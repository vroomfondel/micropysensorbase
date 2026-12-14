import importlib.util
import sys
import types
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "micropysensorbase" / "resetlog.py"


def load(mem: bytes = b"", cfg: dict | None = None):
    """load resetlog.py as micropysensorbase.resetlog with stubbed device modules"""
    store = {"mem": mem}

    class RTC:
        def memory(self, data: bytes | None = None):  # type: ignore[no-untyped-def]
            if data is None:
                return store["mem"]
            store["mem"] = data

    machine = types.ModuleType("machine")
    machine.RTC = RTC  # type: ignore[attr-defined]
    machine.reset_cause = lambda: 1  # type: ignore[attr-defined]
    machine.PWRON_RESET = 1  # type: ignore[attr-defined]
    machine.reset = lambda: None  # type: ignore[attr-defined]

    pkg = types.ModuleType("micropysensorbase")
    pkg.__path__ = []  # type: ignore[attr-defined]
    config = types.ModuleType("micropysensorbase.config")
    config.data = cfg or {}  # type: ignore[attr-defined]
    config.get_config_data_int = lambda d, k: d[k]  # type: ignore[attr-defined]

    class Log:
        def __getattr__(self, n):  # type: ignore[no-untyped-def]
            return lambda *a, **k: None

    logging = types.ModuleType("micropysensorbase.logging")
    logging.get_logger = lambda n: Log()  # type: ignore[attr-defined]
    logging.INFO = 20  # type: ignore[attr-defined]
    time = types.ModuleType("micropysensorbase.time")
    time.ticks_ms = lambda: 0  # type: ignore[attr-defined]
    time.ticks_diff = lambda a, b: a - b  # type: ignore[attr-defined]
    time.sleep = lambda s: None  # type: ignore[attr-defined]
    pkg.config, pkg.logging, pkg.time = config, logging, time  # type: ignore[attr-defined]

    stubs = {
        "machine": machine,
        "micropysensorbase": pkg,
        "micropysensorbase.config": config,
        "micropysensorbase.logging": logging,
        "micropysensorbase.time": time,
    }
    saved = {k: sys.modules.get(k) for k in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location("micropysensorbase.resetlog", SRC)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    return mod, store


def rec(mod, reason="", up=5, benign=False, short=0, crumb="run"):  # type: ignore[no-untyped-def]
    return mod._encode(crumb, reason, up, benign, short, "d")


def test_power_on_is_zero():
    mod, _ = load(b"")
    assert mod.SHORT_BOOTS == 0 and not mod.failsafe_requested()


def test_garbage_and_old_format():
    for raw in (b"\xff\x00garbage", b"RL1|run||5|d", b"RL2|a|b", b"RL2|run||x|0|0|d"):
        mod, _ = load(raw)
        assert mod.SHORT_BOOTS == 0


def test_crash_loop_to_failsafe_and_back():
    mod, store = load(b"")
    mod2, store = load(rec(mod, up=10))  # unintentional short
    assert mod2.SHORT_BOOTS == 1
    mod3, store = load(store["mem"])  # crashed again (uptime 0 < 120)
    assert mod3.SHORT_BOOTS == 2
    mod4, store = load(store["mem"])
    assert mod4.SHORT_BOOTS == 3 and mod4.failsafe_requested()
    assert mod4.LAST["short_boots"] == 3
    mod5, store = load(store["mem"])  # crashes in safe mode
    assert mod5.SHORT_BOOTS == 4 and mod5.failsafe_requested()
    # benign leave
    mod5.reset("leave failsafe", benign=True)
    mod6, _ = load(store["mem"])
    assert mod6.SHORT_BOOTS == 0 and not mod6.failsafe_requested()


def test_non_benign_reset_counts():
    mod, _ = load(b"")
    assert load(rec(mod, reason="mqtt dead", up=10, short=1))[0].SHORT_BOOTS == 2


def test_long_run_then_crash():
    mod, _ = load(b"")
    assert load(rec(mod, up=500, short=2))[0].SHORT_BOOTS == 0


def test_benign_resets_counter():
    mod, _ = load(b"")
    assert load(rec(mod, reason="cmd", up=5, benign=True, short=2))[0].SHORT_BOOTS == 0


def test_config_and_disable():
    mod, _ = load(b"")
    raw = rec(mod, up=100, short=5)
    assert load(raw, {"crashloop_min_uptime_s": 50})[0].SHORT_BOOTS == 0
    m = load(raw, {"crashloop_max_short_boots": 0})[0]
    assert m.SHORT_BOOTS == 6 and not m.failsafe_requested()
    assert load(raw, {"crashloop_max_short_boots": 7})[0].failsafe_requested() is False


def test_first_write_stores_counter_and_size():
    mod, _ = load(b"")
    mod2, store = load(rec(mod, up=1, short=1))
    assert store["mem"].startswith(b"RL2|boot||0|0|2|")
    assert len(store["mem"]) <= 404
