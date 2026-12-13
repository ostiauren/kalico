import types

import pytest

from klippy import pins
from klippy.extras import ads1x1x, danger_options, thermistor


class _FakeMutex:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


class _FakeReactor:
    NOW = 0.0

    def __init__(self):
        self.now = 100.0
        self.timers = []

    def mutex(self):
        return _FakeMutex()

    def monotonic(self):
        return self.now

    def pause(self, waketime):
        self.now = max(self.now, waketime)
        return self.now

    def register_timer(self, callback, waketime):
        self.timers.append(callback)
        return callback


class _FakeMcu:
    def estimated_print_time(self, eventtime):
        return eventtime - 50.0


class _FakeI2C:
    def __init__(self, mcu):
        self.mcu = mcu
        self.conversion = 0
        self.ready = True
        self.fail = False
        self.writes = []

    def get_mcu(self):
        return self.mcu

    def i2c_write(self, data, minclock=0, reqclock=0):
        if self.fail:
            raise Exception("i2c error")
        self.writes.append(list(data))

    def i2c_read(self, write, read_len, retry=True):
        if self.fail:
            raise Exception("i2c error")
        if write[0] == ads1x1x.ADS1X1X_REG_POINTER["CONFIG"]:
            value = 0x8000 if self.ready else 0x0000
        else:
            value = self.conversion
        return {"response": bytes([value >> 8, value & 0xFF])}


class _FakePins:
    def __init__(self):
        self.chips = {}

    def register_chip(self, name, chip):
        self.chips[name] = chip


class _FakePrinter:
    def __init__(self):
        self.reactor = _FakeReactor()
        self.objects = {"pins": _FakePins()}
        self.event_handlers = {}
        self.shutdown_msgs = []

    def get_reactor(self):
        return self.reactor

    def lookup_object(self, name):
        return self.objects[name]

    def add_object(self, name, obj):
        self.objects[name] = obj

    def register_event_handler(self, event, callback):
        self.event_handlers.setdefault(event, []).append(callback)

    def invoke_shutdown(self, msg):
        self.shutdown_msgs.append(msg)


class _FakeConfig:
    def __init__(self, printer, options):
        self.printer = printer
        self.options = options

    def get_printer(self):
        return self.printer

    def get_name(self):
        return "ads1x1x my_adc"

    def get(self, name, default=None):
        return self.options.get(name, default)

    def getchoice(self, name, choices, default=None):
        return choices[self.options.get(name, default)]

    def getfloat(self, name, default=None, above=None):
        return float(self.options.get(name, default))


@pytest.fixture
def make_chip(monkeypatch):
    def _make(**options):
        options.setdefault("chip", "ADS1115")
        printer = _FakePrinter()
        mcu = _FakeMcu()
        i2c = _FakeI2C(mcu)
        addresses = []

        def fake_from_config(config, default_addr=None):
            addresses.append(default_addr)
            return i2c

        monkeypatch.setattr(
            ads1x1x.bus, "MCU_I2C_from_config", fake_from_config
        )
        chip = ads1x1x.ADS1X1X_chip(_FakeConfig(printer, options))
        return chip, printer, i2c, addresses

    return _make


def _pin(chip, name, report_time=0.3, **minmax):
    pin = chip.setup_pin("adc", {"pin": name})
    results = []
    pin.setup_adc_callback(report_time, lambda t, v: results.append((t, v)))
    pin.setup_minmax(0.001, 8, **minmax)
    return pin, results


def test_registers_chip_and_default_address(make_chip):
    chip, printer, _, addresses = make_chip()
    assert printer.objects["pins"].chips["my_adc"] is chip
    assert printer.objects["ads1x1x my_adc"] is chip
    assert addresses == [0x48]


def test_address_pin_selects_address(make_chip):
    _, _, _, addresses = make_chip(address_pin="SCL")
    assert addresses == [0x4B]


def test_scales_to_supply_ratio(make_chip):
    chip, _, i2c, _ = make_chip(pga="4.096V", adc_voltage=3.3)
    pin, results = _pin(chip, "AIN0")
    i2c.conversion = 16384
    next_wake = pin._process_sample(10.0)
    expected = 16384 / 32767.0 * 4.096 / 3.3
    assert results[0][1] == pytest.approx(expected)
    assert next_wake == pytest.approx(10.3)


def test_callback_and_last_value_use_kalico_order(make_chip):
    chip, printer, i2c, _ = make_chip()
    pin, results = _pin(chip, "AIN1")
    i2c.conversion = 8000
    pin._process_sample(0.0)
    read_time, value = results[0]
    assert pin.get_last_value() == (value, read_time)
    assert read_time == pytest.approx(printer.reactor.now - 50.0)


def test_negative_conversion_is_signed(make_chip):
    chip, _, i2c, _ = make_chip(pga="4.096V", adc_voltage=4.096)
    pin, results = _pin(chip, "AIN0")
    i2c.conversion = 0xFFF0  # -16 counts
    pin._process_sample(0.0)
    assert results[0][1] == pytest.approx(-16 / 32767.0)


def test_ads101x_uses_top_12_bits(make_chip):
    chip, _, i2c, _ = make_chip(chip="ADS1015", adc_voltage=4.096)
    pin, results = _pin(chip, "AIN0")
    i2c.conversion = 0x7FF0
    pin._process_sample(0.0)
    assert results[0][1] == pytest.approx(1.0)
    i2c.conversion = 0xFFF0  # -1 count in the top 12 bits
    pin._process_sample(0.0)
    assert results[1][1] == pytest.approx(-1 / 2047.0)


def test_shutdown_after_range_check_count_bad_samples(make_chip):
    chip, printer, i2c, _ = make_chip()
    pin, _ = _pin(chip, "AIN0", minval=0.1, maxval=0.9, range_check_count=4)
    i2c.conversion = 0x7FFF  # full scale, above maxval
    for _ in range(3):
        pin._process_sample(0.0)
    assert printer.shutdown_msgs == []
    pin._process_sample(0.0)
    assert printer.shutdown_msgs == ["ADS1X1X temperature check failed"]


def test_good_sample_resets_bad_count(make_chip):
    chip, printer, i2c, _ = make_chip(adc_voltage=4.096)
    pin, _ = _pin(chip, "AIN0", minval=0.1, maxval=0.9, range_check_count=2)
    i2c.conversion = 0x7FFF
    pin._process_sample(0.0)
    i2c.conversion = 16384  # 0.5, inside the range
    pin._process_sample(0.0)
    i2c.conversion = 0x7FFF
    pin._process_sample(0.0)
    assert printer.shutdown_msgs == []


def test_range_check_count_zero_disables_check(make_chip):
    chip, printer, i2c, _ = make_chip()
    pin, results = _pin(
        chip, "AIN0", minval=0.1, maxval=0.9, range_check_count=0
    )
    i2c.conversion = 0x7FFF
    for _ in range(20):
        pin._process_sample(0.0)
    assert printer.shutdown_msgs == []
    assert len(results) == 20


def test_i2c_failure_counts_as_bad_sample(make_chip):
    chip, printer, i2c, _ = make_chip()
    pin, results = _pin(chip, "AIN0", range_check_count=2)
    i2c.fail = True
    pin._process_sample(0.0)
    pin._process_sample(0.0)
    assert results == []
    assert printer.shutdown_msgs == ["ADS1X1X temperature check failed"]


def test_conversion_timeout_counts_as_bad_sample(make_chip):
    chip, printer, i2c, _ = make_chip()
    pin, results = _pin(chip, "AIN0", range_check_count=1)
    i2c.ready = False
    pin._process_sample(0.0)
    assert results == []
    assert printer.shutdown_msgs == ["ADS1X1X temperature check failed"]


def test_rejects_unknown_and_duplicate_pins(make_chip):
    chip, _, _, _ = make_chip()
    with pytest.raises(pins.error):
        chip.setup_pin("adc", {"pin": "AIN4"})
    chip.setup_pin("adc", {"pin": "AIN0"})
    with pytest.raises(pins.error):
        chip.setup_pin("adc", {"pin": "AIN0"})
    with pytest.raises(pins.error):
        chip.setup_pin("digital_out", {"pin": "AIN1"})


def test_four_inputs_pick_16_samples_per_second(make_chip):
    chip, _, _, _ = make_chip()
    pins_ = [_pin(chip, name)[0] for name in ("AIN0", "AIN1", "AIN2", "AIN3")]
    assert chip.delay == pytest.approx(1 / 16.0)
    rate_bits = ads1x1x.ADS111X_SAMPLES_PER_SECOND["16"]
    for pin in pins_:
        assert pin.pcfg & ads1x1x.ADS1X1X_REG_CONFIG["DATA_RATE_MASK"] == (
            rate_bits
        )


def test_config_register_selects_input_and_gain(make_chip):
    chip, _, i2c, _ = make_chip(pga="2.048V")
    pin, _ = _pin(chip, "AIN2")
    pin._process_sample(0.0)
    reg, high, low = i2c.writes[0]
    pcfg = high << 8 | low
    assert reg == ads1x1x.ADS1X1X_REG_POINTER["CONFIG"]
    assert pcfg & 0x7000 == ads1x1x.ADS1X1X_MUX["AIN2"]
    assert pcfg & 0x0E00 == ads1x1x.ADS1X1X_PGA["2.048V"]
    assert pcfg & 0x0100 == ads1x1x.ADS1X1X_MODE["single"]
    assert pcfg & 0x8000 == ads1x1x.ADS1X1X_OS["OS_SINGLE"]


class _FakeQueryADC:
    def __init__(self):
        self.adc = {}

    def register_adc(self, name, mcu_adc):
        self.adc[name] = mcu_adc


class _FakeSensorConfig:
    def __init__(self, printer, options):
        self.printer = printer
        self.options = options

    def get_printer(self):
        return self.printer

    def get_name(self):
        return "temperature_sensor thermistor_1"

    def get(self, name, default=None):
        return self.options.get(name, default)

    def getfloat(self, name, default=None, **_):
        return float(self.options.get(name, default))


@pytest.fixture
def kalico_sensor(make_chip, monkeypatch):
    # Real Kalico pin registry and thermistor code on top of the fake I2C
    def _make(temp_ignore_limits=False):
        monkeypatch.setattr(
            danger_options,
            "DANGER_OPTIONS",
            types.SimpleNamespace(temp_ignore_limits=temp_ignore_limits),
        )
        printer = _FakePrinter()
        printer.objects["pins"] = pins.PrinterPins()
        query_adc = _FakeQueryADC()
        printer.load_object = lambda config, name: query_adc
        monkeypatch.setattr(
            ads1x1x.bus, "MCU_I2C_from_config", lambda config, addr: i2c
        )
        i2c = _FakeI2C(_FakeMcu())
        ads1x1x.ADS1X1X_chip(
            _FakeConfig(
                printer,
                {"chip": "ADS1115", "pga": "4.096V", "adc_voltage": 3.3},
            )
        )
        config = _FakeSensorConfig(
            printer,
            {"sensor_pin": "my_adc:AIN0", "pullup_resistor": 100000},
        )
        generic_3950 = {
            "t1": 25.0,
            "r1": 100000.0,
            "t2": 150.0,
            "r2": 1770.0,
            "t3": 250.0,
            "r3": 230.0,
        }
        sensor = thermistor.PrinterThermistor(config, generic_3950)
        temps = []
        sensor.setup_callback(lambda t, temp: temps.append(temp))
        sensor.setup_minmax(0.0, 80.0)
        return sensor, i2c, query_adc, printer, temps

    return _make


def test_kalico_thermistor_reads_25c(kalico_sensor):
    sensor, i2c, query_adc, _, temps = kalico_sensor()
    # 100k thermistor and 100k pullup at 25 C: half of the 3.3V supply
    i2c.conversion = round(0.5 * 3.3 / 4.096 * 32767)
    sensor.mcu_adc._process_sample(0.0)
    assert temps[0] == pytest.approx(25.0, abs=0.05)
    assert query_adc.adc["temperature_sensor thermistor_1"] is sensor.mcu_adc
    value, _ = query_adc.adc["temperature_sensor thermistor_1"].get_last_value()
    assert value == pytest.approx(0.5, abs=0.0001)


def test_kalico_sensor_limits_shut_down(kalico_sensor):
    sensor, i2c, _, printer, _ = kalico_sensor()
    assert sensor.mcu_adc.range_check_count == 4
    i2c.conversion = round(0.05 * 3.3 / 4.096 * 32767)  # far above 80 C
    for _ in range(4):
        sensor.mcu_adc._process_sample(0.0)
    assert printer.shutdown_msgs == ["ADS1X1X temperature check failed"]


def test_kalico_temp_ignore_limits_disables_check(kalico_sensor):
    sensor, i2c, _, printer, temps = kalico_sensor(temp_ignore_limits=True)
    assert sensor.mcu_adc.range_check_count == 0
    i2c.conversion = round(0.05 * 3.3 / 4.096 * 32767)
    for _ in range(10):
        sensor.mcu_adc._process_sample(0.0)
    assert printer.shutdown_msgs == []
    assert len(temps) == 10
