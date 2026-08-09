"""Canonical software-simulation adapter and its compatibility seam."""

from dataclasses import asdict

from tisl import registry
from tisl.adapters.reference_awg import ReferenceAwgAdapter
from tisl.adapters.sim import DESCRIPTOR, SimAdapter
from tisl.adapters.software_sim import (
    GROUND_TRUTH_T_PI_US,
    READOUT_FIDELITY,
    SOFTWARE_SIM_CAPABILITY,
    SoftwareSimulationAdapter,
)
from tisl.contracts import RunConfig, RunId, ScanAxis
from tisl.kernels.contract import MODEL_READOUT_FIDELITY, MODEL_T_PI_US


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


def _payload(adapter: SoftwareSimulationAdapter) -> list[dict[str, object]]:
    points = []
    adapter.execute(
        _fixed_config(adapter=adapter.name),
        RunId.mint(
            "fixed",
            now="20260808-000000",
            entropy="cafe" * 6,
        ),
        lambda point: points.append(point) or True,
    )
    return [asdict(point) for point in points]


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

    payload = _payload(adapter)
    assert len(payload) == 3
    assert all(sum(point["counts"]) == point["shots"] for point in payload)


def test_host_model_truths_match_the_kernel_contract() -> None:
    """kernels 刻意不 import adapters（自我包容），同值只能靠這條釘住。

    兩邊的註解都宣稱「刻意同值，兩條 lane 才能直接對比」；對照
    MAX_DDS_PROFILES 在 compiler 與 kernels 各宣告一次、由
    test_ms_gate_design 斷言相等——這裡是同一個模式的 Rabi 版本。
    """
    assert GROUND_TRUTH_T_PI_US == MODEL_T_PI_US
    assert READOUT_FIDELITY == MODEL_READOUT_FIDELITY
