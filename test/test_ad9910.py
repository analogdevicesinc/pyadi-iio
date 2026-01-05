import errno
import zlib
from math import pi

import iio
import numpy as np
import pytest

import adi

hardware = ["ad9910"]
classname = "adi.ad9910"

# Values below are chosen so that they are exactly representable by the
# device (for sysclk = 1 GHz), while tolerances cover the device quantization:
#   - FTW is 32-bit: sysclk / 2^32 ~= 0.23 Hz per LSB
#   - POW is 16-bit: 2 * pi / 2^16 ~= 96 urad per LSB
#   - update rates are sysclk / 4 / N
FREQ_TOL = 1.0
PHASE_TOL = 1e-3
RATE_TOL = 1.0


@pytest.fixture()
def dds(iio_uri):
    dev = adi.ad9910(uri=iio_uri)
    yield dev
    del dev


def _has_ram_fwu(dds):
    # Device.firmware_uploads is only available in libiio >= 1.1
    return "ram" in getattr(dds._ctrl, "firmware_uploads", {})


@pytest.fixture()
def ram_uploads(monkeypatch):
    """Capture RAM firmware images instead of uploading them.

    The firmware upload interface is not emulated by iio-emu, so these tests
    validate the generated images instead. Actual uploads are covered by the
    test_ad9910_ram_upload* tests, which require hardware and libiio >= 1.1.
    """
    uploads = []
    monkeypatch.setattr(
        adi.ad9910.ram_control, "_fw_upload", lambda self, data: uploads.append(data)
    )
    return uploads


#########################################
# Expected label of every channel the class relies on. This guards the
# hardcoded channel IDs in adi.ad9910.channel against driver changes.
_CH = adi.ad9910.channel
CHANNEL_LABELS = {
    _CH.PHY: "phy",
    **{_CH[f"PROFILE_{i}"]: f"profile{i}" for i in range(adi.ad9910.NUM_PROFILES)},
    _CH.PARALLEL_AMP: "parallel_amplitude",
    _CH.PARALLEL_PHASE: "parallel_phase",
    _CH.PARALLEL_FREQ: "parallel_frequency",
    _CH.PARALLEL_POLAR_AMP: "parallel_polar_amplitude",
    _CH.PARALLEL_POLAR_PHASE: "parallel_polar_phase",
    _CH.DRG_FREQ: "drg_frequency",
    _CH.DRG_PHASE: "drg_phase",
    _CH.DRG_AMP: "drg_amplitude",
    _CH.DRG_FREQ_RAMP_UP: "drg_rising_frequency",
    _CH.DRG_FREQ_RAMP_DOWN: "drg_falling_frequency",
    _CH.DRG_PHASE_RAMP_UP: "drg_rising_phase",
    _CH.DRG_PHASE_RAMP_DOWN: "drg_falling_phase",
    _CH.DRG_AMP_RAMP_UP: "drg_rising_amplitude",
    _CH.DRG_AMP_RAMP_DOWN: "drg_falling_amplitude",
    _CH.RAM: "ram",
    _CH.OSK: "osk",
}


@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("channel", list(adi.ad9910.channel), ids=lambda c: c.name)
def test_ad9910_channel_labels(dds, channel):
    ch = dds._ctrl.find_channel(channel.value, True)
    assert ch is not None

    # the emulation context provides the channel label in the XML <channel>
    # element, which is only exposed by libiio >= 1.0, while older versions
    # still see the "label" sysfs attribute of a real device
    ch_label = getattr(ch, "label", None)
    if ch_label is None and "label" in ch.attrs:
        ch_label = ch.attrs["label"].value
    if ch_label is not None:
        assert ch_label == CHANNEL_LABELS[channel]


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("classname", [(classname)])
@pytest.mark.parametrize(
    "attr, start, stop, step, tol, repeats",
    [("dac_full_scale_current", 10.0, 30.0, 5.0, 0.1, 1)],
)
def test_ad9910_attrs(
    test_attribute_single_value,
    iio_uri,
    classname,
    attr,
    start,
    stop,
    step,
    tol,
    repeats,
):
    test_attribute_single_value(
        iio_uri, classname, attr, start, stop, step, tol, repeats
    )


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("classname", [(classname)])
@pytest.mark.parametrize("attr, value", [("powerdown", 1), ("powerdown", 0)])
def test_ad9910_attrs_bool(
    test_attribute_single_value_boolean,
    iio_uri,
    classname,
    attr,
    value,
):
    test_attribute_single_value_boolean(iio_uri, classname, attr, value)


#########################################
@pytest.mark.iio_hardware(hardware)
def test_ad9910_sysclk_frequency(dds):
    sysclk = dds.sysclk_frequency
    assert sysclk > 0
    dds.sysclk_frequency = sysclk
    assert dds.sysclk_frequency == pytest.approx(sysclk, abs=1)


#########################################
@pytest.mark.iio_hardware(hardware)
def test_ad9910_dac_scale(dds):
    fsc = dds.dac_full_scale_current
    assert dds.dac_scale == pytest.approx(fsc / (adi.ad9910.ASF_MAX + 1))
    # amplitude channels share the DAC scale on hardware (out_altcurrent_scale),
    # which iio-emu does not propagate across channels, so only check presence
    assert dds.st.scale > 0
    assert dds.osk.scale > 0
    assert dds.parallel_port.amplitude_scale > 0


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("profile", range(adi.ad9910.NUM_PROFILES))
def test_ad9910_profile_select(dds, profile):
    dds.profile = profile
    assert dds.profile == profile
    assert dds.st.profiles[profile].enable == 1


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("value", [-1, adi.ad9910.NUM_PROFILES])
def test_ad9910_profile_invalid(dds, value):
    with pytest.raises(Exception):
        dds.profile = value


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("profile", range(adi.ad9910.NUM_PROFILES))
@pytest.mark.parametrize("frequency", [1000000, 79062500, 250000000])
def test_ad9910_single_tone_frequency(dds, profile, frequency):
    p = dds.st.profiles[profile]
    p.frequency = frequency
    assert p.frequency == pytest.approx(frequency, abs=FREQ_TOL)


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("profile", range(adi.ad9910.NUM_PROFILES))
@pytest.mark.parametrize("phase", [0.0, pi / 4, pi / 2, pi, 3 * pi / 2])
def test_ad9910_single_tone_phase(dds, profile, phase):
    p = dds.st.profiles[profile]
    p.phase = phase
    assert p.phase == pytest.approx(phase, abs=PHASE_TOL)


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("profile", range(adi.ad9910.NUM_PROFILES))
@pytest.mark.parametrize("raw", [0, 1, 8192, adi.ad9910.ASF_MAX])
def test_ad9910_single_tone_amplitude(dds, profile, raw):
    p = dds.st.profiles[profile]
    p.raw = raw
    assert p.raw == raw
    assert p.amplitude == pytest.approx(raw * p.scale)

    p.amplitude = raw * p.scale
    assert p.raw == raw


#########################################
@pytest.mark.iio_hardware(hardware)
def test_ad9910_single_tone_amplitude_clamp(dds):
    p = dds.st.profiles[0]
    p.amplitude = 2 * (adi.ad9910.ASF_MAX + 1) * p.scale
    assert p.raw == adi.ad9910.ASF_MAX


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("profile", [0, 3, 7])
def test_ad9910_single_tone_active_profile(dds, profile):
    dds.profile = profile
    dds.st.frequency = 100000000
    dds.st.phase = pi / 2
    dds.st.raw = 4096

    p = dds.st.profiles[profile]
    assert dds.st.frequency == pytest.approx(p.frequency)
    assert p.frequency == pytest.approx(100000000, abs=FREQ_TOL)
    assert p.phase == pytest.approx(pi / 2, abs=PHASE_TOL)
    assert p.raw == 4096
    assert dds.st.amplitude == pytest.approx(4096 * dds.st.scale)


#########################################
@pytest.mark.iio_hardware(hardware)
def test_ad9910_single_tone_invalid_channel(dds):
    with pytest.raises(Exception):
        adi.ad9910.single_tone.profile(dds, adi.ad9910.channel.OSK)


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("value", [1, 0])
def test_ad9910_osk_enable(dds, value):
    dds.osk.enable = value
    assert dds.osk.enable == value


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("raw", [0, 1, 8192, adi.ad9910.ASF_MAX])
def test_ad9910_osk_amplitude(dds, raw):
    dds.osk.raw = raw
    assert dds.osk.raw == raw
    assert dds.osk.amplitude == pytest.approx(raw * dds.osk.scale)

    dds.osk.amplitude = raw * dds.osk.scale
    assert dds.osk.raw == raw


#########################################
@pytest.mark.iio_hardware(hardware)
def test_ad9910_osk_slope(dds):
    slopes = dds.osk.slope_available
    assert len(slopes) > 1
    assert slopes[0] == 0
    assert slopes == sorted(slopes)

    for slope in slopes:
        dds.osk.slope = slope
        assert dds.osk.slope == pytest.approx(slope, rel=1e-9)

    dds.osk.slope = 0


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("rate", [1000000, 10000000, 250000000])
def test_ad9910_osk_rate(dds, rate):
    dds.osk.rate = rate
    assert dds.osk.rate == pytest.approx(rate, abs=RATE_TOL)


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("dest", ["frequency", "phase", "amplitude"])
def test_ad9910_drg_enable(dds, dest):
    destination = adi.ad9910.destination[dest.upper()]
    dds.drg.enable(destination)
    ramp = getattr(dds.drg, dest)
    assert dds.drg.active_ramp is ramp
    assert ramp.enable == 1

    dds.drg.disable()
    assert ramp.enable == 0


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("dest", ["frequency", "phase", "amplitude"])
@pytest.mark.parametrize(
    "raw_min, raw_max",
    [(0, 0xFFFFFFFF), (1000, 2000), (0x10000000, 0x7FFFFFFF)],
)
def test_ad9910_drg_limits(dds, dest, raw_min, raw_max):
    ramp = getattr(dds.drg, dest)
    # write in an order that keeps min <= max at all times
    ramp.raw_min = 0
    ramp.raw_max = raw_max
    ramp.raw_min = raw_min
    assert ramp.raw_min == raw_min
    assert ramp.raw_max == raw_max
    assert ramp.min == pytest.approx(raw_min * ramp.scale)
    assert ramp.max == pytest.approx(raw_max * ramp.scale)

    ramp.min = raw_min * ramp.scale
    ramp.max = raw_max * ramp.scale
    assert ramp.raw_min == raw_min
    assert ramp.raw_max == raw_max


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("dest", ["frequency", "phase", "amplitude"])
@pytest.mark.parametrize("direction", ["positive", "negative"])
@pytest.mark.parametrize("rate", [1000000, 10000000, 250000000])
def test_ad9910_drg_slope_rate(dds, dest, direction, rate):
    ramp = getattr(dds.drg, dest)
    setattr(ramp, f"{direction}_slope_rate", rate)
    assert getattr(ramp, f"{direction}_slope_rate") == pytest.approx(rate, abs=RATE_TOL)


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("dest", ["frequency", "phase", "amplitude"])
@pytest.mark.parametrize("direction", ["positive", "negative"])
@pytest.mark.parametrize("step", [1, 3221, 1000000])
def test_ad9910_drg_slope(dds, dest, direction, step):
    ramp = getattr(dds.drg, dest)
    rate = getattr(ramp, f"{direction}_slope_rate")
    # the slope is a step size (in LSBs) applied at the slope rate
    slope = step * rate * ramp.scale
    setattr(ramp, f"{direction}_slope", slope)
    assert getattr(ramp, f"{direction}_slope") == pytest.approx(slope, rel=1e-6)


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("dest", ["frequency", "phase", "amplitude"])
@pytest.mark.parametrize("direction", ["positive", "negative"])
@pytest.mark.parametrize("time", [1e-6, 1e-3])
def test_ad9910_drg_slope_time(dds, dest, direction, time):
    ramp = getattr(dds.drg, dest)
    ramp.raw_min = 0
    ramp.raw_max = 0x80000000
    rate = getattr(ramp, f"{direction}_slope_rate")

    setattr(ramp, f"{direction}_slope_time", time)
    # slope is quantized to one step size LSB per rate period
    span = ramp.max - ramp.min
    slope_tol = rate * ramp.scale
    expected_slope = span / time
    rtol = slope_tol / expected_slope
    assert getattr(ramp, f"{direction}_slope_time") == pytest.approx(
        time, rel=max(rtol, 1e-6)
    )

    # zero selects the steepest slope: whole span in a single step
    setattr(ramp, f"{direction}_slope_time", 0)
    assert getattr(ramp, f"{direction}_slope") == pytest.approx(span * rate, rel=1e-6)


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("dest", ["frequency", "phase", "amplitude"])
@pytest.mark.parametrize("direction", ["positive", "negative"])
@pytest.mark.parametrize("time", [0.0, 1e-5, 1e-4])
def test_ad9910_drg_ctl_time(dds, dest, direction, time):
    ramp = getattr(dds.drg, dest)
    setattr(ramp, f"{direction}_ctl_time", time)
    assert getattr(ramp, f"{direction}_ctl_time") == pytest.approx(
        time, rel=1e-3, abs=1e-9
    )


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("dest", ["frequency", "phase", "amplitude"])
@pytest.mark.parametrize("mode", list(adi.ad9910.digital_ramp_generator.mode))
def test_ad9910_drg_operating_mode(dds, dest, mode):
    ramp = getattr(dds.drg, dest)
    ramp.operating_mode = mode
    assert ramp.operating_mode == mode

    modes = adi.ad9910.digital_ramp_generator.mode
    assert ramp.no_dwell_high == (
        mode in (modes.RAMP_UP, modes.BIDIRECTIONAL_CONTINUOUS)
    )
    assert ramp.no_dwell_low == (
        mode in (modes.RAMP_DOWN, modes.BIDIRECTIONAL_CONTINUOUS)
    )

    # restore the default
    ramp.operating_mode = modes.BIDIRECTIONAL


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("dest", ["frequency", "phase", "amplitude"])
def test_ad9910_drg_active_operating_mode(dds, dest):
    modes = adi.ad9910.digital_ramp_generator.mode
    dds.drg.enable(adi.ad9910.destination[dest.upper()])
    dds.drg.operating_mode = modes.RAMP_UP
    assert dds.drg.operating_mode == modes.RAMP_UP
    assert getattr(dds.drg, dest).operating_mode == modes.RAMP_UP

    dds.drg.operating_mode = modes.BIDIRECTIONAL
    dds.drg.disable()


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("value", [1, 0])
def test_ad9910_ram_enable(dds, value):
    dds.ram.enable = value
    assert dds.ram.enable == value


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("frequency", [1000000, 100000000])
@pytest.mark.parametrize("phase", [0.0, pi / 2])
def test_ad9910_ram_frequency_phase(dds, frequency, phase):
    dds.ram.frequency = frequency
    dds.ram.phase = phase
    assert dds.ram.frequency == pytest.approx(frequency, abs=FREQ_TOL)
    assert dds.ram.phase == pytest.approx(phase, abs=PHASE_TOL)


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("rate", [1000000, 10000000, 250000000])
def test_ad9910_ram_rate(dds, rate):
    dds.ram.rate = rate
    assert dds.ram.rate == pytest.approx(rate, abs=RATE_TOL)


#########################################
@pytest.mark.iio_hardware(hardware)
def test_ad9910_ram_profile_word(dds):
    modes = adi.ad9910.ram_control.mode
    p = dds.ram.profiles[0]
    p.address_range = (16, 1000)
    p.operating_mode = modes.BIDIRECTIONAL
    p.no_dwell_high = True
    p.zero_crossing = True
    p.rate = dds.sysclk_frequency / 4 / 25
    word = p.to_word()

    q = dds.ram.profiles[1]
    q.from_word(word)
    assert q.address_range == (16, 1000)
    assert q.operating_mode == modes.BIDIRECTIONAL
    assert q.no_dwell_high
    assert q.zero_crossing
    assert q.rate == pytest.approx(dds.sysclk_frequency / 4 / 25)
    assert q.to_word() == word


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize(
    "address_range", [(0, 1024), (-1, 10), (10, 9), [0, 10], (0, 1, 2)]
)
def test_ad9910_ram_profile_invalid_range(dds, address_range):
    with pytest.raises(ValueError):
        dds.ram.profiles[0].address_range = address_range


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize(
    "profile, continuous, field",
    [
        (0, False, 0b0000),
        (0, True, 0b0000),
        (1, False, 0b0001),
        (7, False, 0b0111),
        (1, True, 0b1000),
        (7, True, 0b1110),
    ],
)
def test_ad9910_ram_profile_control(dds, ram_uploads, profile, continuous, field):
    dds.ram.profile_control(profile, continuous)
    dds.ram.config_load(None)
    cfr1 = int.from_bytes(ram_uploads[-1][12:16], "big")
    assert (cfr1 >> 17) & 0xF == field


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("profile", [-1, adi.ad9910.NUM_PROFILES])
def test_ad9910_ram_profile_control_invalid(dds, profile):
    with pytest.raises(ValueError):
        dds.ram.profile_control(profile)


#########################################
@pytest.mark.iio_hardware(hardware)
def test_ad9910_ram_config_load_invalid(dds, ram_uploads):
    with pytest.raises(Exception):
        dds.ram.config_load(np.zeros(adi.ad9910.RAM_SIZE_MAX_WORDS + 1))
    assert not ram_uploads


#########################################
@pytest.mark.iio_hardware(hardware)
def test_ad9910_ram_upload_unavailable(dds):
    if _has_ram_fwu(dds):
        pytest.skip("RAM firmware upload interface is available")
    with pytest.raises(RuntimeError, match="firmware"):
        dds.ram.config_load(None)


#########################################
@pytest.mark.iio_hardware(hardware)
def test_ad9910_ram_upload(dds):
    if not _has_ram_fwu(dds):
        pytest.skip("requires libiio >= 1.1 and a RAM firmware upload interface")

    modes = adi.ad9910.ram_control.mode
    n = 256
    p = dds.ram.profiles[0]
    p.address_range = (0, n - 1)
    p.operating_mode = modes.RAMP_UP_CONTINUOUS
    p.rate = dds.sysclk_frequency / 4 / 250
    dds.ram.profile_control(0)

    dds.ram.enable = 0  # the device rejects RAM writes during playback
    dds.ram.amplitude_load(np.linspace(0, dds.dac_full_scale_current, n))
    assert dds._ctrl.firmware_uploads["ram"].status == iio.FwuStatus.IDLE

    dds.ram.enable = 1
    try:
        cfr1 = dds.reg_read(adi.ad9910.reg.CFR1)
        assert cfr1 >> 31 & 0x1  # RAM enable
        assert (cfr1 >> 29) & 0x3 == adi.ad9910.destination.AMPLITUDE.value
        assert (cfr1 >> 17) & 0xF == 0  # internal profile control disabled
        # bits 63:56 of a RAM profile register are unused
        profile0 = dds.reg_read(adi.ad9910.reg.PROFILE0)
        assert profile0 & ((1 << 56) - 1) == p.to_word()
    finally:
        dds.ram.enable = 0


#########################################
@pytest.mark.iio_hardware(hardware)
def test_ad9910_ram_upload_while_enabled(dds):
    if not _has_ram_fwu(dds):
        pytest.skip("requires libiio >= 1.1 and a RAM firmware upload interface")

    dds.ram.enable = 1
    try:
        with pytest.raises(OSError):
            dds.ram.amplitude_load(np.zeros(16))
        # the upload must not disable RAM playback on its own
        assert dds.ram.enable == 1
        assert dds._ctrl.firmware_uploads["ram"].status == iio.FwuStatus.IDLE
    finally:
        dds.ram.enable = 0


#########################################
@pytest.mark.iio_hardware(hardware)
def test_ad9910_ram_upload_invalid_crc(dds, tmp_path):
    if not _has_ram_fwu(dds):
        pytest.skip("requires libiio >= 1.1 and a RAM firmware upload interface")

    dds.ram.enable = 0
    fw_file = tmp_path / "ram.bin"
    dds.ram.amplitude_load(np.zeros(16), fw_file)
    fw = bytearray(fw_file.read_bytes())
    fw[-1] ^= 0xFF  # corrupt the payload so that the CRC no longer matches
    with pytest.raises(OSError) as err:
        dds.ram.firmware_load(bytes(fw))
    assert err.value.errno == errno.EINVAL
    assert dds._ctrl.firmware_uploads["ram"].status == iio.FwuStatus.IDLE


#########################################
@pytest.mark.iio_hardware(hardware)
def test_ad9910_ram_firmware_load_invalid(dds, ram_uploads):
    header_len = adi.ad9910.ram_control._FW_HEADER_LEN
    with pytest.raises(ValueError):
        dds.ram.firmware_load(bytes(header_len - 1), load_config=True)
    assert not ram_uploads


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize(
    "load, dest",
    [
        ("frequency_load", "FREQUENCY"),
        ("phase_deg_load", "PHASE"),
        ("phase_rad_load", "PHASE"),
        ("amplitude_load", "AMPLITUDE"),
        ("polar_load", "POLAR"),
    ],
)
def test_ad9910_ram_load(dds, ram_uploads, tmp_path, load, dest):
    n = 256
    t = np.arange(n) / n
    if load == "frequency_load":
        data = 1e6 + 1e6 * t
    elif load == "phase_deg_load":
        data = 360 * t
    elif load == "phase_rad_load":
        data = 2 * pi * t
    elif load == "amplitude_load":
        data = dds.dac_full_scale_current * t
    else:
        data = dds.dac_full_scale_current * t * np.exp(2j * pi * t)

    p = dds.ram.profiles[0]
    p.address_range = (0, n - 1)
    p.operating_mode = adi.ad9910.ram_control.mode.RAMP_UP_CONTINUOUS
    dds.ram.profile_control(0)

    fw_file = tmp_path / "ram.bin"
    getattr(dds.ram, load)(data, fw_file)
    assert dds.ram.dest == adi.ad9910.destination[dest]

    fw = fw_file.read_bytes()
    assert ram_uploads == [fw]
    header_len = adi.ad9910.ram_control._FW_HEADER_LEN
    assert len(fw) == header_len + 4 * n
    assert int.from_bytes(fw[0:4], "big") == adi.ad9910._RAM_FW_MAGIC
    assert int.from_bytes(fw[4:6], "big") == adi.ad9910._RAM_FW_V1
    assert int.from_bytes(fw[6:8], "big") == n
    # the CRC covers everything from CFR1 onwards
    crc = zlib.crc32(fw[12:], 0xFFFFFFFF) ^ 0xFFFFFFFF
    assert int.from_bytes(fw[8:12], "big") == crc
    cfr1 = int.from_bytes(fw[12:16], "big")
    assert (cfr1 >> 29) & 0x3 == adi.ad9910.destination[dest].value


#########################################
@pytest.mark.iio_hardware(hardware)
def test_ad9910_ram_file_load(dds, ram_uploads, tmp_path):
    modes = adi.ad9910.ram_control.mode
    p = dds.ram.profiles[2]
    p.address_range = (100, 199)
    p.operating_mode = modes.BIDIRECTIONAL_CONTINUOUS
    p.no_dwell_high = True
    dds.ram.dest = adi.ad9910.destination.PHASE
    dds.ram.profile_control(3, continuous=True)

    fw_file = tmp_path / "ram.bin"
    dds.ram.config_load(np.arange(200, dtype=np.uint32) << 16, fw_file)
    words = [prof.to_word() for prof in dds.ram.profiles]

    # parse the firmware back into a fresh RAM control instance
    ram = adi.ad9910.ram_control(dds)
    ram.file_load(fw_file)
    assert ram_uploads == [fw_file.read_bytes()] * 2
    assert ram.dest == adi.ad9910.destination.PHASE
    assert ram._profile_ctl == dds.ram._profile_ctl
    assert [prof.to_word() for prof in ram.profiles] == words
    assert ram.profiles[2].address_range == (100, 199)
    assert ram.profiles[2].operating_mode == modes.BIDIRECTIONAL_CONTINUOUS
    assert ram.profiles[2].no_dwell_high


#########################################
@pytest.mark.iio_hardware(hardware)
def test_ad9910_parallel_port_scales(dds):
    pp = dds.parallel_port
    assert pp.amplitude_scale > 0
    assert pp.phase_scale == pytest.approx(2 * pi / (1 << 16), rel=1e-3)
    assert pp.polar_phase_scale == pytest.approx(2 * pi / (1 << 8), rel=1e-3)
    assert pp.polar_amplitude_scale > pp.amplitude_scale


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("gain", [0, 1, 4, 15])
def test_ad9910_parallel_port_frequency_scale(dds, gain):
    pp = dds.parallel_port
    base = dds.sysclk_frequency / (1 << 32)
    value = base * (1 << gain)
    pp.frequency_scale = value
    # the device rounds the scale up to the closest power of two gain
    assert pp.frequency_scale == pytest.approx(value, rel=1e-6)


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("offset", [0, 1000, 30000])
def test_ad9910_parallel_port_frequency_offset(dds, offset):
    pp = dds.parallel_port
    pp.frequency_scale = dds.sysclk_frequency / (1 << 32)
    pp.frequency_offset = offset
    assert pp.frequency_offset == pytest.approx(offset, abs=1)


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("offset", [0.0, 0.25, 0.5, 0.75])
def test_ad9910_parallel_port_polar_offsets(dds, offset):
    pp = dds.parallel_port
    pp.polar_amplitude_offset = offset
    pp.polar_phase_offset = offset
    assert pp.polar_amplitude_offset == pytest.approx(offset, abs=1 / 64)
    assert pp.polar_phase_offset == pytest.approx(offset, abs=1 / 256)


#########################################
@pytest.mark.iio_hardware(hardware)
@pytest.mark.parametrize("rate", [1000000, 10000000, 250000000])
def test_ad9910_parallel_port_rate(dds, rate):
    dds.parallel_port.rate = rate
    assert dds.parallel_port.rate == pytest.approx(rate, abs=RATE_TOL)


#########################################
@pytest.mark.iio_hardware(hardware)
def test_ad9910_parallel_port_frequency_push(dds):
    pp = dds.parallel_port
    n = 1024
    freq = 100e6 + 1e6 * np.sin(2 * pi * np.arange(n) / n)
    pp.frequency_push(freq)
    try:
        assert dds.tx_enabled_channels == [adi.ad9910.scan_index.FREQ.value]
        assert pp.frequency_scale * ((1 << 16) - 1) >= np.ptp(freq) * (1 - 1e-6)
        assert pp.frequency_offset * pp.frequency_scale <= np.min(freq) + FREQ_TOL
    finally:
        dds.tx_destroy_buffer()


#########################################
@pytest.mark.iio_hardware(hardware)
def test_ad9910_reg_read(dds):
    assert isinstance(dds.reg_read(adi.ad9910.reg.CFR1), int)
    assert isinstance(dds.reg_read(adi.ad9910.reg.PROFILE3), int)
    # reading a profile register restores the active profile
    assert dds.profile == 0
