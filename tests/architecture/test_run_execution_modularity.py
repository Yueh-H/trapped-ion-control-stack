"""Architecture guards for the RunManager execution boundary."""

from __future__ import annotations

import ast
from pathlib import Path

from tisl.service import runs
from tisl.service.run_execution import PhysicalRunStartupError, RunHandle


ROOT = Path(__file__).resolve().parents[2]
RUNS_PATH = ROOT / "src" / "tisl" / "service" / "runs.py"
EXECUTION_PATH = ROOT / "src" / "tisl" / "service" / "run_execution.py"


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _run_manager_method(name: str) -> ast.FunctionDef:
    manager = next(
        node
        for node in _tree(RUNS_PATH).body
        if isinstance(node, ast.ClassDef) and node.name == "RunManager"
    )
    return next(
        node
        for node in manager.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )


def _called_names(node: ast.AST) -> list[str]:
    return [
        call.func.id
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
    ]


def test_run_manager_submit_once_is_only_an_explicit_execution_delegate() -> None:
    method = _run_manager_method("_submit_once")
    called_names = _called_names(method)

    assert called_names.count("RunExecutionServices") == 1
    assert called_names.count("execute_run") == 1
    assert method.end_lineno is not None
    assert method.end_lineno - method.lineno + 1 <= 80

    nested_workers = [
        node
        for node in ast.walk(method)
        if node is not method and isinstance(node, (ast.FunctionDef, ast.Lambda))
    ]
    assert nested_workers == []

    service_call = next(
        call
        for call in ast.walk(method)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == "RunExecutionServices"
    )
    assert {keyword.arg for keyword in service_call.keywords} == {
        "activate_admission",
        "broker",
        "max_photon_histogram_bins_per_qubit",
        "mint_unique_run_id",
        "observability",
        "plugin_identity",
        "prune_terminal_handles",
        "refresh_metrics",
        "release_active_hardware",
        "source_commit",
        "store",
        "wall_clock",
    }


def test_worker_module_owns_effects_without_a_runtime_runs_import() -> None:
    tree = _tree(EXECUTION_PATH)
    imports_runs = [
        node
        for node in ast.walk(tree)
        if (
            isinstance(node, ast.ImportFrom)
            and node.level > 0
            and node.module == "runs"
        )
        or (
            isinstance(node, ast.Import)
            and any(alias.name.endswith("service.runs") for alias in node.names)
        )
    ]
    assert imports_runs == []

    worker = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "execute_run"
    )
    calls = _called_names(worker)
    assert calls.count("Pipeline") == 1
    assert any(
        isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "threading"
        and call.func.attr == "Thread"
        for call in ast.walk(worker)
        if isinstance(call, ast.Call)
    )
    assert not any(
        isinstance(node, ast.Name) and node.id == "RunManager"
        for node in ast.walk(worker)
    )


def test_runs_module_stays_a_bounded_facade_and_reexports_compatibility_types() -> None:
    source = RUNS_PATH.read_text(encoding="utf-8")

    assert len(source.splitlines()) < 1_100
    assert "Pipeline(" not in source
    assert "threading.Thread(" not in source
    assert runs.RunHandle is RunHandle
    assert runs.PhysicalRunStartupError is PhysicalRunStartupError
    assert RunHandle.__module__ == "tisl.service.runs"
    assert PhysicalRunStartupError.__module__ == "tisl.service.runs"
