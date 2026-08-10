"""裝置能力宣告與 admission。

兩個獨立的概念，刻意不合併：

* ``AdapterCapability.max_claim_level`` —— 這個 lane **在型別上**最多能產生多強的證據。
* ``DeviceCapabilities`` —— 這台裝置**目前**允許做什麼（哪些 qubit、哪些 gate）。

第一個是靜態事實（模擬器永遠不可能產生電氣證據）；第二個是會變動的授權狀態。
把它們混在一起會導致「軟體實作完成」被誤讀成「硬體已就緒」——
那是一個真實發生過、而且需要專門寫一個模組去修的錯誤。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any

from .claims import ClaimLevel
from .evidence import sha256_of

SCHEMA = "tisl.device-capabilities/v1"
ADAPTER_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
CONTROL_PROGRAM_KINDS = frozenset({
    "none",
    "qasm",
    "backend_ref",
    "installed_script",
})


def valid_adapter_id(value: object) -> bool:
    """Return whether ``value`` is one executable/catalogue adapter id."""

    return type(value) is str and ADAPTER_ID_PATTERN.fullmatch(value) is not None


class AdmissionError(RuntimeError):
    """請求被 admission 拒絕。預設拒絕，不降級。"""


@dataclass(frozen=True, slots=True)
class AdapterCapability:
    """一個 lane 的靜態能力上限。"""

    adapter: str
    max_claim_level: ClaimLevel
    #: 是否需要人類的單次明示核准才能執行。
    requires_human_approval: bool = False
    #: 產生的資料是否為合成。
    synthetic: bool = True
    #: 這條 lane 在同一個 claim level 之上**還有**什麼不能證明。
    #:
    #: 等級本身推導出來的限制（見 ``core.evidence.limits_for``）是所有 lane
    #: 共通的；但兩條同為 ``software_simulated`` 的 lane 可以有不同的盲點——
    #: 例如「這個模擬器不編譯 kernel」只對其中一條成立。
    #: 讓 lane 在**能力宣告**裡帶著自己的限制，新增一條 lane 仍然是零修改，
    #: 而且限制會自動跟著證據包走，不必靠呼叫端記得填。
    extra_limits: tuple[str, ...] = ()
    #: Program inputs this adapter demonstrably consumes.  A runner rejects
    #: every undeclared kind before execution so program content cannot be
    #: silently ignored by a parameter-only adapter.
    accepted_program_kinds: tuple[str, ...] = ("none",)
    #: Scan-shape contract used before any adapter work begins.
    min_dimensions: int = 0
    max_dimensions: int | None = None
    supports_explicit_axes: bool = True

    def __post_init__(self) -> None:
        if not valid_adapter_id(self.adapter):
            raise AdmissionError(
                "adapter capability id must be 1-128 ASCII letters, digits, '.', "
                "'_', or '-', and start with a letter or digit"
            )
        if not isinstance(self.max_claim_level, ClaimLevel):
            raise AdmissionError("max_claim_level must be a ClaimLevel")
        if type(self.requires_human_approval) is not bool:
            raise AdmissionError("requires_human_approval must be bool")
        if type(self.synthetic) is not bool:
            raise AdmissionError("synthetic must be bool")
        if type(self.extra_limits) is not tuple:
            raise AdmissionError("extra_limits must be a tuple")
        if len(self.extra_limits) > 256:
            raise AdmissionError("extra_limits cannot exceed 256 entries")
        if any(
            type(limit) is not str or not limit.strip() or len(limit) > 2_048
            for limit in self.extra_limits
        ):
            raise AdmissionError(
                "extra_limits must contain non-empty strings of at most 2048 characters"
            )
        if (
            type(self.accepted_program_kinds) is not tuple
            or not self.accepted_program_kinds
            or len(set(self.accepted_program_kinds)) != len(self.accepted_program_kinds)
            or any(
                type(kind) is not str or kind not in CONTROL_PROGRAM_KINDS
                for kind in self.accepted_program_kinds
            )
        ):
            raise AdmissionError(
                "accepted_program_kinds must be a non-empty unique tuple drawn from "
                f"{sorted(CONTROL_PROGRAM_KINDS)}"
            )
        if type(self.min_dimensions) is not int or self.min_dimensions < 0:
            raise AdmissionError("min_dimensions must be a non-negative integer")
        if self.max_dimensions is not None and (
            type(self.max_dimensions) is not int
            or self.max_dimensions < self.min_dimensions
        ):
            raise AdmissionError(
                "max_dimensions must be null or an integer >= min_dimensions"
            )
        if type(self.supports_explicit_axes) is not bool:
            raise AdmissionError("supports_explicit_axes must be bool")


@dataclass(frozen=True, slots=True)
class DeviceCapabilities:
    """一台裝置目前被授權做什麼。

    這份宣告由**伺服端擁有**——請求方不能指定它，也不能指定它的路徑。
    否則 admission 等於形同虛設。
    """

    device_id: str
    addressable_qubits: frozenset[int] = frozenset()
    measurable_qubits: frozenset[int] = frozenset()
    supported_pairs: frozenset[tuple[int, int]] = frozenset()
    features: frozenset[str] = frozenset()
    notes: str = ""

    def __post_init__(self) -> None:
        if type(self.device_id) is not str or not self.device_id.strip():
            raise AdmissionError("device_id must be a non-empty string")
        if type(self.notes) is not str:
            raise AdmissionError("device capability notes must be a string")
        for name in ("addressable_qubits", "measurable_qubits"):
            qubits = getattr(self, name)
            if type(qubits) is not frozenset:
                raise AdmissionError(f"{name} must be a frozenset")
            if any(type(qubit) is not int or qubit < 0 for qubit in qubits):
                raise AdmissionError(
                    f"{name} must contain only non-negative integer qubits"
                )
        if not self.measurable_qubits.issubset(self.addressable_qubits):
            raise AdmissionError("measurable_qubits must be a subset of addressable_qubits")
        if type(self.supported_pairs) is not frozenset:
            raise AdmissionError("supported_pairs must be a frozenset")
        for pair in self.supported_pairs:
            if (
                type(pair) is not tuple
                or len(pair) != 2
                or any(type(qubit) is not int or qubit < 0 for qubit in pair)
                or pair[0] >= pair[1]
            ):
                raise AdmissionError(
                    "supported_pairs must contain canonical (lower, higher) "
                    "non-negative integer tuples"
                )
            if not set(pair).issubset(self.addressable_qubits):
                raise AdmissionError(
                    "supported_pairs qubits must be a subset of addressable_qubits"
                )
        if type(self.features) is not frozenset:
            raise AdmissionError("features must be a frozenset")
        if any(type(feature) is not str or not feature.strip() for feature in self.features):
            raise AdmissionError("features must contain only non-empty strings")

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "addressable_qubits": sorted(self.addressable_qubits),
            "measurable_qubits": sorted(self.measurable_qubits),
            "supported_pairs": [list(pair) for pair in sorted(self.supported_pairs)],
            "features": sorted(self.features),
            "notes": self.notes,
        }

    def sha256(self) -> str:
        """Stable identity for the server-owned admission document."""

        return sha256_of(self.to_dict())

    def admit(self, *, qubits: tuple[int, ...], pairs: tuple[tuple[int, int], ...] = (),
              features: tuple[str, ...] = ()) -> None:
        """不通過就 raise。**沒有回傳 False 的版本**，因為那太容易被忽略。"""
        bad = sorted(q for q in qubits if q not in self.addressable_qubits)
        if bad:
            raise AdmissionError(
                f"device {self.device_id!r} cannot address qubits {bad}; "
                f"addressable={sorted(self.addressable_qubits)}"
            )
        unmeasurable = sorted(q for q in qubits if q not in self.measurable_qubits)
        if unmeasurable:
            raise AdmissionError(
                f"device {self.device_id!r} cannot measure qubits {unmeasurable}; "
                f"measurable={sorted(self.measurable_qubits)}"
            )
        for pair in pairs:
            key = (min(pair), max(pair))
            if key not in self.supported_pairs:
                raise AdmissionError(
                    f"device {self.device_id!r} does not support two-qubit operations on {key}; "
                    f"supported={sorted(self.supported_pairs)}"
                )
        missing = sorted(set(features) - set(self.features))
        if missing:
            raise AdmissionError(
                f"device {self.device_id!r} does not support features {missing}; "
                f"available={sorted(self.features)}"
            )


@dataclass(frozen=True, slots=True)
class ApprovalToken:
    """人類核准。**單次有效、不可累積、綁定特定計畫。**

    刻意不做成 bool 旗標或環境變數：那兩者都會意外地跨越多個動作繼續生效。
    """

    plan_sha256: str
    granted_by: str
    consumed: list[bool] = field(default_factory=lambda: [False])

    def consume(self, plan_sha256: str) -> None:
        if self.consumed[0]:
            raise AdmissionError("approval token already consumed; approval does not accumulate")
        if plan_sha256 != self.plan_sha256:
            raise AdmissionError("approval token was granted for a different plan")
        self.consumed[0] = True
