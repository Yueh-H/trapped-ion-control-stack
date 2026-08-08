from __future__ import annotations

from tisl.contracts import (
    AdapterCapability,
    ClaimLevel,
    LivePoint,
    PluginDescriptor,
    RunConfig,
    RunId,
    ScanAxis,
)
from tisl.plugin_testing import exercise_synthetic_plugin, inspect_plugin


class _ConformingAdapter:
    name = "conforming_demo"
    capability = AdapterCapability(
        adapter=name,
        max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
        synthetic=True,
    )

    def execute(self, cfg: RunConfig, run_id: RunId, sink) -> None:
        for index, x in enumerate(cfg.axes[0].values()):
            if not sink(LivePoint(
                run_id=run_id,
                index=index,
                x=x,
                y=float(index),
                shots=cfg.shots,
                counts=(cfg.shots, 0),
            )):
                return


DESCRIPTOR = PluginDescriptor(
    plugin_id="conforming_demo",
    capability=_ConformingAdapter.capability,
    make=_ConformingAdapter,
    implementation_version="1.0.0",
    config_schema={
        "parameters": [{
            "name": "batch_size", "kind": "int", "default": 2,
            "minimum": 1, "maximum": 8,
        }],
        "additional_properties": False,
    },
    limits={"max_points_per_run": 8},
)


def test_inspection_is_data_only_and_does_not_call_factory():
    catalog = inspect_plugin(DESCRIPTOR)
    assert catalog["plugin_id"] == "conforming_demo"
    assert "make" not in catalog


def test_external_author_conformance_kit_exercises_real_pipeline():
    report = exercise_synthetic_plugin(
        DESCRIPTOR,
        RunConfig(
            profile_id="reference",
            adapter="conforming_demo",
            axes=(ScanAxis("rabi", "duration", 0.0, 2.0, 3),),
            shots=4,
            qubits=(0,),
            analysis="linear",
        ),
    )
    assert report.synthetic_smoke_completed is True
    assert report.completed_points == 3
    assert len(report.descriptor_sha256) == 64
