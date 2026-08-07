"""Reusable computational-basis readout analysis.

These helpers deliberately accept counts rather than GUI payloads.  Transport,
demo, and desktop consumers can therefore share one validated interpretation of
joint readout data without coupling the analysis layer to a presentation format.
"""

from __future__ import annotations

from collections.abc import Sequence


def computational_basis_populations(
    counts: Sequence[int], *, shots: int | None = None
) -> tuple[float, ...]:
    """Return normalized computational-basis populations.

    ``counts`` must contain ``2**n`` non-negative integer bins.  When ``shots``
    is supplied it is treated as an independent contract and must equal the
    count sum; this prevents a consumer from silently normalizing corrupt data.
    """

    bins = tuple(counts)
    if not bins or len(bins) & (len(bins) - 1):
        raise ValueError("outcome counts must contain a non-empty 2**n set of bins")
    if any(isinstance(count, bool) or not isinstance(count, int) or count < 0 for count in bins):
        raise ValueError("outcome counts must be non-negative integers")

    total = sum(bins)
    if shots is not None:
        if isinstance(shots, bool) or not isinstance(shots, int) or shots <= 0:
            raise ValueError("shots must be a positive integer")
        if total != shots:
            raise ValueError(f"count sum {total} != shots {shots}")
        total = shots
    if total <= 0:
        raise ValueError("outcome counts must contain at least one shot")
    return tuple(count / total for count in bins)


def computational_basis_parity(
    counts: Sequence[int], *, shots: int | None = None
) -> float:
    """Return :math:`sum((-1)^popcount(state) P(state))` for joint counts.

    This is a computational-basis summary only.  It is not Bell-state fidelity
    and does not add any physical-evidence claim to its input data.
    """

    populations = computational_basis_populations(counts, shots=shots)
    return sum(
        (-1.0 if outcome.bit_count() % 2 else 1.0) * population
        for outcome, population in enumerate(populations)
    )


__all__ = ["computational_basis_parity", "computational_basis_populations"]
