import gc
import io
import sys

import micropython


def _apply_staged() -> None:
    """Staged update: put new files next to the live ones as <name>.new with a plain file
    transfer (no REPL needed), then put /lib/micropysensorbase/staged.json = {"<target>": size, ...}
    LAST. At the next boot all of them are renamed into place here - only if every .new is
    complete - and the node resets. Runs before any other package module is imported, uses only
    os/json/machine, so it works whatever versions the other modules have. A half transferred
    .new file is simply ignored, the live module is never written to directly."""
    import os
    import json
    import machine as _m
    marker: str = "/lib/micropysensorbase/staged.json"
    try:
        with open(marker) as f:
            staged: dict = json.load(f)
    except OSError:
        return  # nothing staged
    except Exception as ex:
        print("staged update: bad marker, ignored:", ex)
        try:
            os.remove(marker)
        except OSError:
            pass
        return
    try:
        for target, size in staged.items():
            if os.stat(target + ".new")[6] != size:
                raise ValueError(target + ".new has the wrong size")
    except Exception as ex:
        print("staged update: incomplete, ignored:", ex)
        try:
            os.remove(marker)
        except OSError:
            pass
        return
    for target in staged:
        try:
            try:
                os.remove(target)
            except OSError:
                pass
            os.rename(target + ".new", target)
            print("staged update:", target)
        except Exception as ex:
            print("staged update: rename failed for", target, ex)
    try:
        os.remove(marker)
    except OSError:
        pass
    print("staged update applied - resetting")
    _m.reset()  # not via resetlog: its module may just have been replaced


_apply_staged()

from . import logging, time
from .time import sleep  # type: ignore[attr-defined]
from machine import Timer, WDT
import machine

from . import mqttwrap
from . import wifi
from . import config
from . import resetlog
from . import bootcontrol

import _thread

DISABLED_AUTO_SETUP: bool = False

logger = logging.get_logger(__name__)
logger.setLevel(logging.INFO)

if __name__ in config.get_config_data_dict(config.data, "loglevel"):
    melv: int|None = logging.get_log_level_by_name(
        config.get_config_data_str(config.get_config_data_dict(config.data, "loglevel"), "main"))
    if melv is not None:
        logger.setLevel(melv)

mainc: int = 0
logger.debug(f"main.py::{mainc}::STARTING")
mainc += 1


DISABLE_INET: bool = False

if "disable_inet" in config.data and config.get_config_data_bool(config.data, "disable_inet"):
    DISABLE_INET = True

if "disable_autosetup" in config.data:
    if config.get_config_data_bool(config.data, "disable_autosetup"):
        DISABLED_AUTO_SETUP = True
        logger.info(f"{DISABLED_AUTO_SETUP=} ENABLED")
    else:
        logger.info(f"{DISABLED_AUTO_SETUP=}")
else:
    logger.info(f"{DISABLED_AUTO_SETUP=} since not found in config")


msgtimer: Timer = Timer(0)
measuretimer: Timer = Timer(1)
reboottimer: Timer = Timer(2)
rebootfallbacktimer: Timer = Timer(3)
# esp32: four hardware-timers available

lock: _thread.LockType | config.DummyLock = config.DummyLock(name="main", loglevel=logging.INFO)
WATCHDOG: WDT|None = None

def reboot_callback(_: object=None) -> None:
    micropython.schedule(wifi.as_callback, (reboot_trigger, None))


def reboot_hard_callback(_: object=None) -> None:
    """for a hard timer: runs in the interrupt, must not allocate memory"""
    machine.reset()


def reboot_soft_callback(_: object=None) -> None:
    """for a soft timer: like reboot_hard_callback, but can also report the reason"""
    try:
        resetlog.reset("scheduled restart fallback")
    finally:
        machine.reset()


def reboot_trigger(_: object=None) -> None:
    timestring: str = time.getisotimenow()
    logger.info(f"{timestring}::rebooting...")
    if mqttwrap is not None:
        mqttwrap.publish_one(
            topic=mqttwrap.get_feed("loggingfeed"),
            msg=f"rebooting at {timestring}",
            retain=True,
            qos=1,
            reset_if_mqtt_fails=True
        )
        mqttwrap.flush(5_000)
    resetlog.reset("scheduled restart (forcerestart_after_running_seconds)")


_last_diag_ms: int = 0


def diag() -> None:
    """health line every 5 s: always into the RTC memory (so the lastreset feed shows the
    state shortly before a crash) and to the log - which includes the udp log if enabled
    (udp=- in the line when it is not)"""
    global _last_diag_ms
    now: int = time.ticks_ms()  # type: ignore[attr-defined]
    if time.ticks_diff(now, _last_diag_ms) < 5000:  # type: ignore[attr-defined]
        return
    _last_diag_ms = now
    try:
        rssi: object = wifi.wlan.status("rssi") if wifi.wlan.isconnected() else None
    except Exception:
        rssi = "?"
    d: str = f"up={now // 1000}s mem={gc.mem_free()} rssi={rssi} wst={wifi.wlan.status()}" \
        + f" conn={wifi.wlan.isconnected()} mqtt={mqttwrap._mqttclient is not None} udp={logging.udp_stats()}"
    logger.info(f"DIAG {d}")
    resetlog.set_diag(d)


def wifi_command(kind: str, arg: str | None) -> None:
    """rescanwifi / switchap: the mqtt worker thread executes it; without the worker we run it here"""
    wifi.request_action(kind, arg)
    if not mqttwrap._thread_mode:
        act: tuple[str, str | None] | None = wifi.take_action()
        if act is not None:
            wifi.run_action(act[0], act[1], watchdog=WATCHDOG)


def check_msgs(_: object=None) -> None:
    global lock, DISABLE_INET, WATCHDOG

    if WATCHDOG:
        WATCHDOG.feed()

    try:
        diag()
    except Exception as dex:
        logger.error(f"diag failed: {dex}")

    if DISABLE_INET:
        return

    logger.debug("check_msgs")

    if lock.locked():
        logger.debug("main.py()::check:msgs::already LOCKED...")
        return

    acquired: bool = False
    try:
        # never wait (single thread: a held lock is held by ourselves, see mqttwrap._acquire_lock)
        acquired = lock.acquire(False)
    except Exception as ex:
        _out = io.StringIO()
        sys.print_exception(ex)
        sys.print_exception(ex, _out)

        logger.error(_out.getvalue())

    gc.collect()

    if acquired:
        logger.debug("main.py()::check:msgs::lock acquired...")
        try:
            #with lock:
            logger.debug("main.py()::check:msgs::LOCK acquired...")
            wifi.ensure_wifi_catch_reset(reset_if_wifi_fails=True, watchdog=WATCHDOG)
            if WATCHDOG:
                WATCHDOG.feed()

            logger.debug("main.py()::check:msgs::ensuring mqtt_connect...")
            mqttwrap.ensure_mqtt_catch_reset(reset_if_mqtt_fails=True, watchdog=WATCHDOG)
            if WATCHDOG:
                WATCHDOG.feed()

            logger.debug("main.py()::check:msgs::check_msgs called...")
            mqttwrap.check_msgs(reset_if_mqtt_fails=True, watchdog=WATCHDOG)  # check for connect-error!
            if WATCHDOG:
                WATCHDOG.feed()

            ts_cmd_arg: tuple[int, str, str | None] | None

            while True:
                logger.debug("main.py()::check:msgs::while...")
                ts_cmd_arg = mqttwrap.pop_cmd_received()
                if ts_cmd_arg is None:
                    break

                cmd: str = ts_cmd_arg[1]
                if cmd == "reboot" or cmd == "reset":
                    logger.info("reboot command received...")
                    reboot_trigger()
                elif cmd == "switchap":
                    logger.info(f"switchap command received arg={ts_cmd_arg[2]}")
                    wifi_command("switch", ts_cmd_arg[2])
                elif cmd == "rescanwifi":
                    logger.info("rescanwifi command received...")
                    wifi_command("rescan", ts_cmd_arg[2])
                elif cmd in ("safe", "nomeasure", "normal", "update"):
                    # non-retained only (sub_cb drops retained commands): publish the retained
                    # bootcontrol message and reboot; the boot path applies it
                    logger.info(f"{cmd} command received...")
                    bootcontrol.command(cmd)
                else:
                    logger.warning(f"unknown command: {cmd} arg={ts_cmd_arg[2]}")

        except Exception as ex:
            _out = io.StringIO()
            sys.print_exception(ex)
            sys.print_exception(ex, _out)

            logger.error(_out.getvalue())
        except KeyboardInterrupt:
            # Ctrl-C from a (Web)REPL session lands in whatever runs at that moment - also in
            # this callback. Not an Exception subclass: without this and the finally the lock
            # stayed held for good and check_msgs returned early forever (no mqtt commands).
            logger.warning("check_msgs interrupted by Ctrl-C")
        finally:
            lock.release()
    else:
        # not lock acquired
        logger.debug("main.py()::check:msgs::lock NOT acquired...")
        return

    if WATCHDOG:
        WATCHDOG.feed()


def check_msgs_callback(_: object=None) -> None:
    global WATCHDOG
    # logger.debug(f"{type(trigger)=} {trigger=}")
    # DEBUG:__main__:type(trigger)=<class 'Timer'> trigger=Timer(0, mode=PERIODIC, period=3000)

    # feed BEFORE scheduling, like measure_callback does: once the main thread
    # blocks (e.g. a umqtt read without timeout), the schedule-queue fills up and
    # micropython.schedule() raises in here. A feed placed after it would never
    # run again, so the wdt panics 30s later instead of surviving the stall.
    if WATCHDOG:
        WATCHDOG.feed()

    micropython.schedule(wifi.as_callback, (check_msgs, None))

############################# end of boilerplate #############################

logger.debug(f"main.py::{mainc}::After boilerplate")
mainc += 1

# MEASURE_TELE_PERIOD: int = 300
MEASURE_TELE_PERIOD_S: int = 60
CHCKMSGS_PERIOD_MS: int = 3_000
MEASURETIMER_PERIOD_MS: int = 10_000

if "measure_tele_period_s" in config.data:
    MEASURE_TELE_PERIOD_S = config.get_config_data_int(config.data, "measure_tele_period_s")
if "chckmsgs_period_ms" in config.data:
    CHCKMSGS_PERIOD_MS = config.get_config_data_int(config.data, "chckmsgs_period_ms")
if "measuretimer_period_ms" in config.data:
    MEASURETIMER_PERIOD_MS = config.get_config_data_int(config.data, "measuretimer_period_ms")

logger.debug(f"main.py::{mainc}::Before setup definition")
mainc += 1

def setup(with_measurements: bool = True) -> None:
    global msgtimer, measuretimer, MEASURETIMER_PERIOD_MS, CHCKMSGS_PERIOD_MS
    global DISABLE_INET, WATCHDOG, lock

    if config.ENABLE_WATCHDOG:
        WATCHDOG = WDT(timeout=30_000)

    if config.ENABLE_LOCK:
        lock = _thread.allocate_lock()

    logger.debug("main::setup()")

    # from here on a worker thread owns the mqtt socket (see mqttwrap.start_thread)
    mqttwrap.start_thread(reset_if_mqtt_fails=True)

    check_msgs()

    if WATCHDOG:
        WATCHDOG.feed()

    msgtimer.init(
        period=CHCKMSGS_PERIOD_MS, mode=machine.Timer.PERIODIC, callback=check_msgs_callback
    )

    if with_measurements:
        # better put that classes
        gc.collect()  # grosses modul: vorher aufraeumen
        from . import measurements
        measurements.WATCHDOG = WATCHDOG
        if config.ENABLE_LOCK:
            measurements.lock = _thread.allocate_lock()

        measurements.DISABLE_INET = DISABLE_INET

        import micropython

        micropython.mem_info()
        # A failing sensor-setup must not pass for a healthy device: msgtimer and mqtt are
        # already running at this point, so an uncaught exception here leaves the node
        # reporting ONLINE with a growing runtime while it silently never measures anything.
        # Swallow it, but make the failure loud on the logging-feed.
        try:
            measurements.setup_pins()
        except Exception as ex:
            _out = io.StringIO()
            sys.print_exception(ex)
            sys.print_exception(ex, _out)

            logger.error(_out.getvalue())

            if not DISABLE_INET:
                try:
                    mqttwrap.publish_one(
                        topic=mqttwrap.get_feed("loggingfeed"),
                        msg=f"SETUP_PINS FAILED at {time.getisotimenow()}: {ex}",
                        retain=True,
                        qos=1,
                        reset_if_mqtt_fails=False,
                    )
                except Exception as pex:
                    logger.error(f"could not publish setup_pins-failure: {pex}")
        micropython.mem_info()


        if WATCHDOG:
            WATCHDOG.feed()

        # measurement will be executed each MEASURETIMER_PERIOD_MS; MEASURE_TELE_PERIOD will be checked if "overdue";
        # also if threshold since last sent measurement is exceeeded
        # better put internals (ina etc. into method/class)
        if measurements.ina is not None or measurements.dht11 is not None or measurements.dht22 is not None:
            measuretimer.init(
                period=MEASURETIMER_PERIOD_MS, mode=machine.Timer.PERIODIC, callback=measurements.measure_callback
            )

    start_force_restart_timers()

def start_force_restart_timers() -> None:
    if config.get_config_data_int(config.data, "forcerestart_after_running_seconds") > 0:
        reboottimer.init(
            period=config.get_config_data_int(config.data, "forcerestart_after_running_seconds") * 1_000,
            mode=machine.Timer.ONE_SHOT,
            callback=reboot_callback,
        )
        # Rückfall, falls reboot_trigger nicht bis zum Reset kommt. Als Hard-Timer greift er auch bei
        # blockiertem Scheduler. Kann das Board das nicht (esp32: bis 1.24 TypeError, ab 1.28 ValueError),
        # dann als Soft-Timer: hilft bei Exception/voller Schedule-Queue, den Rest fängt der Watchdog ab.
        fallback_ms: int = (config.get_config_data_int(config.data, "forcerestart_after_running_seconds") + 300) * 1_000
        try:
            rebootfallbacktimer.init(
                period=fallback_ms,
                mode=machine.Timer.ONE_SHOT,
                callback=reboot_hard_callback,
                hard=True,  # type: ignore[call-arg]
            )
        except (TypeError, ValueError) as ex:
            logger.info(f"no hard timer ({ex}), using a soft timer as reboot fallback")
            rebootfallbacktimer.init(
                period=fallback_ms,
                mode=machine.Timer.ONE_SHOT,
                callback=reboot_soft_callback,
            )

    # tim2 = Timer(-1)
    # tim2.init(period=30000, mode=Timer.PERIODIC, callback=lambda t: mqttclient.ping())
    # tim.deinit()

    if WATCHDOG:
        WATCHDOG.feed()

def whoami() -> str:
    ret: str = wifi.wlan.config("hostname") + "\t" + mqttwrap.boottime_local_str
    logger.info(ret)
    return ret


def publish_last_reset() -> None:
    """why did the previous run end? retained on the lastreset feed (see resetlog.py)"""
    try:
        import json
        d: dict = dict(resetlog.LAST)
        d["boot_at"] = time.getisotimenow()
        feed: str = mqttwrap.get_feed("lastresetfeed") if "lastresetfeed" in config.get_config_data_dict(config.data, "mosquitto") \
            else mqttwrap.format_with_clientid("esp32/{clientid}/lastreset")  # type: ignore
        logger.info(f"last reset: {d}")
        mqttwrap.publish_one(topic=feed, msg=json.dumps(d), retain=True, qos=0, reset_if_mqtt_fails=True)
    except Exception as ex:
        logger.error(f"could not publish the last reset: {ex}")


def setup_wifi_and_mqtt(mqtt_connect_timeout_s: int| None=30) -> None:
    global mainc

    from . import meminfo

    if not DISABLE_INET:
        logger.debug(f"main.py::{mainc}::BEFORE wifi.ensure_wifi_catch_reset()")
        mainc += 1

        wifi.ensure_wifi_catch_reset()  # without WATCHDOG for the first run!

        meminfo.main()

        logger.debug(f"main.py::{mainc}::BEFORE mqttwrap.ensure_mqtt_catch_reset()")
        mainc += 1
        mqttwrap.ensure_mqtt_catch_reset(watchdog=None, mqtt_connect_timeout_s=mqtt_connect_timeout_s)  # without WATCHDOG for the first run!
        publish_last_reset()

    logger.debug(f"main.py::{mainc}::After INET_CHECK")
    mainc += 1

SAFE_PERIOD_MS: int = 10_000
SAFE_STATUS_PERIOD_S: int = 60
_safe_started_ms: int = 0
_safe_failsafe_s: int = 0  # >0: leave safe mode after that many seconds (crash-loop failsafe)
_safe_last_status_ms: int = 0
_safe_busy: bool = False


def safe_job(_: object = None) -> None:
    """light periodic job of safe mode: control messages + status about once a minute. No
    resets on failures (only the failsafe-over reset, the safe mode watchdog and the forced restart)."""
    global _safe_busy, _safe_last_status_ms
    if _safe_busy:
        return
    _safe_busy = True
    try:
        now: int = time.ticks_ms()  # type: ignore[attr-defined]
        try:
            diag()
        except Exception as dex:
            logger.error(f"diag failed: {dex}")

        if _safe_failsafe_s > 0 and time.ticks_diff(now, _safe_started_ms) > _safe_failsafe_s * 1000:  # type: ignore[attr-defined]
            resetlog.reset("failsafe over, trying normal mode", benign=True)

        if not DISABLE_INET and wifi.wlan.isconnected():
            mqttwrap.ensure_mqtt_catch_reset(reset_if_mqtt_fails=False)
            mqttwrap.check_msg()
            if mqttwrap._mqttclient is not None:
                mqttwrap.ping_if_needed(threshhold=10, reset_if_mqtt_fails=False)
                if _safe_last_status_ms == 0 or time.ticks_diff(now, _safe_last_status_ms) >= SAFE_STATUS_PERIOD_S * 1000:  # type: ignore[attr-defined]
                    _safe_last_status_ms = now or 1
                    mqttwrap.send_status_to_mosquitto(include_wifi_scan=False)
            while True:
                ts_cmd_arg: tuple[int, str, str | None] | None = mqttwrap.pop_cmd_received()
                if ts_cmd_arg is None:
                    break
                cmd: str = ts_cmd_arg[1]
                if cmd == "reboot" or cmd == "reset":
                    reboot_trigger()
                elif cmd == "switchap":
                    wifi_command("switch", ts_cmd_arg[2])
                elif cmd == "rescanwifi":
                    wifi_command("rescan", ts_cmd_arg[2])
                elif cmd in ("safe", "nomeasure", "normal", "update"):
                    bootcontrol.command(cmd)
                else:
                    logger.warning(f"safe mode: ignoring command {cmd}")
    except Exception as ex:
        _out = io.StringIO()
        sys.print_exception(ex, _out)
        logger.error(f"safe_job failed: {_out.getvalue()}")
        try:
            mqttwrap.drop_client()
        except Exception:
            pass
    finally:
        _safe_busy = False


def safe_callback(_: object = None) -> None:
    try:
        micropython.schedule(wifi.as_callback, (safe_job, None))
    except Exception:
        pass  # schedule queue full: skip this tick


def setup_safe(source: str) -> None:
    """minimal mode: WiFi + WebREPL (from boot.py) + safe_job; no 30 s watchdog, no measurements"""
    global _safe_started_ms, _safe_failsafe_s
    logger.warning(f"SAFE MODE ({source}): no measurements")
    _safe_started_ms = time.ticks_ms()  # type: ignore[attr-defined]
    # every safe mode is limited, not only the crash-loop failsafe: a safe mode from a retained
    # bootcontrol message stayed until the 3 h forced restart otherwise
    _safe_failsafe_s = config.get_config_data_int(config.data, "failsafe_duration_s") \
        if "failsafe_duration_s" in config.data else 600
    # the failsafe-over reset runs in safe_job, i.e. only while the scheduler works. A watchdog that is
    # NEVER fed bounds a hang there (e.g. a blocking socket call): it resets in hardware after
    # safe_hard_s, whatever the scheduler does. Started first, so it also covers the lines below.
    # Do not assign it to WATCHDOG: that one gets fed.
    safe_hard_s: int = config.get_config_data_int(config.data, "safe_hard_reset_s") \
        if "safe_hard_reset_s" in config.data else _safe_failsafe_s + 600
    if safe_hard_s > 0:
        try:
            WDT(timeout=safe_hard_s * 1_000)
            logger.warning(f"SAFE MODE: leaving after {_safe_failsafe_s}s, watchdog reset after {safe_hard_s}s")
        except Exception as ex:
            logger.error(f"safe mode watchdog not available: {ex}")
    mqttwrap.start_thread(reset_if_mqtt_fails=False)
    msgtimer.init(period=SAFE_PERIOD_MS, mode=machine.Timer.PERIODIC, callback=safe_callback)
    start_force_restart_timers()


def apply_bootcontrol() -> tuple[str, str]:
    """decide the boot mode (retained bootcontrol message / crash loop) and report it.
    Returns (mode, source); "update" never returns (resets)."""
    mode, source, once, detail = bootcontrol.decide()
    try:
        if once and source == "retained":
            if not bootcontrol.clear_retained():
                if mode == "update":
                    # without the clear: update -> reboot -> update forever
                    detail = "update skipped: could not clear the retained bootcontrol message"
                    logger.error(detail)
                    mode = "normal"
                    source = "default"
                else:
                    logger.warning("could not clear the retained bootcontrol message")
        if mode == "update":
            bootcontrol.publish_state("update", source, "updating")
            bootcontrol.run_update()  # resets
            mode = "normal"  # only if reset did not happen
        bootcontrol.publish_state(mode, source, detail)
    except Exception as ex:
        logger.error(f"apply_bootcontrol: {ex}")
    return mode, source


def main() -> None:
    logger.debug("START::main.py::main()")

    import micropython

    micropython.mem_info()
    setup_wifi_and_mqtt()
    micropython.mem_info()

    if DISABLED_AUTO_SETUP:
        logger.debug("DISABLED AUTO SETUP")
    else:
        mode, source = apply_bootcontrol()
        if mode == "safe":
            setup_safe(source)
            return
        logger.debug("main.py::calling setup()")
        setup(with_measurements=(mode != "nomeasure"))  # also calls setup_pins
        logger.debug("main.py::setup() done.")

        if mode == "nomeasure":
            logger.warning("NOMEASURE MODE: measurements not imported")
            return

        logger.debug("main.py::calling import .measurements.main")

        from .measurements import main as measurements_main
        logger.debug("main.py::calling .measurements.main()")
        measurements_main()

        logger.debug("main.py::DONE::calling .measurements.main()")


    logger.debug("DONE::main::main()")


logger.debug(f"main.py::{mainc}::Before __name__ == \"__main__\"")
mainc += 1

if __name__ == "__main__":
    main()

