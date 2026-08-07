"""Clean-room ARTIQ-like kernel runtime for deterministic host execution.

The public ``sim_env``/``require_dax_sim`` names are retained as migration aliases,
but this module does not load ARTIQ, DAX, vendor drivers, or dynamically imported code.
It implements only the small experiment/device/timeline surface used by this repository.
One machine unit is one nanosecond, matching ``PulseSchedule.flatten()``.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TypeVar

from .device_db_sim import DEVICE_DB, REQUIRED_DEVICES

us = 1e-6
MHz = 1e6
TFloat = float
TInt32 = int
TInt64 = int
TNone = type(None)

_F = TypeVar("_F", bound=Callable[..., Any])
_MISSING = object()
_ACTIVE_RUNTIME: ContextVar[_Runtime | None] = ContextVar("tisl_active_runtime", default=None)


class CleanroomRuntimeError(RuntimeError):
    """The internal simulator cannot construct or execute the requested environment."""


class DaxSimUnavailable(CleanroomRuntimeError):
    """Deprecated compatibility name; no third-party simulator is required anymore."""


class NumberValue:
    """Small argument descriptor compatible with the experiment declarations in this repo."""

    def __init__(self, default: Any, **_metadata: Any) -> None:
        self.default = default


class EnumerationValue:
    def __init__(self, choices: list[str], default: str) -> None:
        if default not in choices:
            raise ValueError(f"default {default!r} is not in {choices}")
        self.default = default


def kernel(function: _F) -> _F:
    """Mark an ARTIQ-like kernel boundary; execution remains ordinary Python."""
    return function


def rpc(function: _F) -> _F:
    """Mark a host callback boundary for source compatibility."""
    return function


def _active() -> _Runtime:
    runtime = _ACTIVE_RUNTIME.get()
    if runtime is None:
        raise CleanroomRuntimeError("timeline operation used outside sim_env")
    return runtime


def delay(seconds: float) -> None:
    _active().advance_mu(_active().core.seconds_to_mu(seconds))


def delay_mu(duration_mu: int) -> None:
    _active().advance_mu(int(duration_mu))


def now_mu() -> int:
    return _active().timeline_mu


def at_mu(timestamp_mu: int) -> None:
    timestamp = int(timestamp_mu)
    if timestamp < 0:
        raise CleanroomRuntimeError(f"negative timeline timestamp {timestamp}")
    _active().timeline_mu = timestamp


class _Core:
    ref_period = 1e-9

    def __init__(self, runtime: _Runtime) -> None:
        self._runtime = runtime

    def reset(self) -> None:
        self._runtime.timeline_mu = 0

    def break_realtime(self) -> None:
        # The clean-room runtime has no asynchronous RTIO producer to catch up with.
        return None

    def seconds_to_mu(self, seconds: float) -> int:
        return round(float(seconds) / self.ref_period)


class _TTL:
    def __init__(self) -> None:
        self.state = False

    def on(self) -> None:
        self.state = True

    def off(self) -> None:
        self.state = False


class _CPLD:
    def __init__(self) -> None:
        self.profile = 0

    def init(self) -> None:
        return None

    def set_profile(self, profile: int) -> None:
        value = int(profile)
        if not 0 <= value < 8:
            raise CleanroomRuntimeError(f"DDS profile {value} is outside 0..7")
        self.profile = value


class _DDS:
    def __init__(self, switch: _TTL, cpld: _CPLD) -> None:
        self.sw = switch
        self.cpld = cpld
        self.attenuation_db = 0.0
        self.profiles: dict[int, dict[str, float]] = {}

    def init(self) -> None:
        return None

    def set(
        self,
        frequency: float,
        *,
        phase: float = 0.0,
        amplitude: float = 0.0,
        profile: int | None = None,
    ) -> None:
        slot = self.cpld.profile if profile is None else int(profile)
        self.profiles[slot] = {
            "frequency": float(frequency),
            "phase": float(phase),
            "amplitude": float(amplitude),
        }

    def set_att(self, attenuation_db: float) -> None:
        self.attenuation_db = float(attenuation_db)


class _EdgeCounter:
    """Deterministic constant-rate source, intentionally independent of qubit state."""

    input_frequency_hz = 20_000.0

    def __init__(self, runtime: _Runtime) -> None:
        self._runtime = runtime
        self._pending_count = 0

    def gate_rising(self, seconds: float) -> None:
        duration = float(seconds)
        self._pending_count = round(duration * self.input_frequency_hz)
        self._runtime.advance_mu(self._runtime.core.seconds_to_mu(duration))

    def gate_rising_mu(self, duration_mu: int) -> None:
        duration = int(duration_mu)
        self._pending_count = round(duration * 1e-9 * self.input_frequency_hz)
        self._runtime.advance_mu(duration)

    def fetch_count(self) -> int:
        return self._pending_count


class _InertDevice:
    pass


class _Runtime:
    def __init__(self, device_db: dict[str, Any], arguments: dict[str, Any]) -> None:
        self.device_db = device_db
        self.arguments = arguments
        self.datasets: dict[str, Any] = {}
        self.timeline_mu = 0
        self.core = _Core(self)
        cpld = _CPLD()
        switches = {name: _TTL() for name in device_db if name.startswith("ttl_")}
        self.devices: dict[str, Any] = {"core": self.core}
        self.devices.update(switches)
        if "urukul0_cpld" in device_db:
            self.devices["urukul0_cpld"] = cpld
        if "dds_raman" in device_db:
            self.devices["dds_raman"] = _DDS(switches.get("ttl_urukul0_sw0", _TTL()), cpld)
        if "dds_raman_blue" in device_db:
            self.devices["dds_raman_blue"] = _DDS(
                switches.get("ttl_urukul0_sw1", _TTL()), cpld
            )
        if "pmt0_counter" in device_db:
            self.devices["pmt0_counter"] = _EdgeCounter(self)
        for name in device_db:
            self.devices.setdefault(name, _InertDevice())

    def advance_mu(self, duration_mu: int) -> None:
        duration = int(duration_mu)
        if duration < 0:
            raise CleanroomRuntimeError(f"negative delay {duration} mu")
        self.timeline_mu += duration


class EnvExperiment:
    """Minimal experiment base: devices, arguments, and in-memory datasets."""

    def __init__(self, runtime: _Runtime) -> None:
        self._runtime = runtime
        self.build()

    def build(self) -> None:
        return None

    def setattr_device(self, name: str) -> None:
        setattr(self, name, self.get_device(name))

    def get_device(self, name: str) -> Any:
        try:
            return self._runtime.devices[name]
        except KeyError:
            raise CleanroomRuntimeError(f"device_db has no device {name!r}") from None

    def setattr_argument(self, name: str, descriptor: NumberValue | EnumerationValue) -> None:
        setattr(self, name, self._runtime.arguments.get(name, descriptor.default))

    def set_dataset(self, key: str, value: Any, *, broadcast: bool = False) -> None:
        del broadcast
        self._runtime.datasets[key] = copy.deepcopy(value)

    def get_dataset(self, key: str, default: Any = _MISSING) -> Any:
        if key in self._runtime.datasets:
            return copy.deepcopy(self._runtime.datasets[key])
        if default is not _MISSING:
            return copy.deepcopy(default)
        raise KeyError(f"dataset {key!r} has not been published")


def require_cleanroom_runtime() -> None:
    """Compatibility preflight; the internal runtime ships with the package."""
    return None


def require_dax_sim() -> None:
    """Deprecated migration alias for :func:`require_cleanroom_runtime`."""
    require_cleanroom_runtime()


def available() -> bool:
    return True


def missing_devices(device_db: dict[str, Any]) -> tuple[str, ...]:
    """Return required logical devices absent from a submitted device description."""
    return tuple(name for name in REQUIRED_DEVICES if name not in device_db)


@contextmanager
def sim_env(
    env_class: type[EnvExperiment],
    *,
    device_db: dict[str, Any] | None = None,
    arguments: dict[str, Any] | None = None,
) -> Iterator[Any]:
    """Construct an isolated clean-room runtime and close it on context exit."""
    ddb = copy.deepcopy(DEVICE_DB if device_db is None else device_db)
    absent = missing_devices(ddb)
    if absent:
        raise DaxSimUnavailable(f"device_db is missing required devices: {list(absent)}")

    runtime = _Runtime(ddb, dict(arguments or {}))
    token = _ACTIVE_RUNTIME.set(runtime)
    try:
        yield env_class(runtime)
    finally:
        _ACTIVE_RUNTIME.reset(token)
