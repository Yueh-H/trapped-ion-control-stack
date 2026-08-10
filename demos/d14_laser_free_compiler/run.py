"""Demo 14 — 同一個電路，兩種物理機制：雷射 Raman vs laser-free MAGIC。

    python demos/d14_laser_free_compiler/run.py

全部段落都使用 vendor-neutral clean-room runtime，不 import ARTIQ/DAX。
``artiq_program`` 舊 lane 名只為 migration compatibility 保留。

它回答的問題：一個控制平台要怎樣才算「換得了物理實作」？
答案不是「有一個 backend 參數」，是**編譯器的骨架不知道任何物理**，
而閘怎麼被驅動完全由一個插件決定。這裡用兩個插件證明它：

* ``raman_laser`` —— 雙光子 Raman，空間定址，MS 雙色邊帶
* ``microwave_nearfield`` —— MAGIC，頻率定址，相位調變連續驅動

MAGIC-inspired 那一邊的參數取自公開文獻 Phys. Rev. X 15, 021079 (2025) /
arXiv:2403.04730。**那些是文獻參考值，本平台一個都沒量過**，也不代表
與任何 vendor-private protocol 相容——這件事會出現在每一份證據裡。
"""

from __future__ import annotations

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from tisl import registry  # noqa: E402
from tisl.analysis import get as get_fitter  # noqa: E402
from tisl.compiler import compile_qasm, modality_ids  # noqa: E402
from tisl.compiler.core import reconstruct_program  # noqa: E402
from tisl.compiler.modalities.microwave_nearfield import REF_RABI_KHZ  # noqa: E402
from tisl.compiler.profiles import magic_reference, raman_reference  # noqa: E402
from tisl.compiler.scan import grid  # noqa: E402
from tisl.contracts import RunConfig, ScanAxis, TerminalState  # noqa: E402
from tisl.contracts.circuit import XXPHASE, parse_qasm  # noqa: E402
from tisl.contracts.schedule import addresses  # noqa: E402
from tisl.core import Pipeline  # noqa: E402
from tisl.kernels import harness  # noqa: E402
from tisl.simulation import sample_counts, simulate  # noqa: E402

CIRCUIT = """
OPENQASM 3.0;
qubit[2] q;
bit[2] c;
rx(pi) q[0];
cx q[0], q[1];
measure q[0];
measure q[1];
"""


def banner(text: str) -> None:
    print(f"\n\033[1m{text}\033[0m\n" + "-" * len(text))


def main() -> int:
    magic, raman = magic_reference(), raman_reference()

    banner("1. 一份 QASM，兩台機器")
    print(f"  modality 插件 : {modality_ids()}")
    for profile in (magic, raman):
        print(f"  {profile.device_id:18s} modality={profile.modality:20s} "
              f"addressing={profile.addressing:9s} laser_free={profile.laser_free_scope}")

    schedules = {p.device_id: compile_qasm(CIRCUIT, p) for p in (magic, raman)}

    banner("2. 編譯結果：差別在哪裡")
    for device_id, schedule in schedules.items():
        xx = [schedule.ops[i] for i in schedule.ops_for_kind(XXPHASE)]
        drive = sorted({op.channel for op in schedule.ops if op.channel != "detection"})
        print(f"  {device_id}")
        print(f"    脈衝數      : {len(schedule.ops)}   總長 {schedule.duration_us:.1f} us")
        print(f"    驅動通道    : {drive}")
        print(f"    XX 閘       : {len(xx)} 個脈衝 —— "
              + ("一顆離子一道相位調變場" if len(xx) == 2 else "一顆離子兩個邊帶 tone"))
        if xx and xx[0].pm_freq_mhz:
            print(f"      相位調變  : f={xx[0].pm_freq_mhz * 1000:.1f} kHz  深度={xx[0].pm_depth:.2f}"
                  f"  失諧={xx[0].detuning_mhz * 1000:+.2f} kHz")
        else:
            print(f"      雙色邊帶  : 失諧 {sorted({round(o.detuning_mhz * 1000, 1) for o in xx})} kHz")

    banner("3. 定址：頻率 vs 空間")
    magic_sched = schedules["magic-reference"]
    tones = sorted({op.freq_mhz for op in magic_sched.ops if op.channel == "mw_drive"})
    print(f"  MAGIC : 一根天線（mw_drive），離子靠 tone 分開 → {tones} MHz")
    print("          19.09 T/m 的梯度讓相鄰離子共振差 4.342 MHz")
    print(f"  Raman : 每顆離子一條光路 → {[c for c in schedules['raman-reference'].channels()]}")
    print("  這不是同一件事的兩個參數：一個是「把頻率調到共振」，一個是「把光束打到位置」。")

    banner("4. laser-free 的界線（跟著編譯產物走，不是寫在報告開頭）")
    for note in magic_sched.notes:
        print(f"  - {note}")

    banner("5. 編譯器是可檢查的：編出去再推回來")
    original = parse_qasm(CIRCUIT).lower()
    for profile in (magic, raman):
        rebuilt = reconstruct_program(schedules[profile.device_id], profile)
        same = all(a.kind == b.kind and abs(a.angle - b.angle) < 1e-9
                   for a, b in zip(original.ops, rebuilt.ops))
        print(f"  {profile.device_id:18s} 往返 {'一致' if same else '不一致（編譯器有錯）'}"
              f"  （{len(original.ops)} 個原生原語）")
    state = simulate(reconstruct_program(magic_sched, magic))
    counts = sample_counts(state, magic_sched.readout_qubits, 1000, random.Random(1))
    print(f"  理想模擬 |00>,|01>,|10>,|11> = {counts}")
    print("  rx(pi) 之後接 CNOT ⇒ |11>。把 rx 換成 h 才是 Bell 態——")
    bell = simulate(parse_qasm(CIRCUIT.replace("rx(pi)", "h")).lower())
    print(f"  h + CNOT 的機率分佈 = {[round(p, 3) for p in bell.probabilities()]}")
    print("  兩者都是模擬，不是量測。")

    banner("6. Arbitrary scan：軸直接定址編譯產物")
    known = addresses(magic_sched)
    print(f"  這份排程上有 {len(known)} 個可掃描位址，例如：")
    for example in ("global.xx_gate_us", "qubit:1.freq_offset_mhz",
                    "op:0.duration_us", "gate:xxphase.pm_depth"):
        print(f"    {example:28s} {'✓' if example in known else '✗'}")
    print("  打錯的位址在第一個點之前就被拒絕——不會靜默掃了一個不存在的東西，")
    print("  然後得到一條完美的平線。")

    if not harness.available():
        banner("7. Clean-room compatibility runner（不可用）")
        print("  Bundled reference runtime should run on vanilla Python.")
        try:
            harness.require_dax_sim()
        except harness.DaxSimUnavailable as exc:
            print(f"\n  {exc}")
        return 1

    banner("7. Clean-room ARTIQ-like schedule runner")
    axis = ScanAxis("op:0", "duration_us", 0.0, 12.0, 21)
    cfg = RunConfig(
        profile_id="bell_rabi", adapter="artiq_program", axes=(axis,),
        shots=300, qubits=(0, 1), seed=20260806, analysis="rabi", label="demo14",
        extras={"qasm": CIRCUIT, "profile": magic.to_dict()},
    )
    result = Pipeline(
        registry.get("artiq_program"), now=lambda: "20260806-120000",
        analyzer=get_fitter("rabi"), analysis_version="1.0.0", source_commit="demo",
    ).run(cfg)
    expected_us = 1.0 / (2.0 * REF_RABI_KHZ * 1e3) * 1e6
    print("  runner      : tisl.kernels.schedule_runner.ScheduleRunner（不知道自己在跑什麼電路）")
    print("  boundary    : API-shape compatibility；不是 ARTIQ compiler/binary/gateware compatibility")
    print(f"  terminal    : {result.terminal_state.value}  ({result.completed_points}/{result.total_points} 點)")
    if result.terminal_state is not TerminalState.COMPLETED:
        reasons = result.evidence.acceptance.reasons if result.evidence.acceptance else ()
        print(f"  failure     : {reasons[0] if reasons else 'run produced no fit'}")
        return 1
    print(f"  fit         : t_pi={result.fit['t_pi']:.4f} us   R²={result.fit['r_squared']:.5f}")
    print(f"  profile 的 Ω₁/2π = {REF_RABI_KHZ} kHz ⇒ 半週期 {expected_us:.4f} us")
    print("  → 編譯鏈自洽（這不是物理量的真值，真值是我們從 profile 餵進去的）")
    print(f"  claim level : {result.evidence.claim_level.value}")

    banner("8. 這條 lane 不能證明什麼")
    for item in result.evidence.does_not_prove:
        print(f"  - {item}")

    banner("9. 2 維掃描")
    axes = (ScanAxis("op:0", "duration_us", 0.0, 10.0, 5),
            ScanAxis("gate:xxphase", "pm_depth", 0.5, 1.0, 3))
    two_d = Pipeline(
        registry.get("artiq_program"), now=lambda: "20260806-120000",
        analyzer=get_fitter("snapshot"), analysis_version="1.0.0", source_commit="demo",
        analyzer_supports_nd=True,
    ).run(RunConfig(profile_id="2d", adapter="artiq_program", axes=axes, shots=60,
                    qubits=(0, 1), seed=1, analysis="snapshot", label="demo14-2d",
                    extras={"qasm": CIRCUIT, "profile": "magic"}))
    expected_points = len(grid(axes))
    print(f"  軸 1 : {axes[0].block}.{axes[0].param}   （脈衝長度）")
    print(f"  軸 2 : {axes[1].block}.{axes[1].param}   （MAGIC 閘的調變深度 Ω₂/Ω₁）")
    print(f"  terminal : {two_d.terminal_state.value}")
    print(f"  點數 : {two_d.completed_points} = {expected_points}，順序與其他 lane 的 product 一致")
    if (
        two_d.terminal_state is not TerminalState.COMPLETED
        or two_d.completed_points != expected_points
    ):
        reasons = two_d.evidence.acceptance.reasons if two_d.evidence.acceptance else ()
        print(f"  failure : {reasons[0] if reasons else '2-D scan did not complete'}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
