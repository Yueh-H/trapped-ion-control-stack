"""Demo 5 的可驗收指標：**新增一條 lane 需要修改的既有檔案數 = 0。**

多數 repo 都說自己「易於擴充」。那句話無法驗證。
這個檔案把它變成一個會失敗的數字。
"""

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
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
def temporary_adapter(tmp_path, monkeypatch):
    from tisl import adapters as adapters_pkg
    from tisl import registry

    plugin_dir = tmp_path / "adapter_plugins"
    plugin_dir.mkdir()
    monkeypatch.setattr(
        adapters_pkg,
        "__path__",
        [*adapters_pkg.__path__, str(plugin_dir)],
    )
    path = plugin_dir / "demo_awg.py"
    before = subprocess.run(
        ["git", "status", "--porcelain", "--", "src/tisl"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    modified_before = tuple(line for line in before if not line.startswith("??"))
    path.write_text(NEW_ADAPTER, encoding="utf-8")
    try:
        yield path, modified_before
    finally:
        sys.modules.pop("tisl.adapters.demo_awg", None)
        sys.modules.pop("tisl.adapters.demo_awg_clash", None)
        monkeypatch.undo()
        registry.all_descriptors(refresh=True)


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

    clash = temporary_adapter[0].with_name("demo_awg_clash.py")
    clash.write_text(NEW_ADAPTER, encoding="utf-8")
    # Keep the tmp_path-owned source available for coverage reporting. The
    # fixture restores the package search path and registry cache.
    with pytest.raises(registry.RegistryError, match="duplicate backend id"):
        registry.all_descriptors(refresh=True)


class _FakeDistribution:
    name = "external-demo"
    version = "3.2.1"


class _FakeEntryPoint:
    def __init__(self, name, value, *, error=None):
        self.name = name
        self.value = f"external_demo:{name}"
        self.dist = _FakeDistribution()
        self._loaded = value
        self._error = error

    def load(self):
        if self._error is not None:
            raise self._error
        return self._loaded


def _external_descriptor(factory):
    from tisl.contracts import AdapterCapability, ClaimLevel
    from tisl.contracts.plugin import PluginDescriptor

    return PluginDescriptor(
        plugin_id="external_demo",
        capability=AdapterCapability(
            adapter="external_demo",
            max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
            synthetic=True,
        ),
        make=factory,
        implementation_version="3.2.1",
        summary="External package adapter",
        config_schema={
            "parameters": [{
                "name": "detuning_hz",
                "kind": "float",
                "required": True,
                "minimum": -1_000_000.0,
                "maximum": 1_000_000.0,
                "unit": "Hz",
            }],
            "additional_properties": False,
        },
        limits={"max_points_per_run": 4096},
    )


def test_external_entry_point_is_discovered_and_catalogued_without_instantiation(monkeypatch):
    from tisl import registry
    from tisl.contracts.plugin import EXECUTION_ADAPTER_ENTRY_POINT_GROUP

    constructed = []

    def factory():
        constructed.append(True)
        return object()

    entry_point = _FakeEntryPoint("external_demo", _external_descriptor(factory))
    monkeypatch.setattr(registry, "_external_entry_points", lambda: (entry_point,))

    assert "external_demo" in registry.all_descriptors(refresh=True)
    catalog = registry.plugin_catalog()
    external = next(
        item for item in catalog["plugins"] if item["plugin_id"] == "external_demo"
    )
    assert catalog["entry_point_group"] == EXECUTION_ADAPTER_ENTRY_POINT_GROUP
    assert external["implementation_version"] == "3.2.1"
    assert external["config_schema"]["parameters"][0]["name"] == "detuning_hz"
    assert external["limits"] == {"max_points_per_run": 4096}
    assert external["source"]["distribution"] == "external-demo"
    assert len(external["identity_sha256"]) == 64
    assert "make" not in external
    assert constructed == [], "catalog discovery must not instantiate plugin factories"


@pytest.mark.parametrize("entry_point", [
    _FakeEntryPoint("malformed", object()),
    _FakeEntryPoint("broken", None, error=ImportError("missing vendor sdk")),
])
def test_malformed_or_unloadable_external_entry_points_fail_closed(monkeypatch, entry_point):
    from tisl import registry

    monkeypatch.setattr(registry, "_external_entry_points", lambda: (entry_point,))
    with pytest.raises(registry.RegistryError):
        registry.all_descriptors(refresh=True)


def test_external_entry_point_duplicate_id_fails_closed(monkeypatch):
    from tisl import registry
    from tisl.contracts import AdapterCapability, ClaimLevel
    from tisl.contracts.plugin import PluginDescriptor

    duplicate = PluginDescriptor(
        plugin_id="sim",
        capability=AdapterCapability(
            adapter="sim",
            max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
            synthetic=True,
        ),
        make=lambda: object(),
        implementation_version="1.0.0",
    )
    monkeypatch.setattr(
        registry,
        "_external_entry_points",
        lambda: (_FakeEntryPoint("sim", duplicate),),
    )
    with pytest.raises(registry.RegistryError, match="duplicate backend id 'sim'"):
        registry.all_descriptors(refresh=True)


@pytest.fixture(autouse=True)
def _restore_registry_cache():
    from tisl import registry

    external_entry_points = registry._external_entry_points
    yield
    registry._external_entry_points = external_entry_points
    registry.all_descriptors(refresh=True)
