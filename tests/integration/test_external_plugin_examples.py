from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tisl.contracts import RunConfig, ScanAxis, TerminalState
from tisl.core import Pipeline
from tisl.plugin_testing import exercise_synthetic_plugin, inspect_plugin


ROOT = Path(__file__).resolve().parents[2]


def _import_example(plugin_dir: str, module: str):
    source = ROOT / "plugins" / plugin_dir / "src"
    sys.path.insert(0, str(source))
    try:
        imported = __import__(module, fromlist=["DESCRIPTOR"])
        return imported.DESCRIPTOR
    finally:
        sys.path.remove(str(source))


def test_trusted_script_example_passes_the_public_conformance_pipeline():
    descriptor = _import_example(
        "tisl-script-example", "tisl_script_example.adapter"
    )

    report = exercise_synthetic_plugin(
        descriptor,
        RunConfig(
            profile_id="reference",
            adapter="trusted_script_demo",
            axes=(ScanAxis("script", "x", 0.0, 1.0, 3),),
            shots=10,
            qubits=(0, 1),
            analysis="linear",
        ),
    )

    assert report.synthetic_smoke_completed is True
    assert report.completed_points == 3


def test_trusted_script_descriptor_and_factory_share_the_linear_1d_contract():
    descriptor = _import_example(
        "tisl-script-example", "tisl_script_example.adapter"
    )
    adapter = descriptor.make()

    assert adapter.capability is descriptor.capability
    assert descriptor.capability.accepted_program_kinds == (
        "none",
        "installed_script",
    )
    assert descriptor.capability.min_dimensions == 1
    assert descriptor.capability.max_dimensions == 1
    assert descriptor.capability.supports_explicit_axes is False


@pytest.mark.parametrize(
    ("axes", "expected_reason"),
    [
        ((), "accepts dimensionality"),
        (
            (ScanAxis.from_values("script", "x", (0.0, 0.25, 1.0)),),
            "does not support explicit scan axes",
        ),
        (
            (
                ScanAxis("script", "x", 0.0, 1.0, 2),
                ScanAxis("script", "y", -1.0, 1.0, 3),
            ),
            "accepts dimensionality",
        ),
    ],
)
def test_trusted_script_rejects_unsupported_shape_before_child_start(
    monkeypatch: pytest.MonkeyPatch,
    axes: tuple[ScanAxis, ...],
    expected_reason: str,
) -> None:
    descriptor = _import_example(
        "tisl-script-example", "tisl_script_example.adapter"
    )
    starts = 0

    def record_forbidden_start(*_args, **_kwargs):
        nonlocal starts
        starts += 1
        raise AssertionError("unsupported shape reached child process launch")

    monkeypatch.setattr(
        "tisl.adapters.subprocess_script.subprocess.Popen",
        record_forbidden_start,
    )
    cfg = RunConfig(
        profile_id="reference",
        adapter="trusted_script_demo",
        axes=axes,
        shots=10,
        qubits=(0,),
        analysis="snapshot" if len(axes) > 1 else "linear",
    )
    result = Pipeline(
        descriptor.make(),
        now=lambda: "20260810-000000",
        analyzer=lambda _xs, _ys: {"r_squared": 1.0},
        analyzer_supports_nd=True,
        analysis_version="shape-admission-v1",
        source_commit="shape-admission-test",
    ).run(cfg)

    assert result.terminal_state is TerminalState.FAILED
    assert starts == 0
    assert expected_reason in result.evidence.acceptance.reasons[0]


def test_artiq_example_is_a_data_only_client_descriptor():
    descriptor = _import_example(
        "tisl-artiq-bridge", "tisl_artiq_bridge.adapter"
    )

    catalog = inspect_plugin(descriptor)

    assert catalog["plugin_id"] == "artiq_bridge"
    assert catalog["capabilities"]["synthetic"] is True
    assert "make" not in catalog
