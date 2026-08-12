"""GUI-neutral default documents shared by independent workspaces."""

from __future__ import annotations

from dataclasses import dataclass

DEFAULT_QASM = (
    "qubit[2] q;\n"
    "rx(pi) q[0];\n"
    "cx q[0], q[1];\n"
    "measure q[0];\n"
    "measure q[1];\n"
)


@dataclass(frozen=True)
class WorkspaceStartAction:
    """Header START presentation and dispatch key for one workspace."""

    action: str
    label: str
    accessible_name: str
    tooltip: str
    requires_scan_run_gate: bool = False
    requires_automation_idle: bool = False
    requires_run_idle: bool = False


PARAMETERS_WORKSPACE = "parameters"
SCAN_WORKSPACE = "scan"
AUTOMATION_WORKSPACE = "automation"
AUTOCAL_WORKSPACE = "autocal"
FULLSTACK_WORKSPACE = "fullstack"

# Single source of the header button's per-workspace contract: the GUI reads it to
# render and dispatch, and the tests read it instead of duplicating the literals.
WORKSPACE_START_ACTIONS: dict[str, WorkspaceStartAction] = {
    PARAMETERS_WORKSPACE: WorkspaceStartAction(
        action="",
        label="START",
        accessible_name="No startable action in the Parameters workspace",
        tooltip=(
            "The Parameters workspace edits the shared workspace document; "
            "it has no startable action."
        ),
    ),
    SCAN_WORKSPACE: WorkspaceStartAction(
        action="scan",
        label="START SCAN",
        accessible_name="Start the current Scan",
        tooltip="Submit the current Scan configuration through the API.",
        requires_scan_run_gate=True,
    ),
    AUTOMATION_WORKSPACE: WorkspaceStartAction(
        action="automation",
        label="START AUTOMATION",
        accessible_name="Start the selected Automation profile",
        tooltip=(
            "Preflight the selected Automation profile when its plan is missing or "
            "stale, then execute the simulated plan."
        ),
        requires_automation_idle=True,
    ),
    AUTOCAL_WORKSPACE: WorkspaceStartAction(
        action="autocal",
        label="START AUTOCAL",
        accessible_name="Start the AutoCal preview for the selected recipe",
        tooltip=(
            "Preview an AutoCal candidate from the selected recipe and completed run. "
            "Committing calibration stays disabled."
        ),
    ),
    FULLSTACK_WORKSPACE: WorkspaceStartAction(
        action="circuit",
        label="SUBMIT CIRCUIT",
        accessible_name="Submit the current quantum circuit",
        tooltip=(
            "Select a program lane in Scan if needed, compile the sequence, and submit "
            "the Fullstack circuit through the API run path."
        ),
        requires_run_idle=True,
    ),
}

__all__ = [
    "AUTOCAL_WORKSPACE",
    "AUTOMATION_WORKSPACE",
    "DEFAULT_QASM",
    "FULLSTACK_WORKSPACE",
    "PARAMETERS_WORKSPACE",
    "SCAN_WORKSPACE",
    "WORKSPACE_START_ACTIONS",
    "WorkspaceStartAction",
]
