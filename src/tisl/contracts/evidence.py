"""證據包。

**這個模組是整個 repo 的核心不變式所在：**

    產出一個沒有標明證據等級的結果，在型別上不可能。

實作方式很土：``EvidenceBundle`` 的 ``claim_level`` 與 ``does_not_prove`` 都是必填，
而且 ``does_not_prove`` 為空會在建構時就拋例外。沒有「之後再補」的路徑。

這條規則的來源是一個觀察：一份好的驗收 artifact 會把「本驗收不證明什麼」
逐字寫進資料本身，而不是寫在報告開頭的免責聲明。跟著資料走的邊界宣告，
才會在資料被複製貼上到別的地方時倖存下來。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any

from .claims import ClaimLevel, hardware_claim_eligible
from .ids import RunId

SCHEMA = "tisl.evidence/v1"


class EvidenceContractError(ValueError):
    """證據包違反契約。這是 fail-closed 的一部分，不要吞掉它。"""


def sha256_of(payload: Any) -> str:
    """對任意可 JSON 序列化的物件取穩定 hash（key 排序，緊湊分隔）。"""
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def sha256_of_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True, slots=True)
class CalibrationRef:
    """一個被使用的校正值，以及它憑什麼被相信。

    ``r_squared`` / ``measured_by_run`` / ``valid_hours`` 三個欄位缺一不可——
    一個沒有來源的校正值，跟一個猜出來的數字沒有區別。
    """

    key: str
    value: float
    r_squared: float
    measured_by_run: str
    valid_hours: float

    def __post_init__(self) -> None:
        if not 0.0 <= self.r_squared <= 1.0:
            raise EvidenceContractError(f"r_squared out of range for {self.key}: {self.r_squared}")
        if self.valid_hours <= 0:
            raise EvidenceContractError(f"valid_hours must be positive for {self.key}")


@dataclass(frozen=True, slots=True)
class Provenance:
    """「這個結果是怎麼來的」——十個環節裡的前八個。"""

    source_commit: str
    dirty: bool
    effective_config_sha256: str
    profile_id: str
    profile_sha256: str
    analysis_version: str
    seed: int | None = None
    calibration: tuple[CalibrationRef, ...] = ()
    scheduler_rid: int | None = None

    def missing_links(self) -> tuple[str, ...]:
        """回報缺失的環節。

        空字串是未知；dirty checkout 若沒有另存 source-tree/build digest，
        只有 base commit 也不能精確識別實際執行的程式碼。
        """
        missing: list[str] = []
        for name in ("source_commit", "effective_config_sha256", "profile_id", "profile_sha256", "analysis_version"):
            if not getattr(self, name):
                missing.append(name)
        if self.dirty:
            missing.append("source_tree_sha256")
        return tuple(missing)


@dataclass(frozen=True, slots=True)
class Acceptance:
    """驗收規則的判定結果。規則是有版本的資料，不是程式碼裡的魔術數字。"""

    rule_id: str
    rule_version: int
    accepted: bool
    reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.accepted and not self.reasons:
            raise EvidenceContractError("a rejected acceptance must say why")


@dataclass(frozen=True, slots=True)
class Artifact:
    path: str
    sha256: str
    kind: str


@dataclass(frozen=True, slots=True)
class LaneInfo:
    """產生這份證據的 lane，以及它在型別上的能力上限。"""

    adapter: str
    max_claim_level: ClaimLevel
    implementation_version: str | None = None
    identity_sha256: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.adapter, str) or not self.adapter.strip():
            raise EvidenceContractError("lane adapter must be a non-empty string")
        if self.implementation_version is not None and (
            not isinstance(self.implementation_version, str)
            or not self.implementation_version.strip()
            or len(self.implementation_version) > 128
        ):
            raise EvidenceContractError(
                "lane implementation_version must be a non-empty string of at most 128 characters"
            )
        if self.identity_sha256 is not None and (
            not isinstance(self.identity_sha256, str)
            or len(self.identity_sha256) != 64
            or any(char not in "0123456789abcdef" for char in self.identity_sha256)
        ):
            raise EvidenceContractError(
                "lane identity_sha256 must be a 64-character lowercase hexadecimal digest"
            )


@dataclass(frozen=True, slots=True)
class EvidenceBundle:
    run_id: RunId
    claim_level: ClaimLevel
    lane: LaneInfo
    provenance: Provenance
    terminal_state: str
    does_not_prove: tuple[str, ...]
    acceptance: Acceptance | None = None
    raw_data: Artifact | None = None
    artifacts: tuple[Artifact, ...] = ()
    synthetic: bool = False
    metrics: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.does_not_prove:
            raise EvidenceContractError(
                "does_not_prove must not be empty: every result has limits, and the ones "
                "you cannot articulate are the ones that will be misread"
            )
        if any(not str(item).strip() for item in self.does_not_prove):
            raise EvidenceContractError("does_not_prove entries must be non-empty strings")
        if self.claim_level > self.lane.max_claim_level:
            raise EvidenceContractError(
                f"lane {self.lane.adapter!r} can produce at most {self.lane.max_claim_level}, "
                f"but this bundle claims {self.claim_level}"
            )

    @property
    def hardware_claim_eligible(self) -> bool:
        """這份證據可不可以被引用為某個真實裝置的能力？"""
        return hardware_claim_eligible(self.claim_level) and not self.synthetic

    @property
    def traceable(self) -> bool:
        return not self.provenance.missing_links()

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["schema"] = SCHEMA
        payload["run_id"] = str(self.run_id)
        payload["claim_level"] = self.claim_level.value
        payload["lane"]["max_claim_level"] = self.lane.max_claim_level.value
        if payload["lane"].get("implementation_version") is None:
            payload["lane"].pop("implementation_version", None)
        if payload["lane"].get("identity_sha256") is None:
            payload["lane"].pop("identity_sha256", None)
        payload["hardware_claim_eligible"] = self.hardware_claim_eligible
        payload["traceable"] = self.traceable
        payload["missing_links"] = list(self.provenance.missing_links())
        return payload

    def content_sha256(self) -> str:
        """證據包**內容**的 hash，用於 replay 比對。

        刻意排除三種「身分而非內容」的欄位：

        * ``run_id`` / ``scheduler_rid`` —— 兩次執行的識別碼必然不同。
        * artifact 的 ``path`` —— 檔名是**位置**不是內容，而且它通常內嵌 run id
          或機器上的目錄。把位置算進內容 hash，會讓「同樣的資料存在不同地方」
          被誤判成「資料不同」。artifact 自己的 ``sha256`` 才是內容。

        剩下的就是：相同設定 + 相同 seed ⇒ 應該完全一致的東西。
        這正是 replay 要驗證的事。
        """
        payload = self.to_dict()
        payload.pop("run_id", None)
        payload["provenance"].pop("scheduler_rid", None)
        for artifact in payload.get("artifacts") or []:
            artifact.pop("path", None)
        if payload.get("raw_data"):
            payload["raw_data"].pop("path", None)
        return sha256_of(payload)
