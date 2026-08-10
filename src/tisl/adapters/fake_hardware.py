"""可注入故障的假硬體 lane —— Demo 8（failure lab）的載體。

存在的理由：**只展示 happy path 等於沒展示可靠性。**

這條 lane 宣稱的能力上限刻意設在 INTEGRATION_TESTED，而不是
ELECTRICALLY_VERIFIED——它是假硬體，不是硬體。這個限制由型別強制：
用它產生的證據包無論如何都爬不到電氣等級。
"""

from __future__ import annotations

import itertools

from ..contracts import AdapterCapability, ClaimLevel, LivePoint, RunConfig, RunId
from ..core.faults import Fault, FaultKind
from ..core.ports import PointSink
from ..registry import AdapterDescriptor
from ..simulation import PHOTON_COUNT_THRESHOLD, synthetic_photon_histograms

#: failure lab 的完整目錄。每一項都必須有：偵測點、分類、terminal state、使用者訊息。
FAILURE_CATALOG: tuple[str, ...] = (
    "stale_dataset",
    "missing_device",
    "invalid_mapping",
    "unsupported_capability",
    "timeout",
    "all_dark_counts",
    "compiler_mismatch",
    "incomplete_artifact",
    "failed_acceptance",
)

_FAULTS: dict[str, Fault] = {
    "stale_dataset": Fault(
        kind=FaultKind.STALE_DATA,
        user_message="Read back data that did not change since the previous run.",
        suggested_action="The device did not actually run. Check the submission path before trusting anything.",
    ),
    "missing_device": Fault(
        kind=FaultKind.MISSING_DEVICE,
        user_message="A required device is not present.",
        suggested_action="Check the device inventory, then resubmit.",
    ),
    "invalid_mapping": Fault(
        kind=FaultKind.INVALID_MAPPING,
        user_message="Qubit-to-detector mapping is inconsistent with the device document.",
        suggested_action="Re-freeze the mapping. Do not reinterpret the data by hand.",
    ),
    "unsupported_capability": Fault(
        kind=FaultKind.UNSUPPORTED_CAPABILITY,
        user_message="The requested operation is not admitted for this device.",
        suggested_action="Request only what the capability document allows; it is owned by the server.",
    ),
    "timeout": Fault(
        kind=FaultKind.TIMEOUT,
        user_message="The device did not respond in time.",
        suggested_action="This is retryable. It will be retried within the configured bound.",
    ),
    "all_dark_counts": Fault(
        kind=FaultKind.ALL_DARK,
        user_message="Every shot read dark; a circuit that should flip did not.",
        suggested_action="Refuse to derive any fidelity from this run. Check the readout chain first.",
    ),
    "compiler_mismatch": Fault(
        kind=FaultKind.COMPILER_MISMATCH,
        user_message="The executing side reported a different program hash than the one submitted.",
        suggested_action="The deployment is stale. Redeploy before running anything else.",
    ),
    "incomplete_artifact": Fault(
        kind=FaultKind.INCOMPLETE_ARTIFACT,
        user_message="An expected evidence artifact was not produced.",
        suggested_action="Treat this run as untraceable; do not cite its numbers.",
    ),
    "failed_acceptance": Fault(
        kind=FaultKind.FAILED_ACCEPTANCE,
        user_message="The run completed but failed its acceptance rule.",
        suggested_action="This is a valid outcome, not an error. Read the acceptance reasons.",
    ),
}


class FakeHardwareAdapter:
    """假硬體。``inject`` 指定要在第幾個點觸發哪一種故障。"""

    name = "fake_hardware"

    def __init__(self, *, inject: str | None = None, fail_at_point: int = 2) -> None:
        if inject is not None and inject not in FAILURE_CATALOG:
            raise ValueError(f"unknown failure {inject!r}; known: {list(FAILURE_CATALOG)}")
        self._inject = inject
        self._fail_at = fail_at_point

    @property
    def capability(self) -> AdapterCapability:
        return AdapterCapability(
            adapter=self.name,
            max_claim_level=ClaimLevel.INTEGRATION_TESTED,
            requires_human_approval=False,
            synthetic=True,
        )

    def execute(self, cfg: RunConfig, run_id: RunId, sink: PointSink) -> None:
        grids = [axis.values() for axis in cfg.axes]
        for index, coords in enumerate(itertools.product(*grids)):
            if self._inject and index == self._fail_at:
                if self._inject == "all_dark_counts":
                    # 全暗不是「執行失敗」，是「執行成功但資料不可用」——
                    # 兩者的處理方式不同，所以先送出點再判定。
                    marginal = ((cfg.shots, 0),)
                    sink(LivePoint(
                        run_id=run_id, index=index,
                        x=coords[0] if coords else 0.0, y=0.0,
                        shots=cfg.shots, counts=(cfg.shots, 0),
                        readout_qubits=(cfg.qubits[0],),
                        per_qubit_counts=marginal,
                        per_qubit_photon_histograms=synthetic_photon_histograms(
                            marginal, seed=cfg.seed or 0, point_index=index,
                        ),
                        photon_count_threshold=PHOTON_COUNT_THRESHOLD,
                        coordinates=tuple(float(value) for value in coords),
                        axis_addresses=tuple(axis.address for axis in cfg.axes),
                    ))
                raise _FAULTS[self._inject]
            if self._inject == "stale_dataset" and index > 0:
                # 陳舊資料：每個點都回傳跟第一個點一樣的值。
                coords = (grids[0][0],) + tuple(coords[1:])
            bright = cfg.shots // 2
            marginal = ((cfg.shots - bright, bright),)
            if not sink(LivePoint(
                run_id=run_id, index=index,
                x=coords[0] if coords else 0.0, y=0.5,
                shots=cfg.shots, counts=(cfg.shots - bright, bright),
                readout_qubits=(cfg.qubits[0],),
                per_qubit_counts=marginal,
                per_qubit_photon_histograms=synthetic_photon_histograms(
                    marginal, seed=cfg.seed or 0, point_index=index,
                ),
                photon_count_threshold=PHOTON_COUNT_THRESHOLD,
                coordinates=tuple(float(value) for value in coords),
                axis_addresses=tuple(axis.address for axis in cfg.axes),
            )):
                return


DESCRIPTOR = AdapterDescriptor(
    backend_id="fake_hardware",
    capability=AdapterCapability(
        adapter="fake_hardware",
        max_claim_level=ClaimLevel.INTEGRATION_TESTED,
        requires_human_approval=False,
        synthetic=True,
    ),
    make=FakeHardwareAdapter,
    summary="Fault-injecting stand-in. It is fake hardware, not hardware.",
)


def fault_for(name: str) -> Fault:
    """給 failure lab 用：不執行也能取得某故障的分類與訊息。"""
    return _FAULTS[name]
