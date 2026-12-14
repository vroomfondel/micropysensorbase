import sys
from . import time
from . import measurements as core   # already fully imported when this module is loaded lazily
if sys.implementation.name != 'micropython':
    # only for the annotations: MicroPython does not evaluate annotations, so the device
    # does not need the import here (the dht objects are created in meas_setup.py)
    import dht

logger = core.logger   # same logger as before, so log name and loglevel config stay identical

last_dht11_measure_sent_gmt: float | None = None
last_dht22_measure_sent_gmt: float | None = None


class DHTREADDATA:
    def __init__(
            self,
            temperature: float,
            humidity: float,
            measure_device_name: str
    ):
        self.temperature = temperature
        self.humidity = humidity
        self.measure_device_name = measure_device_name

    def to_dict(self) -> dict:
        r: dict = {}

        r["temperature"] = self.temperature
        r["humidity"] = self.humidity
        r["measure_device_name"] = self.measure_device_name

        return r


last_dht11_measure_sent_data: DHTREADDATA | None = None
last_dht22_measure_sent_data: DHTREADDATA | None = None


def send(data: DHTREADDATA) -> None:
    core.send_values((
        (data.measure_device_name + "_temperaturefeed", data.temperature),
        (data.measure_device_name + "_humidityfeed", data.humidity),
        ("loggingfeed", data.to_dict()),
    ))


def measure(dht_measuredevice: dht.DHT11 | dht.DHT22, send_data_forced: bool = False,
                send_data_enabled: bool = False) -> None:
    global last_dht11_measure_sent_gmt, last_dht22_measure_sent_gmt
    global last_dht11_measure_sent_data, last_dht22_measure_sent_data

    if core.WATCHDOG:
        core.WATCHDOG.feed()

    now: float = time.mktime(time.gmtime())  # type: ignore[attr-defined]

    dhtdata_last: DHTREADDATA | None = None
    send_data_overdue: bool = False

    n: str = "UNDEFINED"
    if dht_measuredevice == core.dht11:
        n = "dht11"
        dhtdata_last = last_dht11_measure_sent_data
        send_data_overdue = not last_dht11_measure_sent_gmt or now - last_dht11_measure_sent_gmt > core.MEASURE_TELE_PERIOD
    elif dht_measuredevice == core.dht22:
        n = "dht22"
        dhtdata_last = last_dht22_measure_sent_data
        send_data_overdue = not last_dht22_measure_sent_gmt or now - last_dht22_measure_sent_gmt > core.MEASURE_TELE_PERIOD

    logger.debug(f"{send_data_overdue=} {send_data_forced=}")

    dht_measuredevice.measure()

    dhtdata: DHTREADDATA = DHTREADDATA(
        temperature=dht_measuredevice.temperature(),
        humidity=dht_measuredevice.humidity(),
        measure_device_name=n
    )

    logger.info(f"dht_measure({n}): {dhtdata.measure_device_name=}")
    logger.info(f"dht_measure({n}): {dhtdata.temperature=}")
    logger.info(f"dht_measure({n}): {dhtdata.humidity=}")

    temperature_change_send_trigger: bool = False
    humidity_change_send_trigger: bool = False

    if dhtdata_last:
        temperature_diff: float = abs(
            dhtdata.temperature - dhtdata_last.temperature
        )
        humidity_diff: float = abs(
            dhtdata.humidity - dhtdata_last.humidity
        )

        humidity_diff_change_threshold: float = abs(
            dhtdata_last.humidity * 0.1
        )
        temperature_diff_change_threshold: float = abs(
            dhtdata_last.temperature * 0.1
        )

        humidity_diff_change_threshold = min(
            humidity_diff_change_threshold, 1.0
        )
        temperature_diff_change_threshold = min(
            temperature_diff_change_threshold, 0.1
        )

        logger.debug(f"{n}\t{temperature_diff=} {humidity_diff=}")
        logger.debug(
            f"{n}\t{temperature_diff_change_threshold=} {humidity_diff_change_threshold=}"
        )

        if temperature_diff > temperature_diff_change_threshold:
            temperature_change_send_trigger = True

        if humidity_diff > humidity_diff_change_threshold:
            humidity_change_send_trigger = True
    else:
        logger.debug("no previous sent data found...")

    logger.debug(
        f"{send_data_forced=} {send_data_enabled=} {send_data_overdue=}"
    )
    logger.debug(
        f"{temperature_change_send_trigger=} {humidity_change_send_trigger=}"
    )

    if (
            send_data_forced
            or (send_data_enabled and send_data_overdue)
            or (temperature_change_send_trigger or humidity_change_send_trigger)
    ):
        logger.debug("sending data...")

        send(dhtdata)

        if n == "dht11":
            last_dht11_measure_sent_gmt = now
            last_dht11_measure_sent_data = dhtdata
        elif n == "dht22":
            last_dht22_measure_sent_gmt = now
            last_dht22_measure_sent_data = dhtdata

        logger.debug("data sent")
