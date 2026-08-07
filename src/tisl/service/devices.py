"""Composition root for the bundled, deterministic reference devices.

These devices make the HTTP/UI path runnable on any workstation.  They are
explicitly simulated references, not vendor drivers and not hardware claims.
Only methods declared in :class:`DeviceSpec` can cross the service boundary.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from importlib.resources import files

from ..contracts import DeviceSpec
from ..core import DeviceRegistry, load_device_database


_DATABASE_RESOURCE = files("tisl.device_db").joinpath("magic-reference.json")
_DATABASE = load_device_database(_DATABASE_RESOURCE.read_text(encoding="utf-8"))
REFERENCE_NOTICE = {**_DATABASE.profile, "notice": _DATABASE.profile["summary"]}


@dataclass
class _DcChannelState:
    voltage_v: float = 0.0
    current_limit_a: float = 0.1
    output_enabled: bool = False
    interlock_closed: bool = True


@dataclass
class _ReferenceState:
    clock_us: float = 0.0
    frequency_mhz: float = 100.0
    amplitude: float = 0.0
    phase_turns: float = 0.0
    rf_output_enabled: bool = True
    pulse_count: int = 0
    dc_channels: list[_DcChannelState] = field(default_factory=list)
    awg_segments: list[dict[str, float]] = field(default_factory=list)
    awg_waveform_sha256: str = ""
    awg_total_duration_us: float = 0.0
    awg_armed: bool = False
    awg_triggered: bool = False
    awg_trigger_count: int = 0

    def reset(self) -> None:
        self.clock_us = 0.0
        self.frequency_mhz = 100.0
        self.amplitude = 0.0
        self.phase_turns = 0.0
        self.rf_output_enabled = True
        self.pulse_count = 0
        for channel in self.dc_channels:
            channel.voltage_v = 0.0
            channel.current_limit_a = 0.1
            channel.output_enabled = False
            channel.interlock_closed = True
        self.awg_segments.clear()
        self.awg_waveform_sha256 = ""
        self.awg_total_duration_us = 0.0
        self.awg_armed = False
        self.awg_triggered = False
        self.awg_trigger_count = 0


def _finite(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _bounded(name: str, value: object, minimum: float, maximum: float) -> float:
    number = _finite(name, value)
    if not minimum <= number <= maximum:
        raise ValueError(f"{name} must be in [{minimum}, {maximum}], got {number}")
    return number


class _CoreDriver:
    def __init__(self, state: _ReferenceState) -> None:
        self._state = state

    def clock(self) -> dict[str, float]:
        return {"clock_us": self._state.clock_us}

    def reset(self) -> dict[str, float | int | bool]:
        self._state.reset()
        return {"reset": True, "clock_us": 0.0, "pulse_count": 0}


class _MicrowaveDriver:
    def __init__(self, state: _ReferenceState, spec: DeviceSpec) -> None:
        self._state = state
        self._min_frequency_mhz = float(spec.config.get("min_frequency_mhz", 0.001))
        self._max_frequency_mhz = float(spec.config.get("max_frequency_mhz", 6000.0))
        self._max_pulse_duration_us = float(
            spec.config.get("max_pulse_duration_us", 1_000_000.0)
        )

    def set_frequency(self, value_mhz: float) -> dict[str, float]:
        value_mhz = _bounded(
            "value_mhz", value_mhz, self._min_frequency_mhz, self._max_frequency_mhz
        )
        self._state.frequency_mhz = value_mhz
        return {"frequency_mhz": value_mhz}

    def set_amplitude(self, value: float) -> dict[str, float]:
        value = _bounded("value", value, 0.0, 1.0)
        self._state.amplitude = value
        return {"amplitude": value}

    def set_phase(self, value_turns: float) -> dict[str, float]:
        self._state.phase_turns = _finite("value_turns", value_turns) % 1.0
        return {"phase_turns": self._state.phase_turns}

    def output(self, enabled: bool) -> dict[str, bool]:
        if type(enabled) is not bool:
            raise ValueError("enabled must be bool")
        self._state.rf_output_enabled = enabled
        return {"output_enabled": enabled}

    def pulse(self, duration_us: float) -> dict[str, float | int | bool]:
        duration_us = _bounded(
            "duration_us", duration_us, 0.0, self._max_pulse_duration_us,
        )
        self._state.clock_us += duration_us
        self._state.pulse_count += 1
        return {
            "duration_us": duration_us,
            "clock_us": self._state.clock_us,
            "pulse_count": self._state.pulse_count,
            "emitted": (
                duration_us > 0
                and self._state.amplitude > 0
                and self._state.rf_output_enabled
            ),
        }

    def status(self) -> dict[str, float | int | bool]:
        return {
            "frequency_mhz": self._state.frequency_mhz,
            "amplitude": self._state.amplitude,
            "phase_turns": self._state.phase_turns,
            "output_enabled": self._state.rf_output_enabled,
            "pulse_count": self._state.pulse_count,
            "clock_us": self._state.clock_us,
        }


class _DcSupplyDriver:
    def __init__(self, state: _ReferenceState, spec: DeviceSpec) -> None:
        self._state = state
        self._channel_count = int(spec.config.get("channels", 4))
        self._min_voltage_v = float(spec.config.get("min_voltage_v", -10.0))
        self._max_voltage_v = float(spec.config.get("max_voltage_v", 10.0))
        self._max_current_a = float(spec.config.get("max_current_a", 1.0))
        self._load_ohm = float(spec.config.get("simulated_load_ohm", 1000.0))
        if self._channel_count < 1 or self._load_ohm <= 0.0:
            raise ValueError("DC supply needs positive channels and simulated_load_ohm")
        if not state.dc_channels:
            state.dc_channels.extend(_DcChannelState() for _ in range(self._channel_count))
        if len(state.dc_channels) != self._channel_count:
            raise ValueError("shared DC state disagrees with configured channel count")

    def _channel(self, channel: int) -> _DcChannelState:
        if type(channel) is not int or not 0 <= channel < self._channel_count:
            raise ValueError(
                f"channel must be an integer in [0, {self._channel_count - 1}], got {channel!r}"
            )
        return self._state.dc_channels[channel]

    def _required_current(self, voltage_v: float) -> float:
        return abs(voltage_v) / self._load_ohm

    @staticmethod
    def _trip(state: _DcChannelState) -> None:
        state.output_enabled = False
        state.interlock_closed = False

    def set_voltage(self, channel: int, value_v: float) -> dict[str, float | int]:
        state = self._channel(channel)
        value_v = _bounded("value_v", value_v, self._min_voltage_v, self._max_voltage_v)
        if state.output_enabled and self._required_current(value_v) > state.current_limit_a:
            self._trip(state)
            raise ValueError("compliance interlock opened; DC output was disabled")
        state.voltage_v = value_v
        return {"channel": channel, "voltage_v": value_v}

    def set_current_limit(self, channel: int, value_a: float) -> dict[str, float | int]:
        state = self._channel(channel)
        value_a = _bounded("value_a", value_a, 1e-6, self._max_current_a)
        if state.output_enabled and self._required_current(state.voltage_v) > value_a:
            self._trip(state)
            raise ValueError("compliance interlock opened; DC output was disabled")
        state.current_limit_a = value_a
        return {"channel": channel, "current_limit_a": value_a}

    def output(self, channel: int, enabled: bool) -> dict[str, bool | int]:
        state = self._channel(channel)
        if type(enabled) is not bool:
            raise ValueError("enabled must be bool")
        if enabled:
            if not state.interlock_closed:
                raise ValueError("DC output rejected because the compliance interlock is open")
            if self._required_current(state.voltage_v) > state.current_limit_a:
                self._trip(state)
                raise ValueError("compliance interlock opened; DC output was disabled")
        state.output_enabled = enabled
        return {"channel": channel, "output_enabled": enabled}

    def measure(self, channel: int) -> dict[str, float | int | bool]:
        state = self._channel(channel)
        voltage = state.voltage_v if state.output_enabled else 0.0
        current = self._required_current(voltage)
        return {
            "channel": channel,
            "voltage_v": voltage,
            "current_a": current,
            "set_voltage_v": state.voltage_v,
            "current_limit_a": state.current_limit_a,
            "output_enabled": state.output_enabled,
            "interlock_closed": state.interlock_closed,
        }

    def safe_state(self) -> dict[str, object]:
        for state in self._state.dc_channels:
            state.voltage_v = 0.0
            state.output_enabled = False
            state.interlock_closed = True
        return {
            "safe": True,
            "channels": len(self._state.dc_channels),
            "outputs_enabled": 0,
        }


class _SegmentedAwgDriver:
    _SEGMENT_FIELDS = {"duration_us", "amplitude", "phase_turns", "frequency_mhz"}

    def __init__(self, state: _ReferenceState, spec: DeviceSpec) -> None:
        self._state = state
        self._max_segments = int(spec.config.get("max_segments", 32))
        self._max_segment_duration_us = float(
            spec.config.get("max_segment_duration_us", 1_000_000.0)
        )
        self._max_total_duration_us = float(
            spec.config.get("max_total_duration_us", 2_000_000.0)
        )
        self._max_frequency_mhz = float(spec.config.get("max_frequency_mhz", 500.0))
        if self._max_segments < 1:
            raise ValueError("AWG max_segments must be positive")

    def configure_segments(self, segments: object) -> dict[str, object]:
        if self._state.awg_armed:
            raise ValueError("cannot configure segments while the AWG is armed")
        if not isinstance(segments, list) or not segments:
            raise ValueError("segments must be a non-empty JSON array")
        if len(segments) > self._max_segments:
            raise ValueError(
                f"segment count {len(segments)} exceeds capacity {self._max_segments}"
            )

        normalized: list[dict[str, float]] = []
        total_duration_us = 0.0
        for index, raw in enumerate(segments):
            if not isinstance(raw, dict):
                raise ValueError(f"segments[{index}] must be a JSON object")
            fields = set(raw)
            if fields != self._SEGMENT_FIELDS:
                missing = sorted(self._SEGMENT_FIELDS - fields)
                unknown = sorted(fields - self._SEGMENT_FIELDS)
                raise ValueError(
                    f"segments[{index}] fields mismatch: missing={missing}, unknown={unknown}"
                )
            duration_us = _bounded(
                f"segments[{index}].duration_us",
                raw["duration_us"],
                1e-9,
                self._max_segment_duration_us,
            )
            amplitude = _bounded(
                f"segments[{index}].amplitude", raw["amplitude"], -1.0, 1.0
            )
            phase_turns = _bounded(
                f"segments[{index}].phase_turns", raw["phase_turns"], 0.0, 1.0
            )
            if phase_turns == 1.0:
                phase_turns = 0.0
            frequency_mhz = _bounded(
                f"segments[{index}].frequency_mhz",
                raw["frequency_mhz"],
                0.0,
                self._max_frequency_mhz,
            )
            normalized.append({
                "duration_us": duration_us,
                "amplitude": amplitude,
                "phase_turns": phase_turns,
                "frequency_mhz": frequency_mhz,
            })
            total_duration_us += duration_us

        if total_duration_us > self._max_total_duration_us:
            raise ValueError(
                f"total duration {total_duration_us} us exceeds capacity "
                f"{self._max_total_duration_us} us"
            )
        encoded = json.dumps(
            normalized, allow_nan=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        waveform_sha256 = hashlib.sha256(encoded).hexdigest()
        self._state.awg_segments = normalized
        self._state.awg_total_duration_us = total_duration_us
        self._state.awg_waveform_sha256 = waveform_sha256
        self._state.awg_triggered = False
        return {
            "configured": True,
            "segment_count": len(normalized),
            "total_duration_us": total_duration_us,
            "waveform_sha256": waveform_sha256,
        }

    def arm(self) -> dict[str, object]:
        if not self._state.awg_segments:
            raise ValueError("cannot arm the AWG before configuring segments")
        self._state.awg_armed = True
        self._state.awg_triggered = False
        return {
            "armed": True,
            "waveform_sha256": self._state.awg_waveform_sha256,
        }

    def trigger(self) -> dict[str, object]:
        if not self._state.awg_armed:
            raise ValueError("cannot trigger the AWG before it is armed")
        self._state.awg_armed = False
        self._state.awg_triggered = True
        self._state.awg_trigger_count += 1
        self._state.clock_us += self._state.awg_total_duration_us
        return {
            "triggered": True,
            "trigger_count": self._state.awg_trigger_count,
            "clock_us": self._state.clock_us,
            "waveform_sha256": self._state.awg_waveform_sha256,
        }

    def abort(self) -> dict[str, bool]:
        self._state.awg_armed = False
        self._state.awg_triggered = False
        return {"aborted": True, "armed": False, "triggered": False}

    def status(self) -> dict[str, object]:
        return {
            "configured": bool(self._state.awg_segments),
            "segment_count": len(self._state.awg_segments),
            "total_duration_us": self._state.awg_total_duration_us,
            "waveform_sha256": self._state.awg_waveform_sha256,
            "armed": self._state.awg_armed,
            "triggered": self._state.awg_triggered,
            "trigger_count": self._state.awg_trigger_count,
        }


class _DetectorDriver:
    def __init__(self, state: _ReferenceState) -> None:
        self._state = state

    def sample(self, shots: int, seed: int = 0) -> dict[str, object]:
        if shots <= 0:
            raise ValueError("shots must be positive")
        # No hidden RNG: the same visible state and seed always produce the
        # same counts.  The tiny seed term prevents every seed looking equal.
        phase = (
            self._state.frequency_mhz * self._state.clock_us * 1e-3
            + self._state.pulse_count * 0.173
            + seed * 0.011
        )
        probability_one = 0.5 * (1.0 - math.cos(phase)) * self._state.amplitude
        probability_one = min(1.0, max(0.0, probability_one))
        ones = int(round(shots * probability_one))
        return {
            "shots": shots,
            "seed": seed,
            "counts": {"0": shots - ones, "1": ones},
            "probability_one": probability_one,
            "synthetic": True,
        }


def make_reference_registry() -> DeviceRegistry:
    """Build one isolated registry and its shared deterministic device state."""

    state = _ReferenceState()
    factories = {
        "reference.core": lambda _spec: _CoreDriver(state),
        "reference.microwave": lambda spec: _MicrowaveDriver(state, spec),
        "reference.detector": lambda _spec: _DetectorDriver(state),
        "reference.dc_supply": lambda spec: _DcSupplyDriver(state, spec),
        "reference.segmented_awg": lambda spec: _SegmentedAwgDriver(state, spec),
    }
    return _DATABASE.create_registry(factories)


__all__ = ["REFERENCE_NOTICE", "make_reference_registry"]
