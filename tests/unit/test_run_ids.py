"""Run identity format and migration compatibility."""

import pytest

from tisl.contracts import RunId


def test_minted_run_id_uses_a_96_bit_random_tail() -> None:
    run_id = RunId.mint("Rabi scan", now="20260809-120000")

    assert str(run_id).startswith("20260809-120000-rabi-scan-")
    assert len(str(run_id).rsplit("-", 1)[1]) == 24


def test_legacy_four_hex_run_id_remains_readable() -> None:
    assert str(RunId("20260808-120000-legacy-cafe")) == (
        "20260808-120000-legacy-cafe"
    )


def test_deterministic_entropy_must_preserve_the_modern_security_shape() -> None:
    with pytest.raises(ValueError, match="at least 24"):
        RunId.mint("test", now="20260809-120000", entropy="cafe")

    assert str(
        RunId.mint(
            "test",
            now="20260809-120000",
            entropy="0123456789abcdef01234567",
        )
    ).endswith("-0123456789abcdef01234567")
