#!/usr/bin/env python3
"""Receive the UDP log lines of the nodes (logging.UDPHandler, config "udplog").

Every line is printed and appended to <logdir>/<device>.log, prefixed with the
receive time and the sender address. <device> is the first word of the line
(boot.py prefixes the hostname from the config).

    scripts/udplog_receiver.py                 # 0.0.0.0:5140 -> logs/udplog/
    scripts/udplog_receiver.py -p 5140 -d /var/log/udplog -q
"""

import argparse
import datetime
import os
import re
import socket


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-b", "--bind", default="0.0.0.0")
    ap.add_argument("-p", "--port", type=int, default=5140)
    ap.add_argument("-d", "--dir", default=os.path.join(os.path.dirname(__file__), "..", "logs", "udplog"))
    ap.add_argument("-q", "--quiet", action="store_true", help="do not print, only write the files")
    a = ap.parse_args()

    os.makedirs(a.dir, exist_ok=True)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind((a.bind, a.port))
    print(f"listening on {a.bind}:{a.port}, writing to {os.path.abspath(a.dir)}", flush=True)

    files: dict = {}
    while True:
        data, addr = s.recvfrom(8192)
        line = data.decode("utf-8", "replace").rstrip("\r\n")
        dev = line.split(" ", 1)[0] if line else "unknown"
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", dev):
            dev = addr[0]
        out = f"{datetime.datetime.now().isoformat(timespec='milliseconds')} {addr[0]} {line}"
        if not a.quiet:
            print(out, flush=True)
        f = files.get(dev)
        if f is None:
            f = files[dev] = open(os.path.join(a.dir, f"{dev}.log"), "a", buffering=1)
        f.write(out + "\n")


if __name__ == "__main__":
    main()
