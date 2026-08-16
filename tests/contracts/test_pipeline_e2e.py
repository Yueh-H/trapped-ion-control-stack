"""端到端：Demo 1 與 Demo 2 的驗收條件。"""

import json


from tisl import records, registry, scan_store
from tisl.analysis import get as get_fitter
from tisl.contracts import RunConfig, ScanAxis, TerminalState, sha256_of
from tisl.core import Pipeline

NOW = "20260806-142211"


def cfg(**kw) -> RunConfig:
    base = dict(
        profile_id="rabi_time_scan", adapter="sim",
        axes=(ScanAxis("raman", "time", 0.0, 12.0, 25),),
        shots=200, seed=20260806, analysis="rabi", label="e2e",
    )
    base.update(kw)
    return RunConfig(**base)


def pipeline(config: RunConfig, **kw) -> Pipeline:
    return Pipeline(
        registry.get(config.adapter),
        now=lambda: NOW,
        analyzer=get_fitter(config.analysis),
        analysis_version="1.0.0",
        source_commit="0" * 40,
        profile_sha256=sha256_of({"test_profile_id": config.profile_id}),
        **kw,
    )


def test_full_run_produces_evidence_with_a_claim_level():
    c = cfg()
    result = pipeline(c).run(c)
    assert result.terminal_state is TerminalState.COMPLETED
    assert result.completed_points == c.total_points
    assert result.evidence.claim_level.value == "software_simulated"
    assert result.evidence.does_not_prove


def test_simulator_recovers_its_own_ground_truth():
    """R² 高只證明擬合鏈正確——模擬的真值是我們自己設的。"""
    from tisl.adapters.sim import GROUND_TRUTH_T_PI_US

    c = cfg()
    result = pipeline(c).run(c)
    assert result.fit["r_squared"] > 0.98
    assert abs(result.fit["t_pi"] - GROUND_TRUTH_T_PI_US) < 0.3


def test_program_lane_parity_scan_fits_joint_counts_across_all_33_points():
    profile = scan_store.load(scan_store.PARITY_PHASE_SCAN_ID)
    config = RunConfig(
        profile_id=profile["id"],
        adapter=profile["adapter"],
        axes=tuple(ScanAxis.from_dict(axis) for axis in profile["axes"]),
        shots=profile["shots"],
        seed=profile["seed"],
        qubits=tuple(profile["qubits"]),
        analysis=profile["analysis"],
        label="parity-phase-e2e",
        extras={
            "qasm": profile["qasm"],
            "profile": profile["profile"],
            "control_program_kind": "qasm",
        },
    )
    points = []

    result = pipeline(config, on_point=points.append).run(config)

    assert result.terminal_state is TerminalState.COMPLETED
    assert result.completed_points == 33
    assert len(points) == 33
    assert all(point.readout_qubits == (0, 1) for point in points)
    assert all(len(point.counts) == 4 for point in points)
    assert max(point.y for point in points) - min(point.y for point in points) < 0.12
    assert result.fit["amplitude"] > 0.95
    assert result.fit["r_squared"] > 0.98
    assert result.fit["closure_error"] == 0.0
    assert result.fit["displayed_points"] == 33.0
    assert result.fit["fitted_points"] == 32.0
    assert result.evidence.claim_level.value == "software_simulated"


def test_a_simulated_run_is_never_hardware_claim_eligible():
    c = cfg()
    assert pipeline(c).run(c).evidence.hardware_claim_eligible is False


# --- D1 failure injection: cancel_midway -------------------------------------

def test_cancellation_yields_partial_results_and_interrupted_state():
    c = cfg()
    seen: list[int] = []

    def cancel() -> bool:
        return len(seen) >= 5

    p = Pipeline(
        registry.get("sim"), now=lambda: NOW, analyzer=get_fitter("rabi"),
        analysis_version="1.0.0", source_commit="0" * 40,
        on_point=lambda pt: seen.append(pt.index), cancel=cancel,
    )
    result = p.run(c)
    assert result.terminal_state is TerminalState.INTERRUPTED
    assert result.is_partial
    assert 0 < result.completed_points < c.total_points
    assert result.evidence.terminal_state == "interrupted"


def test_lifecycle_always_reaches_a_terminal_state_even_on_failure():
    from tisl.adapters.fake_hardware import FakeHardwareAdapter

    events = []
    p = Pipeline(
        FakeHardwareAdapter(inject="missing_device"), now=lambda: NOW,
        analyzer=get_fitter("rabi"), analysis_version="1.0.0", source_commit="0" * 40,
        on_event=events.append,
    )
    result = p.run(cfg(adapter="fake_hardware"))
    assert result.terminal_state is TerminalState.FAILED
    assert events[-1].is_terminal, "finally 區塊必須留下終點事件"


def test_adapter_emitting_a_foreign_run_id_is_a_loud_failure():
    """靜默接受別人的資料，比大聲失敗糟糕得多。"""
    from tisl.contracts import LivePoint, RunId

    class BadAdapter:
        name = "bad"

        @property
        def capability(self):
            return registry.all_descriptors()["sim"].capability

        def execute(self, config, run_id, sink):
            sink(LivePoint(run_id=RunId("20260806-000000-other-ffff"), index=0,
                           x=0.0, y=0.5, shots=10, counts=(5, 5)))

    p = Pipeline(BadAdapter(), now=lambda: NOW, analyzer=get_fitter("rabi"),
                 analysis_version="1.0.0", source_commit="0" * 40)
    result = p.run(cfg())
    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == 0


# --- D2 / D10: 可重現與可溯源 -------------------------------------------------

def test_same_seed_produces_identical_evidence(tmp_path):
    c = cfg()
    a = pipeline(c).run(c)
    b = pipeline(c).run(c)
    assert a.run_id != b.run_id
    assert a.evidence.content_sha256() == b.evidence.content_sha256()


def test_different_seed_produces_different_evidence():
    a = pipeline(cfg(seed=1)).run(cfg(seed=1))
    b = pipeline(cfg(seed=2)).run(cfg(seed=2))
    assert a.evidence.content_sha256() != b.evidence.content_sha256()


def test_recorded_run_is_fully_traceable(tmp_path):
    c = cfg()
    p = Pipeline(
        registry.get("sim"), now=lambda: NOW, analyzer=get_fitter("rabi"),
        analysis_version="1.0.0", source_commit="0" * 40,
        profile_sha256=sha256_of({"test_profile_id": c.profile_id}),
        raw_writer=records.raw_writer(tmp_path),
    )
    result = p.run(c)
    path = records.save(c, result, tmp_path)
    payload = records.load(path)
    links = records.trace(payload)
    assert records.missing_links(links) == []


def test_record_round_trip_preserves_the_config(tmp_path):
    c = cfg()
    result = pipeline(c).run(c)
    path = records.save(c, result, tmp_path)
    assert records.config_from_record(records.load(path)) == c


def test_raw_data_artifact_uses_a_relative_path(tmp_path):
    """絕對路徑會洩漏開發機的目錄結構，而且換機器就失效。"""
    c = cfg()
    p = Pipeline(
        registry.get("sim"), now=lambda: NOW, analyzer=get_fitter("rabi"),
        analysis_version="1.0.0", source_commit="0" * 40,
        profile_sha256=sha256_of({"test_profile_id": c.profile_id}),
        raw_writer=records.raw_writer(tmp_path),
    )
    artifact = p.run(c).evidence.raw_data
    assert artifact is not None
    assert "/" not in artifact.path and not artifact.path.startswith(str(tmp_path))


def test_evidence_json_is_serialisable():
    c = cfg()
    payload = pipeline(c).run(c).evidence.to_dict()
    json.dumps(payload)  # 不能拋
    assert payload["schema"] == "tisl.evidence/v1"
    assert payload["hardware_claim_eligible"] is False
    assert payload["does_not_prove"]
