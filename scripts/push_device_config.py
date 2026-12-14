#!/usr/bin/env python3
"""Push the compact per-device config to a running node over WebREPL.

    scripts/push_device_config.py hydrostatic6            # upload only, active at the next boot
    scripts/push_device_config.py hydrostatic6 --reset    # upload, then a benign reset
    scripts/push_device_config.py hydrostatic6 --ip 192.168.1.42

What it does:
1. runs scripts/make_device_configs.py, so device_configs/<hostname>/esp32config.local.json
   is fresh (built from esp32config.local.json + the base config),
2. takes the node's IP from its retained MQTT status message (or --ip),
3. in ONE WebREPL session: put as /esp32config.local.json.tmp, compare the size on the
   device, rename into place, and with --reset: resetlog.reset(..., benign=True).

A failure before the rename leaves the old config untouched (plus a .tmp leftover).
WebREPL allows only one connection: close your own WebREPL browser tab first.
"""
import argparse
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import webrepl_session as ws  # noqa: E402

DST = "/esp32config.local.json"


def ip_from_mqtt(cfg: dict, fleet: dict, hostname: str) -> str:
    mac = next((k for k, v in fleet.items() if isinstance(v, dict) and v.get("hostname") == hostname), None)
    if mac is None:
        sys.exit(f"no section with hostname {hostname!r} in the fleet config - pass --ip")
    m = cfg["mosquitto"]
    topic = m["statusfeed"].replace("{clientid}", "esp32_" + mac)
    out = subprocess.run(
        ["mosquitto_sub", "-h", m["MOSQUITTO_HOST"], "-p", str(m["MOSQUITTO_PORT"]), "-u", m["MOSQUITTO_USERNAME"],
         "-P", m["MOSQUITTO_PASSWORD"], "-t", topic, "-C", "1", "-W", "5"],
        capture_output=True, text=True,
    ).stdout
    try:
        st = json.loads(out)["value"]
        ip = st["wifi"]["ip"]
    except Exception:
        sys.exit(f"no usable retained status on {topic} - pass --ip")
    if not ip:
        sys.exit(f"status on {topic} has no ip - pass --ip")
    print(f"{hostname}: ip {ip} from {topic} (running_since {st.get('running_since')})")
    return str(ip)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("hostname")
    ap.add_argument("--ip", help="device address (default: from its retained MQTT status)")
    ap.add_argument("--reset", action="store_true", help="benign reset afterwards (default: no reset)")
    ap.add_argument("--no-make", action="store_true", help="do not run make_device_configs.py first")
    ap.add_argument("--local", default=os.path.join(ROOT, "esp32config.local.json"), help="fleet config")
    ap.add_argument("--outdir", default=os.path.join(ROOT, "device_configs"))
    a = ap.parse_args()

    if not a.no_make:
        subprocess.run(
            [sys.executable, os.path.join(HERE, "make_device_configs.py"), "--local", a.local, "--outdir", a.outdir,
             "--match", a.hostname],
            check=True, stdout=subprocess.DEVNULL,
        )
    src = os.path.join(a.outdir, a.hostname, "esp32config.local.json")
    if not os.path.isfile(src):
        sys.exit(f"{src} not found")
    with open(src) as f:
        cfg = json.load(f)
    if cfg.get("config_complete") is not True or cfg.get("hostname") != a.hostname:
        sys.exit(f"{src} is not a complete config for {a.hostname}")
    size = os.path.getsize(src)
    with open(a.local) as f:
        fleet = json.load(f)
    ip = a.ip or ip_from_mqtt(cfg, fleet, a.hostname)

    try:
        repl = ws.connect(ip, 8266, cfg["webrepl"]["password"], 30.0)
    except Exception as ex:
        print(f"connect/login to {ip} failed: {ex} (another WebREPL session open?)", file=sys.stderr)
        return 1
    try:
        print(f"put {src} ({size} B) -> {DST}.tmp")
        repl.s.settimeout(30.0)
        repl.put_file(src, DST + ".tmp")
        # the marker is split so that the echoed command itself does not match
        commit = (
            "import os\n"
            f"_s = os.stat('{DST}.tmp')[6]\n"
            f"if _s == {size}:\n"
            f"    try: os.remove('{DST}')\n"
            "    except OSError: pass\n"
            f"    os.rename('{DST}.tmp', '{DST}'); print('CFG' + '_OK', _s)\n"
            "else:\n"
            "    print('CFG' + '_BAD', _s)\n"
        )
        out = ws.run_cmd(repl, commit, 30.0, echo=False)
        if b"CFG_OK" not in out:
            print("size check/rename failed - old config still in place:", out[-200:], file=sys.stderr)
            return 2
        print(f"renamed into place, {size} B on the device")
        if a.reset:
            print("benign reset")
            try:
                ws.run_cmd(
                    repl,
                    "from micropysensorbase import resetlog; resetlog.reset('config update', benign=True)",
                    15.0, echo=False,
                )
            except (ws.Reset, ws.Closed, OSError):
                pass
        else:
            print("no reset: the new config is loaded at the next boot")
        return 0
    finally:
        try:
            repl.disconnect()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
