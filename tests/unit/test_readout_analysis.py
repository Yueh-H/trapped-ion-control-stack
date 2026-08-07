from __future__ import annotations

import pytest

from tisl.analysis import computational_basis_parity, computational_basis_populations


def test_joint_readout_analysis_normalizes_and_computes_parity() -> None:
    counts = (40, 10, 10, 40)

    assert computational_basis_populations(counts, shots=100) == (0.4, 0.1, 0.1, 0.4)
    assert computational_basis_parity(counts, shots=100) == pytest.approx(0.6)


@pytest.mark.parametrize(
    ("counts", "shots"),
    [
        ((), None),
        ((1, 2, 3), None),
        ((1, -1), None),
        ((True, 0), None),
        ((1, 1), 3),
        ((0, 0), None),
    ],
)
def test_joint_readout_analysis_rejects_invalid_count_contracts(
    counts: tuple[int, ...], shots: int | None
) -> None:
    with pytest.raises(ValueError):
        computational_basis_parity(counts, shots=shots)
