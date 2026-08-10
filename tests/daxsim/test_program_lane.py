"""``artiq_program`` lane 的 bundled clean-room ARTIQ-like 相容測試。

它以 vanilla Python、零 vendor runtime 相依重播編譯排程；它 does not run
the ARTIQ compiler。edge-counter readout 是 deterministic constant-rate photon
source，不構成硬體或 vendor runtime 驗證。
"""


import pytest

from tisl import registry
from tisl.analysis import get as get_fitter
from tisl.compiler import compile_qasm
from tisl.compiler.modalities.microwave_nearfield import REF_RABI_KHZ
from tisl.compiler.profiles import magic_reference
from tisl.contracts import RunConfig, RunId, ScanAxis, TerminalState
from tisl.core import Pipeline
from tisl.core.faults import Fault, FaultKind
from tisl.kernels import harness
from tisl.kernels.contract import READOUT_EDGE_COUNTER

pytestmark = pytest.mark.daxsim

CIRCUIT_QASM = "qubit[2] q;\nrx(pi) q[0];\ncx q[0], q[1];\nmeasure q[0];\nmeasure q[1];\n"


@pytest.fixture(autouse=True)
def require_dax_sim():
    try:
        harness.require_dax_sim()
    except harness.DaxSimUnavailable as exc:
        pytest.skip(str(exc))


def make_config(axes=None, profile="magic", shots=60, **overrides) -> RunConfig:
    base = dict(
        profile_id="bell", adapter="artiq_program",
        axes=axes or (ScanAxis("op:0", "duration_us", 0.0, 12.0, 9),),
        shots=shots, qubits=(0, 1), seed=20260806, analysis="rabi", label="prog",
        extras={"qasm": CIRCUIT_QASM, "profile": profile},
    )
    base.update(overrides)
    return RunConfig(**base)


def collect(cfg: RunConfig, **adapter_kwargs) -> list:
    points: list = []
    registry.get("artiq_program", **adapter_kwargs).execute(
        cfg, RunId.mint("x", now="20260806-000000"),
        lambda point: (points.append(point), True)[1],
    )
    return points


# --- 端到端 -----------------------------------------------------------------

@pytest.mark.parametrize("profile", ["magic", "raman"])
def test_a_compiled_circuit_runs_on_the_generic_kernel(profile):
    """kernel 不知道自己在跑什麼電路——這正是「有編譯器」的意思。"""
    points = collect(make_config(profile=profile))
    assert len(points) == 9
    assert all(sum(p.counts) == p.shots for p in points)
    assert all(p.readout_qubits == (0, 1) for p in points)
    assert all(len(p.per_qubit_counts) == 2 for p in points)
    assert all(
        dark + bright == point.shots
        for point in points
        for dark, bright in point.per_qubit_counts
    )
    assert all(
        point.per_qubit_counts[0] == point.per_qubit_counts[1]
        for point in points
    ), "Bell-circuit q0/q1 marginals must agree"


def test_the_scan_recovers_the_profiles_own_rabi_frequency():
    """掃第一個脈衝的長度 → 電路輸出振盪，週期由 profile 的 Ω₁ 決定。

    參考值 Ω₁/2π = 94.8 kHz（PRX 15, 021079），所以半週期 ≈ 5.27 μs。
    這條測試斷言的是**編譯鏈自洽**，不是任何物理量的真值。
    """
    points = collect(make_config(shots=400, axes=(ScanAxis("op:0", "duration_us", 0.0, 12.0, 25),)))
    fit = get_fitter("rabi")([p.x for p in points], [p.y for p in points])
    expected_t_pi_us = 1.0 / (2.0 * REF_RABI_KHZ * 1e3) * 1e6
    assert fit["r_squared"] > 0.95
    assert fit["t_pi"] == pytest.approx(expected_t_pi_us, rel=0.05)


def test_the_two_modalities_agree_on_the_logical_result():
    """同一個電路、兩種硬體機制，邏輯結果必須一樣。

    這是編譯器該保證的事：物理實作換掉，電路的意義不變。
    """
    magic = collect(make_config(shots=400, axes=(ScanAxis("op:0", "duration_us", 0.0, 12.0, 5),)))
    raman = collect(make_config(shots=400, profile="raman",
                                axes=(ScanAxis("op:0", "duration_us", 0.0, 4.2 * 2, 5),)))
    # x 軸的單位不同（兩台機器的 π 時間不同），比的是形狀的端點：
    # 兩者都從 |00> 開始、在半週期處達到最大。
    assert magic[0].y == pytest.approx(0.0, abs=0.02)
    assert raman[0].y == pytest.approx(0.0, abs=0.02)
    assert max(p.y for p in magic) > 0.9
    assert max(p.y for p in raman) > 0.9


def test_an_n_dimensional_scan_runs_through_the_unchanged_pipeline():
    axes = (ScanAxis("op:0", "duration_us", 0.0, 10.0, 4),
            ScanAxis("gate:xxphase", "pm_depth", 0.5, 1.0, 3))
    result = Pipeline(
        registry.get("artiq_program"), now=lambda: "20260806-120000",
        analyzer=lambda _xs, ys: {"mean_probability": sum(ys) / len(ys)},
        analysis_version="1.0.0", source_commit="test",
        analyzer_supports_nd=True,
    ).run(make_config(axes=axes, shots=40, analysis="snapshot"))
    assert result.terminal_state is TerminalState.COMPLETED
    assert result.completed_points == 12


# --- kernel 真正量到的東西 ---------------------------------------------------

def test_the_kernel_walks_the_timeline_the_compiler_declared():
    """編譯器與執行器之間唯一的閉環。

    它抓得到的是：少走一個 op、單位寫錯、長度算錯。它抓**不到**起點錯誤——
    起點是餵給 kernel 的輸入，不是它自己算出來的。
    """
    from tisl.kernels.program_contract import DS_SEQUENCE_SPAN_MU
    from tisl.kernels.harness import sim_env
    from tisl.kernels.schedule_runner import ScheduleRunner

    schedule = compile_qasm(CIRCUIT_QASM, magic_reference())
    adapter = registry.get("artiq_program")
    cfg = make_config(shots=2)

    with sim_env(ScheduleRunner) as env:
        adapter._publish(env, schedule, cfg)
        env.prepare()
        env.run()
        span_mu = int(env.get_dataset(DS_SEQUENCE_SPAN_MU))

    assert span_mu == pytest.approx(round(schedule.duration_us * 1000.0), abs=2 * len(schedule.ops))


def test_a_schedule_that_does_not_match_what_ran_is_refused(monkeypatch):
    """時間軸比對必須真的接在逐點迴圈上，不是一個沒人呼叫的純函式。"""
    from tisl.adapters import artiq_program as lane

    monkeypatch.setattr(lane, "SPAN_TOLERANCE_MU_PER_OP", -1)
    with pytest.raises(Fault) as excinfo:
        collect(make_config(axes=(ScanAxis("op:0", "duration_us", 1.0, 2.0, 2),)))
    assert excinfo.value.kind is FaultKind.COMPILER_MISMATCH
    assert not excinfo.value.retryable


def test_an_empty_schedule_is_refused_by_the_kernel():
    """安靜跑完一個空序列，看起來和跑完一個真的序列一模一樣。"""
    from tisl.kernels.harness import sim_env
    from tisl.kernels.program_contract import DS_N_OPS
    from tisl.kernels.schedule_runner import ScheduleRunner

    with sim_env(ScheduleRunner) as env:
        env.set_dataset(DS_N_OPS, 0, broadcast=True)
        with pytest.raises(ValueError, match="no schedule was published"):
            env.prepare()


# --- fail-closed 的設定路徑 ---------------------------------------------------

def test_a_run_without_a_circuit_is_refused():
    with pytest.raises(Fault) as excinfo:
        collect(make_config(extras={"profile": "magic"}))
    assert excinfo.value.kind is FaultKind.CONFIG


def test_nested_sequence_cannot_smuggle_an_undeclared_program():
    hidden = {
        "qasm": CIRCUIT_QASM,
        "qubits": [0, 1],
        "blocks": [],
    }
    with pytest.raises(Fault, match="formally bound QASM") as excinfo:
        collect(make_config(extras={"profile": "magic", "sequence": hidden}))
    assert excinfo.value.kind is FaultKind.CONFIG


def test_sequence_qasm_cannot_override_the_formally_bound_program():
    conflicting = {
        "qasm": "qubit[1] q; measure q[0];",
        "qubits": [0, 1],
        "blocks": [],
    }
    with pytest.raises(Fault, match="second program source") as excinfo:
        collect(make_config(extras={
            "qasm": CIRCUIT_QASM,
            "profile": "magic",
            "sequence": conflicting,
        }))
    assert excinfo.value.kind is FaultKind.CONFIG


def test_sequence_cannot_omit_the_formally_bound_qasm_gate_block():
    sequence = {
        "qubits": [0, 1],
        "blocks": [{"block_id": "detection", "instance_id": "detection"}],
    }
    with pytest.raises(Fault, match="exactly one enabled gate_operation") as excinfo:
        collect(
            make_config(
                extras={
                    "qasm": CIRCUIT_QASM,
                    "profile": "magic",
                    "sequence": sequence,
                }
            )
        )
    assert excinfo.value.kind is FaultKind.CONFIG


def test_sequence_cannot_redirect_qasm_measurement_to_another_qubit():
    qasm = "qubit[2] q; x q[0]; measure q[0];"
    cfg = RunConfig(
        profile_id="measurement-identity",
        adapter="artiq_program",
        axes=(),
        shots=20,
        qubits=(0, 1),
        seed=9,
        analysis="snapshot",
        label="measurement-identity",
        extras={
            "qasm": qasm,
            "profile": "magic",
            "control_program_kind": "qasm",
            "sequence": {
                "blocks": (
                    [
                        {"block_id": "gate_operation", "instance_id": "gate"},
                        {"block_id": "detection", "instance_id": "detection"},
                    ]
                ),
                "qubits": [1],
            },
        },
    )
    with pytest.raises(Fault, match="exactly equal.*measured qubits") as excinfo:
        collect(cfg)
    assert excinfo.value.kind is FaultKind.CONFIG


def test_qasm_x_gate_changes_the_one_shot_result() -> None:
    def one_shot(qasm: str) -> tuple[int, ...]:
        cfg = RunConfig(
            profile_id="single-qasm-sensitivity",
            adapter="artiq_program",
            axes=(),
            shots=20,
            qubits=(0,),
            seed=9,
            analysis="snapshot",
            label="qasm-sensitivity",
            extras={
                "qasm": qasm,
                "profile": "magic",
                "control_program_kind": "qasm",
            },
        )
        return collect(cfg)[0].counts

    identity = one_shot("qubit[1] q; measure q[0];")
    flipped = one_shot("qubit[1] q; x q[0]; measure q[0];")
    assert identity == (20, 0)
    assert flipped == (0, 20)


def test_a_circuit_that_measures_nothing_is_refused():
    with pytest.raises(Fault) as excinfo:
        collect(make_config(extras={"qasm": "qubit[1] q;\nx q[0];\n", "profile": "magic"}))
    assert excinfo.value.kind is FaultKind.NO_DATA


def test_a_mistyped_scan_axis_is_refused_before_any_point_runs():
    with pytest.raises(Fault) as excinfo:
        collect(make_config(axes=(ScanAxis("gate:rx", "duration_uss", 0.0, 1.0, 3),)))
    assert excinfo.value.kind is FaultKind.CONFIG
    assert "did you mean" in excinfo.value.user_message


def test_an_unknown_profile_names_the_ones_that_exist():
    with pytest.raises(Fault, match="unknown profile") as excinfo:
        collect(make_config(extras={"qasm": CIRCUIT_QASM, "profile": "nonexistent"}))
    assert "available" in excinfo.value.user_message


def test_a_profile_can_be_named_by_its_device_id():
    """介面送的是 ``device_id``（那才是會進證據的東西），不是簡稱。

    這條測試存在，是因為 adapter 原本只認得簡稱，於是每一次從網頁
    提交的執行都被拒絕——而兩份名字對照表就會有兩套行為。
    """
    assert len(collect(make_config(extras={"qasm": CIRCUIT_QASM,
                                           "profile": "magic-reference"}))) == 9


def test_the_full_profile_can_travel_in_the_config_so_the_hash_covers_it():
    """證據要能回答「跑的時候用的是哪一組校正值」，不能只記得一個名字。"""
    cfg = make_config(extras={"qasm": CIRCUIT_QASM, "profile": magic_reference().to_dict()})
    assert len(collect(cfg)) == 9
    # profile 換一個數字 ⇒ 設定 hash 一定不同
    tweaked = magic_reference().to_dict()
    tweaked["globals"]["xx_gate_us"] = 250.0
    other = make_config(extras={"qasm": CIRCUIT_QASM, "profile": tweaked})
    assert cfg.sha256() != other.sha256()


# --- 誠實的陰性結果 -----------------------------------------------------------

def test_the_simulated_counter_readout_is_state_independent():
    single_qasm = "qubit[1] q;\nrx(pi) q[0];\nmeasure q[0];\n"
    points = collect(
        make_config(
            qubits=(0,),
            extras={"qasm": single_qasm, "profile": "magic"},
        ),
        readout_source=READOUT_EDGE_COUNTER,
    )
    assert len({p.y for p in points}) == 1, "a constant-rate source cannot produce a curve"


def test_edge_counter_rejects_multi_qubit_qasm_instead_of_dropping_measurements():
    with pytest.raises(Fault, match="exactly one QASM-measured qubit"):
        collect(make_config(), readout_source=READOUT_EDGE_COUNTER)


def test_the_evidence_names_the_source_of_the_numbers():
    result = Pipeline(
        registry.get("artiq_program"), now=lambda: "20260806-120000",
        analyzer=get_fitter("rabi"), analysis_version="1.0.0", source_commit="test",
    ).run(make_config())
    limits = result.evidence.does_not_prove
    assert any("ideal state-vector simulation" in item for item in limits)
    assert any("does not run the ARTIQ compiler" in item for item in limits)
    # 相位調變被記錄但沒有被合成——MAGIC 閘的本體在這條 lane 上沒有真的被驅動。
    assert any("only records them" in item for item in limits)


def test_determinism_is_byte_exact():
    def run():
        return Pipeline(
            registry.get("artiq_program"), now=lambda: "20260806-120000",
            analyzer=get_fitter("rabi"), analysis_version="1.0.0", source_commit="test",
        ).run(make_config())

    assert run().evidence.content_sha256() == run().evidence.content_sha256()
