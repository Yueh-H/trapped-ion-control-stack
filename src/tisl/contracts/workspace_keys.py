"""Namespaced keys in the active Parameter Workspace public contract."""

from __future__ import annotations


class WorkspaceSelection:
    DEVICE_PROFILE = "context.device_profile"
    EXPERIMENT_PROFILE = "context.experiment_profile"
    AUTOMATION_PROFILE = "context.automation_profile"
    CONTROL_OPTIMIZER = "context.control_optimizer"
    AUTOCAL_RECIPE = "context.autocal_recipe"


class WorkspaceValue:
    DEVICE_PROFILE = "device.profile"
    CIRCUIT_SHOTS = "circuit.shots"
    EXPERIMENT_EXTRAS = "experiment.extras"
    SCAN_ADAPTER = "scan.adapter"
    SCAN_ANALYSIS = "scan.analysis"
    SCAN_SHOTS = "scan.shots"
    SCAN_SEED = "scan.seed"
    SCAN_QUBITS = "scan.qubits"
    SCAN_AXES = "scan.axes"
    SCAN_READOUT_SOURCE = "scan.readout_source"
    SEQUENCE_DOCUMENT = "sequence.document"
    AUTOMATION_PARAMETERS = "automation.parameters"
    OPTIMIZATION_PARAMETERS = "optimization.parameters"
    AUTOCAL_RUN_ID = "autocal.run_id"
    PROGRAM_PASSES = "program.passes"


__all__ = ["WorkspaceSelection", "WorkspaceValue"]
