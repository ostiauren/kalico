# Support for I2C based ADS1013, ADS1014, ADS1015, ADS1113, ADS1114 and ADS1115
#
# Copyright (C) 2024  Konstantin Koch <korsarnek@gmail.com>
#
# Ported to Kalico from Klipper's klippy/extras/ads1x1x.py. Changes from
# upstream: Kalico's ADC interface (setup_minmax, setup_adc_callback with a
# report time, get_last_value as (value, time)), conversion results read as
# signed values, and range checks that work like the MCU's analog_in
# (a range_check_count of 0 disables them).
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import logging

from klippy import pins

from . import bus

# Supported chip types
ADS1X1X_CHIP_TYPE = {
    "ADS1013": 3,
    "ADS1014": 4,
    "ADS1015": 5,
    "ADS1113": 13,
    "ADS1114": 14,
    "ADS1115": 15,
}


def isADS101X(chip):
    return (
        chip == ADS1X1X_CHIP_TYPE["ADS1013"]
        or chip == ADS1X1X_CHIP_TYPE["ADS1014"]
        or chip == ADS1X1X_CHIP_TYPE["ADS1015"]
    )


def isADS111X(chip):
    return (
        chip == ADS1X1X_CHIP_TYPE["ADS1113"]
        or chip == ADS1X1X_CHIP_TYPE["ADS1114"]
        or chip == ADS1X1X_CHIP_TYPE["ADS1115"]
    )


# Address is defined by how the address pin is wired
ADS1X1X_CHIP_ADDR = {"GND": 0x48, "VCC": 0x49, "SDA": 0x4A, "SCL": 0x4B}

# Chip "pointer" registers
ADS1X1X_REG_POINTER_MASK = 0x03
ADS1X1X_REG_POINTER = {
    "CONVERSION": 0x00,
    "CONFIG": 0x01,
    "LO_THRESH": 0x02,
    "HI_THRESH": 0x03,
}

# Config register masks
ADS1X1X_REG_CONFIG = {
    "OS_MASK": 0x8000,
    "MULTIPLEXER_MASK": 0x7000,
    "PGA_MASK": 0x0E00,
    "MODE_MASK": 0x0100,
    "DATA_RATE_MASK": 0x00E0,
    "COMPARATOR_MODE_MASK": 0x0010,
    "COMPARATOR_POLARITY_MASK": 0x0008,
    # Determines if ALERT/RDY pin latches once asserted
    "COMPARATOR_LATCHING_MASK": 0x0004,
    "COMPARATOR_QUEUE_MASK": 0x0003,
}

#
# The following enums are to be used with the configuration functions.
#
ADS1X1X_OS = {
    "OS_IDLE": 0x8000,  # Device is not performing a conversion
    "OS_SINGLE": 0x8000,  # Single-conversion
}

ADS1X1X_MUX = {
    "DIFF01": 0x0000,  # Differential P = AIN0, N = AIN1
    "DIFF03": 0x1000,  # Differential P = AIN0, N = AIN3
    "DIFF13": 0x2000,  # Differential P = AIN1, N = AIN3
    "DIFF23": 0x3000,  # Differential P = AIN2, N = AIN3
    "AIN0": 0x4000,  # Single-ended AIN0
    "AIN1": 0x5000,  # Single-ended AIN1
    "AIN2": 0x6000,  # Single-ended AIN2
    "AIN3": 0x7000,  # Single-ended AIN3
}

ADS1X1X_PGA = {
    "6.144V": 0x0000,  # +/-6.144V range = Gain 2/3
    "4.096V": 0x0200,  # +/-4.096V range = Gain 1
    "2.048V": 0x0400,  # +/-2.048V range = Gain 2
    "1.024V": 0x0600,  # +/-1.024V range = Gain 4
    "0.512V": 0x0800,  # +/-0.512V range = Gain 8
    "0.256V": 0x0A00,  # +/-0.256V range = Gain 16
}
ADS1X1X_PGA_VALUE = {
    0x0000: 6.144,
    0x0200: 4.096,
    0x0400: 2.048,
    0x0600: 1.024,
    0x0800: 0.512,
    0x0A00: 0.256,
}
ADS111X_RESOLUTION = 32767.0
ADS101X_RESOLUTION = 2047.0

ADS1X1X_MODE = {
    "continuous": 0x0000,  # Continuous conversion mode
    "single": 0x0100,  # Power-down single-shot mode
}

# Lesser samples per second means it takes and averages more samples before
# returning a result.
ADS101X_SAMPLES_PER_SECOND = {
    "128": 0x0000,
    "250": 0x0020,
    "490": 0x0040,
    "920": 0x0060,
    "1600": 0x0080,
    "2400": 0x00A0,
    "3300": 0x00C0,
}

ADS111X_SAMPLES_PER_SECOND = {
    "8": 0x0000,
    "16": 0x0020,
    "32": 0x0040,
    "64": 0x0060,
    "128": 0x0080,
    "250": 0x00A0,
    "475": 0x00C0,
    "860": 0x00E0,
}

ADS1X1X_COMPARATOR_MODE = {
    "TRADITIONAL": 0x0000,  # Traditional comparator with hysteresis
    "WINDOW": 0x0010,  # Window comparator
}

ADS1X1X_COMPARATOR_POLARITY = {
    "ACTIVE_LO": 0x0000,  # ALERT/RDY pin is low when active
    "ACTIVE_HI": 0x0008,  # ALERT/RDY pin is high when active
}

ADS1X1X_COMPARATOR_LATCHING = {
    "NON_LATCHING": 0x0000,  # Non-latching comparator
    "LATCHING": 0x0004,  # Latching comparator
}

ADS1X1X_COMPARATOR_QUEUE = {
    "QUEUE_1": 0x0000,  # Assert ALERT/RDY after one conversions
    "QUEUE_2": 0x0001,  # Assert ALERT/RDY after two conversions
    "QUEUE_4": 0x0002,  # Assert ALERT/RDY after four conversions
    # Disable the comparator and put ALERT/RDY in high state
    "QUEUE_NONE": 0x0003,
}


class ADS1X1X_chip:
    def __init__(self, config):
        self._printer = config.get_printer()
        self._reactor = self._printer.get_reactor()

        self.name = config.get_name().split()[-1]
        self.chip = config.getchoice("chip", ADS1X1X_CHIP_TYPE)
        address = ADS1X1X_CHIP_ADDR["GND"]
        # If none is specified, i2c_address can be used for a specific address
        if config.get("address_pin", None) is not None:
            address = config.getchoice("address_pin", ADS1X1X_CHIP_ADDR)

        self._ppins = self._printer.lookup_object("pins")
        self._ppins.register_chip(self.name, self)

        self.pga = config.getchoice("pga", ADS1X1X_PGA, "4.096V")
        self.adc_voltage = config.getfloat(
            "adc_voltage", above=0.0, default=3.3
        )
        # Comparators are not implemented, they would only be useful if the
        # alert pin is used, which we haven't made configurable.
        # But that wouldn't be useful for a normal temperature sensor anyway.
        self.comp_mode = ADS1X1X_COMPARATOR_MODE["TRADITIONAL"]
        self.comp_polarity = ADS1X1X_COMPARATOR_POLARITY["ACTIVE_LO"]
        self.comp_latching = ADS1X1X_COMPARATOR_LATCHING["NON_LATCHING"]
        self.comp_queue = ADS1X1X_COMPARATOR_QUEUE["QUEUE_NONE"]
        self._i2c = bus.MCU_I2C_from_config(config, address)

        self.mcu = self._i2c.get_mcu()

        self._printer.add_object("ads1x1x " + self.name, self)
        self._printer.register_event_handler(
            "klippy:connect", self._handle_connect
        )

        self._pins = {}
        self._mutex = self._reactor.mutex()
        # Slowest rate until a pin sets its report time
        self.delay = 1.0 / 8.0

    def setup_pin(self, pin_type, pin_params):
        pin = pin_params["pin"]
        if pin_type == "adc":
            if pin not in ADS1X1X_MUX:
                raise pins.error("ADS1x1x pin %s is not valid" % (pin,))

            pcfg = 0
            pcfg |= ADS1X1X_OS["OS_SINGLE"] & ADS1X1X_REG_CONFIG["OS_MASK"]
            pcfg |= ADS1X1X_MUX[pin] & ADS1X1X_REG_CONFIG["MULTIPLEXER_MASK"]
            pcfg |= self.pga & ADS1X1X_REG_CONFIG["PGA_MASK"]
            # Have to use single mode, because in continuous, it never reaches
            # idle state, which we use to determine if the sampling is done.
            pcfg |= ADS1X1X_MODE["single"] & ADS1X1X_REG_CONFIG["MODE_MASK"]
            # lowest sample rate per default, until report time has been set in
            # setup_adc_callback
            pcfg |= self.comp_mode & ADS1X1X_REG_CONFIG["COMPARATOR_MODE_MASK"]
            pcfg |= (
                self.comp_polarity
                & ADS1X1X_REG_CONFIG["COMPARATOR_POLARITY_MASK"]
            )
            pcfg |= (
                self.comp_latching
                & ADS1X1X_REG_CONFIG["COMPARATOR_LATCHING_MASK"]
            )
            pcfg |= (
                self.comp_queue & ADS1X1X_REG_CONFIG["COMPARATOR_QUEUE_MASK"]
            )

            if pin in self._pins:
                raise pins.error(
                    "pin %s for chip %s is used multiple times"
                    % (pin, self.name)
                )
            pin_obj = ADS1X1X_pin(self, pcfg)
            self._pins[pin] = pin_obj
            return pin_obj
        raise pins.error(
            "Wrong pin or incompatible type: %s with type %s! "
            % (pin, pin_type)
        )

    def _handle_connect(self):
        try:
            # Init all devices on bus for this kind of device
            self._i2c.i2c_write([0x06, 0x00, 0x00])
        except Exception:
            logging.exception("ADS1X1X: error while resetting device")

    def is_ready(self):
        cfg = self._read_register(ADS1X1X_REG_POINTER["CONFIG"])
        return bool(
            (cfg & ADS1X1X_REG_CONFIG["OS_MASK"]) == ADS1X1X_OS["OS_IDLE"]
        )

    def calculate_sample_rate(self):
        pin_count = len(self._pins)
        lowest_report_time = 1
        for pin in self._pins.values():
            lowest_report_time = min(lowest_report_time, pin.report_time)

        sample_rate = 1 / lowest_report_time * pin_count
        samples_per_second = ADS111X_SAMPLES_PER_SECOND
        if isADS101X(self.chip):
            samples_per_second = ADS101X_SAMPLES_PER_SECOND

        # make sure the samples list is sorted correctly by number.
        samples_per_second = sorted(
            samples_per_second.items(), key=lambda t: int(t[0])
        )
        for rate, bits in samples_per_second:
            rate_number = int(rate)
            if sample_rate <= rate_number:
                return (rate_number, bits)
        logging.warning(
            "ADS1X1X: requested sample rate %s is higher than supported by %s.",
            sample_rate,
            self.name,
        )
        return (rate_number, bits)

    def handle_report_time_update(self):
        (sample_rate, sample_rate_bits) = self.calculate_sample_rate()

        for pin in self._pins.values():
            pin.pcfg = (pin.pcfg & ~ADS1X1X_REG_CONFIG["DATA_RATE_MASK"]) | (
                sample_rate_bits & ADS1X1X_REG_CONFIG["DATA_RATE_MASK"]
            )

        self.delay = 1 / float(sample_rate)

    def sample(self, pin):
        with self._mutex:
            try:
                self._write_register(ADS1X1X_REG_POINTER["CONFIG"], pin.pcfg)
                self._reactor.pause(self._reactor.monotonic() + self.delay)
                start_time = self._reactor.monotonic()
                while not self.is_ready():
                    self._reactor.pause(self._reactor.monotonic() + 0.001)
                    # if we waited twice the expected time, mark this an error
                    if start_time + self.delay < self._reactor.monotonic():
                        logging.warning("ADS1X1X: timeout during sampling")
                        return None
                return self._read_register(ADS1X1X_REG_POINTER["CONVERSION"])
            except Exception as e:
                logging.exception("ADS1X1X: error while sampling: %s", e)
                return None

    def _read_register(self, reg):
        # read a single register
        params = self._i2c.i2c_read([reg], 2)
        buff = bytearray(params["response"])
        return buff[0] << 8 | buff[1]

    def _write_register(self, reg, data):
        data = [
            (reg & 0xFF),  # Control register
            ((data >> 8) & 0xFF),  # High byte
            (data & 0xFF),  # Lo byte
        ]
        self._i2c.i2c_write(data)


class ADS1X1X_pin:
    def __init__(self, chip, pcfg):
        self.mcu = chip.mcu
        self.chip = chip
        self.pcfg = pcfg
        self.callback = None
        self.report_time = 1.0
        self.minval = 0.0
        self.maxval = 1.0
        self.range_check_count = 0
        self.invalid_count = 0
        self._last_state = (0.0, 0.0)
        self._reactor = chip._reactor

        self.chip._printer.register_event_handler(
            "klippy:connect", self._handle_connect
        )

    def _handle_connect(self):
        self._sample_timer = self._reactor.register_timer(
            self._process_sample, self._reactor.NOW
        )

    def _process_sample(self, eventtime):
        sample = self.chip.sample(self)
        if sample is None:
            self._record_invalid()
            return eventtime + self.report_time

        # The conversion register holds a two's complement value. A
        # single-ended input slightly below GND reads as a small negative
        # number, not as a value near full scale.
        if sample & 0x8000:
            sample -= 0x10000
        # The sample is encoded in the top 12 or full 16 bits
        # Value's meaning is defined by ADS1X1X_REG_CONFIG['PGA_MASK']
        if isADS101X(self.chip.chip):
            sample >>= 4
            target_value = sample / ADS101X_RESOLUTION
        else:
            target_value = sample / ADS111X_RESOLUTION

        # Thermistors expect a value between 0 and 1 to work. If we use a
        # PGA with 4.096V but supply only 3.3V, the reference voltage for
        # voltage divider is only 3.3V, not 4.096V. So we remap the range
        # from what the PGA allows as range to end up between 0 and 1 for
        # the thermistor logic to work as expected.
        target_value = target_value * (
            ADS1X1X_PGA_VALUE[self.chip.pga] / self.chip.adc_voltage
        )

        if self.minval <= target_value <= self.maxval:
            self.invalid_count = 0
        else:
            logging.warning("ADS1X1X: temperature outside range")
            self._record_invalid()

        # Publish result
        systime = self._reactor.monotonic()
        measured_time = self.mcu.estimated_print_time(systime)
        self._last_state = (target_value, measured_time)
        if self.callback is not None:
            self.callback(measured_time, target_value)
        return eventtime + self.report_time

    def _record_invalid(self):
        # Same rule as the MCU's analog_in: 0 disables the check, otherwise
        # shut down once range_check_count bad samples arrive in a row.
        self.invalid_count += 1
        if (
            self.range_check_count
            and self.invalid_count >= self.range_check_count
        ):
            self.invalid_count = 0
            self.chip._printer.invoke_shutdown(
                "ADS1X1X temperature check failed"
            )

    def get_mcu(self):
        return self.mcu

    def setup_adc_callback(self, report_time, callback):
        self.report_time = report_time
        self.callback = callback
        self.chip.handle_report_time_update()

    def setup_minmax(
        self,
        sample_time,
        sample_count,
        minval=0.0,
        maxval=1.0,
        range_check_count=0,
    ):
        self.minval = minval
        self.maxval = maxval
        self.range_check_count = range_check_count

    def get_last_value(self):
        return self._last_state


def load_config_prefix(config):
    return ADS1X1X_chip(config)
