from . import time
from .time import sleep  # type: ignore[attr-defined]
from . import measurements as core   # already fully imported when this module is loaded lazily

logger = core.logger   # same logger as before, so log name and loglevel config stay identical

last_ina_measure_sent_gmt: float | None = None


class INAREADDATA:
    def __init__(
            self,
            current: float,
            busvoltage: float,
            supplyvoltage: float,
            shuntvoltage: float,
            power: float,
    ):
        self.current = current
        self.busvoltage = busvoltage
        self.supplyvoltage = supplyvoltage
        self.shuntvoltage = shuntvoltage
        self.power = power

    def to_dict(self) -> dict:
        r: dict = {}

        r["current"] = self.current
        r["busvoltage"] = self.busvoltage
        r["shuntvoltage"] = self.shuntvoltage
        r["supplyvoltage"] = self.supplyvoltage
        r["power"] = self.power

        return r


last_ina_measure_sent_data: INAREADDATA | None = None


def ina226read(ina226: INA226) -> INAREADDATA:  # type: ignore
    inadata: INAREADDATA = INAREADDATA(
        current=ina226.current(),
        busvoltage=ina226.voltage(),
        supplyvoltage=ina226.supply_voltage(),
        shuntvoltage=ina226.shunt_voltage(),
        power=ina226.power(),
    )

    logger.info("Bus Voltage    : %.3f V" % inadata.busvoltage)
    logger.info("Bus Current    : %.3f mA" % inadata.current)
    logger.info("Supply Voltage : %.3f V" % inadata.supplyvoltage)
    logger.info("Shunt voltage  : %.3f mV" % inadata.shuntvoltage)
    logger.info("Power          : %.3f mW" % inadata.power)

    return inadata


def send(data: INAREADDATA) -> None:
    core.send_values((
        ("mafeed", data.current),
        ("busvoltagefeed", data.busvoltage),
        ("loggingfeed", data.to_dict()),
    ))


def measure(send_data_forced: bool = False, send_data_enabled: bool = False) -> None:
    global last_ina_measure_sent_gmt, last_ina_measure_sent_data

    if core.WATCHDOG:
        core.WATCHDOG.feed()

    now: float = time.mktime(time.gmtime())  # type: ignore[attr-defined]
    send_data_overdue: bool = (
            not last_ina_measure_sent_gmt or now - last_ina_measure_sent_gmt > core.MEASURE_TELE_PERIOD
    )
    logger.debug(f"{send_data_overdue=} {send_data_forced=}")

    assert core.ina is not None

    ct: int = 0
    while 1:
        ct += 1
        if core.ina.is_conversion_ready():
            sleep(0.2)
            logger.info(f"=====> Conversion ready (after {ct} loops)")
            inadata: INAREADDATA = ina226read(core.ina)

            current_change_send_trigger: bool = False
            busvoltage_change_send_trigger: bool = False

            if last_ina_measure_sent_data:
                current_diff: float = abs(
                    inadata.current - last_ina_measure_sent_data.current
                )
                busvoltage_diff: float = abs(
                    inadata.busvoltage - last_ina_measure_sent_data.busvoltage
                )

                current_diff_change_threshold: float = abs(
                    last_ina_measure_sent_data.current * 0.1
                )
                busvoltage_diff_change_threshold: float = abs(
                    last_ina_measure_sent_data.busvoltage * 0.1
                )

                current_diff_change_threshold = min(
                    current_diff_change_threshold, 1.0
                )  # ~ca. 2cm change bei 16ma für 100cm
                busvoltage_diff_change_threshold = min(
                    busvoltage_diff_change_threshold, 0.32
                )

                logger.debug(f"{current_diff=} {busvoltage_diff=}")
                logger.debug(
                    f"{current_diff_change_threshold=} {busvoltage_diff_change_threshold=}"
                )

                if current_diff > current_diff_change_threshold:
                    current_change_send_trigger = True

                if busvoltage_diff > busvoltage_diff_change_threshold:
                    busvoltage_change_send_trigger = True
            else:
                logger.debug("no previous sent data found...")

            logger.debug(
                f"{send_data_forced=} {send_data_enabled=} {send_data_overdue=}"
            )
            logger.debug(
                f"{current_change_send_trigger=} {busvoltage_change_send_trigger=}"
            )

            if (
                    send_data_forced
                    or (send_data_enabled and send_data_overdue)
                    or (current_change_send_trigger or busvoltage_change_send_trigger)
            ):
                logger.debug("sending data...")

                send(inadata)
                last_ina_measure_sent_gmt = now
                last_ina_measure_sent_data = inadata
                logger.debug("data sent")

            break
