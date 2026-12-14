import machine
from . import config
from . import logging
from . import measurements as core  # already fully imported when this module is loaded lazily

logger = core.logger  # same logger as before, so log name and loglevel config stay identical


def setup_pins() -> None:

    # generally usable pins ( https://www.youtube.com/watch?v=LY-1DHTxRAk  |  https://drive.google.com/file/d/1gbKM7DA7PI7s1-ne_VomcjOrb0bE2TPZ/view )
    # 04, 05, 16, 17, 18, 19, 23, 25, 26, 27, 32, 33

    # RTC_GPIO0 (GPIO36)
    # RTC_GPIO3 (GPIO39)
    # RTC_GPIO4 (GPIO34)
    # RTC_GPIO5 (GPIO35)
    # RTC_GPIO6 (GPIO25)
    # RTC_GPIO7 (GPIO26)
    # RTC_GPIO8 (GPIO33)
    # RTC_GPIO9 (GPIO32)
    # RTC_GPIO10 (GPIO4)
    # RTC_GPIO11 (GPIO0)
    # RTC_GPIO12 (GPIO2)
    # RTC_GPIO13 (GPIO15)
    # RTC_GPIO14 (GPIO13)
    # RTC_GPIO15 (GPIO12)
    # RTC_GPIO16 (GPIO14)
    # RTC_GPIO17 (GPIO27)

    # IO34	I	GPIO34	No	RTC_GPIO04	ADC1_CH06
    # IO35	I	GPIO35	No	RTC_GPIO05	ADC1_CH07
    # SENSOR_VP	I	GPIO36	No	RTC_GPIO00	ADC1_CH0
    # SENSOR_VN	I	GPIO39	No	RTC_GPIO03	ADC1_CH03

    # UART0: tx=1, rx=3
    # UART1: tx=10, rx=9
    # UART2: tx=17, rx=16

    logger.info("Setting up pins")

    smbusc: dict[str, str | float | int | bool] = config.get_config_data_dict(config.data, "smbus")
    if config.get_config_data_bool(smbusc, "enabled"):
        from .usmbus import SMBus

        if not core.smbus_sdapin:
            core.smbus_sdapin = machine.Pin(config.get_config_data_int(smbusc, "sda_pin"))
        else:
            logger.debug("smbus_sdapin already created")

        if not core.smbus_sclpin:
            core.smbus_sclpin = machine.Pin(config.get_config_data_int(smbusc, "scl_pin"))
        else:
            logger.debug("smbus_sclpin already created")

        if not core.smbus:
            core.smbus = SMBus(0, scl=core.smbus_sclpin, sda=core.smbus_sdapin, freq=400_000)
            logger.debug(f"smbus={core.smbus!r}")

            k: list = core.smbus.scan()
            for i in k:
                logger.debug(f"smbus: {i=}")
        else:
            logger.debug("smbus already created")

        ina226c: dict[str, str | float | int | bool] = config.get_config_data_dict(config.data, "ina226")
        if config.get_config_data_bool(ina226c, "enabled") and not core.ina:
            ina_address = 0x40
            if "address" in ina226c:
                ina_address = config.get_config_data_int(ina226c, "address")

            from . ina226_raspi import INA226
            # INA226.__init__ only computes, it never touches the bus - the first real
            # i2c-write happens in configure(). Assigning to the module-global only after
            # that succeeded, so a missing/dead chip does not leave a usable-looking
            # object behind that would let main.setup() start the measure-timer.
            _ina = INA226(
                address=ina_address,
                smbus=core.smbus,
                max_expected_amps=config.get_config_data_float(ina226c, "max_expected_amps"),
                log_level=logging.INFO,
                shunt_ohms=config.get_config_data_float(ina226c, "shunt_ohms")
            )
            _ina.configure(
                avg_mode=_ina.AVG_4BIT,
                bus_ct=_ina.VCT_204us_BIT,
                shunt_ct=_ina.VCT_8244us_BIT
            )  # make avg-mode configurable ?!
            core.ina = _ina

            # ina.configure(avg_mode=ina.AVG_1024BIT, bus_ct=ina.VCT_204us_BIT, shunt_ct=ina.VCT_8244us_BIT)  # make avg-mode configurable ?!

    i2c: dict[str, str | float | int | bool] = config.get_config_data_dict(config.data, "i2c")
    if config.get_config_data_bool(i2c, "enabled"):
        if not core.sdapin:
            core.sdapin = machine.Pin(config.get_config_data_int(i2c, "sda_pin"))
        else:
            logger.debug("sdapin already created")

        if not core.sclpin:
            core.sclpin = machine.Pin(config.get_config_data_int(i2c, "scl_pin"))
        else:
            logger.debug("sclpin already created")

        if not core.soft_i2cbus:
            core.soft_i2cbus = machine.SoftI2C(scl=core.sclpin, sda=core.sdapin)
            logger.debug(f"soft_i2cbus={core.soft_i2cbus!r}")

            i2ck: list = core.soft_i2cbus.scan()
            for i in i2ck:
                logger.debug(f"i2c_scan: {i=}")
        else:
            logger.debug("i2c already created")

        flip_en: bool
        ssd1306: dict[str, str | float | int | bool] = config.get_config_data_dict(config.data, "ssd1306")
        if not core.ssd and config.get_config_data_bool(ssd1306, "enabled"):
            flip_en = False
            if "flip_en" in ssd1306 and config.get_config_data_bool(ssd1306, "flip_en"):
                flip_en = True

            from . ssd1306 import SSD1306_I2C
            core.ssd = SSD1306_I2C(
                width=config.get_config_data_int(ssd1306, "width"),
                height=config.get_config_data_int(ssd1306, "height"),
                i2c=core.soft_i2cbus,
                addr=config.get_config_data_int(ssd1306, "address")
            )
            if flip_en:
                core.ssd.rotate(180)

            core.ssd.init_display()

            core.ssd.text(f"_SCREEN_INIT", 0, 0, 1)
            core.ssd.show()

        sh1106: dict[str, str | float | int | bool] = config.get_config_data_dict(config.data, "sh1106")
        if not core.ssd and config.get_config_data_bool(sh1106, "enabled"):
            flip_en = False
            if "flip_en" in sh1106 and config.get_config_data_bool(sh1106, "flip_en"):
                flip_en = True

            from . sh1106 import SH1106_I2C
            core.ssd = SH1106_I2C(
                width=config.get_config_data_int(sh1106, "width"),
                height=config.get_config_data_int(sh1106, "height"),
                i2c=core.soft_i2cbus,
                addr=config.get_config_data_int(sh1106, "address"),
                rotate=180 if flip_en else 0
            )
            core.ssd.init_display()

            core.ssd.text(f"_SCREEN_INIT", 0, 0, 1)
            core.ssd.show()

    rotary: dict[str, str | float | int | bool] = config.get_config_data_dict(config.data, "rotary")
    if config.get_config_data_bool(rotary, "enabled"):
        ...
        # TODO

    dht22_c: dict[str, str | float | int | bool] = config.get_config_data_dict(config.data, "dht22")
    if config.get_config_data_bool(dht22_c, "enabled"):
        import dht

        dipin: int = config.get_config_data_int(dht22_c, "input_pin")

        logger.info(f"Setting up DHT22 on PIN {dipin}")
        dht22_input_pin: machine.Pin = machine.Pin(dipin, machine.Pin.IN)

        core.dht22 = dht.DHT22(dht22_input_pin)

    dht11_c: dict[str, str | float | int | bool] = config.get_config_data_dict(config.data, "dht11")
    if config.get_config_data_bool(dht11_c, "enabled"):
        import dht

        d11ipin: int = config.get_config_data_int(dht11_c, "input_pin")

        logger.info(f"Setting up DHT11 on PIN {d11ipin}")
        dht11_input_pin: machine.Pin = machine.Pin(d11ipin, machine.Pin.IN)

        core.dht11 = dht.DHT11(dht11_input_pin)

    adc: dict[str, str | float | int | bool] = config.get_config_data_dict(config.data, "adc")
    if config.get_config_data_bool(adc, "enabled"):
        ipin: int = config.get_config_data_int(adc, "input_pin")
        core.adc_input_pin = machine.Pin(ipin, machine.Pin.IN)

        logger.info(f"Setting up ADC on PIN {ipin}")
        core.input_adc = machine.ADC(core.adc_input_pin, atten=machine.ADC.ATTN_11DB)  # TN_11DB)
        core.input_adc.width(machine.ADC.WIDTH_12BIT)
        # adc.atten(ADC.ATTN_11DB)       #Full range: 3.3v
        # ADC.ATTN_0DB: 0dB attenuation, gives a maximum input voltage of 1.00v - this is the default configuration
        # ADC.ATTN_2_5DB: 2.5dB attenuation, gives a maximum input voltage of approximately 1.34v
        # ADC.ATTN_6DB: 6dB attenuation, gives a maximum input voltage of approximately 2.00v
        # ADC.ATTN_11DB: 11dB attenuation, gives a maximum input voltage of approximately 3.6v

    digital_output: dict[str, str | float | int | bool] = config.get_config_data_dict(config.data, "digital_output")
    if config.get_config_data_bool(digital_output, "enabled"):
        opin: int = config.get_config_data_int(digital_output, "output_pin")
        logger.info(f"Setting up DIGITAL OUT on PIN {opin}")

        core.output_pin = machine.Pin(opin, machine.Pin.OUT)  # , pull=machine.Pin.PULL_DOWN)

    digital_input: dict[str, str | float | int | bool] = config.get_config_data_dict(config.data, "digital_input")
    if config.get_config_data_bool(digital_input, "enabled"):
        core.digital_input_pin = machine.Pin(config.get_config_data_int(digital_input, "input_pin"))

        core.pin_low = core.digital_input_pin.value() == 0
        core.digital_input_pin.irq(trigger=machine.Pin.IRQ_FALLING | machine.Pin.IRQ_RISING,
                              handler=core.handle_pin_interrupt_falling_rising)

    wakeup_deepsleep_pin_config: dict[str, str | float | int | bool] = config.get_config_data_dict(config.data,
                                                                                                   "wakeup_deepsleep_pin")
    if config.get_config_data_bool(wakeup_deepsleep_pin_config, "enabled") and not config.get_config_data_bool(rotary,
                                                                                                               "enabled"):
        import esp32

        core.wakeup_deepsleep_pin = machine.Pin(config.get_config_data_int(wakeup_deepsleep_pin_config, "input_pin"))

        trigger_level = esp32.WAKEUP_ANY_HIGH
        if "trigger" in wakeup_deepsleep_pin_config:
            trigger_level = esp32.WAKEUP_ANY_HIGH if config.get_config_data_int(wakeup_deepsleep_pin_config,
                                                                                "trigger") == 1 else esp32.WAKEUP_ALL_LOW

        logger.info(
            f'setting external wakeup-signal to HIGH on PIN#{config.get_config_data_int(wakeup_deepsleep_pin_config, "input_pin")} {trigger_level=}')

        if not "disable_handler" in wakeup_deepsleep_pin_config or not config.get_config_data_bool(
                wakeup_deepsleep_pin_config, "disable_handler"):
            core.wakeup_deepsleep_pin.irq(
                trigger=machine.Pin.IRQ_FALLING | machine.Pin.IRQ_RISING,
                handler=core.handle_pin_interrupt_falling_rising
            )

        esp32.wake_on_ext0(core.wakeup_deepsleep_pin, trigger_level)

    pwm: dict[str, str | float | int | bool] = config.get_config_data_dict(config.data, "pwm")
    if config.get_config_data_bool(pwm, "enabled"):
        pin: int = config.get_config_data_int(pwm, "output_pin")
        logger.info(f"Setting up PWM on PIN {pin}")

        core.output_pin_pwm = machine.Pin(pin)
        core.output_pwm = machine.PWM(
            core.output_pin_pwm,
            duty_u16=0,
            freq=50_000
        )

    uart: dict[str, str | float | int | bool] = config.get_config_data_dict(config.data, "uart")
    if config.get_config_data_bool(uart, "enabled"):
        rxpin: int = config.get_config_data_int(uart, "rx_pin")
        txpin: int = config.get_config_data_int(uart, "tx_pin")

        logger.info(f"Setting up UART on PINs {rxpin} + {txpin}")
        if rxpin == 16 and txpin == 17:
            core.uart2 = machine.UART(2)
            # uart2 = machine.UART(2, baudrate=115201, bits=8, parity=None, stop=1, tx=17, rx=16, rts=-1, cts=-1, txbuf=256, rxbuf=256, timeout=10, timeout_char=10)
            # default: UART(2, baudrate=115201, bits=8, parity=None, stop=1, tx=17, rx=16, rts=-1, cts=-1, txbuf=256, rxbuf=256, timeout=0, timeout_char=0)
            # uart2.init(9600, bits=8, parity=None, stop=1)
            core.uart2.init(timeout=5_000, timeout_char=100)
        else:
            core.uart2 = machine.UART(2, tx=txpin, rx=rxpin, baudrate=115200, bits=8, parity=None, stop=1, txbuf=256,
                                 rxbuf=256)
            # uart2 = machine.UART(2, baudrate=115201, bits=8, parity=None, stop=1, tx=17, rx=16, rts=-1, cts=-1, txbuf=256, rxbuf=256, timeout=10, timeout_char=10)
            # default: UART(2, baudrate=115201, bits=8, parity=None, stop=1, tx=17, rx=16, rts=-1, cts=-1, txbuf=256, rxbuf=256, timeout=0, timeout_char=0)
            # uart2.init(9600, bits=8, parity=None, stop=1)
            core.uart2.init(timeout=5_000, timeout_char=100)
