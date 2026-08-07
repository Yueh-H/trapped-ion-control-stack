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

from .claims import ClaimLevel

SCHEMA = "tisl.device-capabilities/v1"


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
