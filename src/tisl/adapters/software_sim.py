"""Canonical deterministic host-side software-simulation adapter.

This module owns the implementation.  The historical :mod:`tisl.adapters.sim`
module remains a compatibility and registry shim so existing ``adapter="sim"``
requests, imports, saved scans, and evidence hashes keep their public identity.

It proves orchestration, analysis, state-machine, failure-path, and contract
behaviour.  It does not prove real-time timing, hardware behaviour, physical
photon statistics, or the true value of any physical parameter.

All randomness comes from ``random.Random(seed)`` and follows scan-point order.
The same seed and configuration therefore produce byte-for-byte reproducible
telemetry and evidence.
"""

from __future__ import annotations

import itertools
import math
import random
import time

from ..contracts import AdapterCapability, ClaimLevel, LivePoint, RunConfig, RunId
from ..core.ports import PointSink
from ..simulation import (
    PHOTON_COUNT_THRESHOLD,
    SyntheticExperimentError,
    get_experiment,
    synthetic_photon_histograms,
)

#: Declared synthetic truths.  A successful fit only validates the software
#: path; these values are not physical calibrations.
GROUND_TRUTH_T_PI_US = 4.2
READOUT_FIDELITY = 0.985


SOFTWARE_SIM_CAPABILITY = AdapterCapability(
    adapter="sim",
    max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
    requires_human_approval=False,
    synthetic=True,
)


class SoftwareSimulationAdapter:
    """Deterministic host-side execution lane for synthetic experiment models."""

    name = "sim"

    def __init__(
        self,
        *,
        t_pi_us: float = GROUND_TRUTH_T_PI_US,
        readout_fidelity: float = READOUT_FIDELITY,
    ) -> None:
        self._t_pi = t_pi_us
        self._fidelity = readout_fidelity

    @property
    def capability(self) -> AdapterCapability:
        return SOFTWARE_SIM_CAPABILITY

    def execute(self, cfg: RunConfig, run_id: RunId, sink: PointSink) -> None:
        rng = random.Random(cfg.seed if cfg.seed is not None else 0)
        model_id = cfg.extras.get("experiment_model")
        if model_id is not None and not isinstance(model_id, str):
            raise SyntheticExperimentError("extras.experiment_model must be a string")
        model = get_experiment(model_id) if model_id else None
        raw_parameters = cfg.extras.get("model_parameters", {})
        if not isinstance(raw_parameters, dict):
            raise SyntheticExperimentError("extras.model_parameters must be an object")
        grids = [axis.values() for axis in cfg.axes]
        # A small optional delay makes point-boundary cancellation observable in
        # tests without affecting the deterministic numeric random stream.
        delay = float(cfg.extras.get("point_delay_s", 0.0))
        for index, coords in enumerate(itertools.product(*grids)):
            if delay > 0:
                time.sleep(delay)
            self._prepare_point(cfg, tuple(float(value) for value in coords))
            x = coords[0] if coords else 0.0
            parity = False
            if model is None:
                p_bright = self._probability(x)
                correlated = False
            else:
                ideal = model.evaluate(x, raw_parameters)
                p_bright = self._apply_readout_fidelity(ideal)
                correlated = model.correlated_readout
                parity = model.parity_readout
            counts = _sample_joint_counts(
                rng,
                len(cfg.qubits),
                cfg.shots,
                p_bright,
                correlated=correlated,
                parity=parity,
            )
            per_qubit = []
            for bit in range(len(cfg.qubits)):
                bright = sum(
                    value
                    for outcome, value in enumerate(counts)
                    if outcome & (1 << bit)
                )
                per_qubit.append((cfg.shots - bright, bright))
            bright = per_qubit[0][1]
            point = LivePoint(
                run_id=run_id,
                index=index,
                x=x,
                y=bright / cfg.shots,
                shots=cfg.shots,
                counts=counts,
                readout_qubits=cfg.qubits,
                per_qubit_counts=tuple(per_qubit),
                per_qubit_photon_histograms=synthetic_photon_histograms(
                    tuple(per_qubit),
                    seed=cfg.seed or 0,
                    point_index=index,
                ),
                photon_count_threshold=PHOTON_COUNT_THRESHOLD,
                coordinates=tuple(float(value) for value in coords),
                axis_addresses=tuple(axis.address for axis in cfg.axes),
            )
            if not sink(point):
                return

    def _prepare_point(
        self,
        cfg: RunConfig,
        coordinates: tuple[float, ...],
    ) -> None:
        """Optional synthetic-lane hook immediately before point generation."""

    def _probability(self, t: float) -> float:
        ideal = math.sin(math.pi * t / (2.0 * self._t_pi)) ** 2
        return self._apply_readout_fidelity(ideal)

    def _apply_readout_fidelity(self, ideal: float) -> float:
        return (1.0 - self._fidelity) + (2.0 * self._fidelity - 1.0) * ideal


def _sample_joint_counts(
    rng: random.Random,
    qubit_count: int,
    shots: int,
    p_bright: float,
    *,
    correlated: bool = False,
    parity: bool = False,
) -> tuple[int, ...]:
    """Sample one joint computational-basis outcome per shot.

    ``parity`` reads ``p_bright`` as the even-parity probability of a two-qubit
    register: even shots land on |00> or |11>, odd shots on |01> or |10>, each
    pair split uniformly.  It requires exactly two qubits.
    """
    p_bright = min(1.0, max(0.0, p_bright))
    counts = [0] * (1 << qubit_count)
    if parity and qubit_count != 2:
        raise SyntheticExperimentError("parity readout models require exactly two qubits")
    for _shot in range(shots):
        if parity:
            even = rng.random() < p_bright
            second = rng.random() < 0.5
            outcome = (0b11 if second else 0b00) if even else (0b10 if second else 0b01)
            counts[outcome] += 1
            continue
        if correlated:
            outcome = (1 << qubit_count) - 1 if rng.random() < p_bright else 0
            counts[outcome] += 1
            continue
        outcome = 0
        for bit in range(qubit_count):
            if rng.random() < p_bright:
                outcome |= 1 << bit
        counts[outcome] += 1
    return tuple(counts)


__all__ = [
    "GROUND_TRUTH_T_PI_US",
    "READOUT_FIDELITY",
    "SOFTWARE_SIM_CAPABILITY",
    "SoftwareSimulationAdapter",
]
