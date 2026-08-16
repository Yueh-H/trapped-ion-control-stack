"""Guard the PyQt controller split and prevent monolithic tab regressions."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GUI = ROOT / "src" / "tisl" / "gui"


def _class(path: Path, name: str) -> ast.ClassDef:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == name
    )


def _methods(path: Path, name: str) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    return {
        node.name: node
        for node in _class(path, name).body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _relative_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.module or ""
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.level > 0
    }


def test_tab_facades_remain_small_composition_roots():
    expectations = (
        ("scan_tab.py", "ScanTab", 100, {
            "ScanLayoutMixin", "ScanWorkspaceMixin", "ScanSequenceMixin", "ScanRunMixin",
        }),
        ("fullstack_tab.py", "FullstackTab", 100, {
            "FullstackLayoutMixin", "FullstackWorkspaceMixin", "FullstackCircuitMixin",
            "FullstackHardwareMixin", "FullstackAutomationMixin", "FullstackControlMixin",
        }),
    )
    for filename, class_name, line_limit, expected_mixins in expectations:
        path = GUI / filename
        assert len(path.read_text(encoding="utf-8").splitlines()) <= line_limit
        facade = _class(path, class_name)
        assert set(_methods(path, class_name)) == {"__init__"}
        bases = {ast.unparse(base) for base in facade.bases}
        assert expected_mixins <= bases


def test_the_window_delegates_header_action_ownership_like_the_tabs():
    """The anti-monolith rule that guards the tabs has to guard the window too.

    `main_window.py` is the composition root and API orchestrator, so it is
    legitimately larger than a tab facade — but the header action it dispatches
    grew a workspace table, a gate, and a bounded lane/compile/submit chain, and
    nothing here noticed. The ceiling and the ownership split below are what make
    that visible next time.
    """
    window = GUI / "main_window.py"
    owner = GUI / "window_start_actions.py"
    assert len(window.read_text(encoding="utf-8").splitlines()) <= 700

    bases = {ast.unparse(base) for base in _class(window, "ControlStudio").bases}
    assert "WindowStartActionMixin" in bases

    owned = set(_methods(owner, "WindowStartActionMixin"))
    assert {
        "_active_workspace",
        "_start_action_allowed",
        "_apply_start_action",
        "_start_current_workspace",
        "_start_circuit_submission",
        "_advance_circuit_step",
        "_cancel_circuit_submission",
        "_claim_summary",
    } <= owned
    assert owned.isdisjoint(set(_methods(window, "ControlStudio")))


def test_scan_method_ownership_is_cohesive():
    owners = {
        "scan_layout.py": ("ScanLayoutMixin", {"_build", "toggle_profile_pane"}),
        "scan_workspace.py": (
            "ScanWorkspaceMixin", {"set_catalog", "apply_parameter_workspace"},
        ),
        "scan_sequence.py": (
            "ScanSequenceMixin",
            {"sequence_document", "request_sequence_compile", "apply_optimization_bindings"},
        ),
        "scan_run.py": ("ScanRunMixin", {"request_run", "finish_run"}),
    }
    claimed: set[str] = set()
    for filename, (class_name, expected) in owners.items():
        methods = set(_methods(GUI / filename, class_name))
        assert expected <= methods
        assert claimed.isdisjoint(methods)
        claimed.update(methods)


def test_fullstack_method_ownership_is_cohesive_and_preserves_static_helpers():
    owners = {
        "fullstack_layout.py": ("FullstackLayoutMixin", {"_build", "_circuit_page"}),
        "fullstack_workspace.py": (
            "FullstackWorkspaceMixin", {"set_catalog", "_load_profile_inputs"},
        ),
        "fullstack_circuit.py": (
            "FullstackCircuitMixin", {"_compile", "show_compile_result"},
        ),
        "fullstack_hardware.py": (
            "FullstackHardwareMixin",
            {"begin_hardware_prepare", "show_hardware_plan", "hardware_run_started"},
        ),
        "fullstack_automation.py": (
            "FullstackAutomationMixin", {"_compile_automation", "_preview_autocalibration"},
        ),
        "fullstack_control.py": (
            "FullstackControlMixin", {"_optimize_control", "show_control_result"},
        ),
    }
    claimed: set[str] = set()
    for filename, (class_name, expected) in owners.items():
        methods = _methods(GUI / filename, class_name)
        assert expected <= set(methods)
        assert claimed.isdisjoint(methods)
        claimed.update(methods)

    fingerprint = _methods(
        GUI / "fullstack_circuit.py", "FullstackCircuitMixin",
    )["_request_fingerprint"]
    assert [ast.unparse(item) for item in fingerprint.decorator_list] == ["staticmethod"]


def test_scan_and_fullstack_modules_have_no_cross_tab_back_edge():
    scan_modules = sorted(GUI.glob("scan_*.py"))
    fullstack_modules = sorted(GUI.glob("fullstack_*.py"))
    scan_offenders = {
        path.name: sorted(name for name in _relative_imports(path) if name.startswith("fullstack"))
        for path in scan_modules
    }
    fullstack_offenders = {
        path.name: sorted(name for name in _relative_imports(path) if name.startswith("scan"))
        for path in fullstack_modules
    }
    assert not {name: imports for name, imports in scan_offenders.items() if imports}
    assert not {name: imports for name, imports in fullstack_offenders.items() if imports}


def test_shared_default_qasm_lives_in_a_neutral_module():
    defaults = (GUI / "defaults.py").read_text(encoding="utf-8")
    scan = (GUI / "scan_tab.py").read_text(encoding="utf-8")
    fullstack = (GUI / "fullstack_layout.py").read_text(encoding="utf-8")
    assert "DEFAULT_QASM =" in defaults
    assert "from .defaults import DEFAULT_QASM" in scan
    assert "from .defaults import DEFAULT_QASM" in fullstack
    assert "DEFAULT_QASM =" not in scan
    assert "DEFAULT_QASM =" not in fullstack
