"""Demo 5 的可驗收指標：**新增一條 lane 需要修改的既有檔案數 = 0。**

多數 repo 都說自己「易於擴充」。那句話無法驗證。
這個檔案把它變成一個會失敗的數字。
"""

import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ADAPTERS = ROOT / "src" / "tisl" / "adapters"

NEW_ADAPTER = textwrap.dedent(
    '''
    """暫時性的示範 adapter，用來量測擴充成本。"""
    from tisl.contracts import AdapterCapability, ClaimLevel, LivePoint
    from tisl.registry import AdapterDescriptor


    class DemoAwgAdapter:
        name = "demo_awg"

        @property
        def capability(self):
            return AdapterCapability(adapter="demo_awg",
                                     max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
                                     synthetic=True)

        def execute(self, cfg, run_id, sink):
            for i, x in enumerate(cfg.axes[0].values()):
                if not sink(LivePoint(run_id=run_id, index=i, x=x, y=0.5,
                                      shots=cfg.shots,
                                      counts=(cfg.shots // 2, cfg.shots - cfg.shots // 2))):
                    return


    DESCRIPTOR = AdapterDescriptor(
        backend_id="demo_awg",
        capability=AdapterCapability(adapter="demo_awg",
                                     max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
                                     synthetic=True),
        make=DemoAwgAdapter,
        summary="Temporary adapter used to measure the cost of adding a lane.",
    )
    '''
)


@pytest.fixture()
def temporary_adapter():
    path = ADAPTERS / "demo_awg.py"
    assert not path.exists(), "demo_awg.py should not be committed"
    before = subprocess.run(
        ["git", "status", "--porcelain", "--", "src/tisl"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    modified_before = tuple(line for line in before if not line.startswith("??"))
    path.write_text(NEW_ADAPTER, encoding="utf-8")
    try:
        yield path, modified_before
    finally:
        path.unlink(missing_ok=True)
        shutil.rmtree(ADAPTERS / "__pycache__", ignore_errors=True)


def test_adding_a_lane_modifies_zero_existing_files(temporary_adapter):
    """這是 Demo 5 的核心數字，由 git 實際量出來。"""
    out = subprocess.run(
        ["git", "status", "--porcelain", "--", "src/tisl"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    modified = [line for line in out if not line.startswith("??")]
    _path, modified_before = temporary_adapter
    assert tuple(modified) == modified_before, (
        "adding an adapter changed existing files beyond the pre-test worktree: "
        f"before={list(modified_before)}, after={modified}"
    )


def test_the_new_lane_is_discovered_without_touching_the_registry(temporary_adapter):
    from tisl import registry

    assert "demo_awg" in registry.all_descriptors(refresh=True)
    registry.all_descriptors(refresh=True)  # 還原快取（fixture 會刪檔）


def test_the_new_lane_runs_through_the_unchanged_pipeline(temporary_adapter):
    from tisl import registry
    from tisl.analysis import get as get_fitter
    from tisl.contracts import RunConfig, ScanAxis
    from tisl.core import Pipeline

    registry.all_descriptors(refresh=True)
    cfg = RunConfig(profile_id="p", adapter="demo_awg",
                    axes=(ScanAxis("a", "b", 0.0, 1.0, 5),), shots=10, seed=1, analysis="linear")
    result = Pipeline(registry.get("demo_awg"), now=lambda: "20260806-000000",
                      analyzer=get_fitter("linear"), analysis_version="1.0.0",
                      source_commit="0" * 40).run(cfg)
    assert result.completed_points == 5
    assert result.evidence.claim_level.value == "software_simulated"


def test_duplicate_backend_ids_fail_at_registration(temporary_adapter):
    """衝突要在註冊當下就被抓到，不是在執行到一半時。"""
    from tisl import registry

    clash = ADAPTERS / "demo_awg_clash.py"
    clash.write_text(NEW_ADAPTER, encoding="utf-8")
    try:
        with pytest.raises(registry.RegistryError, match="duplicate backend id"):
            registry.all_descriptors(refresh=True)
    finally:
        clash.unlink(missing_ok=True)
        registry.all_descriptors(refresh=True)


@pytest.fixture(autouse=True)
def _restore_registry_cache():
    yield
    from tisl import registry

    registry.all_descriptors(refresh=True)
