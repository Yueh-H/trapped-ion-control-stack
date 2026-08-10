"""Canonical software-simulation adapter and its compatibility seam."""

from dataclasses import asdict
import json
from pathlib import Path
import threading

import pytest

from tisl import registry
from tisl.adapters.reference_awg import (
    AMPLITUDE_ADDRESS,
    FREQUENCY_ADDRESS,
    PARAMETER_LIMITS,
    REFERENCE_CAPABILITY,
    ReferenceAwgAdapter,
)
from tisl.adapters.sim import DESCRIPTOR, SimAdapter
from tisl.adapters.software_sim import (
    GROUND_TRUTH_T_PI_US,
    READOUT_FIDELITY,
    SOFTWARE_SIM_CAPABILITY,
    SoftwareSimulationAdapter,
)
from tisl.contracts import ClaimLevel, RunConfig, RunId, ScanAxis, TerminalState
from tisl.core import Pipeline
from tisl.kernels.contract import MODEL_READOUT_FIDELITY, MODEL_T_PI_US
from tisl.registry import RegistryError
from tisl.service import RunCapacityError, RunManager


ROOT = Path(__file__).resolve().parents[2]


def _fixed_config(*, adapter: str = "sim") -> RunConfig:
    return RunConfig(
        profile_id="fixed-seed",
        adapter=adapter,
        axes=(ScanAxis("raman", "time", 0.0, 4.0, 3),),
        shots=20,
        qubits=(0, 1),
        seed=17,
        analysis="linear",
        label="fixed",
    )


def _payload(
    adapter: SoftwareSimulationAdapter,
    cfg: RunConfig | None = None,
) -> list[dict[str, object]]:
    points = []
    adapter.execute(
        cfg or _fixed_config(adapter=adapter.name),
        RunId.mint(
            "fixed",
            now="20260808-000000",
            entropy="cafe" * 6,
        ),
        lambda point: points.append(point) or True,
    )
    return [asdict(point) for point in points]


def _awg_config(
    *,
    axes: tuple[ScanAxis, ...],
    shots: int = 20,
    extras: dict[str, object] | None = None,
) -> RunConfig:
    return RunConfig(
        profile_id="synthetic-awg",
        adapter="reference_awg",
        axes=axes,
        shots=shots,
        qubits=(0,),
        seed=17,
        analysis="snapshot",
        label="synthetic-awg",
        extras=extras or {},
    )


def test_legacy_sim_adapter_is_the_canonical_class() -> None:
    assert SimAdapter is SoftwareSimulationAdapter


def test_registry_has_one_sim_descriptor_and_uses_the_canonical_class() -> None:
    descriptors = registry.all_descriptors(refresh=True)
    assert [backend_id for backend_id in descriptors if backend_id == "sim"] == ["sim"]
    assert descriptors["sim"] is DESCRIPTOR
    assert descriptors["sim"].make is SoftwareSimulationAdapter
    assert type(registry.get("sim")) is SoftwareSimulationAdapter


def test_descriptor_and_adapter_share_one_capability_object() -> None:
    adapter = SoftwareSimulationAdapter()
    assert adapter.capability is SOFTWARE_SIM_CAPABILITY
    assert DESCRIPTOR.capability is SOFTWARE_SIM_CAPABILITY


def test_fixed_seed_payload_is_stable_through_direct_and_registry_paths() -> None:
    direct = _payload(SoftwareSimulationAdapter())
    discovered = _payload(registry.get("sim"))

    assert direct == discovered
    assert [point["counts"] for point in direct] == [
        (20, 0, 0, 0),
        (3, 11, 6, 0),
        (0, 0, 0, 20),
    ]
    assert [point["per_qubit_counts"] for point in direct] == [
        ((20, 0), (20, 0)),
        ((9, 11), (14, 6)),
        ((0, 20), (0, 20)),
    ]


def test_reference_awg_uses_the_canonical_simulation_executor() -> None:
    adapter = registry.get("reference_awg")
    assert type(adapter) is ReferenceAwgAdapter
    assert isinstance(adapter, SoftwareSimulationAdapter)
    assert adapter.capability.adapter == "reference_awg"

    payload = _payload(
        adapter,
        _awg_config(
            axes=(ScanAxis("logical:awg", "amplitude", 0.0, 1.0, 3),),
        ),
    )
    assert len(payload) == 3
    assert all(sum(point["counts"]) == point["shots"] for point in payload)


@pytest.mark.parametrize("adapter_id", ["reference_awg", "artiq_sim", "artiq_program"])
def test_stateful_bundled_adapters_declare_single_run_capacity(
    adapter_id: str,
) -> None:
    assert registry.plugin_descriptor(adapter_id).limits == {
        "max_concurrent_runs": 1,
    }


def test_reference_awg_rejects_a_second_run_before_shared_state_execution(
    monkeypatch,
) -> None:
    original_execute = ReferenceAwgAdapter.execute
    first_execute_entered = threading.Event()
    allow_first_to_finish = threading.Event()
    execute_calls: list[str] = []

    def blocking_execute(self, cfg, run_id, sink) -> None:
        execute_calls.append(str(run_id))
        first_execute_entered.set()
        if not allow_first_to_finish.wait(timeout=5.0):
            raise RuntimeError("test did not release the first reference_awg run")
        original_execute(self, cfg, run_id, sink)

    monkeypatch.setattr(ReferenceAwgAdapter, "execute", blocking_execute)
    descriptor = registry.plugin_descriptor("reference_awg")
    assert descriptor.limits == {"max_concurrent_runs": 1}

    manager = RunManager(source_commit="reference-awg-concurrency-test")
    cfg = _awg_config(
        axes=(ScanAxis("logical:awg", "amplitude", 0.0, 1.0, 2),),
    )
    first = manager.submit(cfg, now="20260810-010000")
    try:
        assert first_execute_entered.wait(timeout=5.0)

        with pytest.raises(RunCapacityError, match="concurrent-run capacity"):
            manager.submit(cfg, now="20260810-010001")
        assert len(execute_calls) == 1

        unrelated = manager.submit(
            _fixed_config(adapter="sim"),
            now="20260810-010002",
            blocking=True,
        )
        assert unrelated.result is not None
        assert unrelated.result.terminal_state is TerminalState.COMPLETED
        assert len(execute_calls) == 1
    finally:
        allow_first_to_finish.set()
        assert first.thread is not None
        first.thread.join(timeout=5.0)

    assert not first.thread.is_alive()
    assert first.result is not None
    assert first.result.terminal_state is TerminalState.COMPLETED


def test_reference_awg_manifest_and_runtime_bindings_match_exactly() -> None:
    manifest = json.loads(
        (ROOT / "examples" / "backend_manifests" / "awg.json").read_text(
            encoding="utf-8"
        )
    )
    sweep = manifest["sweep_binding"]
    manifest_limits = {
        binding["tisl_address"]: (binding["minimum"], binding["maximum"])
        for binding in sweep["bindings"]
    }

    assert manifest_limits == PARAMETER_LIMITS
    assert sweep["minimum_dimensions"] == REFERENCE_CAPABILITY.min_dimensions
    assert sweep["maximum_dimensions"] == REFERENCE_CAPABILITY.max_dimensions
    assert sweep["supports_explicit_axes"] is REFERENCE_CAPABILITY.supports_explicit_axes
    assert sweep["unknown_address_policy"] == "reject_before_first_point"
    assert manifest["program_binding"]["accepted_control_program_kinds"] == list(
        REFERENCE_CAPABILITY.accepted_program_kinds
    )


def test_reference_awg_dispatches_each_coordinate_and_output_reflects_state() -> None:
    class RecordingReferenceAwgAdapter(ReferenceAwgAdapter):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, float]] = []

        def set_parameter(self, address: str, value: float) -> None:
            self.calls.append((address, value))
            super().set_parameter(address, value)

    adapter = RecordingReferenceAwgAdapter()
    cfg = _awg_config(
        axes=(
            ScanAxis.from_values(
                "logical:awg",
                "frequency_hz",
                (0.0, 10_000_000_000.0),
            ),
            ScanAxis.from_values("logical:awg", "amplitude", (0.0, 1.0)),
        ),
        shots=1_000,
    )

    payload = _payload(adapter, cfg)

    assert adapter.calls == [
        (FREQUENCY_ADDRESS, 0.0),
        (AMPLITUDE_ADDRESS, 0.0),
        (FREQUENCY_ADDRESS, 0.0),
        (AMPLITUDE_ADDRESS, 1.0),
        (FREQUENCY_ADDRESS, 10_000_000_000.0),
        (AMPLITUDE_ADDRESS, 0.0),
        (FREQUENCY_ADDRESS, 10_000_000_000.0),
        (AMPLITUDE_ADDRESS, 1.0),
    ]
    assert [point["coordinates"] for point in payload] == [
        (0.0, 0.0),
        (0.0, 1.0),
        (10_000_000_000.0, 0.0),
        (10_000_000_000.0, 1.0),
    ]
    assert payload[0]["y"] < payload[-1]["y"]
    assert adapter.parameter_state == {
        FREQUENCY_ADDRESS: 10_000_000_000.0,
        AMPLITUDE_ADDRESS: 1.0,
    }


def test_reference_awg_pipeline_evidence_binds_the_exact_synthetic_scan() -> None:
    points = []
    cfg = _awg_config(
        axes=(
            ScanAxis.from_values("logical:awg", "amplitude", (0.0, 0.5, 1.0)),
        ),
        shots=100,
    )

    result = Pipeline(
        ReferenceAwgAdapter(),
        now=lambda: "20260808-000000",
        analyzer=lambda _xs, _ys: {"r_squared": 1.0},
        analysis_version="synthetic-awg-v1",
        source_commit="synthetic-test-commit",
        on_point=points.append,
    ).run(cfg)

    assert result.terminal_state is TerminalState.COMPLETED
    assert [point.coordinates for point in points] == [(0.0,), (0.5,), (1.0,)]
    assert result.evidence.provenance.effective_config_sha256 == cfg.sha256()
    assert result.evidence.lane.adapter == "reference_awg"
    assert result.evidence.claim_level is ClaimLevel.SOFTWARE_SIMULATED
    assert result.evidence.synthetic is True
    assert result.evidence.hardware_claim_eligible is False
    assert (
        "This reference adapter does not prove AWG transport, timing, or electrical behavior."
        in result.evidence.does_not_prove
    )


@pytest.mark.parametrize(
    "axes",
    [
        (ScanAxis("logical:awg", "unknown", 0.0, 1.0, 2),),
        (
            ScanAxis(
                "logical:awg",
                "frequency_hz",
                0.0,
                10_000_000_001.0,
                2,
            ),
        ),
        (ScanAxis("logical:awg", "amplitude", -0.1, 1.0, 2),),
        (
            ScanAxis("logical:awg", "amplitude", 0.0, 1.0, 2),
            ScanAxis("logical:awg", "amplitude", 0.0, 0.5, 2),
        ),
    ],
)
def test_reference_awg_rejects_invalid_scan_before_dispatch_or_point(
    axes: tuple[ScanAxis, ...],
) -> None:
    class RecordingReferenceAwgAdapter(ReferenceAwgAdapter):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, float]] = []

        def set_parameter(self, address: str, value: float) -> None:
            self.calls.append((address, value))
            super().set_parameter(address, value)

    adapter = RecordingReferenceAwgAdapter()
    emitted = []

    with pytest.raises(RegistryError):
        adapter.execute(
            _awg_config(axes=axes),
            RunId.mint("invalid-awg", now="20260808-000000", entropy="beef" * 6),
            lambda point: emitted.append(point) or True,
        )

    assert adapter.calls == []
    assert emitted == []
    assert adapter.parameter_state == {
        FREQUENCY_ADDRESS: 0.0,
        AMPLITUDE_ADDRESS: 0.0,
    }


def test_reference_awg_set_parameter_accepts_only_exact_logical_addresses() -> None:
    adapter = ReferenceAwgAdapter()

    adapter.set_parameter(FREQUENCY_ADDRESS, 1_000_000.0)
    adapter.set_parameter(AMPLITUDE_ADDRESS, 0.25)
    assert adapter.parameter_state == {
        FREQUENCY_ADDRESS: 1_000_000.0,
        AMPLITUDE_ADDRESS: 0.25,
    }

    for alias in ("frequency_hz", "awg.frequency_hz", "logical:awg.frequency"):
        with pytest.raises(RegistryError):
            adapter.set_parameter(alias, 1.0)
    with pytest.raises(ValueError):
        adapter.set_parameter(FREQUENCY_ADDRESS, float("nan"))
    with pytest.raises(ValueError):
        adapter.set_parameter(AMPLITUDE_ADDRESS, 1.01)


@pytest.mark.parametrize(
    "extras",
    [
        {"experiment_model": "rabi"},
        {"model_parameters": {"t_pi_us": 1.0}},
    ],
)
def test_reference_awg_rejects_shared_model_override_before_first_point(
    extras: dict[str, object],
) -> None:
    adapter = ReferenceAwgAdapter()
    emitted = []

    with pytest.raises(RegistryError, match="simulation-model extras"):
        adapter.execute(
            _awg_config(
                axes=(ScanAxis("logical:awg", "amplitude", 0.0, 1.0, 2),),
                extras=extras,
            ),
            RunId.mint("model-bypass", now="20260808-000000", entropy="fade" * 6),
            lambda point: emitted.append(point) or True,
        )

    assert emitted == []
    assert adapter.parameter_state == {
        FREQUENCY_ADDRESS: 0.0,
        AMPLITUDE_ADDRESS: 0.0,
    }


def test_host_model_truths_match_the_kernel_contract() -> None:
    """kernels 刻意不 import adapters（自我包容），同值只能靠這條釘住。

    兩邊的註解都宣稱「刻意同值，兩條 lane 才能直接對比」；對照
    MAX_DDS_PROFILES 在 compiler 與 kernels 各宣告一次、由
    test_ms_gate_design 斷言相等——這裡是同一個模式的 Rabi 版本。
    """
    assert GROUND_TRUTH_T_PI_US == MODEL_T_PI_US
    assert READOUT_FIDELITY == MODEL_READOUT_FIDELITY
