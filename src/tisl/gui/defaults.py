"""GUI-neutral default documents shared by independent workspaces."""

from __future__ import annotations

from dataclasses import dataclass

from ..circuit_catalog import load_catalog

DEFAULT_QASM = (
    "qubit[2] q;\n"
    "rx(pi) q[0];\n"
    "cx q[0], q[1];\n"
    "measure q[0];\n"
    "measure q[1];\n"
)


@dataclass(frozen=True)
class CircuitPreset:
    """One bounded, compiler-supported program offered by the native GUI."""

    preset_id: str
    label: str
    qasm: str
    experiment_kind: str = "circuit"
    note: str = ""
    category: str = "General"
    expected_states: tuple[str, ...] = ()
    collection: str = "TISL samples"
    catalog_path: str = ""
    n_qubits: int = 0


_LEGACY_CIRCUIT_PRESETS: tuple[CircuitPreset, ...] = (
    CircuitPreset(
        "identity_zero",
        "Identity / |0⟩ baseline",
        "qubit[1] q;\nmeasure q[0];\n",
        note="No coherent gate; establishes the computational-basis |0⟩ baseline.",
        category="Baseline",
        expected_states=("0",),
    ),
    CircuitPreset(
        "reference_rx_cnot",
        "Reference RX + CNOT",
        DEFAULT_QASM,
        note="Historical two-qubit reference program.",
        category="Two-qubit",
        expected_states=("11",),
    ),
    CircuitPreset(
        "single_x",
        "Single-qubit |1⟩",
        "qubit[1] q;\nx q[0];\nmeasure q[0];\n",
        note="One X gate followed by computational-basis readout.",
        category="Single-qubit",
        expected_states=("1",),
    ),
    CircuitPreset(
        "single_plus",
        "Single-qubit |+⟩",
        "qubit[1] q;\nh q[0];\nmeasure q[0];\n",
        note="One Hadamard followed by computational-basis readout.",
        category="Single-qubit",
        expected_states=("0", "1"),
    ),
    CircuitPreset(
        "single_minus",
        "Single-qubit |−⟩ phase contrast",
        "qubit[1] q;\nh q[0];\nz q[0];\nmeasure q[0];\n",
        note=(
            "A phase-flipped superposition. Z-basis counts match |+⟩, showing "
            "why counts alone do not reconstruct phase."
        ),
        category="Single-qubit",
        expected_states=("0", "1"),
    ),
    CircuitPreset(
        "single_rx_half",
        "RX(π/2) balanced readout",
        "qubit[1] q;\nrx(pi/2) q[0];\nmeasure q[0];\n",
        note="A native half rotation with an ideal 50/50 Z-basis distribution.",
        category="Single-qubit",
        expected_states=("0", "1"),
    ),
    CircuitPreset(
        "product_11",
        "Two-qubit product |11⟩",
        (
            "qubit[2] q;\n"
            "x q[0];\n"
            "x q[1];\n"
            "measure q[0];\n"
            "measure q[1];\n"
        ),
        note="Independent X gates provide a deterministic two-qubit product-state case.",
        category="Two-qubit",
        expected_states=("11",),
    ),
    CircuitPreset(
        "uniform_2q",
        "Two-qubit uniform superposition",
        (
            "qubit[2] q;\n"
            "h q[0];\n"
            "h q[1];\n"
            "measure q[0];\n"
            "measure q[1];\n"
        ),
        note="Two independent Hadamards populate all four computational-basis outcomes.",
        category="Two-qubit",
        expected_states=("00", "01", "10", "11"),
    ),
    CircuitPreset(
        "bell_phi_plus",
        "Bell |Φ+⟩",
        (
            "qubit[2] q;\n"
            "h q[0];\n"
            "cx q[0], q[1];\n"
            "measure q[0];\n"
            "measure q[1];\n"
        ),
        note="Two-qubit Bell-state circuit; software counts do not prove entanglement.",
        category="Entanglement",
        expected_states=("00", "11"),
    ),
    CircuitPreset(
        "bell_phi_minus",
        "Bell |Φ−⟩ phase contrast",
        (
            "qubit[2] q;\n"
            "h q[0];\n"
            "cx q[0], q[1];\n"
            "z q[0];\n"
            "measure q[0];\n"
            "measure q[1];\n"
        ),
        note=(
            "Bell phase contrast with the same Z-basis counts as |Φ+⟩; "
            "additional measurement bases are required to distinguish them."
        ),
        category="Entanglement",
        expected_states=("00", "11"),
    ),
    CircuitPreset(
        "native_xx_pair",
        "Native XX(π/4) pair",
        (
            "qubit[2] q;\n"
            "xxphase(pi/4) q[0], q[1];\n"
            "measure q[0];\n"
            "measure q[1];\n"
        ),
        note="A native trapped-ion XX interaction from |00⟩.",
        category="Entanglement",
        expected_states=("00", "11"),
    ),
    CircuitPreset(
        "cnot_swap_2q",
        "CNOT SWAP decomposition",
        (
            "qubit[2] q;\n"
            "x q[0];\n"
            "cx q[0], q[1];\n"
            "cx q[1], q[0];\n"
            "cx q[0], q[1];\n"
            "measure q[0];\n"
            "measure q[1];\n"
        ),
        note="Moves the initial q0 excitation to q1 using three compiler-supported CNOTs.",
        category="Two-qubit",
        expected_states=("01",),
    ),
    CircuitPreset(
        "rb_1q_m5_identity",
        "1Q RB-style identity sample · m=5",
        (
            "qubit[1] q;\n"
            "h q[0];\n"
            "x q[0];\n"
            "y q[0];\n"
            "z q[0];\n"
            "h q[0];\n"
            "h q[0];\n"
            "z q[0];\n"
            "y q[0];\n"
            "x q[0];\n"
            "h q[0];\n"
            "measure q[0];\n"
        ),
        experiment_kind="rb_sample",
        note=(
            "One fixed Clifford-generating sequence followed by its exact inverse. "
            "It exposes per-sequence counts; it is not a uniformly sampled RB "
            "decay/EPC campaign."
        ),
        category="Benchmark sample",
        expected_states=("0",),
    ),
)


_LEGACY_BY_ID = {preset.preset_id: preset for preset in _LEGACY_CIRCUIT_PRESETS}
_PARITY_CHECK_PRESET_IDS = frozenset({"bell_phi_plus", "bell_psi_plus"})
_EXTRA_IDS = (
    "reference_rx_cnot",
    "single_minus",
    "product_11",
    "bell_phi_minus",
    "rb_1q_m5_identity",
)

CATALOG_PRESETS: tuple[CircuitPreset, ...] = tuple(
    CircuitPreset(
        preset_id=entry.preset_id,
        label=entry.label,
        qasm=entry.qasm,
        experiment_kind=(
            "parity_check"
            if entry.preset_id in _PARITY_CHECK_PRESET_IDS
            else "circuit"
        ),
        note=entry.note,
        category=entry.category,
        expected_states=entry.expected_states,
        collection="Circuit catalog",
        catalog_path=entry.reference_path.removeprefix("scripts/circuits/"),
        n_qubits=entry.n_qubits,
    )
    for entry in load_catalog()
)

EXTRA_CIRCUIT_PRESETS: tuple[CircuitPreset, ...] = tuple(
    _LEGACY_BY_ID[preset_id] for preset_id in _EXTRA_IDS
)

# Keep the historical reference program first so DEFAULT_QASM, the initial
# selector, and the Scan workspace continue to start from the same exact text.
# The direct Circuit profile selector includes the packaged catalog plus the
# specialty reference samples used by focused compiler/result workflows.
CIRCUIT_PRESETS: tuple[CircuitPreset, ...] = (
    EXTRA_CIRCUIT_PRESETS[0],
    *CATALOG_PRESETS,
    *EXTRA_CIRCUIT_PRESETS[1:],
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
    "CATALOG_PRESETS",
    "CIRCUIT_PRESETS",
    "CircuitPreset",
    "DEFAULT_QASM",
    "FULLSTACK_WORKSPACE",
    "EXTRA_CIRCUIT_PRESETS",
    "PARAMETERS_WORKSPACE",
    "SCAN_WORKSPACE",
    "WORKSPACE_START_ACTIONS",
    "WorkspaceStartAction",
]
