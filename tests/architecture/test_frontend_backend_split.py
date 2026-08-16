"""PyQt desktop / HTTP API separation is an executable architecture rule.

The GUI is optional and may disappear entirely; the service remains headless.
Conversely, every desktop operation crosses one strict, versioned API client.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

from tisl.contracts import API_PREFIX
from tisl.service import API_ROUTE_COUNT, ROUTE_COUNT, ROUTES

ROOT = Path(__file__).resolve().parents[2]
SERVICE = ROOT / "src" / "tisl" / "service"
GUI = ROOT / "src" / "tisl" / "gui"


def _sources(*names: str) -> str:
    return "\n".join((GUI / name).read_text(encoding="utf-8") for name in names)


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    result: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            result.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            result.add(node.module)
    return result


def test_the_backend_is_api_only_and_every_route_is_versioned():
    assert ROUTE_COUNT == API_ROUTE_COUNT == len(ROUTES)
    assert all(route.is_api and route.path.startswith(API_PREFIX) for route in ROUTES)
    assert not (SERVICE / "ui").exists(), "the browser frontend should not remain bundled"


def test_the_headless_service_never_imports_qt_or_the_desktop_package():
    offenders = []
    for path in SERVICE.glob("*.py"):
        for imported in _imports(path):
            if imported.startswith(("PyQt6", "tisl.gui", "..gui")):
                offenders.append(f"{path.name}: {imported}")
    assert not offenders


def test_service_import_and_api_construction_work_when_pyqt_is_unavailable():
    script = r'''
import builtins
real_import = builtins.__import__
def guarded(name, *args, **kwargs):
    if name.startswith("PyQt6"):
        raise ModuleNotFoundError("blocked by architecture test", name="PyQt6")
    return real_import(name, *args, **kwargs)
builtins.__import__ = guarded
from tisl.service import API_ROUTE_COUNT, RunManager, make_server
server = make_server(RunManager(source_commit="test"), host="127.0.0.1", port=0)
assert API_ROUTE_COUNT > 0
server.server_close()
'''
    environment = dict(os.environ)
    source_path = str(ROOT / "src")
    environment["PYTHONPATH"] = os.pathsep.join(
        part for part in (source_path, environment.get("PYTHONPATH", "")) if part
    )
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=ROOT, env=environment,
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_gui_has_one_transport_module_and_no_screen_opens_network_connections():
    transport = GUI / "api_client.py"
    transport_tree = ast.parse(transport.read_text(encoding="utf-8"))
    assert any(
        isinstance(node, ast.ImportFrom)
        and node.level == 2
        and node.module == "contracts"
        and any(alias.name == "API_PREFIX" for alias in node.names)
        for node in ast.walk(transport_tree)
    )
    offenders = []
    for path in GUI.glob("*.py"):
        if path == transport:
            continue
        imported = _imports(path)
        direct = {name for name in imported if name.startswith(("urllib", "requests", "httpx", "socket"))}
        if direct:
            offenders.append(f"{path.name}: {sorted(direct)}")
    assert not offenders, f"screens bypass ApiClient: {offenders}"


def test_scan_and_fullstack_are_separate_native_tabs_with_schema_driven_controls():
    window = (GUI / "main_window.py").read_text(encoding="utf-8")
    scan = _sources(
        "scan_tab.py", "scan_layout.py", "scan_sections.py", "scan_workspace.py",
        "scan_sequence.py", "scan_run.py",
    )
    fullstack = _sources(
        "fullstack_tab.py", "fullstack_layout.py", "fullstack_sections.py",
        "fullstack_workspace.py", "fullstack_circuit.py", "fullstack_automation.py",
        "fullstack_control.py", "fullstack_hardware.py",
    )
    assert 'self.tabs.addTab(self.scan, "Scan' in window
    assert 'self.tabs.addTab(self.fullstack, "Quantum Fullstack' in window
    for contract in ("payload[\"lanes\"]", "payload[\"profiles\"]", "payload[\"scans\"]",
                     "payload[\"blocks\"]"):
        assert contract in scan
    assert "self.qasm" not in scan, "Scan must not own a second quantum-program editor"
    assert "self.program_qasm" in scan and "program_requested" in scan
    assert "self.fullstack.qasm.textChanged.connect" in window
    assert "self.run_button.setEnabled(False)" in scan
    assert "if self.current_run_id != run_id" in scan
    assert 'payload["control_optimizers"]' in fullstack
    assert 'for parameter in spec["parameters"]' in fullstack
    assert 'profile["modality"] in spec["compatible_modalities"]' in fullstack
    for kind in ('kind == "int"', 'kind == "float"', 'kind == "bool"', 'kind == "string"'):
        assert kind in fullstack
    for strategy_detail in ("rabi_pi_pulse", "ms_phase_robustness", "detuning_span_khz"):
        assert strategy_detail not in fullstack


def test_operator_workspaces_do_not_use_raw_json_as_the_primary_ui():
    scan = _sources(
        "scan_tab.py", "scan_layout.py", "scan_sections.py", "scan_workspace.py",
        "scan_sequence.py", "scan_run.py",
    )
    fullstack = _sources(
        "fullstack_tab.py", "fullstack_layout.py", "fullstack_sections.py",
        "fullstack_workspace.py", "fullstack_circuit.py", "fullstack_automation.py",
        "fullstack_control.py", "fullstack_hardware.py",
    )
    presentation = (GUI / "structured_views.py").read_text(encoding="utf-8")

    for source in (scan, fullstack):
        assert "JsonView" not in source
        assert "Parameters JSON" not in source
        assert "Named arguments JSON" not in source
    assert "SchemaParameterForm" in scan and "SchemaParameterForm" in fullstack
    assert "class StructuredContractView" in presentation
    assert "class EventTimelineView" in presentation
    assert "class JsonArrayTableEditor" in presentation
    assert 'self.sections.addTab(input_page, "Input / Run / LivePoint")' in scan
    assert 'self.sections.addTab(self.input_parameters_page, "Input Parameters")' in fullstack
    assert fullstack.count('insertTab(0, input_page, "Input Parameters")') == 2


def test_the_service_layer_does_not_implement_compilation_or_profiles():
    banned_calls = {"parse_qasm", "compile_program", "compile_qasm", "simulate",
                    "optimise_phases", "DeviceProfile("}
    for path in SERVICE.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        called = {
            node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            for node in ast.walk(tree) if isinstance(node, ast.Call)
        }
        overlap = called & banned_calls
        assert not overlap, f"{path.name} implements business logic: {overlap}"


def test_the_service_layer_imports_the_compiler_lazily():
    text = (SERVICE / "app.py").read_text(encoding="utf-8")
    module_level = [
        line for line in text.splitlines()
        if line.startswith(("import ", "from ")) and "compiler" in line
    ]
    assert not module_level, f"compiler imported at module level: {module_level}"


def test_neither_service_nor_gui_imports_vendor_runtimes():
    offenders = []
    for path in (*SERVICE.glob("*.py"), *GUI.glob("*.py")):
        for imported in _imports(path):
            if imported.split(".", 1)[0] in {"artiq", "dax"}:
                offenders.append(f"{path.name}: {imported}")
    assert not offenders
