"""證據包的組裝。

兩個設計決定值得記下來：

1. **在提交之前就先把設定 hash 起來。** 這樣即使執行中途死掉，
   證據裡仍然留得下「我當時打算跑什麼」。事後除錯時，這個資訊的價值
   遠高於它的實作成本。

2. **``does_not_prove`` 由 lane 的能力等級推導，而不是由呼叫端自由填寫。**
   讓每個呼叫端自己想「我這次不能證明什麼」，結果必然是有人填空字串。
   推導出來的清單至少不會漏掉最重要的那幾條。
"""

from __future__ import annotations

from ..contracts import (
    Acceptance,
    Artifact,
    ClaimLevel,
    EvidenceBundle,
    LaneInfo,
    Provenance,
    RunId,
    TerminalState,
)

#: 各等級**共通**無法證明的事。每個 lane 會在此之上再加自己的限制。
_BASE_LIMITS: dict[ClaimLevel, tuple[str, ...]] = {
    ClaimLevel.SOFTWARE_SIMULATED: (
        "real-time hardware timing",
        "actual device behaviour",
        "true photon statistics",
        "the true value of any physical parameter",
    ),
    ClaimLevel.PHOTON_SIMULATED: (
        "ion physics (no ions are involved)",
        "the true value of any physical parameter",
    ),
    ClaimLevel.ELECTRICALLY_VERIFIED: (
        "absolute RF phase",
        "spectral purity",
        "optical coupling",
        "ion-state fidelity",
    ),
    ClaimLevel.INTEGRATION_TESTED: (
        "hardware behaviour",
        "real-time timing",
    ),
    ClaimLevel.UNIT_TESTED: ("anything about the running system as a whole",),
}

_SYNTHETIC_LIMIT = "any measured value of a real device (this data is synthetic)"


def limits_for(level: ClaimLevel, *, synthetic: bool, extra: tuple[str, ...] = ()) -> tuple[str, ...]:
    """推導這個等級**不能**證明什麼。保證非空。"""
    limits = list(_BASE_LIMITS.get(level, ("anything beyond what its own tests assert",)))
    if synthetic:
        limits.insert(0, _SYNTHETIC_LIMIT)
    if level < ClaimLevel.PHYSICAL_ION_VERIFIED:
        limits.append("any gate or state fidelity of a physical device")
    limits.extend(extra)
    # dict preserves insertion order, so this removes duplicates without a
    # side-effecting membership expression.
    return tuple(dict.fromkeys(limits))


def build_bundle(
    *,
    run_id: RunId,
    claim_level: ClaimLevel,
    adapter: str,
    adapter_implementation: str | None = None,
    adapter_identity_sha256: str | None = None,
    max_claim_level: ClaimLevel,
    provenance: Provenance,
    terminal_state: TerminalState,
    synthetic: bool,
    acceptance: Acceptance | None = None,
    raw_data: Artifact | None = None,
    artifacts: tuple[Artifact, ...] = (),
    metrics: dict[str, float] | None = None,
    extra_limits: tuple[str, ...] = (),
) -> EvidenceBundle:
    return EvidenceBundle(
        run_id=run_id,
        claim_level=claim_level,
        lane=LaneInfo(
            adapter=adapter,
            max_claim_level=max_claim_level,
            implementation_version=adapter_implementation,
            identity_sha256=adapter_identity_sha256,
        ),
        provenance=provenance,
        terminal_state=terminal_state.value,
        does_not_prove=limits_for(claim_level, synthetic=synthetic, extra=extra_limits),
        acceptance=acceptance,
        raw_data=raw_data,
        artifacts=artifacts,
        synthetic=synthetic,
        metrics=dict(metrics or {}),
    )
