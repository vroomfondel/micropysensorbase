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

def ensure_wifi(watchdog: machine.WDT|None = None) -> tuple|None:
    # global data
    global wlan, wlan_scanlist, boot_ssd_enabled

    ret: tuple | None = None if not wlan.isconnected() else wlan.ifconfig()

    if watchdog:
        watchdog.feed()

    # 0 = ohne Frist (altes Verhalten); sonst gibt ensure_wifi None zurück und ensure_wifi_catch_reset setzt zurück
    timeout_s: int = _WIFI_CONNECT_TIMEOUT_S
    started_ms: int = time.ticks_ms()  # type: ignore[attr-defined]

    if not wlan.isconnected():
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
        best: dict = {}
        gc.collect()  # scan-ergebnis ist eine groessere allokation
        try:
            for ssid_b, bssid_b, channel, RSSI, authmode, hidden in wlan.scan():
                s_name: str = ssid_b.decode("utf-8", "replace")
                if s_name not in best or best[s_name][0] < RSSI:
                    best[s_name] = (RSSI, bssid_b, channel)
        except Exception as scex:
            logger.error(f"wifi scan failed: {scex}")
        if watchdog:
            watchdog.feed()

        slots: list = []  # (slot, ssid, retries)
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

