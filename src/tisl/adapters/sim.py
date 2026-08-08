"""Compatibility and registration shim for the host software simulator.

The canonical implementation is :class:`SoftwareSimulationAdapter` in
``tisl.adapters.software_sim``.  This module deliberately owns the only
``DESCRIPTOR`` so registry discovery still exposes exactly one public ``sim``
lane while legacy ``SimAdapter`` imports remain valid.
"""

from __future__ import annotations

from ..registry import AdapterDescriptor
from .software_sim import (
    GROUND_TRUTH_T_PI_US,
    READOUT_FIDELITY,
    SOFTWARE_SIM_CAPABILITY,
    SoftwareSimulationAdapter,
)

SimAdapter = SoftwareSimulationAdapter


DESCRIPTOR = AdapterDescriptor(
    backend_id="sim",
    capability=SOFTWARE_SIM_CAPABILITY,
    make=SoftwareSimulationAdapter,
    summary="Deterministic host-side simulator. Same seed, same bytes.",
)


__all__ = [
    "DESCRIPTOR",
    "GROUND_TRUTH_T_PI_US",
    "READOUT_FIDELITY",
    "SOFTWARE_SIM_CAPABILITY",
    "SimAdapter",
    "SoftwareSimulationAdapter",
]
