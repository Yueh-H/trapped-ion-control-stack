from __future__ import annotations

import sys
from pathlib import Path

from tisl.contracts import RunConfig, ScanAxis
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


def test_artiq_example_is_a_data_only_client_descriptor():
    descriptor = _import_example(
        "tisl-artiq-bridge", "tisl_artiq_bridge.adapter"
    )

    catalog = inspect_plugin(descriptor)

    assert catalog["plugin_id"] == "artiq_bridge"
    assert catalog["capabilities"]["synthetic"] is True
    assert "make" not in catalog
