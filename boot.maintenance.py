# Minimal "maintenance" boot.py: wifi + WebREPL, nothing else.
#
# Upload as /boot.py (together with main.maintenance.py as /main.py):
#     mpremote fs cp boot.maintenance.py :boot.py + fs cp main.maintenance.py :main.py
#     python webrepl_cli.py -p <pw> boot.maintenance.py <ip>:/boot.py
#
# Imports neither the flat install in / nor the package in /lib - no timers, no
# watchdog, no mqtt, no measurements. Works with both layouts because it reads
# the config from wherever it is:
#   /esp32config.json                          (flat install)
#   /lib/micropysensorbase/esp32config.json    (package install)
#   /esp32config.local.json                    (both, merged on top)
# plus the per-MAC block, same as config.py.
#
# Retries wifi forever - in the field there is no serial console to fall back
# to. Ctrl-C on serial (KeyboardInterrupt is not an Exception) drops to the REPL.

import sys

# With the flat install still in /, "import time" etc. would pick up /time.py and
# friends. Import the built-ins with an empty path, like micropysensorbase/time.py.
_path = sys.path
sys.path = ()  # type: ignore
try:
    import gc
    import json
    import network
    import time
    import ubinascii
finally:
    sys.path = _path
    del _path

print("MIGRATE-BOOT active - wifi + WebREPL only, nothing else initialised")


def _merge(base: dict, upd: dict) -> dict:
    for k in upd:
        v = upd[k]
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def _load_config(mac: str) -> dict:
    cfg: dict = {}
    for fn in (
        "/esp32config.json",
        "/lib/micropysensorbase/esp32config.json",
        "/esp32config.local.json",
    ):
        try:
            fp = open(fn)
            try:
                _merge(cfg, json.load(fp))
            finally:
                fp.close()
            print("MIGRATE-BOOT config read:", fn)
        except Exception:
            pass
    if isinstance(cfg.get(mac), dict):
        print("MIGRATE-BOOT per-MAC block found:", mac)
        _merge(cfg, cfg[mac])
    return cfg


def _connect(wl: network.WLAN, cfg: dict) -> None:
    _round = 0
    while not wl.isconnected():
        _round += 1
        for slot in ("wifi1", "wifi2", "wifi3"):
            w = cfg.get(slot)
            if not isinstance(w, dict) or not w.get("SSID"):
                continue
            if int(w.get("retries", 0)) <= 0:
                continue
            print("MIGRATE-BOOT round", _round, "connecting to", w["SSID"])
            try:
                wl.disconnect()
            except Exception:
                pass
            try:
                wl.connect(w["SSID"], w["password"])
            except Exception as cex:
                print("MIGRATE-BOOT connect() failed:", cex)
                continue
            for _ in range(30):
                if wl.isconnected():
                    break
                time.sleep(1)
            if wl.isconnected():
                break
        if not wl.isconnected():
            print("MIGRATE-BOOT no wifi after round", _round, "- retrying")
            wl.active(False)
            time.sleep(2)
            wl.active(True)


def _boot() -> None:
    wl = network.WLAN(network.STA_IF)
    wl.active(True)
    mac: str = ubinascii.hexlify(wl.config("mac")).decode()
    cfg: dict = _load_config(mac)

    hostname = cfg.get("hostname")
    if isinstance(hostname, str) and hostname:
        try:
            network.hostname(hostname)  # type: ignore[attr-defined]  # MicroPython >= 1.20
        except Exception:
            try:
                wl.config(dhcp_hostname=hostname)  # older firmware
            except Exception as hnex:
                print("MIGRATE-BOOT could not set hostname:", hnex)

    _connect(wl, cfg)
    print("MIGRATE-BOOT wlan:", wl.ifconfig())

    import webrepl

    pw = cfg.get("webrepl", {}).get("password") if isinstance(cfg.get("webrepl"), dict) else None
    if isinstance(pw, str) and pw:
        webrepl.start(password=pw)
    else:
        print("MIGRATE-BOOT no webrepl.password in config - falling back to webrepl_cfg.py")
        webrepl.start()


try:
    _boot()
except Exception as ex:
    print("MIGRATE-BOOT failed:", ex)

gc.collect()
