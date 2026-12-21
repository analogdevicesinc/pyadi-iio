# Copyright (C) 2026 Analog Devices, Inc.
#
# SPDX short identifier: ADIBSD

from adi.attribute import attribute
from adi.context_manager import context_manager


def _checked_attr(name, doc, only_on=None):
    """Build a string property validated against its ``*_available`` list.

    Args:
        name: IIO device attribute name. The allowed values are read from
            the ``<name>_available`` attribute.
        doc: Docstring of the generated property.
        only_on: Optional tuple of device names supporting the attribute.
            Accessing it on any other device raises an AttributeError.

    Returns:
        A property reading and writing the attribute.
    """

    def check(self):
        if only_on is not None and self._device_name not in only_on:
            raise AttributeError(
                f"'{name}' is only supported on {list(only_on)}, "
                f"not {self._device_name}"
            )

    def getter(self):
        check(self)
        return self._get_iio_dev_attr_str(name)

    def setter(self, value):
        check(self)
        options = self._get_iio_dev_attr_str(name + "_available").split()
        if value not in options:
            raise ValueError(f"Invalid {name}: {value}. Options: {options}")
        self._set_iio_dev_attr_str(name, value)

    return property(getter, setter, doc=doc)


def _available_attr(name, doc, only_on=None):
    """Build a read-only property returning the options of an attribute.

    Args:
        name: IIO device attribute name. The options are read from the
            ``<name>_available`` attribute.
        doc: Docstring of the generated property.
        only_on: Optional tuple of device names supporting the attribute.
            Accessing it on any other device raises an AttributeError.

    Returns:
        A read-only property returning the list of valid options.
    """

    def getter(self):
        if only_on is not None and self._device_name not in only_on:
            raise AttributeError(
                f"'{name}_available' is only supported on {list(only_on)}, "
                f"not {self._device_name}"
            )
        return self._get_iio_dev_attr_str(name + "_available").split()

    return property(getter, doc=doc)


class adgm3053(context_manager, attribute):
    """ADGM3053 quad SPDT MEMS switch.

    The same class also drives the ADGM1144 and ADGM1121 MEMS switches, which
    share the switch enable controls. Select the part with ``device_name``
    (``dev_adgm3053``, ``dev_adgm1144`` or ``dev_adgm1121``). The IN pin level
    and ``mode`` controls are only available on the ADGM3053.

    Args:
        uri: URI of the IIO context. Auto-discovered if empty.
        device_name: Name of the IIO device. Defaults to ``dev_adgm3053``.
    """

    _compatible_parts = ["dev_adgm3053", "dev_adgm1144", "dev_adgm1121"]
    _pin_parts = ("dev_adgm3053",)
    _device_name = ""

    def __init__(self, uri="", device_name=""):
        if not device_name:
            device_name = self._compatible_parts[0]
        elif device_name not in self._compatible_parts:
            raise Exception("Not a compatible device: " + device_name)

        self._device_name = device_name
        context_manager.__init__(self, uri, self._device_name)

        self._ctrl = self._ctx.find_device(self._device_name)
        if not self._ctrl:
            raise Exception(self._device_name + " device not found")

    internal_error = property(
        lambda self: self._get_iio_dev_attr_str("internal_error"),
        doc="Internal error status reported by the device (read only).",
    )

    sw1_en = _checked_attr("sw1_en", "Enable state of switch 1 (``false``/``true``).")
    sw1_en_available = _available_attr("sw1_en", "Valid options of ``sw1_en``.")
    sw2_en = _checked_attr("sw2_en", "Enable state of switch 2 (``false``/``true``).")
    sw2_en_available = _available_attr("sw2_en", "Valid options of ``sw2_en``.")
    sw3_en = _checked_attr("sw3_en", "Enable state of switch 3 (``false``/``true``).")
    sw3_en_available = _available_attr("sw3_en", "Valid options of ``sw3_en``.")
    sw4_en = _checked_attr("sw4_en", "Enable state of switch 4 (``false``/``true``).")
    sw4_en_available = _available_attr("sw4_en", "Valid options of ``sw4_en``.")

    in1_pin = _checked_attr(
        "in1_pin", "IN1 pin level (``gnd``/``vdd``). ADGM3053 only.", _pin_parts
    )
    in1_pin_available = _available_attr(
        "in1_pin", "Valid options of ``in1_pin``. ADGM3053 only.", _pin_parts
    )
    in2_pin = _checked_attr(
        "in2_pin", "IN2 pin level (``gnd``/``vdd``). ADGM3053 only.", _pin_parts
    )
    in2_pin_available = _available_attr(
        "in2_pin", "Valid options of ``in2_pin``. ADGM3053 only.", _pin_parts
    )
    in3_pin = _checked_attr(
        "in3_pin", "IN3 pin level (``gnd``/``vdd``). ADGM3053 only.", _pin_parts
    )
    in3_pin_available = _available_attr(
        "in3_pin", "Valid options of ``in3_pin``. ADGM3053 only.", _pin_parts
    )
    in4_pin = _checked_attr(
        "in4_pin", "IN4 pin level (``gnd``/``vdd``). ADGM3053 only.", _pin_parts
    )
    in4_pin_available = _available_attr(
        "in4_pin", "Valid options of ``in4_pin``. ADGM3053 only.", _pin_parts
    )
    mode = _checked_attr(
        "mode",
        "Control mode (``pin_mode``/``spi_mode``). ADGM3053 only.",
        _pin_parts,
    )
    mode_available = _available_attr(
        "mode", "Valid options of ``mode``. ADGM3053 only.", _pin_parts
    )


class adgm1144(adgm3053):
    """ADGM1144 MEMS switch.

    Args:
        uri: URI of the IIO context. Auto-discovered if empty.
    """

    def __init__(self, uri=""):
        super().__init__(uri=uri, device_name="dev_adgm1144")


class adgm1121(adgm3053):
    """ADGM1121 MEMS switch.

    Args:
        uri: URI of the IIO context. Auto-discovered if empty.
    """

    def __init__(self, uri=""):
        super().__init__(uri=uri, device_name="dev_adgm1121")
