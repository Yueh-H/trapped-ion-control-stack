"""Reference adapter showing the zero-core-edit extension seam.

This module is intentionally self-contained: the registry discovers ``DESCRIPTOR``
by scanning the adapter package.  Parameter identifiers and their dispatch table
are validated while the module is imported, so an incomplete adapter never reaches
runtime admission.
"""

from __future__ import annotations

from collections.abc import Mapping
import math

from .. import __version__
from ..contracts import (
    AdapterCapability,
    ClaimLevel,
    DeviceCapabilities,
    PluginDescriptor,
    RunConfig,
    RunId,
)
from ..core.ports import PointSink
from ..registry import RegistryError
from .software_sim import SoftwareSimulationAdapter


PARAMETER_CODES: tuple[tuple[str, int], ...] = (
    ("frequency_hz", 0),
    ("amplitude", 1),
)

PARAMETER_DISPATCH: Mapping[str, str] = {
    "frequency_hz": "set_frequency_hz",
    "amplitude": "set_amplitude",
}

FREQUENCY_ADDRESS = "logical:awg.frequency_hz"
AMPLITUDE_ADDRESS = "logical:awg.amplitude"

PARAMETER_ADDRESSES: Mapping[str, str] = {
    FREQUENCY_ADDRESS: "frequency_hz",
    AMPLITUDE_ADDRESS: "amplitude",
}

PARAMETER_LIMITS: Mapping[str, tuple[float, float]] = {
    FREQUENCY_ADDRESS: (0.0, 10_000_000_000.0),
    AMPLITUDE_ADDRESS: (0.0, 1.0),
}


def validate_parameter_dispatch(
    parameter_codes: tuple[tuple[str, int], ...],
    dispatch: Mapping[str, object],
    *,
    owner: type[object] | None = None,
) -> None:
    """Reject ambiguous codes, incomplete tables, and missing call targets."""
    names = [name for name, _code in parameter_codes]
    codes = [code for _name, code in parameter_codes]
    if any(not name.isidentifier() for name in names):
        raise RegistryError("parameter names must be valid identifiers")
    if any(type(code) is not int or code < 0 for code in codes):
        raise RegistryError("parameter codes must be non-negative integers")
    if len(names) != len(set(names)):
        raise RegistryError("duplicate parameter name")
    if len(codes) != len(set(codes)):
        collisions = {
            code: sorted(name for name, declared_code in parameter_codes if declared_code == code)
            for code in set(codes)
            if codes.count(code) > 1
        }
        raise RegistryError(f"duplicate parameter code assignments: {collisions}")

    missing = sorted(set(names) - set(dispatch))
    unexpected = sorted(set(dispatch) - set(names))
    if missing or unexpected:
        raise RegistryError(
            f"parameter dispatch is incomplete: missing={missing}, unexpected={unexpected}"
        )
    if owner is not None:
        invalid_targets = sorted(
            str(target)
            for target in dispatch.values()
            if not isinstance(target, str) or not callable(getattr(owner, target, None))
        )
        if invalid_targets:
            raise RegistryError(
                f"parameter dispatch targets are not callable: {invalid_targets}"
            )


def validate_scan_bindings(
    parameter_codes: tuple[tuple[str, int], ...],
    addresses: Mapping[str, str],
    limits: Mapping[str, tuple[float, float]],
) -> None:
    """Reject incomplete logical-address or bounds declarations at import."""

    names = {name for name, _code in parameter_codes}
    if set(addresses.values()) != names or len(addresses) != len(names):
        raise RegistryError("reference_awg logical-address bindings are incomplete")
    if any(address != f"logical:awg.{name}" for address, name in addresses.items()):
        raise RegistryError("reference_awg logical-address binding is not canonical")
    if set(limits) != set(addresses):
        raise RegistryError("reference_awg parameter bounds are incomplete")
    for address, bounds in limits.items():
        if (
            type(bounds) is not tuple
            or len(bounds) != 2
            or any(not math.isfinite(value) for value in bounds)
            or bounds[0] > bounds[1]
        ):
            raise RegistryError(f"invalid reference_awg bounds for {address!r}")


REFERENCE_CAPABILITY = AdapterCapability(
    adapter="reference_awg",
    max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
    requires_human_approval=False,
    synthetic=True,
    extra_limits=(
        "This reference adapter does not prove AWG transport, timing, or electrical behavior.",
    ),
    accepted_program_kinds=("none",),
    min_dimensions=0,
    max_dimensions=2,
    supports_explicit_axes=True,
)


class ReferenceAwgAdapter(SoftwareSimulationAdapter):
    """Synthetic AWG-shaped reference lane using the shared simulation executor."""

    name = "reference_awg"

    def __init__(self) -> None:
        super().__init__()
        self._frequency_hz = 0.0
        self._amplitude = 0.0

    @property
    def capability(self) -> AdapterCapability:
        return REFERENCE_CAPABILITY

    @property
    def parameter_state(self) -> dict[str, float]:
        return {
            FREQUENCY_ADDRESS: self._frequency_hz,
            AMPLITUDE_ADDRESS: self._amplitude,
        }

    def set_frequency_hz(self, value: float) -> None:
        value = float(value)
        minimum, maximum = PARAMETER_LIMITS[FREQUENCY_ADDRESS]
        if not math.isfinite(value) or not minimum <= value <= maximum:
            raise ValueError(
                f"frequency_hz must be between {minimum:g} and {maximum:g}"
            )
        self._frequency_hz = value

    def set_amplitude(self, value: float) -> None:
        value = float(value)
        minimum, maximum = PARAMETER_LIMITS[AMPLITUDE_ADDRESS]
        if not math.isfinite(value) or not minimum <= value <= maximum:
            raise ValueError(
                f"amplitude must be between {minimum:g} and {maximum:g}"
            )
        self._amplitude = value

    def set_parameter(self, address: str, value: float) -> None:
        try:
            parameter_name = PARAMETER_ADDRESSES[address]
        except KeyError:
            raise RegistryError(
                f"unknown reference_awg parameter address {address!r}"
            ) from None
        target_name = PARAMETER_DISPATCH[parameter_name]
        target = getattr(self, target_name, None)
        if not callable(target):
            raise RegistryError(
                f"reference_awg dispatch target {target_name!r} is not callable"
            )
        target(value)

    def execute(self, cfg: RunConfig, run_id: RunId, sink: PointSink) -> None:
        self._validate_scan_binding(cfg)
        self._frequency_hz = 0.0
        self._amplitude = 0.0
        super().execute(cfg, run_id, sink)

    def _validate_scan_binding(self, cfg: RunConfig) -> None:
        forbidden_model_keys = sorted(
            {"experiment_model", "model_parameters"}.intersection(cfg.extras)
        )
        if forbidden_model_keys:
            raise RegistryError(
                "reference_awg does not accept shared simulation-model extras: "
                f"{forbidden_model_keys}"
            )
        seen: set[str] = set()
        for axis in cfg.axes:
            address = axis.address
            if address not in PARAMETER_ADDRESSES:
                raise RegistryError(
                    f"unknown reference_awg parameter address {address!r}"
                )
            if address in seen:
                raise RegistryError(
                    f"duplicate reference_awg parameter address {address!r}"
                )
            seen.add(address)
            minimum, maximum = PARAMETER_LIMITS[address]
            for value in axis.values():
                if not minimum <= value <= maximum:
                    raise RegistryError(
                        f"reference_awg parameter {address!r} value {value!r} is outside "
                        f"[{minimum:g}, {maximum:g}]"
                    )

    def _prepare_point(
        self,
        cfg: RunConfig,
        coordinates: tuple[float, ...],
    ) -> None:
        for axis, value in zip(cfg.axes, coordinates, strict=True):
            self.set_parameter(axis.address, value)

    def _probability(self, _scan_coordinate: float) -> float:
        """Bounded synthetic signature of the currently dispatched AWG state."""

        frequency_maximum = PARAMETER_LIMITS[FREQUENCY_ADDRESS][1]
        frequency_fraction = self._frequency_hz / frequency_maximum
        ideal = 0.05 + 0.45 * frequency_fraction + 0.45 * self._amplitude
        return self._apply_readout_fidelity(ideal)


validate_parameter_dispatch(
    PARAMETER_CODES,
    PARAMETER_DISPATCH,
    owner=ReferenceAwgAdapter,
)
validate_scan_bindings(
    PARAMETER_CODES,
    PARAMETER_ADDRESSES,
    PARAMETER_LIMITS,
)


DEVICE_CAPABILITIES = DeviceCapabilities(
    device_id="reference_awg",
    addressable_qubits=frozenset({0}),
    measurable_qubits=frozenset({0}),
    features=frozenset({"single_tone"}),
    notes="Reference descriptor only; it is not a physical AWG capability document.",
)


DESCRIPTOR = PluginDescriptor(
    plugin_id="reference_awg",
    capability=REFERENCE_CAPABILITY,
    make=ReferenceAwgAdapter,
    implementation_version=__version__,
    summary="Auto-discovered synthetic AWG reference adapter with fail-fast dispatch validation.",
    limits={"max_concurrent_runs": 1},
)
