"""Core 對外界的 port（介面），由 adapters 實作。

方向很重要：**port 定義在 core，實作在 adapters**。

如果反過來（core import adapters 取得型別），core 就會依賴具體實作，
「同一個 core、不同 adapter」這個結構保證就只是口號。
架構測試 A2 會檢查 core 沒有 import 任何具體 adapter。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, runtime_checkable

from ..contracts import (
    AdapterCapability,
    Artifact,
    DeviceCapabilities,
    HardwareReadiness,
    HardwareSafetyDocuments,
    HardwareStopReport,
    LivePoint,
    RunConfig,
    RunId,
)

#: 執行端每完成一個點就呼叫一次。回傳 False 代表請求停止（取消）。
PointSink = Callable[[LivePoint], bool]


@runtime_checkable
class CancellationAwarePointSink(Protocol):
    """Optional sink extension for adapters that can poll between points."""

    def __call__(self, point: LivePoint) -> bool: ...

    def cancelled(self) -> bool:
        """Return the caller's current cancellation state without publishing."""


@runtime_checkable
class RetryControlledExecutionAdapter(Protocol):
    """Optional adapter policy for work with pre-point external side effects."""

    retry_before_first_point: bool


@runtime_checkable
class ArtifactWriter(Protocol):
    """Persist a run's bounded points and return a content-addressed reference.

    The execution core owns neither a filesystem nor an object-storage SDK. A
    composition root supplies this port, and the returned :class:`Artifact`
    binds the evidence bundle to the stored bytes by digest.
    """

    def __call__(self, run_id: RunId, points: list[LivePoint]) -> Artifact:
        ...


@runtime_checkable
class ExecutionAdapter(Protocol):
    """一條執行 lane。

    ``capability.max_claim_level`` 是這個 lane 的**型別層上限**：
    證據包在建構時會檢查 claim level 不超過它。所以模擬器在型別上
    不可能產生電氣層級的證據——這不需要靠 code review 抓。
    """

    name: str

    @property
    def capability(self) -> AdapterCapability:
        ...

    def execute(self, cfg: RunConfig, run_id: RunId, sink: PointSink) -> None:
        """執行掃描，逐點呼叫 ``sink``。

        實作必須在 ``sink`` 回傳 False 時盡快、乾淨地停止——
        取消不是「殺掉」，是「停在一個能留下 partial 證據的地方」。
        """
        ...


@runtime_checkable
class HardwareExecutionAdapter(ExecutionAdapter, Protocol):
    """Physical-lane extension with explicit readiness and stop boundaries.

    Implementing this protocol is not evidence that a device is physically
    verified.  The returned contracts remain adapter reports until independent
    hardware acceptance has been completed.
    """

    @property
    def resource_ids(self) -> tuple[str, ...]:
        """Exclusive resources that must be leased before execution."""
        ...

    @property
    def device_capabilities(self) -> DeviceCapabilities:
        """Server-owned admission limits for the attached device."""
        ...

    def hardware_preflight(self, cfg: RunConfig) -> HardwareReadiness:
        """Capture a time-bounded readiness snapshot without authorizing execution."""
        ...

    def hardware_safety_documents(self, cfg: RunConfig) -> HardwareSafetyDocuments:
        """Return server-owned limits/calibration/commands for this exact config."""
        ...

    def execution_timeout_s(self, cfg: RunConfig) -> float:
        """Server-owned upper bound before the watchdog requests inhibition."""
        ...

    def safe_state(self, reason: str) -> HardwareStopReport:
        """Request the adapter's declared safe state and report its observations."""
        ...

    def emergency_stop(self, reason: str) -> HardwareStopReport:
        """Request the adapter's highest-priority software stop path."""
        ...
