"""確定性軟體模擬 lane。

它證明什麼：編排、分析、狀態機、失敗路徑、契約一致性——
也就是一個控制系統絕大部分的程式碼，以及最常出 bug 的部分。

它**不**證明什麼：即時時序、硬體行為、真實光子統計、任何物理參數的真值。
這份清單不是寫在這裡讓人讀爽的，它會被 :func:`tisl.core.evidence.limits_for`
放進每一份由這條 lane 產生的證據包。

確定性：所有隨機性來自 ``random.Random(seed)``，而且抽樣順序完全由
點的順序決定。相同 seed + 相同設定 ⇒ 逐 byte 相同的證據包。
"""

from __future__ import annotations

import itertools
import math
import random
import time

from ..contracts import AdapterCapability, ClaimLevel, LivePoint, RunConfig, RunId
from ..core.ports import PointSink
from ..registry import AdapterDescriptor

#: 模擬器的「真值」。它是我們自己設的——所以擬合出來的 R² 高，
#: 只證明擬合鏈正確，**不證明物理正確**。
GROUND_TRUTH_T_PI_US = 4.2
READOUT_FIDELITY = 0.985


class SimAdapter:
    """Host-side 模擬器。"""

    name = "sim"

    def __init__(self, *, t_pi_us: float = GROUND_TRUTH_T_PI_US, readout_fidelity: float = READOUT_FIDELITY) -> None:
        self._t_pi = t_pi_us
        self._fidelity = readout_fidelity

    @property
    def capability(self) -> AdapterCapability:
        return AdapterCapability(
            adapter=self.name,
            max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
            requires_human_approval=False,
            synthetic=True,
        )

    def execute(self, cfg: RunConfig, run_id: RunId, sink: PointSink) -> None:
        rng = random.Random(cfg.seed if cfg.seed is not None else 0)
        grids = [axis.values() for axis in cfg.axes]
        # 模擬每點的採集耗時。真實系統的一個點要花時間，而「取消」這件事
        # 只有在執行確實需要時間時才有意義——否則測試會變成賽跑。
        # 它不影響任何數值：亂數序列與延遲無關，所以 replay 仍然逐 byte 相同。
        delay = float(cfg.extras.get("point_delay_s", 0.0))
        for index, coords in enumerate(itertools.product(*grids)):
            if delay > 0:
                time.sleep(delay)
            x = coords[0]
            p_bright = self._probability(x)
            bright = _binomial(rng, cfg.shots, p_bright)
            point = LivePoint(
                run_id=run_id,
                index=index,
                x=x,
                y=bright / cfg.shots,
                shots=cfg.shots,
                counts=(bright, cfg.shots - bright),
            )
            if not sink(point):
                return

    def _probability(self, t: float) -> float:
        ideal = math.sin(math.pi * t / (2.0 * self._t_pi)) ** 2
        # 讀出誤差把對比壓縮，但不改變週期——這是真實系統的行為。
        return (1.0 - self._fidelity) + (2.0 * self._fidelity - 1.0) * ideal


DESCRIPTOR = AdapterDescriptor(
    backend_id="sim",
    capability=AdapterCapability(
        adapter="sim",
        max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
        requires_human_approval=False,
        synthetic=True,
    ),
    make=SimAdapter,
    summary="Deterministic host-side simulator. Same seed, same bytes.",
)


def _binomial(rng: random.Random, n: int, p: float) -> int:
    """用 stdlib 抽二項分佈。

    n 在這裡只有幾百，直接抽 n 次比引入 numpy 划算，
    而且**抽樣順序完全確定**，這是 replay 能逐 byte 比對的前提。
    """
    p = min(1.0, max(0.0, p))
    return sum(1 for _ in range(n) if rng.random() < p)
