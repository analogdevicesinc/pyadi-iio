import pytest

import adi
from adi.adgm3053 import adgm3053
from adi.context_manager import context_manager

ATTRS = {
    "internal_error": "0",
    "sw1_en": "false",
    "sw2_en": "false",
    "sw3_en": "false",
    "sw4_en": "false",
    "in1_pin": "gnd",
    "in2_pin": "gnd",
    "in3_pin": "gnd",
    "in4_pin": "gnd",
    "mode": "spi_mode",
}
AVAILABLE = {
    "sw1_en": "false true",
    "sw2_en": "false true",
    "sw3_en": "false true",
    "sw4_en": "false true",
    "in1_pin": "gnd vdd",
    "in2_pin": "gnd vdd",
    "in3_pin": "gnd vdd",
    "in4_pin": "gnd vdd",
    "mode": "pin_mode spi_mode",
}
SWITCH_ONLY = ["internal_error"] + [f"sw{i}_en" for i in range(1, 5)]
PIN_ONLY = [f"in{i}_pin" for i in range(1, 5)] + ["mode"]


class FakeAttr:
    def __init__(self, value):
        self.value = value


class FakeDevice:
    def __init__(self, name):
        self.name = name
        self.attrs = {k: FakeAttr(v) for k, v in ATTRS.items()}
        for k, v in AVAILABLE.items():
            self.attrs[k + "_available"] = FakeAttr(v)


class FakeContext:
    def __init__(self, name):
        self._dev = FakeDevice(name)

    def find_device(self, name):
        return self._dev if name == self._dev.name else None


@pytest.fixture
def make_dev(monkeypatch):
    def _make(cls, device_name=None):
        def fake_init(self, uri="", _device_name=""):
            self._ctx = FakeContext(_device_name)

        monkeypatch.setattr(context_manager, "__init__", fake_init)
        if device_name is None:
            return cls()
        return cls(device_name=device_name)

    return _make


def test_default_device_is_adgm3053(make_dev):
    assert make_dev(adgm3053)._device_name == "dev_adgm3053"


def test_incompatible_device_rejected(make_dev):
    with pytest.raises(Exception, match="Not a compatible device"):
        make_dev(adgm3053, "dev_ad5592r")


@pytest.mark.parametrize(
    "cls, name",
    [(adi.adgm1144, "dev_adgm1144"), (adi.adgm1121, "dev_adgm1121")],
)
def test_subclasses_select_device(make_dev, cls, name):
    assert make_dev(cls)._device_name == name


@pytest.mark.parametrize("name", ["dev_adgm3053", "dev_adgm1144", "dev_adgm1121"])
@pytest.mark.parametrize("attr", [a for a in SWITCH_ONLY if a != "internal_error"])
def test_switch_enable(make_dev, name, attr):
    dev = make_dev(adgm3053, name)
    assert getattr(dev, attr + "_available") == ["false", "true"]
    setattr(dev, attr, "true")
    assert getattr(dev, attr) == "true"
    with pytest.raises(ValueError):
        setattr(dev, attr, "maybe")
    assert getattr(dev, attr) == "true"


@pytest.mark.parametrize("name", ["dev_adgm3053", "dev_adgm1144", "dev_adgm1121"])
def test_internal_error_read_only(make_dev, name):
    dev = make_dev(adgm3053, name)
    assert dev.internal_error == "0"
    with pytest.raises(AttributeError):
        dev.internal_error = "1"


@pytest.mark.parametrize("attr", PIN_ONLY)
def test_pin_and_mode_on_adgm3053(make_dev, attr):
    dev = make_dev(adgm3053)
    options = getattr(dev, attr + "_available")
    setattr(dev, attr, options[1])
    assert getattr(dev, attr) == options[1]
    with pytest.raises(ValueError):
        setattr(dev, attr, "invalid")


@pytest.mark.parametrize("name", ["dev_adgm1144", "dev_adgm1121"])
@pytest.mark.parametrize("attr", PIN_ONLY)
def test_pin_and_mode_unsupported_on_other_parts(make_dev, name, attr):
    dev = make_dev(adgm3053, name)
    with pytest.raises(AttributeError):
        getattr(dev, attr)
    with pytest.raises(AttributeError):
        setattr(dev, attr, "gnd")
    with pytest.raises(AttributeError):
        getattr(dev, attr + "_available")


#########################################
def _exercise_switches(dev):
    assert dev.internal_error == "0"
    for n in range(1, 5):
        attr = f"sw{n}_en"
        assert getattr(dev, attr + "_available") == ["false", "true"]
        setattr(dev, attr, "true")
        assert getattr(dev, attr) == "true"
        setattr(dev, attr, "false")
        assert getattr(dev, attr) == "false"


@pytest.mark.iio_hardware("dev_adgm3053")
def test_adgm3053_emulated(iio_uri):
    dev = adgm3053(uri=iio_uri)
    _exercise_switches(dev)
    for n in range(1, 5):
        attr = f"in{n}_pin"
        assert getattr(dev, attr + "_available") == ["gnd", "vdd"]
        setattr(dev, attr, "vdd")
        assert getattr(dev, attr) == "vdd"
    assert dev.mode_available == ["pin_mode", "spi_mode"]
    dev.mode = "pin_mode"
    assert dev.mode == "pin_mode"


@pytest.mark.iio_hardware("dev_adgm1144")
def test_adgm1144_emulated(iio_uri):
    dev = adi.adgm1144(uri=iio_uri)
    _exercise_switches(dev)
    with pytest.raises(AttributeError):
        dev.mode


@pytest.mark.iio_hardware("dev_adgm1121")
def test_adgm1121_emulated(iio_uri):
    dev = adi.adgm1121(uri=iio_uri)
    _exercise_switches(dev)
    with pytest.raises(AttributeError):
        dev.in1_pin
