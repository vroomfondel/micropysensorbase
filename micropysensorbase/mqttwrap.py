from . import config
from . import wifi

import machine
import sys
import io
if sys.implementation.name != 'micropython':
    # MicroPython has no typing module; annotations are not evaluated on the device
    from typing import Callable

from . import logging, time
from . import resetlog

logger = logging.get_logger(__name__)
logger.setLevel(logging.INFO)

# key is the short module name: __name__ is "micropysensorbase.mqttwrap" since the package migration
if "mqttwrap" in config.get_config_data_dict(config.data, "loglevel"):
    melv: int|None = logging.get_log_level_by_name(
        config.get_config_data_str(config.get_config_data_dict(config.data, "loglevel"), "mqttwrap"))
    if melv is not None:
        logger.setLevel(melv)

# from umqtt.simple import MQTTClient as MQTTClientSimple
# from umqtt.robust import MQTTClient as MQTTClientRobust

#### needed for retain-bit ####
# from umqtt.simple import MQTTException
# taken from https://github.com/micropython/micropython-lib/blob/master/micropython/umqtt.simple/umqtt/simple.py
# and adapted
import struct
import umqtt.simple
class MQTTClientSimple(umqtt.simple.MQTTClient):
    # Wait for a single incoming MQTT message and process it.
    # Subscribed messages are delivered to a callback previously
    # set by .set_callback() method. Other (internal) MQTT
    # messages processed internally.
    def wait_msg(self) -> int:
        assert self.sock is not None

        global _last_rx_ms
        res = self.sock.read(1)
        # not setblocking(True): that clears the timeout and a stalled read blocks forever
        self.sock.settimeout(_sock_timeout_s)
        if res:
            _last_rx_ms = time.ticks_ms()  # type: ignore[attr-defined]
            if _checking:
                _crumb("mqtt_check_msg")  # only now: the rest of the packet is read with a timeout
        if res is None:
            return None  # type: ignore
        if res == b"":
            raise OSError(-1)
        if res == b"\xd0":  # PINGRESP
            sz = self.sock.read(1)[0]
            assert sz == 0
            return None  # type: ignore
        op = res[0]
        if op & 0xF0 != 0x30:
            return op
        sz = self._recv_len()
        topic_len = self.sock.read(2)
        topic_len = (topic_len[0] << 8) | topic_len[1]
        topic = self.sock.read(topic_len)
        sz -= topic_len + 2
        if op & 6:
            pid = self.sock.read(2)
            pid = pid[0] << 8 | pid[1]
            sz -= 2
        msg = self.sock.read(sz)

        # do not ignore retained
        retained = op & 0x01

        if self.cb is not None:
            self.cb(topic, msg, retained == 1)

        if op & 6 == 2:
            pkt = bytearray(b"\x40\x02\0\0")
            struct.pack_into("!H", pkt, 2, pid)
            self.sock.write(pkt)
        elif op & 6 == 4:
            assert 0
        return op



import _thread

lock: _thread.LockType | config.DummyLock = config.DummyLock(name="mqttwrap", loglevel=logging.INFO)
if config.ENABLE_LOCK:
    lock = _thread.allocate_lock()

# Everything runs in ONE thread (timer callbacks via micropython.schedule). If the lock is
# already held here, it is held by ourselves - a call nested into a blocking socket read, or
# a lock that was never released. Waiting would wait forever (seen on mynode: frozen
# in ensure_mqtt_connect "before trying to get lock" until the watchdog reset the node).
# So never wait: skip the call, log who holds the lock, and reset only if it stays held.
# mqtt errors: drop the connection and reconnect on the next call; reset only when
# mqtt keeps failing without a single success for mqtt_fail_reset_after_s (default 300)
_mqtt_budget = resetlog.FailureBudget(
    "mqtt",
    config.get_config_data_int(config.data, "mqtt_fail_reset_after_s") if "mqtt_fail_reset_after_s" in config.data else 300,
)


def _mqtt_failed(where: str, ex: BaseException) -> None:
    if _mqtt_budget.first_fail_ms is None:
        # full traceback only for the first failure of an episode; the repeats (every few seconds
        # while mqtt is down) get the one-line warning from _mqtt_budget.fail() below
        _out = io.StringIO()
        sys.print_exception(ex, _out)
        logger.error(f"{where} failed, dropping the mqtt connection: {_out.getvalue()}")
        del _out
    drop_client()
    _mqtt_budget.fail(f"{where}: {type(ex).__name__} {ex}")


_lock_owner: str | None = None
_lock_skips: int = 0
LOCK_MAX_SKIPS: int = 40  # ~2 min at the 3 s check_msgs period


def _acquire_lock(who: str) -> bool:
    global _lock_owner, _lock_skips
    if lock.acquire(False):
        _lock_owner = who
        _lock_skips = 0
        return True
    _lock_skips += 1
    logger.warning(f"{who}: mqtt lock held by {_lock_owner} - skipping ({_lock_skips}x)")
    if _lock_skips > LOCK_MAX_SKIPS:
        resetlog.reset(f"mqtt lock held by {_lock_owner} for {_lock_skips} calls")
    return False


def _release_lock() -> None:
    global _lock_owner
    _lock_owner = None
    lock.release()


# --- MQTT worker thread (start_thread) ---------------------------------------------------------
# Before: every socket call ran in a scheduled timer callback, so one blocking read/connect froze
# the whole scheduler - WebREPL (its accept runs as a scheduled callback), watchdog feed,
# measurements. Now ONE worker thread owns the socket: connect, publish, check_msg, ping. While
# it blocks in a socket call the GIL is released, so the main thread / scheduler keeps running.
# Calls from any other thread are routed: publish_one() queues, the socket functions are no-ops.
# Before start_thread() (boot, bootcontrol) everything works synchronously as before.
_thread_mode: bool = False
_worker_ident: int = -1
_worker_reset_on_fail: bool = True
_worker_beat_ms: int = 0
_worker_inflight: bool = False
_drop_requested: bool = False
_pending_subs: list[str] = []
_outq: list[tuple[str, str, int, bool]] = []
_outq_lock = _thread.allocate_lock()
# oldest dropped beyond that (measurements while offline); every entry keeps topic + payload alive
OUTQ_MAX: int = config.get_config_data_int(config.data, "mqtt_outq_max") if "mqtt_outq_max" in config.data else 8
WORKER_PERIOD_MS: int = 200
WORKER_STUCK_S: int = 120  # check_msgs resets the node if the worker did not loop for that long
# pause after a failed connect: doubles from MIN to MAX, 0 = connect right away. Without it the
# worker retried every WORKER_PERIOD_MS (dns lookup + log line each) while the broker refused.
CONNECT_BACKOFF_MIN_MS: int = 2_000
CONNECT_BACKOFF_MAX_MS: int = 30_000
_connect_backoff_ms: int = 0
_next_connect_ms: int = 0


_checking: bool = False  # inside check_msg(): wait_msg sets the crumb once data really arrives


def _crumb(phase: str) -> None:
    """breadcrumb of whoever owns the socket: the worker thread has its own (see resetlog.wcrumb)"""
    if _thread_mode:
        resetlog.wcrumb(phase)
    else:
        resetlog.crumb(phase)


def _routed() -> bool:
    """True: called outside the worker while the worker owns the socket"""
    return _thread_mode and not wifi.is_owner()  # see wifi.as_callback


def _enqueue(topic: str, msg: str, qos: int, retain: bool) -> bool:
    _outq_lock.acquire()
    try:
        _outq.append((topic, msg, qos, retain))
        while len(_outq) > OUTQ_MAX:
            dropped = _outq.pop(0)
            logger.warning(f"mqtt queue full - dropped {dropped[0]}")
    finally:
        _outq_lock.release()
    return True


def _dequeue() -> tuple[str, str, int, bool] | None:
    _outq_lock.acquire()
    try:
        return _outq.pop(0) if _outq else None
    finally:
        _outq_lock.release()


def _requeue_front(item: tuple[str, str, int, bool]) -> None:
    _outq_lock.acquire()
    try:
        _outq.insert(0, item)
    finally:
        _outq_lock.release()


def flush(timeout_ms: int = 10_000) -> bool:
    """wait until the worker handed every queued message to the socket (True) or timeout (False).
    Use before an intentional reset, otherwise the queued messages are lost."""
    if not _thread_mode:
        return True
    start: int = time.ticks_ms()  # type: ignore[attr-defined]
    while _outq or _worker_inflight:
        if time.ticks_diff(time.ticks_ms(), start) > timeout_ms:  # type: ignore[attr-defined]
            return False
        time.sleep_ms(50)  # type: ignore[attr-defined]  # releases the GIL - the worker runs
    return True


def worker_stuck() -> bool:
    return _thread_mode and time.ticks_diff(time.ticks_ms(), _worker_beat_ms) > WORKER_STUCK_S * 1000  # type: ignore[attr-defined]


def _worker_fail(where: str, ex: BaseException) -> None:
    if _worker_reset_on_fail:
        _mqtt_failed(where, ex)  # drop + failure budget (resets only after mqtt_fail_reset_after_s)
    else:
        logger.warning(f"mqtt worker: {where} failed: {ex}")
        drop_client()


class _Beat:
    """passed as 'watchdog' into the wifi slot loop: every retry there marks the worker as alive"""
    def feed(self) -> None:
        global _worker_beat_ms
        _worker_beat_ms = time.ticks_ms()  # type: ignore[attr-defined]


_beat = _Beat()


def _worker_step() -> None:
    global _drop_requested, _worker_inflight, _connect_backoff_ms, _next_connect_ms
    if _drop_requested:
        _drop_requested = False
        drop_client()
    if config.DISABLE_INET:
        return
    wifi.periodic_check()
    act: tuple[str, str | None] | None = wifi.take_action()
    if act is not None:
        wifi.run_action(act[0], act[1], watchdog=_beat)  # type: ignore[arg-type]
    if not wifi.wlan.isconnected():
        # the same slot logic as at boot (wifi1 > wifi2 > ...), in safe mode too - before, safe mode
        # never reconnected and normal mode did it in a timer callback, blocking the scheduler.
        # Normal mode: reset after wifi_connect_timeout_s without wifi, safe mode: never.
        drop_client()
        wifi.ensure_wifi_catch_reset(reset_if_wifi_fails=_worker_reset_on_fail, watchdog=_beat)  # type: ignore[arg-type]
        if not wifi.wlan.isconnected():
            return
        _connect_backoff_ms = 0  # wifi is back: try the broker right away
    if _mqttclient is None:
        if _connect_backoff_ms and time.ticks_diff(time.ticks_ms(), _next_connect_ms) < 0:  # type: ignore[attr-defined]
            return
        try:
            ensure_mqtt_catch_reset(reset_if_mqtt_fails=_worker_reset_on_fail)
        except Exception as ex:
            logger.warning(f"mqtt worker: connect failed: {ex}")
        if _mqttclient is None:
            _connect_backoff_ms = min(max(_connect_backoff_ms * 2, CONNECT_BACKOFF_MIN_MS), CONNECT_BACKOFF_MAX_MS)
            _next_connect_ms = time.ticks_add(time.ticks_ms(), _connect_backoff_ms)  # type: ignore[attr-defined]
            return
        _connect_backoff_ms = 0
    while _pending_subs and _mqttclient is not None:
        t: str = _pending_subs[0]
        try:
            _mqttclient.subscribe(topic=t)  # type: ignore
            _pending_subs.pop(0)
        except Exception as ex:
            _worker_fail("subscribe", ex)
            return
    while _mqttclient is not None:
        item = _dequeue()
        if item is None:
            break
        _worker_inflight = True
        try:
            ok: bool = publish_one(item[0], item[1], qos=item[2], retain=item[3],
                                   reset_if_mqtt_fails=_worker_reset_on_fail)
        except Exception as ex:
            ok = False
            _worker_fail("publish", ex)
        finally:
            _worker_inflight = False
        if not ok:
            _requeue_front(item)  # connection gone: send it after the reconnect
            return
    if _mqttclient is not None:
        try:
            check_msg()
            ping_if_needed(threshhold=10, reset_if_mqtt_fails=_worker_reset_on_fail)
        except Exception as ex:
            _worker_fail("check_msg", ex)


def _worker_main() -> None:
    global _worker_ident, _worker_beat_ms
    _worker_ident = _thread.get_ident()  # first: before this, our own calls would be routed
    wifi.owner_ident = _worker_ident
    logger.info("mqtt worker thread running")
    while True:
        _worker_beat_ms = time.ticks_ms()  # type: ignore[attr-defined]
        try:
            _worker_step()
        except Exception as ex:
            _out = io.StringIO()
            sys.print_exception(ex, _out)
            logger.error(f"mqtt worker: {_out.getvalue()}")
            drop_client()
        time.sleep_ms(WORKER_PERIOD_MS)  # type: ignore[attr-defined]


def start_thread(reset_if_mqtt_fails: bool = True) -> bool:
    """hand the socket to a worker thread (config mqtt_thread, default true). reset_if_mqtt_fails
    False (safe mode): failures only drop the connection, never reset."""
    global _thread_mode, _worker_reset_on_fail, _worker_beat_ms
    if _thread_mode:
        return True
    if "mqtt_thread" in config.data and not config.get_config_data_bool(config.data, "mqtt_thread"):
        logger.info("mqtt_thread disabled - socket stays in the timer callbacks")
        return False
    _worker_reset_on_fail = reset_if_mqtt_fails
    _worker_beat_ms = time.ticks_ms()  # type: ignore[attr-defined]
    try:
        stack: int = config.get_config_data_int(config.data, "mqtt_thread_stack") \
            if "mqtt_thread_stack" in config.data else 8192
        _thread.stack_size(stack)  # type: ignore[attr-defined]
        _thread.start_new_thread(_worker_main, ())
    except Exception as ex:
        logger.error(f"could not start the mqtt worker thread, staying synchronous: {ex}")
        return False
    _thread_mode = True
    return True

TELE_PERIOD: int = 60

last_status_gmt: float | None = None

import json
import socket


boottime_gmt: float = time.mktime(time.gmtime())  # type: ignore[attr-defined]
boottime_local_str = time.getisotime(boottime_gmt)

_lastping: int = time.time()  # type: ignore[attr-defined]  # last packet SENT to the broker (wall clock)
# ticks_ms of the last byte received from the broker / of the last PINGREQ: a half-open connection
# still accepts writes, so only incoming data proves that the broker is there (see ping_if_needed)
_last_rx_ms: int = 0
_last_pingreq_ms: int = 0

_mqttclient: MQTTClientSimple | None = None
_keepalive: int = 60
_controlfeed: str | None = None
# mosquitto.qos_max caps the qos of every publish_one (0: never wait for a PUBACK - on a weak
# link the blocking wait in umqtt.simple can hang until the watchdog resets the node)
_qos_max: int = 2
# timeout for every read/write on the mqtt socket (mosquitto.socket_timeout_s)
_sock_timeout_s: float = 5.0  # was 20: on a weak link several 20 s reads add up to minutes
if "socket_timeout_s" in config.get_config_data_dict(config.data, "mosquitto"):
    _sock_timeout_s = float(config.get_config_data_int(config.get_config_data_dict(config.data, "mosquitto"), "socket_timeout_s"))
if "qos_max" in config.get_config_data_dict(config.data, "mosquitto"):
    _qos_max = config.get_config_data_int(config.get_config_data_dict(config.data, "mosquitto"), "qos_max")
_received_commands: list[tuple[int, str, str | None]] = []
# generic topic subscriptions: topic -> handler(topic, msg, retained). Handlers run INSIDE
# check_msg() with the mqtt lock held: they must only store the message, never publish.
_handlers: dict[str, Callable[[str, str, bool], None]] = {}


_client_id: str = "esp32_" + wifi.mac_no_colon
_feed_cache: dict[str, str] = {}  # feedname -> formatted topic (config is static after boot)


def get_client_id() -> str:
    return _client_id
    # import machine
    # return hexlify(machine.unique_id())


def format_with_clientid(topic: str) -> str:
    return topic.format(clientid=get_client_id())


def get_feed(feedname: str) -> str:
    if feedname in _feed_cache:
        return _feed_cache[feedname]
    mos: dict[str, str|float|int] = config.data["mosquitto"]  # type: ignore
    fn: str = mos[feedname]  # type: ignore
    _feed_cache[feedname] = format_with_clientid(fn)
    return _feed_cache[feedname]


def get_feed_opt(feedname: str, default: str) -> str:
    """get_feed() for optional keys that old local configs lack"""
    if feedname in _feed_cache:
        return _feed_cache[feedname]
    mos: dict = config.data["mosquitto"]  # type: ignore
    if feedname not in mos:
        _feed_cache[feedname] = format_with_clientid(default)
        return _feed_cache[feedname]
    return get_feed(feedname)


mosquitto_to_send_base_data: dict = {
    "lat": config.data["mosquitto"]["lat_loc2"],  # type: ignore
    "lon": config.data["mosquitto"]["lon_loc2"],  # type: ignore
    "ele": config.data["mosquitto"]["ele_loc2"],  # type: ignore
}


def pop_cmd_received() -> tuple[int, str, str | None] | None:
    if len(_received_commands) > 0:
        r: tuple[int, str, str | None] = _received_commands.pop(0)
        return r

    return None


def sub_cb(_topic: bytes, _msg: bytes, retained: bool|None = None) -> None:
    logger.debug(f"mqttwrap::sub_cb:called {_topic=} {_msg=} {retained=}")

    # not _lastping: the broker's keepalive only counts what WE send, so a received message
    # must not postpone the next ping
    received_at: int = time.time()  # type: ignore

    msg: str = _msg.decode("utf-8")
    topic = _topic.decode("utf-8")
    logger.info(f"{topic=} {msg=} {retained=}")

    if topic in _handlers:
        try:
            _handlers[topic](topic, msg, bool(retained))
        except Exception as hex_:
            logger.error(f"handler for {topic=} failed: {hex_}")
    elif topic == _controlfeed:
        cmd_arg = msg.split(None, 1)
        cmd: str = cmd_arg[0]
        arg: str | None = None

        if len(cmd_arg) > 1:
            arg = cmd_arg[1]

        logger.info(f"received {cmd=} {arg=} {retained=}")
        if not retained:
            _received_commands.append((received_at, cmd, arg))


def get_ip(host: str, port: int = 80) -> str:
    addr_info: list[tuple[int, int, int, str, tuple[str, int] | tuple[str, int, int, int]]] = socket.getaddrinfo(host, port)
    # fe: tuple[int, int, int, str, tuple[str, int] | tuple[str, int, int, int]] = addr_info[0]
    # fele: tuple[str, int] | tuple[str, int, int, int] = fe[-1]
    # felefe: str = fele[0]
    # return felefe
    return addr_info[0][-1][0]  # type: ignore


def subscribe_topic(topic: str, handler: Callable[[str, str, bool], None]) -> None:
    """register a handler; (re)subscribed on every new client (see ensure_mqtt_connect).
    Subscribes right away if connected - an error there only drops the client, the
    next ensure_mqtt_connect() subscribes again."""
    _handlers[topic] = handler
    if _routed():
        _pending_subs.append(topic)
        return
    if _mqttclient is not None and _acquire_lock("subscribe_topic"):
        try:
            _mqttclient.subscribe(topic=topic)  # type: ignore
        except Exception as ex:
            logger.error(f"subscribe {topic=} failed: {ex}")
            drop_client()
        finally:
            _release_lock()


def ensure_mqtt_connect(watchdog: machine.WDT|None = None, timeout_s: float|None=None) -> None:
    global _mqttclient, _keepalive, _controlfeed, _lastping, lock, _last_rx_ms, _last_pingreq_ms

    if _routed():
        return  # the worker thread connects
    logger.debug(f"mqttwrap.py::ensure_mqtt_connect::called {watchdog=} {timeout_s=}")

    if watchdog:
        watchdog.feed()

    logger.debug("mqttwrap.py::ensure_mqtt_connect::before trying to get lock...")
    if not _acquire_lock("ensure_mqtt_connect"):
        return
    try:
        logger.debug("mqttwrap.py::ensure_mqtt_connect::AFTER trying to get lock...")

        if watchdog:
            watchdog.feed()

        if _mqttclient is None:
            _crumb("mqtt_connect")
            _mqttclient = MQTTClientSimple(
                client_id=get_client_id(),
                server=config.data["mosquitto"]["MOSQUITTO_HOST"],  # type: ignore
                port=config.data["mosquitto"]["MOSQUITTO_PORT"],  # type: ignore
                ssl=None,
                keepalive=_keepalive,
                password=config.data["mosquitto"]["MOSQUITTO_PASSWORD"],  # type: ignore
                user=config.data["mosquitto"]["MOSQUITTO_USERNAME"],  # type: ignore
            )
            if watchdog:
                watchdog.feed()

            _mqttclient.set_callback(sub_cb)

            lwtf: str = config.get_config_data_str(config.get_config_data_dict(config.data, "mosquitto"), "lwtfeed")
            lwtfeed: str = format_with_clientid(lwtf)

            logger.debug(f"mqttwrap.py::ensure_mqtt_connect::lwt_feed: {lwtfeed}")
            _mqttclient.set_last_will(
                topic=lwtfeed,  # type: ignore
                msg="OFFLINE",
                qos=0,
                retain=True,
            )

            logger.debug("mqttwrap.py::ensure_mqtt_connect::before call to .connect()")


            logger.debug(f"mqttwrap.py::ensure_mqtt_connect::before trying to connect to {_mqttclient.server=}:{_mqttclient.port=}")

            # no getaddrinfo() here just for the log: umqtt's connect() resolves the name itself, and
            # every lookup blocks without a timeout we could set

            logger.debug(f"mqttwrap.py::ensure_mqtt_connect::before trying to connect with {_mqttclient.user=} {_mqttclient.pswd=}")
            # never connect without a timeout: umqtt.simple does sock.settimeout(timeout), and None
            # blocks socket connect + CONNACK read forever. Reconnects run inside timer callbacks,
            # so that stalls the whole scheduler (WebREPL, keepalive, watchdog feed) on a weak link.
            if timeout_s is None:
                timeout_s = _sock_timeout_s
            # older umqtt.simple (e.g. the one frozen into the esp32-firmware) has no timeout-param in connect()
            try:
                _mqttclient.connect(clean_session=True, timeout=timeout_s)
            except TypeError:
                logger.debug("mqttwrap.py::ensure_mqtt_connect::umqtt.simple without timeout-param -> retrying without it")
                _mqttclient.connect(clean_session=True)
            logger.debug("mqttwrap.py::ensure_mqtt_connect::after call to .connect()")
            _mqttclient.sock.settimeout(_sock_timeout_s)  # type: ignore
            _last_rx_ms = time.ticks_ms()  # type: ignore[attr-defined]  # CONNACK
            _last_pingreq_ms = _last_rx_ms

            if watchdog:
                watchdog.feed()

            _mqttclient.publish(
                format_with_clientid(config.data["mosquitto"]["lwtfeed"]),  # type: ignore
                "ONLINE",
                qos=0,
                retain=True,
            )

            _controlfeed = format_with_clientid(config.data["mosquitto"]["controlfeed"])  # type: ignore
            _mqttclient.subscribe(
                topic=_controlfeed
            )
            for _t in _handlers:
                _mqttclient.subscribe(topic=_t)
    finally:
        _release_lock()

    if watchdog:
        watchdog.feed()

    # acquires its own lock...
    # ping(reset_if_mqtt_fails=False)

    if watchdog:
        watchdog.feed()


def drop_client() -> None:
    """close the socket; the next ensure_mqtt_connect() builds a new client"""
    global _mqttclient, _drop_requested
    if _routed():
        _drop_requested = True  # the worker owns the socket and closes it
        return
    try:
        if _mqttclient is not None and _mqttclient.sock is not None:
            _mqttclient.sock.close()
    except Exception:
        pass
    _mqttclient = None


def ensure_mqtt_catch_reset(reset_if_mqtt_fails: bool = True, watchdog: machine.WDT|None = None, mqtt_connect_timeout_s: float|None = None) -> None:
    if _routed():
        return  # the worker thread connects
    try:
        ensure_mqtt_connect(watchdog=watchdog, timeout_s=mqtt_connect_timeout_s)
        _crumb("mqtt_idle")
    except Exception as ex:
        # also drops the half-built client: before, a failed connect() left _mqttclient set
        # and the node never tried to connect again
        if reset_if_mqtt_fails:
            _mqtt_failed("mqtt_connect", ex)
        else:
            drop_client()
            raise


def value_to_mqtt_string(
        value: str | float | int | dict, created_at: str | None = None
) -> str:
    d: dict = mosquitto_to_send_base_data.copy()  # ggf. aus performancegründen einfach gar kein copy...
    d["created_at"] = time.getisotimenow() if created_at is None else created_at
    d["value"] = value

    return json.dumps(d)


def publish_one(topic: str, msg: str, qos: int = 1, retain: bool = True, reset_if_mqtt_fails: bool = True, watchdog: machine.WDT|None = None) -> bool:
    """True if the publish was handed to the socket (False: not connected / lock busy / failed).
    With the worker thread running: queued, True (see flush())."""
    global _lastping, _mqttclient, lock

    if _routed():
        return _enqueue(topic, msg, min(qos, _qos_max), retain)

    qos = min(qos, _qos_max)
    logger.debug(f"publish_one {topic=} {len(msg)=} {qos=}")
    if watchdog:
        watchdog.feed()

    if _mqttclient is None:
        logger.warning(f"publish_one {topic=}: not connected - skipped")
        return False
    if not _acquire_lock("publish_one"):
        return False
    try:
        if watchdog:
            watchdog.feed()

        _crumb("mqtt_publish")
        if reset_if_mqtt_fails:
            try:
                _mqttclient.publish(topic=topic, msg=msg, retain=retain, qos=qos)  #type: ignore
                _mqtt_budget.ok()
            except Exception as iex:
                _mqtt_failed("publish", iex)
                return False
        else:
            _mqttclient.publish(topic=topic, msg=msg, retain=retain, qos=qos)  #type: ignore
        _crumb("mqtt_idle")
    finally:
        _release_lock()

    logger.debug(f"published {topic=}")
    _lastping = time.time()  # type: ignore[attr-defined]

    if watchdog:
        watchdog.feed()
    return True


def check_msg(watchdog: machine.WDT|None = None) -> None:
    global _mqttclient, _checking
    if watchdog:
        watchdog.feed()
    if _routed():
        return  # the worker thread reads

    if _mqttclient is None:
        return
    if not _acquire_lock("check_msg"):
        return
    try:
        if watchdog:
            watchdog.feed()

        # no crumb before the read: it is non-blocking, and with nothing to read (the normal case,
        # 5x per second in the worker) two crumbs here rewrote the rtc memory on every loop.
        # wait_msg sets "mqtt_check_msg" when a packet starts; the "mqtt_idle" below then resets it
        # and does nothing if the phase did not change.
        _checking = True
        try:
            _mqttclient.check_msg()  # type: ignore
        finally:
            _checking = False
        _crumb("mqtt_idle")
    finally:
        _release_lock()

    if watchdog:
        watchdog.feed()


def ping(reset_if_mqtt_fails: bool = True, watchdog: machine.WDT|None = None) -> None:
    global _lastping, lock, _mqttclient, _last_pingreq_ms
    now: int = time.time()  # type: ignore[attr-defined]
    if _routed():
        return  # the worker thread pings
    logger.debug("mqttwrap::ping()::trying to get lock...")
    if _mqttclient is None:
        return
    if not _acquire_lock("ping"):
        return
    try:
        logger.debug("mqttwrap::ping()::got lock...")
        if watchdog:
            watchdog.feed()

        # assert _mqttclient is not None
        _crumb("mqtt_ping")
        _last_pingreq_ms = time.ticks_ms()  # type: ignore[attr-defined]
        if reset_if_mqtt_fails:
            try:
                _mqttclient.ping()  # type: ignore
                _mqtt_budget.ok()
            except Exception as ex:
                _mqtt_failed("ping", ex)
                return
        else:
            _mqttclient.ping()  # type: ignore
        _crumb("mqtt_idle")

        _lastping = now

        if watchdog:
            watchdog.feed()
    finally:
        _release_lock()

def ping_if_needed(threshhold: int = 10, reset_if_mqtt_fails: bool = True, watchdog: machine.WDT|None = None) -> None:
    global _keepalive
    global _lastping
    if _routed() or _mqttclient is None:
        return  # the worker thread pings / nothing to ping
    now: int = time.time()  # type: ignore[attr-defined]
    now_ms: int = time.ticks_ms()  # type: ignore[attr-defined]
    rx_age_ms: int = time.ticks_diff(now_ms, _last_rx_ms)  # type: ignore[attr-defined]
    if rx_age_ms > _keepalive * 1500:
        # the pings below went out, but nothing came back (no PINGRESP, PUBACK, message)
        dead = OSError(f"nothing received from the broker for {rx_age_ms // 1000}s")
        if reset_if_mqtt_fails:
            _mqtt_failed("keepalive", dead)
        else:
            logger.warning(f"mqtt: {dead} - dropping the connection")
            drop_client()
        return
    ping_ms: int = (_keepalive - threshhold) * 1000
    # 1st: nothing sent for a while (broker keepalive). 2nd: nothing received for a while, also
    # when we keep publishing with qos 0 - the PINGRESP is the proof of life checked above
    if now - _lastping > _keepalive - threshhold or (
            rx_age_ms > ping_ms and time.ticks_diff(now_ms, _last_pingreq_ms) > ping_ms):  # type: ignore[attr-defined]
        # acquires own lock
        ping(reset_if_mqtt_fails=reset_if_mqtt_fails, watchdog=watchdog)



def send_status_to_mosquitto(include_wifi_scan: bool = True, watchdog: machine.WDT|None = None, also_send_LWT: bool = True) -> None:
    global boottime_local_str, boottime_gmt, last_status_gmt

    ifconfig: tuple = wifi.ensure_wifi_catch_reset(reset_if_wifi_fails=True, watchdog=watchdog)
    ensure_mqtt_catch_reset(reset_if_mqtt_fails=True, watchdog=watchdog)

    statusdata: dict = {
        "wifi": {
            "ip": ifconfig[0],
            "subnet": ifconfig[1],
            "gateway": ifconfig[2],
            "dns": ifconfig[3],
            "strength": wifi.get_wifi_strength(),
            "config": wifi.get_wifi_config(),
        }
    }

    if include_wifi_scan:
        statusdata["wifi_scan"] = wifi.get_wifi_scan()
    else:
        statusdata["wifi_scan"] = None

    rtseconds: int = round(time.time() - boottime_gmt)  # type: ignore[attr-defined]
    statusdata["runtime_seconds"] = rtseconds
    statusdata["running_since"] = boottime_local_str

    statusdata["reboot_pending_in"] = -1
    if config.data["forcerestart_after_running_seconds"] > 0:  # type: ignore
        statusdata["reboot_pending_in"] = (
                config.data["forcerestart_after_running_seconds"] - rtseconds  # type: ignore
        )

    msg: str = value_to_mqtt_string(value=statusdata)

    logger.debug(msg)

    publish_one(
        topic=get_feed("statusfeed"),
        msg=msg,
        qos=1,
        retain=True,
        reset_if_mqtt_fails=True,
        watchdog=watchdog
    )
    # mqttwrap.loop()
    last_status_gmt = time.mktime(time.gmtime())  # type: ignore

    if also_send_LWT:
        publish_one(
            topic=get_feed("lwtfeed"),
            msg="ONLINE",
            qos=1,
            retain=True,
            reset_if_mqtt_fails=True,
            watchdog=watchdog
        )


def check_msgs(reset_if_mqtt_fails: bool = True, watchdog: machine.WDT|None = None) -> None:
    """ also pings if needed """
    global last_status_gmt, TELE_PERIOD

    if watchdog:
        watchdog.feed()

    if reset_if_mqtt_fails and worker_stuck():
        resetlog.reset(f"mqtt worker thread stuck > {WORKER_STUCK_S}s")

    now: float = time.mktime(time.gmtime())  # type: ignore[attr-defined]
    ll: float = -1
    if last_status_gmt:
        ll = now - last_status_gmt

    # logger.debug(f"{last_status_gmt=} now-last_status_gmt={ll} {TELE_PERIOD=}")

    if not last_status_gmt or now - last_status_gmt > TELE_PERIOD:
        send_status_to_mosquitto(include_wifi_scan=False, watchdog=watchdog)
        last_status_gmt = now

    # logger.debug("check_msgs")

    if reset_if_mqtt_fails:
        try:
            check_msg(watchdog=watchdog)
            ping_if_needed(threshhold=10, reset_if_mqtt_fails=True, watchdog=watchdog)
        except OSError as ex:
            # -1: connection closed by the broker; anything else (timeout, ...) leaves the
            # stream out of sync - both: reconnect on the next call
            _mqtt_failed("check_msg", ex)
    else:
        check_msg(watchdog=watchdog)
        ping_if_needed(threshhold=10, reset_if_mqtt_fails=False, watchdog=watchdog)


# def loop():
#     # logger.debug("loop")
#     ifdata: str | None = wifi.ensure_wifi()
#     if not ifdata:
#         logger.error("No wifi connected - sleeping 30s now and then restarting...")
#         time.sleep(30)
#         machine.reset()
#
#     with lock:
#         _mqttclient.check_msg()
#
#     # logger.debug("looped")