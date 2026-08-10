"""``artiq_sim`` lane 在**沒有 ARTIQ 的機器上**該有的行為。

這個檔案的存在本身就是一條規則：一條需要重型相依的 lane，
它的「被發現、被描述、被拒絕」路徑不該需要那個相依。
真的要跑 kernel 的測試在 ``tests/daxsim/``。
"""

import pytest

from tisl import registry
from tisl.adapters.artiq_sim import ArtiqSimAdapter, limits_for_readout
from tisl.contracts import ClaimLevel, RunConfig, RunId, ScanAxis
from tisl.core.faults import Fault, FaultKind
from tisl.kernels import harness
from tisl.kernels.contract import READOUT_EDGE_COUNTER, READOUT_HOST_MODEL, READOUT_SOURCES
from tisl.kernels.device_db_sim import DEVICE_DB, REQUIRED_DEVICES


def test_the_lane_is_discoverable_without_artiq():
    """列出有哪些 lane 不該需要裝 ARTIQ。"""
    assert "artiq_sim" in registry.all_descriptors()


def test_the_descriptor_cannot_claim_more_than_software_simulated():
    descriptor = registry.all_descriptors()["artiq_sim"]
    assert descriptor.capability.max_claim_level is ClaimLevel.SOFTWARE_SIMULATED
    assert descriptor.capability.synthetic is True
    assert descriptor.capability.accepted_program_kinds == ("none",)
    assert descriptor.capability.min_dimensions == 1
    assert descriptor.capability.max_dimensions == 1
    assert descriptor.capability.supports_explicit_axes is False


@pytest.mark.parametrize("readout", READOUT_SOURCES)
def test_every_readout_source_declares_the_compiler_limitation(readout):
    """Bundled clean-room runtime 重播 ARTIQ-like API，但不執行 vendor compiler。"""
    limits = limits_for_readout(readout)
    assert any("does not run the ARTIQ compiler" in item for item in limits)
    assert all(item.strip() for item in limits)


def test_the_two_readout_sources_declare_different_blind_spots():
    """否則把它做成參數就沒有意義。"""
    assert set(limits_for_readout(READOUT_HOST_MODEL)) != set(
        limits_for_readout(READOUT_EDGE_COUNTER)
    )


def test_capability_carries_the_readout_specific_limits():
    cap = ArtiqSimAdapter(readout_source=READOUT_EDGE_COUNTER).capability
    assert cap.extra_limits == limits_for_readout(READOUT_EDGE_COUNTER)


def test_an_unknown_readout_source_is_rejected_at_construction():
    with pytest.raises(ValueError, match="unknown readout_source"):
        ArtiqSimAdapter(readout_source="whatever_looks_plausible")


def test_a_multi_axis_run_is_refused_before_anything_is_imported():
    """這條 lane 只掃一條軸。拒絕要發生在載入 ARTIQ 之前。"""
    cfg = RunConfig(
        profile_id="p", adapter="artiq_sim",
        axes=(ScanAxis("raman", "time", 0.0, 12.0, 5), ScanAxis("raman", "amp", 0.0, 1.0, 3)),
        shots=10,
    )
    with pytest.raises(Fault) as excinfo:
        ArtiqSimAdapter().execute(cfg, RunId.mint("x", now="20260806-000000"), lambda _p: True)
    assert excinfo.value.kind is FaultKind.UNSUPPORTED_CAPABILITY


def test_an_explicit_axis_is_refused_before_kernel_execution() -> None:
    cfg = RunConfig(
        profile_id="p",
        adapter="artiq_sim",
        axes=(ScanAxis.from_values("raman", "time", (0.0, 1.0, 3.0)),),
        shots=10,
    )
    with pytest.raises(Fault) as excinfo:
        ArtiqSimAdapter().execute(
            cfg,
            RunId.mint("x", now="20260806-000000"),
            lambda _point: True,
        )
    assert excinfo.value.kind is FaultKind.UNSUPPORTED_CAPABILITY
    assert "linear 1-D" in excinfo.value.user_message


def test_the_shipped_device_db_satisfies_the_kernel():
    assert harness.missing_devices(DEVICE_DB) == ()


def test_a_device_db_missing_a_device_is_named_not_a_keyerror():
    """少一個裝置的訊息必須說出少了哪一個。"""
    stripped = {k: v for k, v in DEVICE_DB.items() if k != "dds_raman"}
    assert harness.missing_devices(stripped) == ("dds_raman",)


def test_required_devices_is_not_secretly_empty():
    """一份空清單會讓上面那條 preflight 永遠通過。"""
    assert set(REQUIRED_DEVICES) <= set(DEVICE_DB)
    assert len(REQUIRED_DEVICES) >= 5


def test_cleanroom_runtime_is_available_and_executes_the_adapter():
    assert harness.available() is True
    cfg = RunConfig(
        profile_id="p", adapter="artiq_sim",
        axes=(ScanAxis("raman", "time", 0.0, 12.0, 5),), shots=10,
    )
    points = []
    ArtiqSimAdapter().execute(
        cfg,
        RunId.mint("x", now="20260806-000000"),
        lambda point: (points.append(point), True)[1],
    )
    assert [point.index for point in points] == list(range(5))
    assert all(sum(point.counts) == point.shots == 10 for point in points)
    assert all(point.counts == point.per_qubit_counts[0] for point in points)


def test_run_level_readout_selection_updates_execution_capability():
    cfg = RunConfig(
        profile_id="p", adapter="artiq_sim",
        axes=(ScanAxis("raman", "time", 1.0, 1.0, 1),), shots=10,
        extras={"readout_source": READOUT_EDGE_COUNTER},
    )
    adapter = ArtiqSimAdapter()
    adapter.execute(cfg, RunId.mint("x", now="20260806-000000"), lambda _point: True)
    assert adapter.readout_source == READOUT_EDGE_COUNTER
    assert adapter.capability.extra_limits == limits_for_readout(READOUT_EDGE_COUNTER)
