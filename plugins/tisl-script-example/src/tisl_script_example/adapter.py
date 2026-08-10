"""Descriptor for one reviewed, installed JSONL worker."""

from __future__ import annotations

import sys
from pathlib import Path

from tisl.adapters.subprocess_script import SubprocessScriptAdapter
from tisl.plugin_sdk import (
    AdapterCapability,
    ClaimLevel,
    PluginDescriptor,
    ScriptLimits,
    ScriptSpec,
)

from . import __version__

PLUGIN_ID = "trusted_script_demo"
PACKAGE_DIR = Path(__file__).resolve().parent

CAPABILITY = AdapterCapability(
    adapter=PLUGIN_ID,
    max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
    synthetic=True,
    accepted_program_kinds=("none", "installed_script"),
    min_dimensions=1,
    max_dimensions=1,
    supports_explicit_axes=False,
    extra_limits=(
        "The packaged reference worker supports one linear scan axis only.",
        "Subprocess execution is not an OS sandbox and only trusted installed scripts are allowed.",
    ),
)


def _make() -> SubprocessScriptAdapter:
    return SubprocessScriptAdapter(
        ScriptSpec(
            script_id=PLUGIN_ID,
            argv=(sys.executable, str(PACKAGE_DIR / "worker.py")),
            cwd=str(PACKAGE_DIR),
            env=(("PYTHONIOENCODING", "utf-8"),),
            limits=ScriptLimits(
                timeout_s=30.0,
                terminate_grace_s=0.5,
                max_events=1_001,
                max_stdout_bytes=8_388_608,
            ),
        ),
        capability=CAPABILITY,
    )


DESCRIPTOR = PluginDescriptor(
    plugin_id=PLUGIN_ID,
    capability=CAPABILITY,
    make=_make,
    implementation_version=__version__,
    summary="Reference trusted JSONL subprocess plugin with deterministic output.",
    config_schema={
        "parameters": [{
            "name": "contrast",
            "kind": "float",
            "default": 0.8,
            "minimum": 0.0,
            "maximum": 1.0,
            "step": 0.05,
            "label": "Synthetic contrast",
            "description": "Software-model contrast; it is not a measured fidelity.",
        }],
        "additional_properties": False,
    },
    limits={
        "max_points_per_run": 1_000,
        "max_total_shots_per_run": 1_000_000,
        "max_qubits": 8,
        "max_dense_result_cells_per_run": 1_000_000,
        "max_concurrent_runs": 4,
    },
)

__all__ = ["CAPABILITY", "DESCRIPTOR", "PLUGIN_ID"]
