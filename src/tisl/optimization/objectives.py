"""Reference optimization objectives derived only from ideal state vectors."""

from __future__ import annotations

from ..simulation import StateVector


class ObjectiveError(ValueError):
    """An objective cannot be evaluated for the supplied states."""


def state_fidelity(before: StateVector, after: StateVector) -> float:
    """Return normalized pure-state fidelity ``|<before|after>|^2``.

    Global phase is intentionally ignored. This is a software equivalence check,
    not an estimate of hardware fidelity.
    """
    if before.n_qubits != after.n_qubits:
        raise ObjectiveError(
            f"state widths differ: {before.n_qubits} != {after.n_qubits}"
        )
    if len(before.amplitudes) != len(after.amplitudes):
        raise ObjectiveError("state-vector lengths differ")

    norm_before = sum(abs(value) ** 2 for value in before.amplitudes)
    norm_after = sum(abs(value) ** 2 for value in after.amplitudes)
    if norm_before <= 0.0 or norm_after <= 0.0:
        raise ObjectiveError("state fidelity is undefined for a zero-norm state")

    overlap = sum(
        left.conjugate() * right
        for left, right in zip(before.amplitudes, after.amplitudes, strict=True)
    )
    value = abs(overlap) ** 2 / (norm_before * norm_after)
    return min(1.0, max(0.0, float(value)))
