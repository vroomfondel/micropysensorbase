import gc
import sys
import io
import network
from . import config
import machine
import ubinascii

wlan = network.WLAN(network.STA_IF)
wlan.active(True)

# "wifi_power_save": false (default, also when the key is missing) -> no modem sleep
# (more current, but on a weak link the sleeping radio is a known source of stalls in
# the network stack). Set it to true to keep the ESP-IDF default modem sleep.
if not ("wifi_power_save" in config.data and config.get_config_data_bool(config.data, "wifi_power_save")):
    try:
        wlan.config(pm=network.WLAN.PM_NONE)  # type: ignore[attr-defined]
    except Exception as _pmex:
        print(f"wifi: could not switch off power save: {_pmex}")

wlan_scanlist: list[str] = ["wifi1", "wifi2", "wifi3"]

from micropysensorbase import logging, time
from . import resetlog

# an unexpected exception in ensure_wifi() is retried; reset only if it persists
_wifi_budget = resetlog.FailureBudget("wifi", 300)

# einmal beim import lesen statt bei jedem ensure_wifi()-tick (config ist nach dem boot statisch)
# 0 = ohne Frist (altes Verhalten); sonst gibt ensure_wifi None zurück und ensure_wifi_catch_reset setzt zurück
_WIFI_CONNECT_TIMEOUT_S: int = config.get_config_data_int(config.data, "wifi_connect_timeout_s") if "wifi_connect_timeout_s" in config.data else 600
# wifi_select_by_rssi (default false): try the configured SSIDs strongest first
_WIFI_SELECT_BY_RSSI: bool = config.get_config_data_bool(config.data, "wifi_select_by_rssi") if "wifi_select_by_rssi" in config.data else False

# rescanwifi / switchap (see README "Remote maintenance"); all ints, old local configs lack them
_ROAM_MIN_GAIN_DB: int = config.get_config_data_int(config.data, "wifi_roam_min_gain_db") if "wifi_roam_min_gain_db" in config.data else 8
_SWITCH_TIMEOUT_S: int = config.get_config_data_int(config.data, "wifi_switch_timeout_s") if "wifi_switch_timeout_s" in config.data else 20
_ACTION_MIN_INTERVAL_S: int = config.get_config_data_int(config.data, "wifi_action_min_interval_s") if "wifi_action_min_interval_s" in config.data else 60
_RESCAN_PERIOD_S: int = config.get_config_data_int(config.data, "wifi_rescan_period_s") if "wifi_rescan_period_s" in config.data else 0
_RESCAN_BELOW_RSSI: int = config.get_config_data_int(config.data, "wifi_rescan_below_rssi") if "wifi_rescan_below_rssi" in config.data else -75

logger = logging.get_logger(__name__)
logger.setLevel(logging.DEBUG)

mac: str = ubinascii.hexlify(network.WLAN().config('mac'), ':').decode()  # type: ignore
mac_no_colon: str = mac.replace(':', '')
logger.info(f"MAC: {mac}")

# wlan.config(reconnects=5)

if "hostname" in config.data:
    wlan.config(hostname=config.data['hostname'])
elif "hostnameprefix" in config.data:
    wlan.config(hostname=f"{config.data['hostnameprefix']}{mac_no_colon}")
else:
    wlan.config(hostname=f"esp32_{mac_no_colon}")

boot_ssd_enabled: bool = False

if "boot_ssd" in config.data and config.get_config_data_bool(config.data, "boot_ssd"):
    try:
        import boot_ssd
        boot_ssd_enabled = True
    except Exception as ex:
        _out = io.StringIO()
        sys.print_exception(ex)
        sys.print_exception(ex, _out)

        logger.error(_out.getvalue())


def get_wifi_strength() -> object|None:
    global wlan
    try:
        return wlan.status('rssi')

    except Exception as ex:
        logger.exception(str(ex))
        return None

def get_wifi_scan() -> list[dict]|None:
    global wlan
    ret: list[dict] = []
    try:
        scaninfo = wlan.scan()
        for i in scaninfo:
            ssid, bssid, channel, RSSI, authmode, hidden = i
            bssid_s = ubinascii.hexlify(bssid)

            ret.append({"ssid": ssid, "bssid": bssid_s, "channel": channel, "rssi": RSSI})
            logger.info(f"{ssid=} bssid={bssid_s} {channel=} {RSSI=} {authmode=} {hidden=}")
    except Exception as ex:
        return None

    return ret

def get_wifi_config() -> dict:
    global wlan
    global mac
    ret: dict = {"mac": None, "ssid": None, "channel": None, "reconnects": None, "hostname": None}

    #logger.info(wlan.config())

    for k in ret.keys():
        if k == "mac":
            ret[k] = mac
        else:
            ret[k] = wlan.config(k)

    return ret

# BSSID / slot of the last successful wlan.connect() (MicroPython cannot report the BSSID of the current AP)
connected_bssid: bytes | None = None
connected_slot: str | None = None

# pending request for the worker thread (last one wins), see request_action()
_action: tuple[str, str | None] | None = None
_last_action_ms: int | None = None
_last_periodic_ms: int | None = None


def scan_entries() -> list[tuple[str, bytes, int, int]]:
    """one scan: (ssid, bssid, rssi, channel) per access point; [] if the scan failed"""
    entries: list[tuple[str, bytes, int, int]] = []
    gc.collect()  # scan-ergebnis ist eine groessere allokation
    try:
        for ssid_b, bssid_b, channel, RSSI, authmode, hidden in wlan.scan():
            entries.append((ssid_b.decode("utf-8", "replace"), bssid_b, RSSI, channel))
    except Exception as scex:
        logger.error(f"wifi scan failed: {scex}")
    return entries


def best_from_entries(entries: list[tuple[str, bytes, int, int]]) -> dict[str, tuple[int, bytes, int]]:
    """ssid -> (rssi, bssid, channel) of the strongest access point per SSID"""
    best: dict[str, tuple[int, bytes, int]] = {}
    for s_name, bssid_b, RSSI, channel in entries:
        if s_name not in best or best[s_name][0] < RSSI:
            best[s_name] = (RSSI, bssid_b, channel)
    return best


def scan_best() -> dict[str, tuple[int, bytes, int]]:
    return best_from_entries(scan_entries())


def all_slots() -> list[tuple[str, str]]:
    """(slot, ssid) of every configured slot, regardless of retries"""
    ret: list[tuple[str, str]] = []
    for w in wlan_scanlist:
        if w in config.data:
            ret.append((w, config.get_config_data_str(config.get_config_data_dict(config.data, w), "SSID")))
    return ret


def slot_candidates(best: dict, by_rssi: bool = False) -> list[tuple[str, str, int]]:
    """(slot, ssid, retries) of the slots with retries > 0 in priority order"""
    slots: list[tuple[str, str, int]] = []
    for w in wlan_scanlist:
        if w not in config.data:
            continue
        wd: dict = config.get_config_data_dict(config.data, w)
        r: int = config.get_config_data_int(wd, "retries")
        if r <= 0:
            continue
        slots.append((w, config.get_config_data_str(wd, "SSID"), r))
    if by_rssi:
        # stable sort: visible ones by rssi (strongest first), unseen keep config order behind them
        slots.sort(key=lambda t: -best[t[1]][0] if t[1] in best else 1000)
    return slots


def ensure_wifi(watchdog: machine.WDT|None = None) -> tuple|None:
    # global data
    global wlan, wlan_scanlist, boot_ssd_enabled, connected_bssid, connected_slot

    ret: tuple | None = None if not wlan.isconnected() else wlan.ifconfig()

    if watchdog:
        watchdog.feed()

    # 0 = ohne Frist (altes Verhalten); sonst gibt ensure_wifi None zurück und ensure_wifi_catch_reset setzt zurück
    timeout_s: int = _WIFI_CONNECT_TIMEOUT_S
    started_ms: int = time.ticks_ms()  # type: ignore[attr-defined]

    if not wlan.isconnected():
        connected_bssid = None  # unknown until the connect below succeeds
        connected_slot = None
        if is_owner():  # the mqtt worker reconnects: its own crumb, not the one of the main thread
            resetlog.wcrumb("wifi_connect")
        else:
            resetlog.crumb("wifi_connect")

    # wifi_select_by_rssi (default false): try the configured SSIDs strongest first instead of
    # strictly in the order wifi1 > wifi2 > wifi3. SSIDs not seen in the scan come last, in config order.
    by_rssi: bool = _WIFI_SELECT_BY_RSSI

    while not wlan.isconnected():
        attempted: bool = False

        # one scan per round: best (rssi, bssid) per ssid; within an SSID the strongest BSSID is used
        best: dict = scan_best()
        if watchdog:
            watchdog.feed()

        slots: list = slot_candidates(best, by_rssi)  # (slot, ssid, retries)
        logger.info("wifi candidates: " + ", ".join(
            f"{t[0]}={t[1]}({best[t[1]][0] if t[1] in best else 'not seen'})" for t in slots))

        for w, wanted_ssid, retries in slots:
            if wlan.isconnected():
                break

            if timeout_s > 0 and time.ticks_diff(time.ticks_ms(), started_ms) > timeout_s * 1000:  # type: ignore[attr-defined]
                logger.error(f"no WIFI after {timeout_s}s, giving up")
                return None

            attempted = True

            _bssid = best[wanted_ssid][1] if wanted_ssid in best else None

            if _bssid is None:
                logger.info(
                    f'connecting to network {wanted_ssid} bssid=NONE...')  # or just scan and connect to best ?!
            else:
                logger.info(
                    f'connecting to network {wanted_ssid} bssid={ubinascii.hexlify(_bssid)}...')  # or just scan and connect to best ?!

            apssid = wanted_ssid  # config.data[w]["SSID"]

            try:
                if boot_ssd_enabled and boot_ssd.ssd:
                    boot_ssd.ssd.fill(0)
                    boot_ssd.ssd.text(f"Connecting WiFi", 0, 0, 1)
                    boot_ssd.ssd.text(f"SSID: {apssid}", 0, 9, 1)
                    boot_ssd.ssd.show()
            except Exception as exx:
                logger.error(str(exx))

            pw: str = config.get_config_data_str(config.get_config_data_dict(config.data, w), "password")

            wlan.connect(apssid, pw, bssid=_bssid)
            for _ in range(retries):
                if watchdog:
                    watchdog.feed()

                if wlan.isconnected():
                    ret = wlan.ifconfig()
                    connected_bssid = _bssid
                    connected_slot = w
                    update_udplog()  # new wifi = new network = other receiver address
                    logger.info(f'network config: wlan.ifconfig()={ret}')  # (ip, subnet, gateway, dns)
                    logger.info(f"WIFI-Strength: wlan.status('rssi')={wlan.status('rssi')}")
                    # wlan.status()
                    # ensureWEBREpl()

                    try:
                        if boot_ssd_enabled and boot_ssd.ssd:
                            boot_ssd.ssd.text(f"Connected.", 0, 18, 1)
                            boot_ssd.ssd.show()
                    except Exception as exx:
                        logger.error(str(exx))

                    break
                else:
                    time.sleep(1)  # type: ignore[attr-defined]
            else:
                logger.info("disonnecting WIFI")
                wlan.disconnect()

        if not attempted:
            logger.error("no WIFI slot with retries > 0")
            if watchdog:
                watchdog.feed()
            time.sleep(1)  # type: ignore[attr-defined]

    # nicht ret: verbindet sich der ESP32 von selbst neu (auto-reconnect), endet die Schleife
    # über "if wlan.isconnected(): break", ohne dass ret gesetzt wurde -> falsches "WIFI FAILED" + Reset
    return wlan.ifconfig() if wlan.isconnected() else None

def update_udplog() -> None:
    """point the udp log at the receiver for the wifi we are in right now.

    "udplog": {"enabled": true, "port": 5140, "hosts": {"<SSID>": "<ip>", ...}, "host": "<fallback ip>"}
    - each wifi is a different network, so the receiver has a different address in each"""
    if "udplog" not in config.data:
        return
    try:
        ul: dict = config.get_config_data_dict(config.data, "udplog")
        if not config.get_config_data_bool(ul, "enabled"):
            return
        ssid: str = wlan.config("ssid")
        hosts: dict = ul["hosts"] if "hosts" in ul else {}
        host: str | None = hosts[ssid] if ssid in hosts else (ul["host"] if "host" in ul else None)
        if not host:
            logger.warning(f"udplog: no host for wifi {ssid}")
            return
        port: int = config.get_config_data_int(ul, "port")
        prefix: str = (config.data["hostname"] if "hostname" in config.data else mac_no_colon) + " "  # type: ignore
        logging.set_udp_target(host, port, prefix)
        logger.info(f"udplog -> {host}:{port} (wifi {ssid})")
    except Exception as ex:
        logger.error(f"udplog setup failed: {ex}")


# ident of the thread that owns the wifi reconnect (the mqtt worker, see mqttwrap.start_thread);
# -1: whoever calls. Calls from other threads then only report the state, so two threads never
# drive wlan.connect() at the same time and the timer callbacks never block in the slot loop.
owner_ident: int = -1

# Scheduled callbacks (micropython.schedule) do NOT only run in the main thread: with the GIL,
# MicroPython runs pending callbacks in whichever thread waits next - also inside the worker's
# sleep_ms / socket poll. Routing by thread ident alone then took a timer callback running in the
# worker thread for the worker itself, and it did blocking socket calls nested into the worker
# (hydrostatic3: "mqtt worker thread stuck"). So every timer callback runs through as_callback(),
# which marks its thread as "inside a callback"; code there is always routed.
_cb_depth: dict[int, int] = {}


def as_callback(fn_arg: tuple) -> None:
    """micropython.schedule(wifi.as_callback, (fn, arg)) instead of micropython.schedule(fn, arg)"""
    import _thread
    ident: int = _thread.get_ident()
    _cb_depth[ident] = _cb_depth.get(ident, 0) + 1
    try:
        fn_arg[0](fn_arg[1])
    finally:
        _cb_depth[ident] -= 1


def is_owner() -> bool:
    """True: the calling code is the owner thread's own code (not a callback nested into it)"""
    import _thread
    ident: int = _thread.get_ident()
    return ident == owner_ident and _cb_depth.get(ident, 0) == 0


def ensure_wifi_catch_reset(reset_if_wifi_fails: bool = True, watchdog: machine.WDT|None = None) -> tuple:
    if owner_ident != -1 and not is_owner():
        return wlan.ifconfig() if wlan.isconnected() else (None, None, None, None, None)
    try:
        ret: tuple|None = ensure_wifi(watchdog=watchdog)
    except Exception as ex:
        _out = io.StringIO()
        sys.print_exception(ex)
        sys.print_exception(ex, _out)
        logger.error(_out.getvalue())

        if reset_if_wifi_fails:
            _wifi_budget.fail(f"{type(ex).__name__}: {ex}")  # resets only if it keeps failing
        return None, None, None, None, None

    if ret is None:
        # ensure_wifi() already tried every slot for wifi_connect_timeout_s - give up
        if reset_if_wifi_fails:
            resetlog.reset("wifi: no connection within wifi_connect_timeout_s")
        return None, None, None, None, None

    _wifi_budget.ok()
    return ret

def start_web_repl() -> None:
    import webrepl
    webrepl.start(password=config.data["webrepl"]["password"])  #type: ignore




# --- rescanwifi / switchap -----------------------------------------------------------------------
def request_action(kind: str, arg: str | None) -> None:
    """kind "rescan" (arg None) or "switch" (arg = slot / ssid / bssid). From timer callbacks: the
    mqtt worker runs it (mqttwrap._worker_step); without the worker the caller uses run_action()."""
    global _action
    _action = (kind, arg)  # last request wins


def take_action() -> tuple[str, str | None] | None:
    global _action
    act: tuple[str, str | None] | None = _action
    _action = None
    return act


def current_slot() -> str | None:
    """slot of the current link; after an auto-reconnect (connected_slot unknown) derived from the SSID"""
    if connected_slot is not None:
        return connected_slot
    try:
        ssid: str = wlan.config("ssid")
        for slot, s_ssid in all_slots():
            if s_ssid == ssid:
                return slot
    except Exception as ex:
        logger.error(f"current_slot failed: {ex}")
    return None


def periodic_check() -> None:
    """worker thread, every step: request a rescan every wifi_rescan_period_s while in a fallback slot
    or on a weak link (a node on its preferred wifi with a good link never scans)"""
    global _action, _last_periodic_ms
    if _RESCAN_PERIOD_S <= 0 or _action is not None or not wlan.isconnected():
        return
    now: int = time.ticks_ms()  # type: ignore[attr-defined]
    if _last_periodic_ms is None:
        _last_periodic_ms = now
        return
    if time.ticks_diff(now, _last_periodic_ms) < _RESCAN_PERIOD_S * 1000:  # type: ignore[attr-defined]
        return
    _last_periodic_ms = now
    try:
        cands: list[tuple[str, str, int]] = slot_candidates({})
        fallback: bool = len(cands) > 0 and current_slot() != cands[0][0]
        rssi: object = wlan.status("rssi")
        weak: bool = isinstance(rssi, int) and rssi < _RESCAN_BELOW_RSSI
        if fallback or weak:
            logger.info(f"periodic rescan ({fallback=} {weak=})")
            _action = ("rescan", None)
    except Exception as ex:
        logger.error(f"periodic_check failed: {ex}")


def _emit(result: dict) -> None:
    """publish the result (non-retained, qos 0). Worker: queued at the front, goes out after the mqtt
    reconnect (publish_one from the worker itself would be skipped while the client is dropped)."""
    import json
    from . import mqttwrap
    try:
        topic: str = mqttwrap.get_feed_opt("wififeed", "esp32/{clientid}/wifi")
        msg: str = json.dumps(result)
        logger.info(f"wifi action result: {msg}")
        if mqttwrap._thread_mode:
            mqttwrap._requeue_front((topic, msg, 0, False))
        else:
            mqttwrap.ensure_mqtt_catch_reset(reset_if_mqtt_fails=False)
            mqttwrap.publish_one(topic, msg, qos=0, retain=False, reset_if_mqtt_fails=False)
    except Exception as ex:
        _out = io.StringIO()
        sys.print_exception(ex, _out)
        logger.error(f"wifi action result not sent: {_out.getvalue()}")


def _hex(b: bytes) -> str:
    return ubinascii.hexlify(b).decode()


def run_action(kind: str, arg: str | None, watchdog: machine.WDT | None = None) -> None:
    """execute rescan/switch. Owner thread only (the mqtt worker, or the caller when there is no worker)."""
    global connected_bssid, connected_slot
    try:
        _run_action(kind, arg, watchdog)
    except Exception as ex:
        _out = io.StringIO()
        sys.print_exception(ex, _out)
        logger.error(f"wifi action {kind} failed: {_out.getvalue()}")
        try:
            if not wlan.isconnected():
                connected_bssid = None
                connected_slot = None
        except Exception:
            pass


def _run_action(kind: str, arg: str | None, watchdog: machine.WDT | None) -> None:
    global _last_action_ms
    from . import wifiselect
    if kind != "rescan" and kind != "switch":
        logger.warning(f"unknown wifi action {kind}")
        return
    now: int = time.ticks_ms()  # type: ignore[attr-defined]
    if _last_action_ms is not None and time.ticks_diff(now, _last_action_ms) < _ACTION_MIN_INTERVAL_S * 1000:  # type: ignore[attr-defined]
        logger.warning(f"wifi action {kind} dropped: less than {_ACTION_MIN_INTERVAL_S}s since the last one")
        return
    _last_action_ms = now
    if is_owner():
        resetlog.wcrumb("wifi_action")
    else:
        resetlog.crumb("wifi_action")

    result: dict = {"action": kind, "arg": arg, "switched": False, "reason": None}
    if not wlan.isconnected():
        result["reason"] = "not connected"  # ensure_wifi() takes over
        _emit(result)
        return

    from_slot: str | None = current_slot()
    from_rssi: int | None = None
    try:
        r_obj: object = wlan.status("rssi")
        from_rssi = r_obj if isinstance(r_obj, int) else None
        from_ssid: str | None = wlan.config("ssid")
    except Exception:
        from_ssid = None
    result["from"] = {"slot": from_slot, "ssid": from_ssid, "rssi": from_rssi}

    entries: list[tuple[str, bytes, int, int]] = scan_entries()
    if watchdog:
        watchdog.feed()
    if not entries:
        result["reason"] = "scan failed or empty"
        _emit(result)
        return
    best: dict = best_from_entries(entries)

    choice: tuple | None
    if kind == "rescan":
        cands: list[tuple[str, str, int]] = slot_candidates(best, _WIFI_SELECT_BY_RSSI)
        result["candidates"] = [[c[0], c[1], best[c[1]][0] if c[1] in best else None] for c in cands]
        # optional arg: min gain in dB for this call ("rescanwifi 3"), "best" = any stronger AP (1 dB)
        gain: int = _ROAM_MIN_GAIN_DB
        if arg is not None and arg.strip():
            a: str = arg.strip().lower()
            if a == "best":
                gain = 1
            else:
                try:
                    gain = max(1, int(a))
                except ValueError:
                    logger.warning(f"rescanwifi: ignoring argument {arg}")
        result["min_gain_db"] = gain
        sel: tuple | None = wifiselect.choose_rescan(
            cands, best, from_slot, connected_bssid, from_rssi, gain, _WIFI_SELECT_BY_RSSI)
        choice = (sel[0], sel[1], sel[2], sel[3]) if sel is not None else None
        result["reason"] = sel[4] if sel is not None else "no better access point"
    else:
        choice = wifiselect.resolve_switch_target(arg, all_slots(), best, entries)
        result["reason"] = "forced" if choice is not None else "target not found in scan or config"
    entries = []  # free before the connect
    gc.collect()
    if choice is None:
        logger.info(f"wifi action {kind}: staying ({result['reason']})")
        _emit(result)
        return

    slot, ssid, bssid, rssi = choice
    result["to"] = {"slot": slot, "ssid": ssid, "bssid": _hex(bssid), "rssi": rssi}
    result["switched"] = _switch(slot, ssid, bssid, watchdog)
    if not result["switched"]:
        result["reason"] = f"connect timeout after {_SWITCH_TIMEOUT_S}s"
    _emit(result)


def _switch(slot: str, ssid: str, bssid: bytes, watchdog: machine.WDT | None) -> bool:
    """only called with a target that is in the scan. On timeout: disconnect, ensure_wifi() takes over."""
    global connected_bssid, connected_slot
    from . import mqttwrap
    pw: str = config.get_config_data_str(config.get_config_data_dict(config.data, slot), "password")
    logger.info(f"switching to {slot} {ssid} bssid={_hex(bssid)}")
    mqttwrap.drop_client()
    wlan.disconnect()
    connected_bssid = None
    connected_slot = None
    wlan.connect(ssid, pw, bssid=bssid)
    for _ in range(_SWITCH_TIMEOUT_S):
        if watchdog:
            watchdog.feed()
        if wlan.isconnected():
            break
        time.sleep(1)  # type: ignore[attr-defined]
    if watchdog:
        watchdog.feed()
    if not wlan.isconnected():
        logger.warning("switch failed, disconnecting; the normal wifi loop takes over")
        wlan.disconnect()
        return False
    connected_bssid = bssid
    connected_slot = slot
    update_udplog()  # new network = other log receiver
    mqttwrap._connect_backoff_ms = 0  # try the broker right away
    logger.info(f"switched: wlan.ifconfig()={wlan.ifconfig()}")
    return True
