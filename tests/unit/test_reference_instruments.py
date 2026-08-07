from __future__ import annotations

import math

import pytest

from tisl.core import DeviceRegistryError
from tisl.service.devices import make_reference_registry


@pytest.fixture()
def devices():
    return make_reference_registry()


def value(result):
    return result.value


def test_rf_source_keeps_microwave_calls_and_adds_output_phase_and_status(devices):
    rf = devices.get_device("rf0")
    assert rf is devices.get_device("mw0")
    assert value(rf.set_frequency(value_mhz=125.0)) == {"frequency_mhz": 125.0}
    assert value(rf.set_amplitude(value=0.4)) == {"amplitude": 0.4}
    assert value(rf.set_phase(value_turns=1.25)) == {"phase_turns": 0.25}

    assert value(rf.output(enabled=False)) == {"output_enabled": False}
    assert value(rf.pulse(duration_us=5.0))["emitted"] is False
    assert value(rf.output(enabled=True)) == {"output_enabled": True}
    pulse = value(rf.pulse(duration_us=7.0))
    assert pulse["emitted"] is True
    assert pulse["clock_us"] == pytest.approx(12.0)

    status = value(rf.status())
    assert status == {
        "frequency_mhz": 125.0,
        "amplitude": 0.4,
        "phase_turns": 0.25,
        "output_enabled": True,
        "pulse_count": 2,
        "clock_us": 12.0,
    }


@pytest.mark.parametrize(
    ("method", "kwargs"),
    [
        ("set_frequency", {"value_mhz": 0.0}),
        ("set_frequency", {"value_mhz": 6000.1}),
        ("set_amplitude", {"value": -0.1}),
        ("set_amplitude", {"value": 1.1}),
        ("set_phase", {"value_turns": math.inf}),
        ("pulse", {"duration_us": -1.0}),
    ],
)
def test_rf_source_rejects_non_finite_and_out_of_range_calls(devices, method, kwargs):
    with pytest.raises(DeviceRegistryError):
        devices.call("rf0", method, **kwargs)


def test_rf_pulse_duration_is_bounded_before_shared_state_mutation(devices):
    before = value(devices.call("core", "clock"))["clock_us"]

    for duration in (1e308, 10**400):
        with pytest.raises(DeviceRegistryError):
            devices.call("rf0", "pulse", duration_us=duration)

    status = value(devices.call("rf0", "status"))
    assert status["clock_us"] == before
    assert status["pulse_count"] == 0
    assert math.isfinite(status["clock_us"])


def test_dc_supply_configures_measures_and_enters_safe_state(devices):
    dc = devices.get_device("dc0")
    assert value(dc.set_voltage(channel=2, value_v=5.0)) == {
        "channel": 2,
        "voltage_v": 5.0,
    }
    assert value(dc.set_current_limit(channel=2, value_a=0.02)) == {
        "channel": 2,
        "current_limit_a": 0.02,
    }
    assert value(dc.output(channel=2, enabled=True)) == {
        "channel": 2,
        "output_enabled": True,
    }
    measured = value(dc.measure(channel=2))
    assert measured["voltage_v"] == pytest.approx(5.0)
    assert measured["current_a"] == pytest.approx(0.005)
    assert measured["interlock_closed"] is True

    assert value(dc.safe_state()) == {"safe": True, "channels": 4, "outputs_enabled": 0}
    safe = value(dc.measure(channel=2))
    assert safe["voltage_v"] == 0.0
    assert safe["set_voltage_v"] == 0.0
    assert safe["output_enabled"] is False


@pytest.mark.parametrize(
    ("method", "kwargs"),
    [
        ("set_voltage", {"channel": -1, "value_v": 0.0}),
        ("set_voltage", {"channel": 4, "value_v": 0.0}),
        ("set_voltage", {"channel": 0, "value_v": 10.1}),
        ("set_voltage", {"channel": 0, "value_v": math.nan}),
        ("set_current_limit", {"channel": 0, "value_a": 0.0}),
        ("set_current_limit", {"channel": 0, "value_a": 1.1}),
        ("output", {"channel": 0, "enabled": 1}),
    ],
)
def test_dc_supply_rejects_invalid_channel_range_finite_and_bool_values(
    devices, method, kwargs,
):
    with pytest.raises(DeviceRegistryError):
        devices.call("dc0", method, **kwargs)


def test_dc_compliance_interlock_latches_off_until_safe_state(devices):
    dc = devices.get_device("dc_supply0")
    dc.set_voltage(channel=0, value_v=10.0)
    dc.set_current_limit(channel=0, value_a=0.001)

    with pytest.raises(DeviceRegistryError, match="interlock opened"):
        dc.output(channel=0, enabled=True)
    tripped = value(dc.measure(channel=0))
    assert tripped["output_enabled"] is False
    assert tripped["interlock_closed"] is False
    with pytest.raises(DeviceRegistryError, match="interlock is open"):
        dc.output(channel=0, enabled=True)

    dc.safe_state()
    recovered = value(dc.measure(channel=0))
    assert recovered["interlock_closed"] is True
    assert recovered["set_voltage_v"] == 0.0


SEGMENTS = [
    {"duration_us": 2.0, "amplitude": 0.4, "phase_turns": 0.0, "frequency_mhz": 80.0},
    {"duration_us": 3.0, "amplitude": -0.2, "phase_turns": 0.5, "frequency_mhz": 81.0},
]


def test_segmented_awg_hashes_arms_and_triggers_one_shot(devices):
    awg = devices.get_device("awg0")
    with pytest.raises(DeviceRegistryError, match="before it is armed"):
        awg.trigger()

    configured = value(awg.configure_segments(segments=SEGMENTS))
    assert configured["segment_count"] == 2
    assert configured["total_duration_us"] == pytest.approx(5.0)
    assert len(configured["waveform_sha256"]) == 64
    assert value(awg.status())["waveform_sha256"] == configured["waveform_sha256"]

    assert value(awg.arm())["armed"] is True
    triggered = value(awg.trigger())
    assert triggered["trigger_count"] == 1
    assert triggered["clock_us"] == pytest.approx(5.0)
    status = value(awg.status())
    assert status["armed"] is False
    assert status["triggered"] is True
    with pytest.raises(DeviceRegistryError, match="before it is armed"):
        awg.trigger()

    assert value(awg.abort()) == {"aborted": True, "armed": False, "triggered": False}


def test_segmented_awg_hash_is_deterministic_and_reconfigure_while_armed_is_rejected(devices):
    awg = devices.get_device("awg0")
    first = value(awg.configure_segments(segments=SEGMENTS))["waveform_sha256"]
    second = value(awg.configure_segments(segments=SEGMENTS))["waveform_sha256"]
    assert first == second
    awg.arm()
    with pytest.raises(DeviceRegistryError, match="while the AWG is armed"):
        awg.configure_segments(segments=SEGMENTS)


@pytest.mark.parametrize(
    "segments",
    [
        [],
        [{"duration_us": 1.0}] * 33,
        [{"duration_us": 1.0, "amplitude": 0.1, "phase_turns": 0.0}],
        [{**SEGMENTS[0], "unknown": 1.0}],
        [{**SEGMENTS[0], "duration_us": 0.0}],
        [{**SEGMENTS[0], "duration_us": math.inf}],
        [{**SEGMENTS[0], "amplitude": 1.1}],
        [{**SEGMENTS[0], "phase_turns": -0.1}],
        [{**SEGMENTS[0], "frequency_mhz": 500.1}],
        [
            {**SEGMENTS[0], "duration_us": 700_000.0},
            {**SEGMENTS[0], "duration_us": 700_000.0},
            {**SEGMENTS[0], "duration_us": 700_000.0},
        ],
    ],
)
def test_segmented_awg_rejects_invalid_schema_non_finite_ranges_and_capacity(
    devices, segments,
):
    with pytest.raises(DeviceRegistryError):
        devices.call("awg0", "configure_segments", segments=segments)


def test_core_reset_clears_all_shared_instrument_state(devices):
    rf = devices.get_device("rf0")
    dc = devices.get_device("dc0")
    awg = devices.get_device("awg0")
    rf.set_amplitude(value=0.8)
    rf.pulse(duration_us=2.0)
    dc.set_voltage(channel=0, value_v=3.0)
    dc.output(channel=0, enabled=True)
    awg.configure_segments(segments=SEGMENTS)
    awg.arm()

    devices.call("core", "reset")

    assert value(rf.status())["clock_us"] == 0.0
    assert value(rf.status())["amplitude"] == 0.0
    assert value(dc.measure(channel=0))["set_voltage_v"] == 0.0
    assert value(awg.status())["configured"] is False
    assert value(awg.status())["armed"] is False
