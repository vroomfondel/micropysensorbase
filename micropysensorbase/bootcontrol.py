"""boot control over a RETAINED mqtt message - a control path independent of WebREPL.

Topic (config mosquitto.bootcontrolfeed, default esp32/{clientid}/bootcontrol), payload
    {"mode": "safe", "once": true}   or just   safe
modes: normal | nomeasure | safe | update. Empty payload = no instruction.
The node reads the message once per boot (main.main(), before watchdog/timers start) and
publishes what it did to <topic>/state (retained JSON).
"""
import io
import json
import sys

from . import config
from . import logging, time
from . import mqttwrap
from . import resetlog

logger = logging.get_logger(__name__)
logger.setLevel(logging.INFO)

MODES: tuple[str, ...] = ("normal", "nomeasure", "safe", "update")

_DEFAULT_FEED: str = "esp32/{clientid}/bootcontrol"

_received: str | None = None


def get_topic() -> str:
    mos: dict = config.get_config_data_dict(config.data, "mosquitto")
    tmpl: str = mos["bootcontrolfeed"] if "bootcontrolfeed" in mos else _DEFAULT_FEED  # type: ignore
    return mqttwrap.format_with_clientid(tmpl)


def get_state_topic() -> str:
    return get_topic() + "/state"


def _on_msg(topic: str, msg: str, retained: bool) -> None:
    # runs inside mqttwrap.check_msg() with the mqtt lock held: only store
    global _received
    _received = msg


def parse(payload: str) -> tuple[str, bool, str | None]:
    """-> (mode, once, error). Empty / invalid payload gives mode "normal"."""
    p: str = payload.strip()
    if p == "":
        return "normal", False, None
    mode: object = p
    once: bool = False
    if p.startswith("{"):
        try:
            d: dict = json.loads(p)
            mode = d.get("mode", "")
            once = bool(d.get("once", False))
        except Exception as ex:
            return "normal", False, f"bad json: {ex}"
    if not isinstance(mode, str):
        return "normal", False, f"bad mode: {mode}"
    mode = mode.strip().lower()
    if mode not in MODES:
        return "normal", False, f"unknown mode: {mode}"
    return mode, once, None


def publish_state(mode: str, source: str, detail: str | None = None) -> None:
    """retained feedback; never raises"""
    try:
        d: dict = {"mode": mode, "source": source, "time": time.getisotimenow()}
        if detail:
            d["detail"] = detail
        mqttwrap.publish_one(
            topic=get_state_topic(), msg=json.dumps(d), qos=1, retain=True, reset_if_mqtt_fails=False
        )
    except Exception as ex:
        logger.error(f"could not publish bootcontrol state: {ex}")


def clear_retained() -> bool:
    """empty retained payload deletes the retained message on the broker (umqtt sends len 0 fine)"""
    try:
        return mqttwrap.publish_one(
            topic=get_topic(), msg="", qos=1, retain=True, reset_if_mqtt_fails=False
        )
    except Exception as ex:
        logger.error(f"could not clear the bootcontrol message: {ex}")
        return False


def _wait_for_message(wait_s: float) -> str | None:
    """subscribe and poll the non-blocking check_msg for at most wait_s seconds"""
    global _received
    _received = None
    if mqttwrap._mqttclient is None:
        return None
    mqttwrap.subscribe_topic(get_topic(), _on_msg)
    start: int = time.ticks_ms()  # type: ignore[attr-defined]
    while _received is None and mqttwrap._mqttclient is not None:
        if time.ticks_diff(time.ticks_ms(), start) >= int(wait_s * 1000):  # type: ignore[attr-defined]
            break
        try:
            mqttwrap.check_msg()
        except Exception as ex:
            logger.warning(f"check_msg while waiting for bootcontrol failed: {ex}")
            mqttwrap.drop_client()
            break
        time.sleep_ms(50)  # type: ignore[attr-defined]
    return _received


def decide() -> tuple[str, str, bool, str | None]:
    """-> (mode, source, once, detail). Never raises, never blocks longer than bootcontrol_wait_s
    (plus one bounded socket operation)."""
    mode: str = "normal"
    source: str = "default"
    once: bool = False
    detail: str | None = None
    try:
        wait_s: float = float(config.get_config_data_int(config.data, "bootcontrol_wait_s")) \
            if "bootcontrol_wait_s" in config.data else 3.0
        payload: str | None = _wait_for_message(wait_s) if wait_s > 0 else None
        if payload is not None and payload.strip() != "":
            mode, once, err = parse(payload)
            source = "retained"
            if err is not None:
                logger.warning(f"bootcontrol: {err} (payload {payload[:60]!r}) -> normal")
                detail = err
                source = "default"
    except Exception as ex:
        _out = io.StringIO()
        sys.print_exception(ex, _out)
        logger.error(f"bootcontrol read failed: {_out.getvalue()}")
        detail = f"read failed: {ex}"
    try:
        if source != "retained" and resetlog.failsafe_requested():
            mode, source, once = "safe", "crashloop", False
            detail = f"crash loop: {resetlog.SHORT_BOOTS} short boots" + (f"; {detail}" if detail else "")
    except Exception as ex:
        logger.error(f"failsafe_requested failed: {ex}")
    logger.info(f"bootcontrol: {mode=} {source=} {once=} {detail=}")
    return mode, source, once, detail


def run_update() -> None:
    """over-the-air update via mip, no WebREPL, no watchdog running. Returns only if it did NOT
    update (clear failed); otherwise resets."""
    index: str = config.get_config_data_str(config.data, "mip_index")
    err: str | None = None
    try:
        import gc
        gc.collect()
        import mip  # type: ignore
        mip.install("micropysensorbase", index=index)
    except Exception as ex:
        _out = io.StringIO()
        sys.print_exception(ex, _out)
        logger.error(f"update failed: {_out.getvalue()}")
        err = f"{type(ex).__name__}: {ex}"
    if err is None:
        publish_state("update", "retained", "update done, rebooting")
        resetlog.reset("update done", benign=True)
    else:
        publish_state("normal", "retained", f"update failed: {err}"[:200])
        resetlog.reset(f"update failed: {err}"[:100], benign=True)


def command(cmd: str) -> None:
    """runtime command (control feed): publish the matching retained message, then reboot so the
    one boot code path applies it. No reboot if the publish did not go out."""
    ok: bool
    if cmd == "normal":
        ok = clear_retained()
    else:
        payload: str = json.dumps({"mode": cmd, "once": True}) if cmd == "update" else json.dumps({"mode": cmd})
        try:
            ok = mqttwrap.publish_one(
                topic=get_topic(), msg=payload, qos=1, retain=True, reset_if_mqtt_fails=False
            )
        except Exception as ex:
            logger.error(f"command {cmd}: publish failed: {ex}")
            ok = False
    if ok:
        ok = mqttwrap.flush(10_000)  # queued only, with the worker thread
    if not ok:
        logger.error(f"command {cmd}: could not publish the bootcontrol message - not rebooting")
        return
    resetlog.reset(f"command: {cmd}", benign=True)
