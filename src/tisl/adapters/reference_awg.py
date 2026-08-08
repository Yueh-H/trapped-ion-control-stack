"""Reference adapter showing the zero-core-edit extension seam.

This module is intentionally self-contained: the registry discovers ``DESCRIPTOR``
by scanning the adapter package.  Parameter identifiers and their dispatch table
are validated while the module is imported, so an incomplete adapter never reaches
runtime admission.
"""

from __future__ import annotations

from collections.abc import Mapping

from ..contracts import AdapterCapability, ClaimLevel, DeviceCapabilities
from ..registry import AdapterDescriptor, RegistryError
from .software_sim import SoftwareSimulationAdapter


PARAMETER_CODES: tuple[tuple[str, int], ...] = (
    ("frequency_hz", 0),
    ("amplitude", 1),
)

PARAMETER_DISPATCH: Mapping[str, str] = {
    "frequency_hz": "set_frequency_hz",
    "amplitude": "set_amplitude",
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


REFERENCE_CAPABILITY = AdapterCapability(
    adapter="reference_awg",
    max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
    requires_human_approval=False,
    synthetic=True,
    extra_limits=(
        "This reference adapter does not prove AWG transport, timing, or electrical behavior.",
    ),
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
            "frequency_hz": self._frequency_hz,
            "amplitude": self._amplitude,
        }

    def set_frequency_hz(self, value: float) -> None:
        value = float(value)
        if value < 0.0:
            raise ValueError("frequency_hz must be non-negative")
        self._frequency_hz = value

    def set_amplitude(self, value: float) -> None:
        value = float(value)
        if not 0.0 <= value <= 1.0:
            raise ValueError("amplitude must be between 0 and 1")
        self._amplitude = value

    def set_parameter(self, name: str, value: float) -> None:
        try:
            target_name = PARAMETER_DISPATCH[name]
        except KeyError:
            raise RegistryError(f"unknown reference_awg parameter {name!r}") from None
        target = getattr(self, target_name, None)
        if not callable(target):
            raise RegistryError(
                f"reference_awg dispatch target {target_name!r} is not callable"
            )
        target(value)


validate_parameter_dispatch(
    PARAMETER_CODES,
    PARAMETER_DISPATCH,
    owner=ReferenceAwgAdapter,
)


DEVICE_CAPABILITIES = DeviceCapabilities(
    device_id="reference_awg",
    addressable_qubits=frozenset({0}),
    measurable_qubits=frozenset({0}),
    features=frozenset({"single_tone"}),
    notes="Reference descriptor only; it is not a physical AWG capability document.",
)


DESCRIPTOR = AdapterDescriptor(
    backend_id="reference_awg",
    capability=REFERENCE_CAPABILITY,
    make=ReferenceAwgAdapter,
    summary="Auto-discovered synthetic AWG reference adapter with fail-fast dispatch validation.",
)
