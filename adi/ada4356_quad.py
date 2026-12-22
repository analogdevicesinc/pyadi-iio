# Copyright (C) 2026 Analog Devices, Inc.
#
# SPDX short identifier: ADIBSD

"""Quad ADA4356 synchronized capture with AXI TDD controller."""

from threading import Thread

import iio
import numpy as np

from adi._ada4356_align import ALIGN_GUARD, CHANNEL_LABELS, _ada4356_alignment
from adi.ad9517 import ad9517
from adi.ada4355 import ada4355
from adi.context_manager import context_manager
from adi.tddn import tddn


class _tddn_quad(tddn):
    """tddn subclass that finds the TDD device by the name the
    adi,iio-fake-platform-device driver actually registers: 'adi-iio-fakedev'.

    parameters:
        uri: type=string|iio.Context
            URI of the IIO context with the TDD controller, or the context.

    Raises:
        Exception: If 'adi-iio-fakedev' is not found in the IIO context.
    """

    def __init__(self, uri=""):
        if isinstance(uri, iio.Context):
            self._ctx = uri
        context_manager.__init__(self, uri, "")
        self._ctrl = self._ctx.find_device("adi-iio-fakedev")
        if not self._ctrl:
            raise Exception("TDD device 'adi-iio-fakedev' not found in context")
        self.channel = []
        for ch in self._ctrl.channels:
            self.channel.append(self._channel(self._ctrl, ch._id))


class _ada4356_ch_a(ada4355):
    _device_name = "ada4356-a"
    compatible_parts = ["ada4356-a"]


class _ada4356_ch_b(ada4355):
    _device_name = "ada4356-b"
    compatible_parts = ["ada4356-b"]


class _ada4356_ch_c(ada4355):
    _device_name = "ada4356-c"
    compatible_parts = ["ada4356-c"]


class _ada4356_ch_d(ada4355):
    _device_name = "ada4356-d"
    compatible_parts = ["ada4356-d"]


_CHANNEL_CLASSES = [_ada4356_ch_a, _ada4356_ch_b, _ada4356_ch_c, _ada4356_ch_d]

# AD9517-4 output and divider per ADC.
_AD9517_OUTPUT = {"A": 4, "B": 5, "C": 6, "D": 7}
_AD9517_DIVIDER = {"AB": 2, "CD": 3}
AD9517_DEFAULT_RAMP = 0x39  # the only ramp characterised: 0.040-0.043 ns/LSB
# Fractions >= 44 at ramp 0x39 froze the board.
AD9517_DELAY_SAFE_PS = 2200


class ada4356_quad(context_manager, _ada4356_alignment):
    """Quad ADA4356 with TDD-synchronized DMA capture.

    TDD channel mapping (set at block-design level):
      ch0  → trig_fmc_out  (external laser / trigger output)
      ch1  → DMA-A sync
      ch2  → DMA-B sync
      ch3  → DMA-C sync
      ch4  → DMA-D sync

    All four DMAs start capturing on the same TDD frame cycle so the
    sample streams are aligned to within one adc_clk period (8 ns).

    All sub-devices share one IIO context; close() or a with block releases it.

    parameters:
        uri: type=string
            Optional parameter for the URI of IIO context with the Quad ADA4356.
    """

    compatible_parts = ["ada4356-a", "ada4356-b", "ada4356-c", "ada4356-d"]
    _device_name = "ada4356-a"

    def __init__(self, uri=""):
        context_manager.__init__(self, uri, self._device_name)
        self.ch_a = _ada4356_ch_a(uri=self._ctx)
        self.ch_b = _ada4356_ch_b(uri=self._ctx)
        self.ch_c = _ada4356_ch_c(uri=self._ctx)
        self.ch_d = _ada4356_ch_d(uri=self._ctx)
        self.channels = [self.ch_a, self.ch_b, self.ch_c, self.ch_d]

        self.tdd = _tddn_quad(self._ctx)
        self.ad9517 = ad9517(self._ctx)

        self._align_delays = None
        self._align_frac = None
        self._clk_delay = {}
        self._rx_buffer_size = int(self.ch_a.rx_buffer_size)

    def close(self):
        """Destroy the RX buffers and release the shared IIO context."""
        for dev in [*self.channels, self.tdd, self.ad9517]:
            dev.close()
        context_manager.close(self)

    @property
    def rx_buffer_size(self):
        """Number of samples per capture per channel."""
        return self._rx_buffer_size

    @rx_buffer_size.setter
    def rx_buffer_size(self, value):
        self._rx_buffer_size = int(value)
        self._push_buffer_size()

    def _push_buffer_size(self):
        """Resize the per-channel buffers, guard region included.

        The old buffer has to be dropped first or the new size is silently
        ignored: it is built once on the first rx() and cached from then on.
        """
        n = self._rx_buffer_size
        if self._align_delays is not None:
            n += ALIGN_GUARD

        for ch in self.channels:
            ch.rx_destroy_buffer()
            ch._rx_stream = None  # libiio v1 caches the stream separately
            ch.rx_buffer_size = n

    def _rx_raw(self):
        """Capture one TDD-gated buffer per channel, with no realignment.

        Arms all four DMAs in parallel threads then waits for completion.
        The TDD controller gates each DMA via ch1..ch4, so all four start
        on the same clock edge.

        The TDD must already be configured and enabled before calling
        this method.

        returns: type=list of numpy.array
            One array per channel, [A, B, C, D], rx_buffer_size long plus the
            alignment guard once a calibration is active.

        Raises:
            ExceptionGroup: one sub-exception per channel whose rx() failed,
                each with its original type (e.g. TimeoutError).
        """
        # Unarmed DMAs start independently: hundreds of samples of skew.
        for ch in self.channels:
            ch._set_iio_dev_attr_str("sync_start_enable", "arm")

        results = [None] * 4
        errors = [None] * 4

        def _capture(idx, ch):
            try:
                results[idx] = ch.rx()
            except Exception as exc:
                errors[idx] = exc

        threads = [
            Thread(target=_capture, args=(i, ch)) for i, ch in enumerate(self.channels)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        failed = [
            (label, e) for label, e in zip(CHANNEL_LABELS, errors) if e is not None
        ]
        if failed:
            # Raise them all: the first alone would hide that, say, B and D both
            # timed out on the same missing TDD pulse.
            raise ExceptionGroup(
                "rx failed on channel " + ", ".join(label for label, _ in failed),
                [e for _, e in failed],
            )

        return results

    def rx_raw(self):
        """One synchronized capture with no alignment applied.

        Pair with apply_alignment() to get a corrected/uncorrected A/B from the
        *same* acquisition.  Two separate rx() calls only compare if the
        stimulus repeats shot to shot, which a free-running generator does not.

        returns: type=list of numpy.array
            One raw array per channel, [A, B, C, D], as passed to
            apply_alignment().

        Raises:
            ExceptionGroup: If the capture failed on one or more channels.
        """
        return self._rx_raw()

    def rx(self):
        """Capture one synchronized buffer from all four channels.

        Once calibrate_alignment() has run, the per-boot offset is taken out
        here, so the four arrays share a sample index.

        returns: type=list of numpy.array
            One array per channel, [A, B, C, D], each rx_buffer_size long.

        Raises:
            ExceptionGroup: If the capture failed on one or more channels.
        """
        return self.apply_alignment(self._rx_raw())

    @property
    def gain_mode_available(self):
        """Transimpedance settings the driver accepts, e.g. ['133k', '11k', '4k54']."""
        return (
            self.ch_a._get_iio_attr_str("voltage0", "gain_mode_available", False)
            .strip()
            .split()
        )

    @property
    def gain_mode(self):
        """Per-channel transimpedance, as a dict keyed by A..D."""
        return {
            label: ch._get_iio_attr_str("voltage0", "gain_mode", False).strip()
            for label, ch in zip(CHANNEL_LABELS, self.channels)
        }

    @gain_mode.setter
    def gain_mode(self, value):
        available = self.gain_mode_available
        if value not in available:
            raise ValueError(f"gain_mode must be one of {available}, got {value!r}")

        # Transimpedance moves the front-end delay.  Dropping the calibration
        # also stops the buffers, which must happen first: the driver refuses
        # the switch (EBUSY) while a capture buffer is enabled.
        self._reset_alignment()

        for ch in self.channels:
            ch._set_iio_attr("voltage0", "gain_mode", False, value)

    @property
    def filter_mode_available(self):
        """FREQ_SEL settings the driver accepts, named after the pin level."""
        return (
            self.ch_a._get_iio_attr_str("voltage0", "filter_mode_available", False)
            .strip()
            .split()
        )

    @property
    def filter_mode(self):
        """Per-channel FREQ_SEL filter, as a dict keyed by A..D."""
        return {
            label: ch._get_iio_attr_str("voltage0", "filter_mode", False).strip()
            for label, ch in zip(CHANNEL_LABELS, self.channels)
        }

    @filter_mode.setter
    def filter_mode(self, value):
        available = self.filter_mode_available
        if value not in available:
            raise ValueError(f"filter_mode must be one of {available}, got {value!r}")

        # Group-delay effect not measured, so do not trust the old calibration.
        # Runs first to stop the buffers, as for gain_mode.
        self._reset_alignment()

        for ch in self.channels:
            ch._set_iio_attr("voltage0", "filter_mode", False, value)

    @property
    def source_enable_available(self):
        """SRC_EN settings the driver accepts, e.g. ['off', 'on']."""
        return (
            self.ch_a._get_iio_attr_str("voltage0", "source_enable_available", False)
            .strip()
            .split()
        )

    @property
    def source_enable(self):
        """Per-channel Howland current source, as a dict keyed by A..D."""
        return {
            label: ch._get_iio_attr_str("voltage0", "source_enable", False).strip()
            for label, ch in zip(CHANNEL_LABELS, self.channels)
        }

    @source_enable.setter
    def source_enable(self, value):
        available = self.source_enable_available
        if value not in available:
            raise ValueError(f"source_enable must be one of {available}, got {value!r}")

        # With the source off a channel carries no tone; the old calibration
        # no longer describes the data.  Runs first to stop the buffers, as
        # for gain_mode.
        self._reset_alignment()

        for ch in self.channels:
            ch._set_iio_attr("voltage0", "source_enable", False, value)

    @property
    def current_divider_available(self):
        """CURR_DIV_EN settings the driver accepts, e.g. ['off', 'on']."""
        return (
            self.ch_a._get_iio_attr_str("voltage0", "current_divider_available", False)
            .strip()
            .split()
        )

    @property
    def current_divider(self):
        """Per-channel external current divider, as a dict keyed by A..D."""
        return {
            label: ch._get_iio_attr_str("voltage0", "current_divider", False).strip()
            for label, ch in zip(CHANNEL_LABELS, self.channels)
        }

    @current_divider.setter
    def current_divider(self, value):
        available = self.current_divider_available
        if value not in available:
            raise ValueError(
                f"current_divider must be one of {available}, got {value!r}"
            )

        # The divider sits in the input path; its delay effect is not
        # measured, so do not trust the old calibration.  Runs first to stop
        # the buffers, as for gain_mode.
        self._reset_alignment()

        for ch in self.channels:
            ch._set_iio_attr("voltage0", "current_divider", False, value)

    @property
    def clock_delay(self):
        """Fine delay last written per channel by this object.

        The board cannot read the AD9517-4 back (SDO is not driven), so this is
        the state this object wrote, not a readback. A reboot restores the
        firmware state: all bypassed.

        returns: type=dict
            Keyed by A..D. Each entry is None if never written, otherwise
            {'enabled', 'ramp', 'fraction', 'estimate_ps'}.
        """
        return {label: self._clk_delay.get(label) for label in CHANNEL_LABELS}

    def set_clock_delay(self, channel, fraction, ramp=AD9517_DEFAULT_RAMP, enable=None):
        """Delay one ADC's sample clock with the AD9517 fine delay (adds delay only).

        parameters:
            channel: type=string
                ADC channel, A..D.
            fraction: type=int
                Delay fraction, 0..ad9517.MAX_FRACTION.
            ramp: type=int
                AD9517 ramp register value, 0..0x3F.
            enable: type=bool
                Route the clock through the delay block. Defaults to
                fraction > 0; True with fraction 0 still adds ~0.4-0.5 ns.

        Raises:
            ValueError: If an argument is out of range, or the delay exceeds
                AD9517_DELAY_SAFE_PS.
        """
        label = channel.upper()
        if label not in _AD9517_OUTPUT:
            raise ValueError(
                f"channel must be one of {CHANNEL_LABELS}, got {channel!r}"
            )
        fraction, ramp = int(fraction), int(ramp)
        est = ad9517.delay_estimate_ps(ramp, fraction)
        if est > AD9517_DELAY_SAFE_PS:
            raise ValueError(
                f"ramp {ramp:#04x} fraction {fraction} ~{est:.0f} ps exceeds the "
                f"{AD9517_DELAY_SAFE_PS} ps cap (fraction >= 44 froze the board)"
            )

        enable = bool(fraction) if enable is None else bool(enable)
        self.ad9517.set_output_delay(_AD9517_OUTPUT[label], fraction, ramp, enable)

        self._clk_delay[label] = {
            "enabled": enable,
            "ramp": ramp,
            "fraction": fraction,
            "estimate_ps": est if enable else 0.0,
        }
        self._reset_alignment()

    def bypass_clock_delays(self):
        """Put all four ADC clocks back on the undelayed path (firmware state)."""
        for label in CHANNEL_LABELS:
            self.set_clock_delay(label, 0)

    def set_clock_phase(self, pair, offset, sync=True):
        """Divider phase offset for a clock pair.

        One step = one 250 MHz divider-input cycle = 4 ns. Takes effect only on a
        sync, which restarts all four ADC clocks -- check 'frame align:' in dmesg
        afterwards.

        parameters:
            pair: type=string
                'AB' (OUT4/5) or 'CD' (OUT6/7).
            offset: type=int
                Phase offset in divider input cycles, 0..15.
            sync: type=bool
                Apply it with clock_sync() right away.

        Raises:
            ValueError: If an argument is out of range.
        """
        pair = pair.upper()
        if pair not in _AD9517_DIVIDER:
            raise ValueError(f"pair must be 'AB' or 'CD', got {pair!r}")
        # .2 stage is bypassed by the firmware, so clearing its phase is harmless.
        self.ad9517.set_divider_phase(_AD9517_DIVIDER[pair], offset)
        if sync:
            self.clock_sync()

    def clock_sync(self):
        """AD9517 soft sync: realigns every divider, briefly stopping all ADC clocks."""
        self.ad9517.soft_sync()
        self._reset_alignment()

    @property
    def sampling_frequency(self):
        """ADC sample rate (Hz), read from channel A."""
        return float(self.ch_a.sampling_frequency)
