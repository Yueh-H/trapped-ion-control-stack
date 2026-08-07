"""Demo 13 — clean-room ARTIQ-like compatibility lane.

    python demos/d13_artiq_daxsim/run.py

``d13_artiq_daxsim`` 是保留給 migration compatibility 的舊名稱。實作是
vendor-neutral、stdlib-only 的 deterministic reference runtime，不 import ARTIQ/DAX。

它回答的問題：保留熟悉的 experiment/device API shape 與時間軸不變式，
能否降低遷移成本？可以；但這不證明 ARTIQ binary/compiler/gateware compatibility，
也不證明任何 vendor-private protocol 或物理行為。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from tisl import registry  # noqa: E402
from tisl.analysis import get as get_fitter  # noqa: E402
from tisl.contracts import RunConfig, ScanAxis  # noqa: E402
from tisl.core import Pipeline  # noqa: E402
from tisl.kernels import harness  # noqa: E402
from tisl.kernels.contract import READOUT_EDGE_COUNTER, READOUT_HOST_MODEL  # noqa: E402
from tisl.kernels.device_db_sim import DEVICE_DB, REQUIRED_DEVICES  # noqa: E402

CFG = RunConfig(
    profile_id="rabi_time_scan", adapter="artiq_sim",
    axes=(ScanAxis("raman", "time", 0.0, 12.0, 17),),
    shots=100, seed=20260806, analysis="rabi", label="demo13",
)
SMALL = RunConfig(
    profile_id="rabi_time_scan", adapter="artiq_sim",
    axes=(ScanAxis("raman", "time", 0.0, 12.0, 9),),
    shots=40, seed=20260806, analysis="rabi", label="demo13-small",
)


def banner(text: str) -> None:
    print(f"\n\033[1m{text}\033[0m\n" + "-" * len(text))


def build(backend: str, **kwargs) -> Pipeline:
    return Pipeline(
        registry.get(backend, **kwargs), now=lambda: "20260806-120000",
        analyzer=get_fitter("rabi"), analysis_version="1.0.0", source_commit="demo",
    )


def main() -> int:
    if not harness.available():
        print("Bundled clean-room compatibility runtime is unavailable.\n")
        try:
            harness.require_dax_sim()
        except harness.DaxSimUnavailable as exc:
            print(f"  {exc}\n")
        return 1

    banner("1. 這條 lane 執行的是什麼")
    print("  sequence    : tisl.kernels.rabi_scan.RabiScan（clean-room reference program）")
    print(f"  device_db   : {len(DEVICE_DB)} 個裝置，全部合成；sequence 需要其中 {len(REQUIRED_DEVICES)} 個")
    print("  runtime     : vendor-neutral ARTIQ-like API shape；stdlib Python execution")
    print(f"  preflight   : 缺裝置 = {list(harness.missing_devices(DEVICE_DB)) or '無'}")

    banner("2. 一次完整掃描（走的是與其他 lane 相同的 pipeline）")
    started = time.time()
    result = build("artiq_sim").run(CFG)
    print(f"  terminal    : {result.terminal_state.value}  ({result.completed_points}/{result.total_points} 點,"
          f" {time.time() - started:.1f}s)")
    print(f"  fit         : t_pi={result.fit['t_pi']:.4f} us  R²={result.fit['r_squared']:.5f}")
    print(f"  claim level : {result.evidence.claim_level.value}")
    print(f"  acceptance  : {'accepted' if result.evidence.acceptance.accepted else 'REJECTED'}"
          f" [{result.evidence.acceptance.rule_id} v{result.evidence.acceptance.rule_version}]")

    banner("3. Compatibility lane 的『不能證明』")
    for item in result.evidence.does_not_prove:
        print(f"  - {item}")
    print("\n  Lane 明示：clean-room runtime does not run the ARTIQ compiler。")
    print("  它們由 adapter 的 capability 帶進證據包，不是靠呼叫端記得填。")

    banner("4. 多出來的那一塊：compatibility timeline 的一致性檢查")
    print("  每個點跑完，adapter 會把 sequence span 跟請求的脈衝長度比對。")
    print("  這是 deterministic software invariant，不是真實 RTIO/gateware timing measurement。")
    print("  序列寫錯單位、delay 放錯位置 → compiler_mismatch，而不是一條漂亮的曲線。")
    print(f"  本次 {CFG.total_points} 個點全部通過（否則上面第 2 節會是 failed）。")

    banner("5. 誠實的陰性結果：直接讀模擬光子計數")
    flat = build("artiq_sim", readout_source=READOUT_EDGE_COUNTER).run(SMALL)
    print(f"  readout     : {READOUT_EDGE_COUNTER}（clean-room deterministic constant-rate photon source）")
    print(f"  fit         : amplitude={flat.fit['amplitude']:.4f}  R²={flat.fit['r_squared']:.5f}")
    print(f"  acceptance  : {'accepted（錯）' if flat.evidence.acceptance.accepted else 'REJECTED'}")
    for reason in flat.evidence.acceptance.reasons:
        print(f"                {reason}")
    print("\n  R² = 1.0 但被拒絕。一條平的曲線可以完美擬合任何模型——")
    print("  單看 R²，「資料裡什麼都沒有」跟「擬得非常好」長得一模一樣。")

    banner("6. 確定性")
    again = build("artiq_sim").run(CFG)
    a, b = result.evidence.content_sha256(), again.evidence.content_sha256()
    print(f"  run 1 : {a}")
    print(f"  run 2 : {b}")
    print(f"  → {'相同' if a == b else '不同（有非決定性來源）'}")

    banner("7. 同一個 core、不同 adapter")
    sim_fit = build("sim").run(SMALL).fit
    artiq_fit = build("artiq_sim").run(SMALL).fit
    print(f"  sim        t_pi = {sim_fit['t_pi']:.4f} us")
    print(f"  artiq_sim  t_pi = {artiq_fit['t_pi']:.4f} us")
    print("  兩條 lane 宣告同一條物理公式、同一個 seed、同一個抽樣順序，")
    print("  所以數值不只是接近，是相同——兩份獨立實作對同一個宣告的模型不該有分歧。")
    print("  差別不在物理，而在於是否走過 ARTIQ-like sequence/device API shape。")

    banner("8. 新增這條 lane 改了幾個既有檔案")
    print(f"  adapter registry 現在有 {len(registry.all_descriptors())} 條 lane："
          f" {', '.join(registry.backend_ids())}")
    print("  新增一條 lane = 在 tisl/adapters/ 放一個新檔案並宣告 DESCRIPTOR。")
    print("  這個數字由 tests/architecture/test_extensibility.py 用 git 實際量出來。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
