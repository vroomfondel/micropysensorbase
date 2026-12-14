import gc
import io
import sys
from . import logging, time
import micropython
from machine import Timer, WDT
import machine

from . import mqttwrap
from . import wifi
from . import resetlog
from . import config

import _thread

if sys.implementation.name != 'micropython':
    # only for the annotations below: MicroPython does not evaluate annotations, so the device does
    # not load these here. dht / usmbus are imported in meas_setup.py, and only if enabled.
    import dht
    from .usmbus import SMBus

DISABLED_AUTO_SETUP: bool = False

logger = logging.get_logger(__name__)
logger.setLevel(logging.DEBUG)

if "measurements" in config.get_config_data_dict(config.data, "loglevel"):
    melv: int|None = logging.get_log_level_by_name(
        config.get_config_data_str(config.get_config_data_dict(config.data, "loglevel"), "measurements"))
    if melv is not None:
        logger.setLevel(melv)

measurec: int = 0
logger.debug(f"measurements.py::{measurec}::STARTING")
measurec += 1

# will be set by call from main...
lock: _thread.LockType | config.DummyLock = config.DummyLock(name="measurements", loglevel=logging.INFO)

# will be set by call from main...
WATCHDOG: WDT|None = None

# will be set by call from main...
DISABLE_INET: bool = False

logger.debug(f"measurements.py::{measurec}::After boilerplate")
measurec += 1


soft_i2cbus: machine.SoftI2C | None = None
ssd: SH1106_I2C | SSD1306_I2C | None = None  # type: ignore

sdapin: machine.Pin | None = None
sclpin: machine.Pin | None = None

smbus_sdapin: machine.Pin | None = None
smbus_sclpin: machine.Pin | None = None

smbus: SMBus | None = None

# both are one-wire-type
dht22: dht.DHT22 | None = None
dht11: dht.DHT11 | None = None


if "boot_ssd" in config.data and config.get_config_data_bool(config.data, "boot_ssd"):
    logger.debug("boot_ssd was active... flipping from there...")
    from . import boot_ssd

    ssd = boot_ssd.ssd
    sdapin = boot_ssd.sdapin
    sclpin = boot_ssd.sclpin
    soft_i2cbus = boot_ssd.soft_i2cbus
    boot_ssd.disable()
    logger.debug("\t-> flipping done")

    # TODO HT20251130 check what happens with sdapin vs smbus_sdapin etc...

logger.debug(f"measurements.py::{measurec}::After check for boot_ssd")
measurec += 1

ina: INA226 | None = None  # type: ignore

adc_input_pin: machine.Pin | None = None
digital_input_pin: machine.Pin | None = None

wakeup_deepsleep_pin: machine.Pin | None = None

input_adc: machine.ADC | None = None

output_pin: machine.Pin | None = None

output_pin_pwm: machine.Pin | None = None
output_pwm: machine.PWM | None = None

uart2: machine.UART | None = None
pin_low: bool = False

# MEASURE_TELE_PERIOD: int = 300
MEASURE_TELE_PERIOD: int = 60


def handle_pin_interrupt_falling_rising(arg_pin: machine.Pin) -> None:
    global pin_low
    v: float | bool | int = arg_pin.value()
    pin_low = 0 == v
    logger.debug(f"handle_pin_value :: {v} {arg_pin=}")



# --- lazily loaded parts ------------------------------------------------------------------------
# measurements.py used to hold the setup code for every kind of hardware plus the measure/send code
# for every sensor - all of it loaded (= bytecode in the heap) on every node. Now:
#   meas_setup.py   setup_pins() for all hardware: imported for the one call, then unloaded again
#   meas_ina226.py  INA226 measure + send: only imported if an INA226 is configured
#   meas_dht.py     DHT11/DHT22 measure + send: only imported if a DHT is configured
# The state (pins, buses, sensor objects) stays here: main.py reads measurements.ina / .dht11 / .dht22.


def _unload(name: str) -> None:
    """forget a helper module that is needed only once, so the gc can free its bytecode"""
    try:
        pkg: str = __name__.rsplit(".", 1)[0]
        full: str = pkg + "." + name
        if full in sys.modules:
            del sys.modules[full]
        p = sys.modules.get(pkg)
        if p is not None and hasattr(p, name):
            delattr(p, name)  # "from . import x" also stores x in the package
    except Exception as ex:
        logger.warning(f"could not unload {name}: {ex}")
    gc.collect()


def setup_pins() -> None:
    gc.collect()
    from . import meas_setup
    try:
        meas_setup.setup_pins()
    finally:
        del meas_setup
        _unload("meas_setup")

    # load the sensor code now (not in the first timer tick), while nothing else is going on
    if ina is not None:
        from . import meas_ina226
    if dht11 is not None or dht22 is not None:
        from . import meas_dht
    gc.collect()


def send_values(feeds_values: tuple) -> None:
    """((feedname, value), ...): one timestamp for all of them, published in the given order"""
    if DISABLE_INET:
        return

    # with the watchdog: waiting for wifi (retries x 1 s per slot) can take longer than its 30 s
    wifi.ensure_wifi_catch_reset(reset_if_wifi_fails=True, watchdog=WATCHDOG)
    mqttwrap.ensure_mqtt_catch_reset(reset_if_mqtt_fails=True, watchdog=WATCHDOG)

    timestring: str = time.getisotimenow()

    for feedname, value in feeds_values:
        msgd: str = mqttwrap.value_to_mqtt_string(value=value, created_at=timestring)
        topicd: str = mqttwrap.get_feed(feedname)

        logger.info(f"send_data_to_mosquitto({topicd})")
        mqttwrap.publish_one(
            topic=topicd,
            msg=msgd,
            retain=True,
            qos=1,
            reset_if_mqtt_fails=True,
            watchdog=WATCHDOG,
        )

    gc.collect()
    logger.debug(f"{gc.mem_free()=}")


def measure_masked_arg(arg: int) -> None:
    global lock, WATCHDOG
    global ina, dht11, dht22

    if WATCHDOG:
        WATCHDOG.feed()

    resetlog.crumb("measure")

    # send_data_forced: bool = bool(arg ^ 0b10)
    # send_data_enabled: bool = bool((arg ^ 0b01) >> 1)

    send_data_forced: bool = bool(arg & 0b10)
    send_data_enabled: bool = bool(arg & 0b01)

    logger.debug(f"measurements.py::measure_masked_arg: {send_data_forced=} {send_data_enabled=} ")

    gc.collect()

    acquired: bool = False
    try:
        # never wait: everything runs in one thread, and while a send blocks in the socket,
        # MicroPython runs the next timer callback nested inside it. A blocking acquire here
        # then waits for the very measurement it is nested in -> deadlock -> watchdog
        # (seen on mynode: "measure" stuck while publish_one hung on a weak link)
        acquired = lock.acquire(False)
    except Exception as ex:
        _out = io.StringIO()
        sys.print_exception(ex)
        sys.print_exception(ex, _out)

        logger.error(_out.getvalue())

    if WATCHDOG:
        WATCHDOG.feed()

    if not acquired:
        logger.warning("measure: previous measurement still running (send blocked?) - skipped")
        return

    try:
        for measuredevice in ["ina", "dht11", "dht22"]:
            if measuredevice is None:
                continue

            try:
                # the imports only look the module up after the first time (see setup_pins)
                if measuredevice == "ina" and ina is not None:
                    from . import meas_ina226
                    meas_ina226.measure(
                        send_data_forced=send_data_forced, send_data_enabled=send_data_enabled
                    )
                elif measuredevice == "dht11" and dht11 is not None:
                    from . import meas_dht
                    meas_dht.measure(
                        dht_measuredevice=dht11,
                        send_data_forced=send_data_forced,
                        send_data_enabled=send_data_enabled
                    )
                elif measuredevice == "dht22" and dht22 is not None:
                    from . import meas_dht
                    meas_dht.measure(
                        dht_measuredevice=dht22,
                        send_data_forced=send_data_forced,
                        send_data_enabled=send_data_enabled
                    )

            except Exception as ex:
                _out = io.StringIO()
                sys.print_exception(ex)
                sys.print_exception(ex, _out)

                logger.error(_out.getvalue())

            if WATCHDOG:
                WATCHDOG.feed()
    except KeyboardInterrupt:
        # Ctrl-C from a (Web)REPL session lands in whatever runs at that moment - also here.
        # Without the finally the lock stayed held and the next measurement waited forever.
        logger.warning("measurement interrupted by Ctrl-C")
    finally:
        logger.debug("measurements.py::measure_masked_arg()::releasing lock")
        resetlog.crumb("measure_done")
        lock.release()



send_data_forced_always: bool = False


def measure_callback(trigger: Timer) -> None:
    global WATCHDOG
    global send_data_forced_always

    global ina, dht11, dht22

    logger.debug(f"{type(trigger)=} {trigger=}")
    # ina219measureCB::type(trigger)=<class 'Timer'> trigger=Timer(3ffea620; alarm_en=1, auto_reload=1, counter_en=1)

    send_data_forced: bool = send_data_forced_always
    send_data_enabled: bool = True

    # arg: int = send_data_forced | send_data_enabled << 1
    arg: int = (send_data_forced << 1) | send_data_enabled

    if WATCHDOG:
        WATCHDOG.feed()

    if ina is not None or dht11 is not None or dht22 is not None:
        micropython.schedule(wifi.as_callback, (measure_masked_arg, arg))

        if WATCHDOG:
            WATCHDOG.feed()


logger.debug(f"measurements.py::{measurec}::Before setup definition")
measurec += 1

def main() -> None:
    global ina, dht11, dht22

    logger.debug("START::measurements.py::main()")

    if ina is not None or dht11 is not None or dht22 is not None:
        # ina226_measure(send_data_enabled=True)
        send_data_forced: bool = send_data_forced_always
        send_data_enabled: bool = True

        arg: int = (send_data_forced << 1) | send_data_enabled
        measure_masked_arg(arg)

    for n in ["dht11", "dht22"]:
        d = None
        if n == "dht11":
            d = dht11
        elif n == "dht22":
            d = dht22

        if d is not None:
            logger.debug(f"d={n} {d.measure()=}")
            logger.debug(f"d={n} {d.temperature()=}")
            logger.debug(f"d={n} {d.humidity()=}")

    logger.debug("DONE::main::main()")


logger.debug(f"measurements.py::{measurec}::Before __name__ == \"__main__\"")
measurec += 1

if __name__ == "__main__":
    setup_pins()
