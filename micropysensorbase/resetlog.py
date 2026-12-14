# Why did the node reset? Breadcrumbs and reset reasons that survive a reset.
#
# The RTC memory (machine.RTC().memory(), up to 2 KiB) keeps its content across
# machine.reset(), watchdog and panic resets - only a power loss / brownout clears
# it. No flash wear, so it can be written on every phase change.
#
# - crumb("mqtt_connect")  marks the phase the node is in right now
# - reset("why")           every intentional reset goes through here
# - LAST                   what the previous run left behind, read once at import
#                          (import this module as early as possible in boot.py)
#
# main.py publishes LAST together with machine.reset_cause() to the lastreset feed,
# so a watchdog reset shows the phase it hung in, an intentional one its reason,
# and a power-on reset with empty RTC memory points at the power supply.

import machine

from . import config, logging, time

logger = logging.get_logger(__name__)
logger.setLevel(logging.INFO)

_MAGIC: bytes = b"RL2|"  # format: crumb|reason|uptime_s|benign(0/1)|short_boots|diag
_rtc = machine.RTC()

_crumb: str = "boot"
# phase of the mqtt worker thread ("" = none): kept apart, otherwise the worker overwrites the
# phase of the main thread several times a second. Stored as "<main>+<worker>" in the crumb field.
_wcrumb: str = ""
_diag: str = ""
_benign: bool = False
# set by reset(): from then on only reset() itself may write the record. Otherwise a crumb()/wcrumb()/
# set_diag() from a timer callback or the mqtt worker during reset()'s sleep overwrites the reason
# and benign flag with ""/0 - the benign restart then counts as a crash (seen: reason=null).
_resetting: bool = False
_short: int = 0  # SHORT_BOOTS of this boot, stored in every record
_boot_ms: int = time.ticks_ms()  # type: ignore[attr-defined]


def _crumbs() -> str:
    return _crumb + "+" + _wcrumb if _wcrumb else _crumb


def _uptime_s() -> int:
    return time.ticks_diff(time.ticks_ms(), _boot_ms) // 1000  # type: ignore[attr-defined]


def _encode(crumb_: str, reason: str, uptime_s: int, benign: bool, short: int, diag: str) -> bytes:
    return _MAGIC + f"{crumb_}|{reason}|{uptime_s}|{1 if benign else 0}|{short}|{diag}".encode()[:400]


def _decode(raw: bytes) -> dict:
    """record -> dict; old format, garbage or nothing -> all None (never raises)"""
    ret: dict = {"crumb": None, "reason": None, "uptime_s": None, "benign": False, "short_boots": 0, "diag": None}
    try:
        if raw and raw.startswith(_MAGIC):
            parts = raw[len(_MAGIC) :].decode().split("|", 5)
            if len(parts) == 6:
                uptime_s = int(parts[2])
                short = int(parts[4])
                ret["crumb"] = parts[0]
                ret["reason"] = parts[1] or None
                ret["uptime_s"] = uptime_s
                ret["benign"] = parts[3] == "1"
                ret["short_boots"] = short
                ret["diag"] = parts[5] or None
    except Exception:
        return {"crumb": None, "reason": None, "uptime_s": None, "benign": False, "short_boots": 0, "diag": None}
    return ret


def _next_short_boots(prev: dict, min_uptime_s: int) -> int:
    """prev count + 1 if the previous run ended unintentionally or non-benign AND was shorter than
    min_uptime_s; otherwise 0 (benign reset, long run, power-on / no record)"""
    if prev["crumb"] is None or prev["uptime_s"] is None or prev["benign"]:
        return 0
    if prev["uptime_s"] >= min_uptime_s:
        return 0
    return int(prev["short_boots"]) + 1


def _cfg_int(key: str, default: int) -> int:
    try:
        if key in config.data:
            return config.get_config_data_int(config.data, key)
    except Exception:
        pass
    return default


def _write_rtc_memory(reason: str, benign: bool = False, final: bool = False) -> None:
    if _resetting and not final:
        return
    try:
        _rtc.memory(_encode(_crumbs(), reason, _uptime_s(), benign, _short, _diag))  # type: ignore[attr-defined]
    except Exception:
        pass


def _read() -> dict:
    try:
        return _decode(_rtc.memory())  # type: ignore[attr-defined]
    except Exception as ex:
        logger.error(f"resetlog: could not read rtc memory: {ex}")
        return _decode(b"")


def reset_cause_name() -> str:
    rc = machine.reset_cause()
    for n in ("PWRON_RESET", "HARD_RESET", "WDT_RESET", "DEEPSLEEP_RESET", "SOFT_RESET"):
        if hasattr(machine, n) and rc == getattr(machine, n):
            return n
    return f"UNKNOWN({rc})"


# what the previous run left behind - read before this run overwrites it
LAST: dict = _read()
LAST["reset_cause"] = reset_cause_name()

# --- crash-loop detection ---
# SHORT_BOOTS = number of consecutive boots whose predecessor died young (unintentionally or via a
# non-benign reset() within crashloop_min_uptime_s). Life cycle with max=3:
#   long healthy run, then one crash        -> next boot: 0 (run was long)
#   crash, crash, crash (each < min uptime) -> 1, 2, 3 -> failsafe_requested(): boot into safe mode
#   the safe-mode boot itself               -> SHORT_BOOTS stays 3, it just runs the minimal firmware
#   crashes again in safe mode (short)      -> 4 -> failsafe again (stays in safe mode)
#   leaves safe mode via reset(benign=True) -> 0 -> normal attempt; if that crashes young: 1, 2, 3 again
#   safe mode ran long, then crashed        -> 0
# The new counter is stored by the very first write below, so a crash before any later write counts.
SHORT_BOOTS: int = _next_short_boots(LAST, _cfg_int("crashloop_min_uptime_s", 120))
_short = SHORT_BOOTS
LAST["short_boots"] = SHORT_BOOTS
_write_rtc_memory("")


def crumb(phase: str) -> None:
    """mark the current phase; cheap, call it at every phase change"""
    global _crumb
    if phase != _crumb:
        _crumb = phase
        _write_rtc_memory("")


def wcrumb(phase: str) -> None:
    """like crumb(), for the mqtt worker thread. Every change rewrites the rtc memory (a few
    short-lived strings), so only call it where the phase really changes - not per idle loop."""
    global _wcrumb
    if phase != _wcrumb:
        _wcrumb = phase
        _write_rtc_memory("")


def set_diag(diag: str) -> None:
    """last periodic health line (see main.diag): survives the reset, shows the state just before it"""
    global _diag
    _diag = diag.replace("|", "/")[:150]
    _write_rtc_memory("")


def failsafe_requested() -> bool:
    """True if the node should boot into safe mode because it is in a crash loop"""
    max_short = _cfg_int("crashloop_max_short_boots", 3)
    return max_short > 0 and SHORT_BOOTS >= max_short


def reset(reason: str, benign: bool = False) -> None:
    """every intentional reset goes through here, so the next boot can report why.
    benign=True: a wanted restart (command, update, schedule) - must not count as a crash"""
    global _resetting
    logger.error(f"RESET: {reason} (phase {_crumbs()}, up {_uptime_s()}s)")
    _resetting = True
    reason = reason.replace("|", "/")
    _write_rtc_memory(reason, benign, final=True)
    time.sleep(0.2)  # type: ignore[attr-defined]  # let the log line get out (uart/udp)
    # again: a write of another thread that was already past the _resetting check may have landed late
    _write_rtc_memory(reason, benign, final=True)
    machine.reset()


class FailureBudget:
    """Retry instead of reset: only when `what` keeps failing for longer than
    budget_s without a single success in between, the node is reset."""

    def __init__(self, what: str, budget_s: int) -> None:
        self.what: str = what
        self.budget_s: int = budget_s
        self.first_fail_ms: int | None = None
        self.fails: int = 0

    def ok(self) -> None:
        if self.first_fail_ms is not None:
            logger.info(f"{self.what}: ok again after {self.fails} failure(s)")
        self.first_fail_ms = None
        self.fails = 0

    def fail(self, detail: str) -> None:
        now: int = time.ticks_ms()  # type: ignore[attr-defined]
        if self.first_fail_ms is None:
            self.first_fail_ms = now
        self.fails += 1
        failing_s: int = time.ticks_diff(now, self.first_fail_ms) // 1000  # type: ignore[attr-defined]
        logger.warning(f"{self.what} failed ({self.fails}x, for {failing_s}s of {self.budget_s}s): {detail}")
        if failing_s > self.budget_s:
            reset(f"{self.what} failing for {failing_s}s ({self.fails}x): {detail}"[:200])
