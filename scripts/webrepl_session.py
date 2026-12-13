#!/usr/bin/env python3
"""Robust stand-in for .venv/bin/webreplcmd, used by migrate_flat_to_package.sh.

Same idea and the same subset of the command line (-i/-p/-B, cmd/put/ls), the same
`webrepl` library for the protocol - but with two defects of webreplcmd fixed:

1. Prompt detection. webrepl.Webrepl.read_cmd() only stops when '\\r\\n' and '>>> '
   arrive as two *separate* websocket frames. If the device sends them in one
   frame, or split differently, it waits forever. Here the output is buffered and
   the command counts as done as soon as the buffer ends with the '>>> ' prompt.
2. No timeout. The socket blocked forever, e.g. after a panic-reset that sends no
   FIN. Here every receive has a timeout (-t for -B and put, -T for the main cmd,
   which may run long - the migration does a mip install).

Unlike webreplcmd it also fails loudly: a Traceback in the output of a -B command
(i.e. the quiesce) exits non-zero *before* the main action runs, instead of
printing and carrying on.

A reset is recognised instead of waited out: once the command is a reset
(machine.reset() / machine.soft_reset()) or the output announces one
("resetting...", "soft reboot"), the receive timeout drops to a few seconds and
a timeout or a closed connection counts as success. A hard reset sends no FIN,
so without this the caller would sit out the full -T timeout.

exit codes: 0 ok (including an expected reset), 1 usage/connect/login,
            2 Traceback in a command's output, 3 timeout,
            4 connection closed by the device unexpectedly
"""

import argparse
import socket
import sys
import time

import webrepl  # type: ignore[import-not-found]

PROMPT = b">>> "
# bytes in flight at most - the device's stdin ring buffer holds ~256, and
# every chunk waits for its echo before the next one goes out
CHUNK = 32
# output that announces a reset: the migration script prints "resetting...",
# MicroPython prints "MPY: soft reboot" on a soft reset
RESET_MARKERS = (b"resetting...", b"soft reboot")
# commands that reset the device themselves
RESET_CMDS = ("machine.reset()", "soft_reset()")
# once a reset is announced: how long to wait for more output before calling it done
RESET_GRACE_S = 3.0


class Closed(Exception):
    pass


class Reset(Exception):
    """The device went away after announcing a reset - the expected outcome."""


def read_frame(repl: "webrepl.Webrepl") -> bytes:
    try:
        return bytes(repl.ws.read(4096, text_ok=True, size_match=False))
    except AssertionError as ex:
        # recvexactly() returned short: the peer closed the connection
        raise Closed("connection closed by the device") from ex
    except ConnectionError as ex:
        raise Closed(str(ex)) from ex


def read_until(
    repl: "webrepl.Webrepl", marker: bytes, echo: bool, expect_reset: bool = False, total_s: float = 0.0
) -> bytes:
    """total_s > 0: overall deadline. The socket timeout alone never fires while
    the device keeps logging, so without it a lost prompt means waiting forever."""
    buf = b""
    resetting = False
    deadline = time.monotonic() + total_s if total_s > 0 else None
    if expect_reset:
        repl.s.settimeout(RESET_GRACE_S)
        resetting = True
    while not buf.endswith(marker):
        if deadline is not None and not resetting and time.monotonic() > deadline:
            raise socket.timeout("no prompt within %.0fs" % total_s)
        try:
            chunk = read_frame(repl)
        except (socket.timeout, Closed):
            if resetting:
                raise Reset()
            raise
        buf += chunk
        if echo:
            sys.stdout.write(chunk.decode("utf-8", "replace"))
            sys.stdout.flush()
        if not resetting and any(m in buf for m in RESET_MARKERS):
            resetting = True
            repl.s.settimeout(RESET_GRACE_S)
    return buf


def run_cmd(repl: "webrepl.Webrepl", cmd: str, timeout_s: float, echo: bool = True) -> bytes:
    """Run cmd in paste mode (Ctrl-E ... Ctrl-D), flow-controlled by its echo.

    Root cause of the webreplcmd hang (seen on device, MicroPython 1.26.1):
    input beyond the ~256-byte stdin ring buffer is silently dropped when the
    REPL does not drain it fast enough - in one big frame always, in small
    frames whenever the old install keeps the CPU busy. A long line (the
    362-byte QUIESCE) then arrives cut off, with unbalanced brackets, the REPL
    sits at a '... ' continuation prompt and the '>>> ' a reader waits for
    never comes. Hence: small chunks, each sent only after the previous one was
    echoed, and paste mode so that no continuation heuristic or auto-indent is
    involved at all.
    """
    repl.s.settimeout(timeout_s)
    # leave whatever state the REPL is in (e.g. a pending '... ' continuation
    # or a half-filled paste buffer from an aborted run)
    repl.ws.writetext(b"\x03\x03")
    time.sleep(0.3)
    repl.ws.writetext(b"\x05")
    read_until(repl, b"=== ", echo=False)
    data = cmd.encode("utf-8") + b"\r"
    deadline = time.monotonic() + timeout_s
    try:
        # Flow control: paste mode echoes every byte once the REPL has taken it
        # out of the device's ~256-byte stdin ring buffer. Only send the next
        # chunk once the previous one has come back, so the buffer can never
        # overflow - it does when the old install keeps the CPU busy (seen on
        # hydrostatic0: 60 bytes silently lost around offset 256).
        # Interleaved log output only makes us send a little earlier; the
        # in-flight amount stays far below the buffer size either way.
        #
        # Only real echo counts: log lines of a running install arrive as frames
        # of their own and are skipped. Counting them too (as before) made the
        # sender run ahead after a log burst and overflow the buffer again - the
        # quiesce then arrived cut off and the session hung (hydrostatic3).
        # Paste mode echoes '\r' as '\r\n=== ', everything else verbatim.
        expected = data.replace(b"\r", b"\r\n=== ")
        exp_pos = 0
        for i in range(0, len(data), CHUNK):
            chunk = data[i : i + CHUNK]
            repl.ws.writetext(chunk)
            exp_end = len(data[: i + len(chunk)].replace(b"\r", b"\r\n=== "))
            while exp_pos < exp_end:
                if time.monotonic() > deadline:
                    raise socket.timeout("echo incomplete after %.0fs - input lost?" % timeout_s)
                frame = read_frame(repl)
                if echo:
                    sys.stdout.write(frame.decode("utf-8", "replace"))
                    sys.stdout.flush()
                if frame and expected.startswith(frame, exp_pos):
                    exp_pos += len(frame)
        repl.ws.writetext(b"\x04")
        return read_until(
            repl, PROMPT, echo, expect_reset=any(c in cmd for c in RESET_CMDS), total_s=timeout_s
        )
    except socket.timeout:
        # do not leave the REPL stuck in paste mode for the next session
        try:
            repl.ws.writetext(b"\x03")
        except Exception:
            pass
        raise


def connect(host: str, port: int, password: str, timeout_s: float) -> "webrepl.Webrepl":
    repl = webrepl.Webrepl(host=host, port=port, noauto=True)
    # timeout already for connect/handshake/login - a dead device must not hang us
    socket.setdefaulttimeout(timeout_s)
    repl.connect(host, port)
    repl.login(password)
    if not repl.connected:
        raise RuntimeError("login failed - wrong password, or the single WebREPL slot is taken")
    return repl


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-i", "--host", required=True)
    ap.add_argument("-P", "--port", type=int, default=8266)
    ap.add_argument("-p", "--password", required=True)
    ap.add_argument("-B", "--before", action="append", default=[], help="command to run first, same session")
    ap.add_argument("-t", "--timeout", type=float, default=30.0, help="receive timeout for -B / put / ls (s)")
    ap.add_argument("-T", "--cmd-timeout", type=float, default=300.0, help="receive timeout for 'cmd' (s)")
    ap.add_argument("action", choices=["cmd", "put", "ls"])
    ap.add_argument("args", nargs="*")
    a = ap.parse_args()

    if a.action == "cmd" and len(a.args) != 1:
        ap.error("cmd takes exactly one argument")
    if a.action == "put" and len(a.args) != 2:
        ap.error("put takes <local> <remote>")

    try:
        repl = connect(a.host, a.port, a.password, a.timeout)
    except Exception as ex:
        print("[e] connect/login to", a.host, "failed:", ex, file=sys.stderr)
        return 1

    try:
        for b in a.before:
            print("[i] before:", b)
            out = run_cmd(repl, b, a.timeout)
            print()
            if b"Traceback" in out:
                print("[e] the -B command raised - not continuing", file=sys.stderr)
                return 2

        if a.action == "put":
            print("[i] put", a.args[0], "->", a.args[1])
            repl.s.settimeout(a.timeout)
            repl.put_file(a.args[0], a.args[1])
            print("[i] put ok")
        elif a.action == "ls":
            run_cmd(repl, "import os; print(os.listdir())", a.timeout)
            print()
        else:
            out = run_cmd(repl, a.args[0], a.cmd_timeout)
            print()
            if b"Traceback" in out:
                return 2
        return 0
    except Reset:
        print("\n[i] device is resetting - connection dropped as expected")
        return 0
    except socket.timeout:
        print("\n[e] timeout - no data from the device", file=sys.stderr)
        return 3
    except Closed as ex:
        print("\n[i]", ex, file=sys.stderr)
        return 4
    except Exception as ex:
        print("\n[e]", type(ex).__name__, ex, file=sys.stderr)
        return 1
    finally:
        try:
            time.sleep(0.2)
            repl.disconnect()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
