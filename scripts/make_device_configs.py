#!/usr/bin/env python3
"""Build one complete, compact config per device from the fleet config.

On the device, config.py normally parses the base esp32config.json, parses the whole
esp32config.local.json (with the sections of ALL devices), merges them and then merges the
section of its own MAC over the root. That needs the heap for both files at boot.

This script does the same three steps on the host and writes, per device,

    <outdir>/<hostname>/esp32config.local.json

containing only what that device ends up with, marked with "config_complete": true.
config.py then takes that file as it is and does not load the base config at all.

The output contains the secrets of the local config: the file name matches *.local.* and is
therefore ignored by git - keep it that way.

    scripts/make_device_configs.py                    # every device of the local config
    scripts/make_device_configs.py --match hydro      # only hostnames containing "hydro"
"""
import argparse
import json
import os
import sys

HEX = "0123456789abcdefABCDEF"


def is_mac_section(key: str, value: object) -> bool:
    # same rule as in micropysensorbase/config.py
    return isinstance(value, dict) and len(key) in (12, 14) and all(c in HEX for c in key)


def update_deep(base: dict, u: dict) -> dict:
    # same semantics as config.update_deep for dicts; lists are not supported there either
    for k, v in u.items():
        if isinstance(v, dict):
            sub = base.get(k, {})
            base[k] = update_deep(sub if isinstance(sub, dict) else {}, v)
        elif isinstance(v, list):
            raise ValueError(f"lists are not supported by config.update_deep (key {k!r})")
        else:
            base[k] = v
    return base


def build(base: dict, local: dict, mac: str) -> dict:
    data: dict = update_deep(json.loads(json.dumps(base)), json.loads(json.dumps(local)))
    if mac in data:
        update_deep(data, json.loads(json.dumps(data[mac])))
    for k in [k for k, v in data.items() if is_mac_section(k, v)]:
        del data[k]
    data["config_complete"] = True
    return data


def main() -> int:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base", default=os.path.join(root, "micropysensorbase", "esp32config.json"))
    ap.add_argument("--local", default=os.path.join(root, "esp32config.local.json"))
    ap.add_argument("--outdir", default=os.path.join(root, "device_configs"))
    ap.add_argument("--match", default="", help="only devices whose hostname contains this text")
    args = ap.parse_args()

    with open(args.base) as fp:
        base: dict = json.load(fp)
    with open(args.local) as fp:
        local: dict = json.load(fp)

    # only the devices of the local config: the MAC sections of the base config are placeholders
    macs = [k for k, v in local.items() if is_mac_section(k, v)]
    fleet_size = len(json.dumps(base, separators=(",", ":"))) + len(json.dumps(local, separators=(",", ":")))
    done = 0
    for mac in macs:
        data = build(base, local, mac)
        hostname = str(data.get("hostname") or mac)
        if args.match and args.match not in hostname:
            continue
        outdir = os.path.join(args.outdir, hostname)
        os.makedirs(outdir, exist_ok=True)
        out = os.path.join(outdir, "esp32config.local.json")
        text = json.dumps(data, separators=(",", ":"))
        with open(out, "w") as fp:
            fp.write(text)
        os.chmod(out, 0o600)
        done += 1
        print(f"{hostname:20s} ..{mac[-4:]}  {len(text):5d} bytes (fleet: {fleet_size})  {os.path.relpath(out, root)}")

    if not done:
        print("no device matched", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
