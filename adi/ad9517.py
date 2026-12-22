# Copyright (C) 2026 Analog Devices, Inc.
#
# SPDX short identifier: ADIBSD

import iio

from adi.attribute import attribute
from adi.context_manager import context_manager


class ad9517(context_manager, attribute):
    """AD9517-4 clock generator.

    Outputs are exposed as altvoltage<N>_raw and altvoltage<N>_frequency. The
    fine delay, divider phase and soft sync have no IIO attributes, so they are
    written through debugfs.

    parameters:
        uri: type=string|iio.Context
            URI of IIO context with the AD9517-4, or the context.

    Raises:
        Exception: If the AD9517-4 device is not found in the IIO context.
    """

    _device_name = "ad9517-4"

    MAX_FRACTION = 47
    DELAY_OFFSET_PS = 460  # datasheet, at fraction 0

    _DELAY_BASE = {4: 0xA0, 5: 0xA3, 6: 0xA6, 7: 0xA9}  # bypass; ramp +1; fraction +2
    _PHASE_REG = {2: 0x19A, 3: 0x19F}
    _SOFT_SYNC_REG = 0x230

    def __init__(self, uri=""):
        if isinstance(uri, iio.Context):
            self._ctx = uri
        context_manager.__init__(self, uri, self._device_name)
        self._ctrl = self._ctx.find_device(self._device_name)
        if not self._ctrl:
            raise Exception("AD9517-4 device not found")
        self._add_channel_properties()

    def _make_channel_property(self, channel, attr):
        def getter(self):
            return self._get_iio_attr(channel, attr, True, self._ctrl)

        def setter(self, value):
            self._set_iio_attr(channel, attr, True, value, self._ctrl)

        return property(getter, setter)

    _channel_attrs = ["frequency", "raw"]

    def _add_channel_properties(self):
        for ch in self._ctrl.channels:
            if not ch._id.startswith("altvoltage"):
                continue
            for attr in self._channel_attrs:
                setattr(
                    self.__class__,
                    f"{ch._id}_{attr}",
                    self._make_channel_property(ch._id, attr),
                )

    @staticmethod
    def delay_estimate_ps(ramp, fraction):
        """Fine delay of an output, from the datasheet formula.

        parameters:
            ramp: type=int
                Ramp register value: capacitors in bits [5:3], current in [2:0].
            fraction: type=int
                Delay fraction, 0..MAX_FRACTION.

        returns: type=float
            Estimated delay in ps, including DELAY_OFFSET_PS.
        """
        caps = 4 - bin((ramp >> 3) & 0x7).count("1")
        iramp_ua = 200 * ((ramp & 0x7) + 1)
        range_ps = 265720 * (caps + 3) / iramp_ua
        return range_ps * fraction / 63 + ad9517.DELAY_OFFSET_PS

    def set_output_delay(self, output, fraction, ramp, enable=True):
        """Set the fine delay of one of OUT4..OUT7.

        parameters:
            output: type=int
                Output number, 4..7.
            fraction: type=int
                Delay fraction, 0..MAX_FRACTION.
            ramp: type=int
                Ramp register value, 0..0x3F.
            enable: type=bool
                Route the output through the delay block. False bypasses it.

        Raises:
            ValueError: If an argument is out of range.
        """
        if output not in self._DELAY_BASE:
            raise ValueError(f"output must be 4..7, got {output!r}")
        fraction, ramp = int(fraction), int(ramp)
        if not 0 <= ramp <= 0x3F:
            raise ValueError(f"ramp must be 0..0x3F, got {ramp:#x}")
        if not 0 <= fraction <= self.MAX_FRACTION:
            raise ValueError(f"fraction must be 0..{self.MAX_FRACTION}, got {fraction}")

        base = self._DELAY_BASE[output]
        # Bypass first, so no intermediate ramp/fraction pair reaches the clock.
        self._ctrl.reg_write(base, 1)
        self._ctrl.reg_write(base + 1, ramp)
        self._ctrl.reg_write(base + 2, fraction)
        if enable:
            self._ctrl.reg_write(base, 0)

    def set_divider_phase(self, divider, offset):
        """Set the phase offset of divider 2 (OUT4/5) or 3 (OUT6/7).

        Takes effect on the next soft_sync(). The whole register is written,
        so the phase of the divider .2 stage is set to 0.

        parameters:
            divider: type=int
                Divider number, 2 or 3.
            offset: type=int
                Phase offset in divider input cycles, 0..15.

        Raises:
            ValueError: If an argument is out of range.
        """
        if divider not in self._PHASE_REG:
            raise ValueError(f"divider must be 2 or 3, got {divider!r}")
        offset = int(offset)
        if not 0 <= offset <= 15:
            raise ValueError(f"offset must be 0..15, got {offset}")
        self._ctrl.reg_write(self._PHASE_REG[divider], offset)

    def soft_sync(self):
        """Realign every divider; all outputs stop briefly."""
        self._ctrl.reg_write(self._SOFT_SYNC_REG, 1)
        self._ctrl.reg_write(self._SOFT_SYNC_REG, 0)
