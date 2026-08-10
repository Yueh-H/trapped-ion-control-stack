from __future__ import annotations

import pytest

from tisl.contracts import (
    AdapterCapability,
    ClaimLevel,
    LivePoint,
    RunConfig,
    RunId,
    ScanAxis,
    TerminalState,
)
from tisl.core import Pipeline


RUN_ID = RunId("20260810-060000-coherence-000000000000000000000001")


def test_joint_counts_and_reported_marginals_must_agree_lsb_first() -> None:
    with pytest.raises(ValueError, match="does not match computational-basis counts"):
        LivePoint(
            run_id=RUN_ID,
            index=0,
            x=0.0,
            y=1.0,
            shots=4,
            counts=(4, 0),
            readout_qubits=(3,),
            per_qubit_counts=((0, 4),),
        )

    point = LivePoint(
        run_id=RUN_ID,
        index=0,
        x=0.0,
        y=0.5,
        shots=4,
        counts=(0, 1, 2, 1),
        readout_qubits=(3, 7),
        per_qubit_counts=((2, 2), (1, 3)),
    )
    assert point.per_qubit_counts == ((2, 2), (1, 3))


def test_thresholded_photon_histogram_must_agree_with_the_marginal() -> None:
    with pytest.raises(ValueError, match="thresholded photon histogram"):
        LivePoint(
            run_id=RUN_ID,
            index=0,
            x=0.0,
            y=0.5,
            shots=4,
            counts=(2, 2),
            readout_qubits=(0,),
            per_qubit_counts=((2, 2),),
            per_qubit_photon_histograms=((4, 0, 0),),
            photon_count_threshold=1,
        )


def test_control_pipeline_can_require_typed_readout_identity() -> None:
    class UntypedAdapter:
        name = "untyped"
        capability = AdapterCapability(
            adapter="untyped",
            max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
            synthetic=True,
        )

        def execute(self, cfg, run_id, sink) -> None:
            sink(
                LivePoint(
                    run_id=run_id,
                    index=0,
                    x=0.0,
                    y=0.5,
                    shots=cfg.shots,
                    counts=(cfg.shots // 2, cfg.shots - cfg.shots // 2),
                    coordinates=(0.0,),
                    axis_addresses=(cfg.axes[0].address,),
                )
            )

    cfg = RunConfig(
        profile_id="typed-readout",
        adapter="untyped",
        axes=(ScanAxis("raman", "time", 0.0, 0.0, 1),),
        shots=4,
        qubits=(0,),
        seed=1,
        analysis="snapshot",
        label="typed-readout",
    )
    result = Pipeline(
        UntypedAdapter(),
        now=lambda: "20260810-060001",
        analyzer=lambda _xs, ys: {"mean": sum(ys) / len(ys)},
        analysis_version="test",
        source_commit="0" * 40,
        require_typed_readout=True,
    ).run(cfg)

    assert result.terminal_state is TerminalState.FAILED
    assert "readout-qubit identity" in result.evidence.acceptance.reasons[0]


def test_control_pipeline_rejects_y_that_contradicts_first_readout_probability() -> None:
    class ContradictoryYAdapter:
        name = "contradictory-y"
        capability = AdapterCapability(
            adapter=name,
            max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
            synthetic=True,
        )

        def execute(self, cfg, run_id, sink) -> None:
            sink(
                LivePoint(
                    run_id=run_id,
                    index=0,
                    x=0.0,
                    y=1.0,
                    shots=cfg.shots,
                    counts=(cfg.shots, 0),
                    readout_qubits=(cfg.qubits[0],),
                    per_qubit_counts=((cfg.shots, 0),),
                )
            )

    cfg = RunConfig(
        profile_id="typed-readout",
        adapter="contradictory-y",
        axes=(),
        shots=10,
        qubits=(0,),
        seed=1,
        analysis="snapshot",
        label="contradictory-y",
    )
    result = Pipeline(
        ContradictoryYAdapter(),
        now=lambda: "20260810-060002",
        analyzer=lambda _xs, ys: {"mean": sum(ys) / len(ys)},
        analysis_version="test",
        source_commit="0" * 40,
        require_typed_readout=True,
    ).run(cfg)

    assert result.terminal_state is TerminalState.FAILED
    assert "first readout-qubit probability" in result.evidence.acceptance.reasons[0]
