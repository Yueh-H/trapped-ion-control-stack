"""證據契約：本 repo 的核心不變式。

如果這個檔案裡的測試被刪掉或放寬，整個 repo 的主張就垮了。
"""

import pytest

from tisl.contracts import (
    Acceptance,
    CalibrationRef,
    ClaimLevel,
    EvidenceBundle,
    EvidenceContractError,
    LaneInfo,
    Provenance,
    RunId,
)

RID = RunId("20260806-142211-demo-a1b2")
PROV = Provenance(
    source_commit="0" * 40,
    dirty=False,
    effective_config_sha256="a" * 64,
    profile_id="p",
    profile_sha256="b" * 64,
    analysis_version="1.0.0",
)


def _bundle(**kw):
    base = dict(
        run_id=RID,
        claim_level=ClaimLevel.SOFTWARE_SIMULATED,
        lane=LaneInfo("sim", ClaimLevel.SOFTWARE_SIMULATED),
        provenance=PROV,
        terminal_state="completed",
        does_not_prove=("hardware behaviour",),
    )
    base.update(kw)
    return EvidenceBundle(**base)


def test_does_not_prove_cannot_be_empty():
    with pytest.raises(EvidenceContractError, match="does_not_prove"):
        _bundle(does_not_prove=())


def test_does_not_prove_cannot_be_blank_strings():
    with pytest.raises(EvidenceContractError):
        _bundle(does_not_prove=("  ",))


def test_lane_ceiling_is_enforced():
    """一條模擬 lane 在型別上不可能產生電氣等級的證據。"""
    with pytest.raises(EvidenceContractError, match="can produce at most"):
        _bundle(claim_level=ClaimLevel.ELECTRICALLY_VERIFIED)


def test_lane_plugin_identity_metadata_is_bounded_and_typed():
    with pytest.raises(EvidenceContractError, match="implementation_version"):
        LaneInfo("sim", ClaimLevel.SOFTWARE_SIMULATED, implementation_version="")
    with pytest.raises(EvidenceContractError, match="identity_sha256"):
        LaneInfo("sim", ClaimLevel.SOFTWARE_SIMULATED, identity_sha256="not-a-digest")

    lane = LaneInfo(
        "sim",
        ClaimLevel.SOFTWARE_SIMULATED,
        implementation_version="1.2.3",
        identity_sha256="a" * 64,
    )
    assert lane.identity_sha256 == "a" * 64


def test_simulated_result_is_never_hardware_eligible():
    assert _bundle().hardware_claim_eligible is False


def test_even_electrical_evidence_is_not_hardware_claim_eligible():
    """電氣驗證證明的是電訊號，不是量子態。把它當裝置 fidelity 是一整類誤讀。"""
    bundle = _bundle(
        claim_level=ClaimLevel.ELECTRICALLY_VERIFIED,
        lane=LaneInfo("scope", ClaimLevel.ELECTRICALLY_VERIFIED),
    )
    assert bundle.hardware_claim_eligible is False


def test_synthetic_data_is_never_hardware_eligible_even_at_top_level():
    bundle = _bundle(
        claim_level=ClaimLevel.PHYSICAL_ION_VERIFIED,
        lane=LaneInfo("replay", ClaimLevel.PHYSICAL_ION_VERIFIED),
        synthetic=True,
    )
    assert bundle.hardware_claim_eligible is False


def test_rejected_acceptance_must_give_reasons():
    with pytest.raises(EvidenceContractError, match="say why"):
        Acceptance(rule_id="r", rule_version=1, accepted=False, reasons=())


def test_calibration_ref_requires_sane_provenance():
    with pytest.raises(EvidenceContractError):
        CalibrationRef(key="k", value=1.0, r_squared=1.5, measured_by_run="r", valid_hours=8.0)
    with pytest.raises(EvidenceContractError):
        CalibrationRef(key="k", value=1.0, r_squared=0.99, measured_by_run="r", valid_hours=0.0)


def test_missing_links_are_reported_not_silently_blank():
    prov = Provenance(
        source_commit="",
        dirty=False,
        effective_config_sha256="a" * 64,
        profile_id="p",
        profile_sha256="b" * 64,
        analysis_version="1.0.0",
    )
    assert "source_commit" in prov.missing_links()
    assert _bundle(provenance=prov).traceable is False


def test_content_hash_ignores_run_id():
    """兩次執行的 run id 必然不同，但相同設定/seed 應得到相同內容 hash。"""
    a = _bundle()
    b = _bundle(run_id=RunId("20260806-999999-demo-ffff"))
    assert a.content_sha256() == b.content_sha256()


def test_claim_levels_are_ordered():
    assert ClaimLevel.UNIT_TESTED < ClaimLevel.SOFTWARE_SIMULATED
    assert ClaimLevel.ELECTRICALLY_VERIFIED < ClaimLevel.PHYSICAL_ION_VERIFIED
    # max() 走自訂 __lt__ 全序，明確不依賴 enum 的宣告順序。
    assert max(ClaimLevel) is ClaimLevel.PHYSICAL_ION_VERIFIED


def test_unknown_claim_level_fails_loudly():
    with pytest.raises(ValueError, match="unknown claim level"):
        ClaimLevel.parse("probably_fine")
