"""Demo 2 — Software Simulation：完全不需硬體的完整路徑。

    python demos/d02_software_sim/run.py

它回答八個問題，其中最重要的一個是：
**如何避免 software-sim 被誤認為 physical evidence？**
"""

from __future__ import annotations

import sys
import tempfile
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from tisl import records, registry  # noqa: E402
from tisl.analysis import get as get_fitter  # noqa: E402
from tisl.calibration import CalibrationStore  # noqa: E402
from tisl.contracts import (  # noqa: E402
    CalibrationEntry,
    CalibrationRejected,
    DataSource,
    RunConfig,
    ScanAxis,
)
from tisl.core import Pipeline  # noqa: E402

CFG = RunConfig(
    profile_id="rabi_time_scan", adapter="sim",
    axes=(ScanAxis("raman", "time", 0.0, 12.0, 25),),
    shots=200, seed=20260806, analysis="rabi", label="demo2",
)


def banner(text: str) -> None:
    print(f"\n\033[1m{text}\033[0m\n" + "-" * len(text))


def build(out: Path | None = None) -> Pipeline:
    return Pipeline(
        registry.get("sim"), now=lambda: "20260806-120000",
        analyzer=get_fitter("rabi"), analysis_version="1.0.0", source_commit="demo",
        raw_writer=records.raw_writer(out) if out else None,
    )


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="tisl-demo2-"))

    banner("1. 一條不碰硬體的完整路徑")
    result = build(tmp).run(CFG)
    print(f"terminal   : {result.terminal_state.value}")
    print(f"fit        : t_pi={result.fit['t_pi']:.4f}  R²={result.fit['r_squared']:.5f}")
    print(f"claim level: {result.evidence.claim_level.value}")

    banner("2. 它不能證明什麼（這份清單跟著資料走，不是寫在報告開頭）")
    for item in result.evidence.does_not_prove:
        print(f"  - {item}")

    banner("3. 確定性：同 seed ⇒ 逐 byte 相同")
    again = build(tmp).run(CFG)
    a, b = result.evidence.content_sha256(), again.evidence.content_sha256()
    print(f"  run 1 : {a}")
    print(f"  run 2 : {b}")
    print(f"  → {'相同' if a == b else '不同（有非決定性來源）'}")

    other = replace(CFG, seed=1)
    print(f"  換 seed 之後 : "
          f"{'仍相同（錯）' if build(tmp).run(other).evidence.content_sha256() == a else '不同（正確）'}")

    banner("4. 三層防護：為什麼模擬結果不可能被誤讀成硬體證據")
    print(f"  ① 型別層：sim lane 的上限是 {registry.all_descriptors()['sim'].capability.max_claim_level.value}")
    print("            —— 它在型別上無法產生更高等級的證據包")
    print(f"  ② 資料層：hardware_claim_eligible = {result.evidence.hardware_claim_eligible}，隨結果流動")
    print("  ③ 寫入層：見下")

    banner("5. 寫入層：模擬值不得污染校正基準")
    store = CalibrationStore()
    sim_entry = CalibrationEntry(
        key="raman.t_pi_us", value=result.fit["t_pi"], data_source=DataSource.SOFTWARE_SIM,
        r_squared=result.fit["r_squared"], measured_by_run=str(result.run_id), valid_hours=8.0,
    )
    try:
        store.propose(sim_entry)
        print("  寫入成功 —— 這是錯的，gate 沒有生效")
    except CalibrationRejected as exc:
        print(f"  拒絕： {exc}")
    print(f"  校正基準內容 : {store.values or '（空的，正確）'}")
    print(f"  但提案仍被記錄 : accepted={store.history[0]['accepted']}")
    print("  → 被拒絕的提案往往比被接受的更有除錯價值")

    banner("6. 同一個 core、不同 adapter")
    print("  sim 與（假想的）真硬體走的是同一條 pipeline，")
    print("  差別只有 readout adapter。所以「模擬驗證過這條路徑」")
    print("  指的真的是硬體會走的那條路徑。")
    print("  這由架構測試 A2 強制：core 不得 import 任何具體 adapter。")

    banner("7. 重播")
    path = records.save(CFG, result, tmp)
    print(f"  證據包 : {path.name}")
    print(f"  重播   : tisl replay {path}")
    links = records.trace(records.load(path))
    missing = records.missing_links(links)
    print(f"  溯源   : {'完整' if not missing else f'缺 {missing}'}"
          f"（n/a: {[x['link'] for x in links if x['status'] == 'n/a']}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
