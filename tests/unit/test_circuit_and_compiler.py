"""電路 IR、編譯器、modality 邊界。**不需要 ARTIQ。**

這個檔案守的是一句話：換一種物理實作方式（雷射 → laser-free 微波），
編譯器的骨架不用改。一個只被一種 modality 用過的 modality 抽象層，
是沒有被驗證過的抽象層——所以幾乎每條測試都同時跑兩種。
"""

import math

import pytest

from tisl.compiler import CompileError, compile_program, compile_qasm, modality_ids
from tisl.compiler.core import reconstruct_program
from tisl.compiler.modalities import get_modality
from tisl.compiler.profiles import magic_reference, raman_reference
from tisl.compiler.scan import grid, sweep, validate_axes
from tisl.contracts import ScanAxis
from tisl.contracts.circuit import (
    GATE_CODE,
    MEASURE,
    NATIVE_OPS,
    RX,
    SUPPORTED_GATES,
    XXPHASE,
    Circuit,
    CircuitError,
    CircuitParseError,
    NativeOp,
    parse_qasm,
)
from tisl.contracts.device import (
    LASER_FREE_GATES,
    LASER_FREE_NONE,
    DeviceProfile,
    DeviceProfileError,
)
from tisl.contracts.schedule import ScheduleError, addresses, apply, resequence
from tisl.simulation import sample_counts, simulate

BELL_QASM = """
OPENQASM 3.0;
qubit[2] q;
bit[2] c;
h q[0];
cx q[0], q[1];
measure q[0];
measure q[1];
"""

PROFILES = {"magic": magic_reference, "raman": raman_reference}


def _assert_state_up_to_global_phase(
    actual: list[complex], expected: list[complex], *, abs_tolerance: float = 1e-9,
) -> None:
    reference = next(
        index for index, amplitude in enumerate(expected)
        if abs(amplitude) > abs_tolerance
    )
    phase = actual[reference] / expected[reference]
    assert abs(phase) == pytest.approx(1.0, abs=abs_tolerance)
    assert actual == pytest.approx(
        [phase * amplitude for amplitude in expected],
        abs=abs_tolerance,
    )


@pytest.fixture(params=sorted(PROFILES))
def profile(request):
    return PROFILES[request.param]()


# --- parser ------------------------------------------------------------------

def test_single_line_semicolon_separated_statements_are_all_parsed():
    circuit = parse_qasm("qubit[1] q; RZ(pi/3) q[0]; measure q[0];")

    assert [gate[0] for gate in circuit.gates] == ["rz", MEASURE]
    assert circuit.gates[0][2] == pytest.approx(math.pi / 3)


def test_standard_catalog_gates_parse_with_angles_and_operand_bindings():
    circuit = parse_qasm("""
OPENQASM 3.0;
include "stdgates.inc";
qubit[3] q;
t q[0];
swap q[0], q[1];
cz q[1], q[2];
cp(pi/2) q[0], q[2];
cry(-pi/3) q[1], q[2];
ccx q[0], q[1], q[2];
""")

    assert [gate[0] for gate in circuit.gates] == [
        "t", "swap", "cz", "cp", "cry", "ccx",
    ]
    assert circuit.gates[3][2] == pytest.approx(math.pi / 2)
    assert circuit.gates[4][2] == pytest.approx(-math.pi / 3)
    assert [binding["operation"] for binding in circuit.metadata["qasm_bindings"]] == [
        "t", "swap", "cz", "cp", "cry", "ccx",
    ]
    assert circuit.metadata["qasm_bindings"][-1]["quantum"] == [
        {"register": "q", "index": 0},
        {"register": "q", "index": 1},
        {"register": "q", "index": 2},
    ]


def test_supported_gate_report_includes_only_the_added_standard_spellings():
    assert SUPPORTED_GATES == (
        "ccx", "cnot", "cp", "cry", "cx", "cz", "h", "idle", "measure",
        "rx", "ry", "rz", "swap", "t", "x", "xxphase", "y", "z",
    )
    assert "toffoli" not in SUPPORTED_GATES


@pytest.mark.parametrize("unsupported", [
    "qubit[3] q; toffoli q[0], q[1], q[2];",
    "qubit[1] q; garbage;",
])
def test_each_unsupported_statement_is_refused_on_a_single_line(unsupported):
    with pytest.raises(CircuitParseError, match="does not map to any native primitive"):
        parse_qasm(unsupported)


def test_inline_comments_and_multiline_statements_remain_legal():
    circuit = parse_qasm("""
OPENQASM 3.0; // a semicolon here ; is comment text, not a statement
include "stdgates.inc";
qubit[1] q; // declaration and operation may share a line
rz(
    pi / 3
) q[0]; // inline comment
measure q[0];
""")

    assert [gate[0] for gate in circuit.gates] == ["rz", MEASURE]


@pytest.mark.parametrize(
    "declaration",
    [
        "OPENQASM 999.0;",
        'OPENQASM 3.0; include "vendor-private.inc";',
    ],
)
def test_qasm_rejects_unsupported_version_and_include(declaration):
    with pytest.raises(CircuitParseError, match="does not map to any native primitive"):
        parse_qasm(f"{declaration} qubit[1] q; measure q[0];")


@pytest.mark.parametrize(
    "declaration",
    [
        "qubit[100000000] q;",
        "qubit[1] q; bit[100000000] c;",
    ],
)
def test_qasm_rejects_oversized_registers_before_allocation(declaration):
    with pytest.raises(CircuitParseError, match="12-bit limit"):
        parse_qasm(f"{declaration} measure q[0];")


@pytest.mark.parametrize("malformed, message", [
    ("qubit[1] q; x q[0] trailing;", "does not map to any native primitive"),
    ("qubit[1] q; x q[0]", "missing terminating"),
])
def test_trailing_garbage_and_missing_delimiters_are_refused(malformed, message):
    with pytest.raises(CircuitParseError, match=message):
        parse_qasm(malformed)


@pytest.mark.parametrize("statement", [
    "t q[0], q[1];",
    "swap q[0];",
    "cz q[0], q[1], q[2];",
    "cp(pi/2) q[0];",
    "cry(pi/2) q[0], q[1], q[2];",
    "ccx q[0], q[1];",
])
def test_standard_gate_statements_with_the_wrong_arity_are_refused(statement: str):
    with pytest.raises(CircuitParseError, match="does not map to any native primitive"):
        parse_qasm(f"qubit[3] q; {statement}")

def test_an_unrecognised_statement_is_refused_not_dropped():
    """安靜丟掉看不懂的那一行，會讓「電路跑完了」與「一半沒跑」長得一樣。"""
    with pytest.raises(CircuitError, match="does not map to any native primitive"):
        parse_qasm("qubit[1] q;\ntoffoli q[0];\n")


def test_the_error_names_the_line_number():
    with pytest.raises(CircuitError, match="line 3"):
        parse_qasm("qubit[1] q;\nx q[0];\nwibble q[0];\n")


@pytest.mark.parametrize("angle_text,expected", [
    ("pi", math.pi), ("pi/2", math.pi / 2), ("-pi/4", -math.pi / 4),
    ("2*pi", 2 * math.pi), ("1.5708", 1.5708), ("0", 0.0),
])
def test_angles_are_parsed_without_eval(angle_text, expected):
    circuit = parse_qasm(f"qubit[1] q;\nrx({angle_text}) q[0];\n")
    assert circuit.gates[0][2] == pytest.approx(expected)


@pytest.mark.parametrize("payload", [
    "__import__('os').system('true')", "open('/etc/passwd')", "pi.__class__",
])
def test_an_angle_cannot_smuggle_code(payload):
    """先用 regex 過濾再 eval 的寫法歷史上被繞過太多次。這裡走 AST 白名單。"""
    with pytest.raises(CircuitError):
        parse_qasm(f"qubit[1] q;\nrx({payload}) q[0];\n")


def test_measure_of_a_whole_register_expands_per_qubit():
    circuit = parse_qasm("qubit[3] q;\nbit[3] c;\nmeasure q -> c;\n")
    assert [g[0] for g in circuit.gates] == [MEASURE] * 3


@pytest.mark.parametrize(
    "qasm",
    [
        (
            "qubit[1] q; bit[1] c; h q[0]; measure q[0] -> c[0]; "
            "h q[0]; measure q[0] -> c[0];"
        ),
        "qubit[1] q; measure q[0]; measure q[0];",
    ],
)
def test_mid_circuit_and_repeated_measurement_fail_closed(qasm: str) -> None:
    with pytest.raises(CircuitParseError, match="after measurement|more than once"):
        parse_qasm(qasm)


@pytest.mark.parametrize("statement", [
    "t q[1];",
    "swap q[1], q[2];",
    "cz q[1], q[2];",
    "cp(pi/2) q[1], q[2];",
    "cry(pi/2) q[1], q[2];",
    "ccx q[0], q[1], q[2];",
])
def test_new_coherent_gates_are_refused_after_measurement(statement: str):
    with pytest.raises(CircuitParseError, match="after measurement"):
        parse_qasm(f"qubit[3] q; measure q[0]; {statement}")


@pytest.mark.parametrize(
    "qasm, quantum_name, classical_name",
    [
        (
            "OPENQASM 2.0; include \"qelib1.inc\"; qreg qa[2]; creg ca[2]; "
            "h qa[0]; cx qa[0], qa[1]; measure qa[0] -> ca[0];",
            "qa",
            "ca",
        ),
        (
            "OPENQASM 3.0; qubit[2] ions; bit[2] readout; "
            "h ions[0]; cx ions[0], ions[1]; measure ions -> readout;",
            "ions",
            "readout",
        ),
    ],
)
def test_openqasm_2_and_3_preserve_validated_register_bindings(
    qasm, quantum_name, classical_name
):
    circuit = parse_qasm(qasm)

    assert circuit.metadata["qasm_registers"] == {
        "quantum": {"name": quantum_name, "size": 2},
        "classical": {"name": classical_name, "size": 2},
    }
    bindings = circuit.metadata["qasm_bindings"]
    assert bindings[0] == {
        "operation": "h",
        "quantum": [{"register": quantum_name, "index": 0}],
        "classical": None,
    }
    assert bindings[-1]["operation"] == MEASURE
    assert bindings[-1]["quantum"][0]["register"] == quantum_name
    assert bindings[-1]["classical"]["register"] == classical_name


@pytest.mark.parametrize(
    "declarations",
    [
        "qubit[1] q; qubit[1] ancilla;",
        "qreg q[1]; qreg ancilla[1];",
        "qubit[1] q; qreg ancilla[1];",
    ],
)
def test_the_subset_refuses_more_than_one_quantum_register(declarations):
    with pytest.raises(CircuitParseError, match="exactly one quantum register"):
        parse_qasm(declarations)


@pytest.mark.parametrize(
    "declarations",
    [
        "qubit[1] q; bit[1] c; bit[1] aux;",
        "qreg q[1]; creg c[1]; creg aux[1];",
    ],
)
def test_the_subset_refuses_more_than_one_classical_register(declarations):
    with pytest.raises(CircuitParseError, match="at most one classical register"):
        parse_qasm(declarations)


@pytest.mark.parametrize(
    "statement",
    [
        "x ghost[0];",
        "t ghost[0];",
        "rx(pi/2) ghost[0];",
        "cx q[0], ghost[1];",
        "swap q[0], ghost[1];",
        "cz ghost[0], q[1];",
        "cp(pi/2) q[0], ghost[1];",
        "cry(pi/2) ghost[0], q[1];",
        "ccx q[0], q[1], ghost[0];",
        "xxphase(pi/4) ghost[0], q[1];",
        "delay[1us] ghost[0];",
        "measure ghost[0] -> c[0];",
        "barrier q[0], ghost[1];",
    ],
)
def test_every_quantum_operand_must_name_the_declared_register(statement):
    with pytest.raises(CircuitParseError, match="undeclared"):
        parse_qasm(f"qubit[2] q; bit[2] c; {statement}")


@pytest.mark.parametrize(
    "statement",
    [
        "x q[2];",
        "t q[2];",
        "rx(pi/2) q[2];",
        "cx q[0], q[2];",
        "swap q[0], q[2];",
        "cz q[2], q[1];",
        "cp(pi/2) q[0], q[2];",
        "cry(pi/2) q[2], q[1];",
        "ccx q[0], q[1], q[2];",
        "xxphase(pi/4) q[2], q[1];",
        "delay[1us] q[2];",
        "measure q[2] -> c[0];",
        "barrier q[2];",
    ],
)
def test_every_quantum_operand_index_must_fit_the_declared_register(statement):
    with pytest.raises(CircuitParseError, match="outside declared register"):
        parse_qasm(f"qubit[2] q; bit[2] c; {statement}")


@pytest.mark.parametrize(
    "qasm, message",
    [
        (
            "qubit[2] q; measure q[0] -> ghost[0];",
            "classical operand ghost\\[0\\].*register declaration",
        ),
        (
            "qubit[2] q; bit[2] c; measure q[0] -> ghost[0];",
            "classical operand ghost\\[0\\].*undeclared",
        ),
        (
            "qubit[2] q; bit[1] c; measure q[1] -> c[1];",
            "classical operand c\\[1\\].*outside declared register",
        ),
        (
            "qubit[2] q; bit[2] c; measure q[0] -> c[1];",
            "non-identity measurement mapping",
        ),
        (
            "qubit[2] q; bit[1] c; measure q -> c;",
            "whole-register measurement requires equal sizes",
        ),
        (
            "qubit[1] q; bit[1] q;",
            "cannot share the name",
        ),
    ],
)
def test_invalid_classical_destinations_are_refused_explicitly(qasm, message):
    with pytest.raises(CircuitParseError, match=message):
        parse_qasm(qasm)


def test_an_operation_cannot_precede_its_register_declaration():
    with pytest.raises(CircuitParseError, match="before its register declaration"):
        parse_qasm("x q[0]; qubit[1] q;")


# --- lowering ----------------------------------------------------------------

def test_cnot_lowers_to_native_primitives_only():
    """離子阱沒有原生 CNOT。分解方式有名字、可被測試，不散落在各 backend。"""
    program = parse_qasm("qubit[2] q;\ncx q[0], q[1];\n").lower()
    assert {op.kind for op in program.ops} <= set(NATIVE_OPS)
    assert program.two_qubit_pairs == ((0, 1),)


@pytest.mark.parametrize(("statement", "native_count"), [
    ("t q[0];", 1),
    ("swap q[0], q[1];", 15),
    ("cz q[0], q[1];", 9),
    ("cp(pi/3) q[0], q[1];", 13),
    ("cry(pi/3) q[0], q[1];", 12),
    ("ccx q[0], q[1], q[2];", 41),
])
def test_standard_catalog_gates_lower_to_the_stable_native_set(
    statement: str, native_count: int,
):
    program = parse_qasm(f"qubit[3] q; {statement}").lower()

    assert len(program.ops) == native_count
    assert {operation.kind for operation in program.ops} <= set(NATIVE_OPS)


@pytest.mark.parametrize("statement", [
    "cx q[0], q[0];",
    "swap q[0], q[0];",
    "cz q[0], q[0];",
    "cp(pi/2) q[0], q[0];",
    "cry(pi/2) q[0], q[0];",
    "xxphase(pi/4) q[0], q[0];",
    "ccx q[0], q[1], q[1];",
])
def test_multi_qubit_qasm_gates_require_distinct_targets(statement: str):
    with pytest.raises(CircuitParseError, match="requires distinct quantum operands"):
        parse_qasm(f"qubit[3] q; {statement}")


@pytest.mark.parametrize(("gate", "qubits", "message"), [
    ("t", (), "exactly 1"),
    ("swap", (0,), "exactly 2"),
    ("ccx", (0, 1), "exactly 3"),
    ("cry", (0, 0), "distinct"),
    ("ccx", (0, 1, 1), "distinct"),
])
def test_direct_circuit_ir_enforces_gate_arity_and_distinct_targets(
    gate: str, qubits: tuple[int, ...], message: str,
):
    with pytest.raises(CircuitError, match=message):
        Circuit(n_qubits=3, gates=((gate, qubits, 0.25),)).lower()


def test_gate_codes_are_stable():
    """順序即編碼。重排會讓已落盤的事件表被誤讀，而且不會有錯誤訊息。"""
    assert GATE_CODE == {"rx": 0, "ry": 1, "rz": 2, "xxphase": 3, "idle": 4, "measure": 5}


def test_a_program_refuses_qubits_it_did_not_declare():
    with pytest.raises(CircuitError, match="declares only"):
        Circuit(n_qubits=1, gates=(("x", (3,), 0.0),)).lower()


def test_flatten_produces_aligned_parallel_arrays():
    flat = parse_qasm(BELL_QASM).lower().flatten()
    assert len({len(v) for v in flat.values()}) == 1


# --- modality 邊界 -----------------------------------------------------------

def test_both_modalities_are_discovered_without_a_handwritten_list():
    assert modality_ids() == ["microwave_nearfield", "raman_laser"]


def test_the_same_circuit_compiles_for_both_modalities(profile):
    schedule = compile_qasm(BELL_QASM, profile)
    assert schedule.ops
    assert schedule.readout_qubits == (0, 1)
    assert schedule.modality == profile.modality


def test_the_two_modalities_differ_in_how_the_two_qubit_gate_is_driven():
    """MS 是雙色邊帶（每顆離子兩個 tone）；MAGIC 是一道相位調變場（一個 tone）。

    這條測試是整個 modality 抽象層存在的理由：如果介面只是裝飾，
    這兩種結構不可能都自然地表達出來。
    """
    magic = compile_qasm(BELL_QASM, magic_reference())
    raman = compile_qasm(BELL_QASM, raman_reference())

    magic_xx = [magic.ops[i] for i in magic.ops_for_kind(XXPHASE)]
    raman_xx = [raman.ops[i] for i in raman.ops_for_kind(XXPHASE)]

    assert len(magic_xx) == 2, "MAGIC: one phase-modulated tone per ion"
    assert len(raman_xx) == 4, "Raman MS: two sideband tones per ion"

    assert all(op.pm_freq_mhz > 0 and op.pm_depth > 0 for op in magic_xx)
    assert all(op.pm_freq_mhz == 0 for op in raman_xx)
    # 雙色 = 紅藍成對，失諧符號相反
    assert sorted({round(op.detuning_mhz, 6) for op in raman_xx}) == pytest.approx(
        sorted({-abs(raman_xx[0].detuning_mhz), abs(raman_xx[0].detuning_mhz)})
    )


def test_addressing_is_spectral_for_magic_and_spatial_for_raman():
    """定址語意的差別：一個是「頻率」，一個是「哪一條光路」。"""
    magic = compile_qasm(BELL_QASM, magic_reference())
    raman = compile_qasm(BELL_QASM, raman_reference())

    # MAGIC：一根天線，不同 tone
    drive_channels = {op.channel for op in magic.ops if op.channel != "detection"}
    assert drive_channels == {"mw_drive"}
    assert len({op.freq_mhz for op in magic.ops if op.qubits and op.channel == "mw_drive"}) > 1

    # Raman：每顆離子一條光路
    assert {"raman_ind_0", "raman_ind_1"} <= set(raman.channels())


def test_a_profile_whose_addressing_contradicts_its_modality_is_refused():
    magic = magic_reference()
    wrong = DeviceProfile(**{**{f.name: getattr(magic, f.name)
                                for f in magic.__dataclass_fields__.values()},
                             "addressing": "spatial"})
    with pytest.raises(DeviceProfileError, match="frequency space"):
        get_modality(magic.modality).validate(wrong)


def test_ions_that_are_not_spectrally_resolved_are_refused():
    """頻譜定址特有的失敗模式：兩顆離子太近就沒有個別定址可言。"""
    base = magic_reference(2)
    crowded = DeviceProfile.from_dict({
        **base.to_dict(),
        "qubits": [
            {"qubit": 0, "values": {**base.calibration(0), "freq_offset_mhz": 0.0}},
            {"qubit": 1, "values": {**base.calibration(1), "freq_offset_mhz": 0.02}},
        ],
    })
    with pytest.raises(DeviceProfileError, match="Spectral addressing needs the ions resolved"):
        get_modality(base.modality).validate(crowded)


def test_a_circuit_too_wide_for_the_device_is_refused_not_truncated():
    with pytest.raises(CompileError, match="refused rather than truncated"):
        compile_qasm("qubit[4] q;\nx q[0];\nmeasure q[0];\n", magic_reference(2))


# --- laser-free 的界線 --------------------------------------------------------

def test_laser_free_means_gates_and_the_schedule_says_so():
    """laser-free 在文獻裡指的是同調控制。讀出仍然是光學的。

    這個限制太容易在轉述時消失，所以它跟著編譯產物走。
    """
    schedule = compile_qasm(BELL_QASM, magic_reference())
    assert magic_reference().laser_free_scope == LASER_FREE_GATES
    assert any("laser-free applies to coherent control only" in note for note in schedule.notes)
    assert any("still laser-based" in note for note in schedule.notes)


def test_the_reference_numbers_are_labelled_as_literature_not_measurement():
    schedule = compile_qasm(BELL_QASM, magic_reference())
    assert any("arXiv:2403.04730" in note for note in schedule.notes)
    assert any("not measurements taken on this device" in note or
               "no value here was measured by this platform" in note
               for note in schedule.notes)


def test_the_raman_profile_does_not_claim_to_be_laser_free():
    assert raman_reference().laser_free_scope == LASER_FREE_NONE


def test_measuring_without_a_readout_channel_is_refused():
    """laser-free 的驅動不會順便附贈讀出。"""
    base = magic_reference()
    no_readout = DeviceProfile.from_dict({
        **base.to_dict(),
        "channels": [c for c in base.to_dict()["channels"] if c["role"] != "readout"],
    })
    with pytest.raises(CompileError, match="readout is still optical"):
        compile_qasm(BELL_QASM, no_readout)


# --- 編譯的往返 ---------------------------------------------------------------

def test_compiling_then_reconstructing_returns_the_original_angles(profile):
    """單向的編譯器沒有任何東西能證明它算對了。"""
    original = parse_qasm(BELL_QASM).lower()
    rebuilt = reconstruct_program(compile_program(original, profile), profile)

    assert len(rebuilt.ops) == len(original.ops)
    for before, after in zip(original.ops, rebuilt.ops):
        assert after.kind == before.kind
        assert after.qubits == before.qubits
        assert after.angle == pytest.approx(before.angle, abs=1e-9)


def test_a_profile_survives_a_serialisation_round_trip(profile):
    """證據裡要放得下整份 profile，否則只記得一個可能已經改過的名字。"""
    assert DeviceProfile.from_dict(profile.to_dict()).to_dict() == profile.to_dict()


# --- arbitrary scan ----------------------------------------------------------

def test_every_documented_address_scope_exists(profile):
    known = addresses(compile_qasm(BELL_QASM, profile))
    scopes = {a.split(".", 1)[0].split(":", 1)[0] for a in known}
    assert {"global", "qubit", "channel", "op", "gate"} <= scopes


def test_a_mistyped_address_is_refused_with_a_suggestion(profile):
    schedule = compile_qasm(BELL_QASM, profile)
    with pytest.raises(ScheduleError, match="did you mean"):
        apply(schedule, "gate:rx", "duration_uss", 1.0)


def test_a_mistyped_axis_is_caught_before_the_first_point(profile):
    """打錯位址的症狀是一條完美的平線——那是最容易被當成結果的東西。"""
    schedule = compile_qasm(BELL_QASM, profile)
    with pytest.raises(ScheduleError):
        validate_axes(schedule, (ScanAxis("gate:rx", "durationn", 0.0, 1.0, 3),))


def test_lengthening_a_pulse_pushes_the_later_pulses_back(profile):
    """漏掉重排的症狀是脈衝重疊：模擬裡只是曲線怪怪的，真機上是兩個訊號同時上線。"""
    schedule = compile_qasm(BELL_QASM, profile)
    before = schedule.duration_us
    after = apply(schedule, "op:0", "duration_us", schedule.ops[0].duration_us + 50.0)
    assert after.duration_us == pytest.approx(before + 50.0)
    assert _no_overlap_within_a_channel(after)


def test_the_detection_window_is_shared_by_all_measured_ions(profile):
    """所有離子的螢光是同一次曝光收下來的，不是一顆一顆排隊。"""
    schedule = compile_qasm(BELL_QASM, profile)
    starts = {op.start_us for op in schedule.ops if op.origin_kind == MEASURE}
    assert len(starts) == 1


def test_the_compiler_and_the_scanner_use_the_same_time_model(profile):
    """兩邊各寫一份時間模型是很典型的漂移來源，而症狀非常難查。"""
    schedule = compile_qasm(BELL_QASM, profile)
    assert resequence(schedule).to_dict() == schedule.to_dict()


def test_an_n_dimensional_scan_has_the_product_shape(profile):
    axes = (ScanAxis("op:0", "duration_us", 0.0, 10.0, 5),
            ScanAxis("gate:xxphase", "duration_us", 100.0, 300.0, 3))
    schedule = compile_qasm(BELL_QASM, profile)
    points = list(sweep(schedule, axes))
    assert len(points) == 15 == len(grid(axes))
    assert [p[1] for p in points] == grid(axes), "order must match itertools.product"


def test_scanning_changes_the_reconstructed_circuit(profile):
    """沒有反向路徑，掃描就掃不到模擬器，曲線會是一條平線。"""
    schedule = compile_qasm(BELL_QASM, profile)
    stretched = apply(schedule, "op:0", "duration_us", schedule.ops[0].duration_us * 2.0)
    before = reconstruct_program(schedule, profile).ops[0].angle
    after = reconstruct_program(stretched, profile).ops[0].angle
    assert after == pytest.approx(2.0 * before)


def _no_overlap_within_a_channel(schedule) -> bool:
    by_channel: dict[str, list] = {}
    for op in schedule.ops:
        by_channel.setdefault(op.channel, []).append(op)
    for ops in by_channel.values():
        ordered = sorted(ops, key=lambda o: o.start_us)
        for left, right in zip(ordered, ordered[1:]):
            # 相等起點是允許的（同一個原語、同一個偵測窗）；交錯不是。
            if left.start_us != right.start_us and left.end_us > right.start_us + 1e-9:
                return False
    return True


# --- 理想模擬器 ---------------------------------------------------------------

def test_h_lowering_preserves_the_plus_state_relative_phase():
    state = simulate(parse_qasm("qubit[1] q; h q[0];").lower())

    _assert_state_up_to_global_phase(
        state.amplitudes,
        [1 / math.sqrt(2), 1 / math.sqrt(2)],
    )


def test_bell_phi_plus_lowering_preserves_the_declared_relative_phase():
    state = simulate(parse_qasm(BELL_QASM).lower())

    _assert_state_up_to_global_phase(
        state.amplitudes,
        [1 / math.sqrt(2), 0, 0, 1 / math.sqrt(2)],
    )


def test_t_lowering_preserves_ramsey_interference_not_just_z_counts():
    state = simulate(parse_qasm("qubit[1] q; h q[0]; t q[0]; h q[0];").lower())
    phase = complex(math.cos(math.pi / 4), math.sin(math.pi / 4))

    _assert_state_up_to_global_phase(
        state.amplitudes,
        [(1 + phase) / 2, (1 - phase) / 2],
    )


@pytest.mark.parametrize(("gate", "marked_phase"), [
    ("cz q[0], q[1]", -1 + 0j),
    ("cp(pi/2) q[0], q[1]", 1j),
])
def test_controlled_phase_lowering_preserves_relative_phase(
    gate: str, marked_phase: complex,
):
    state = simulate(parse_qasm(
        f"qubit[2] q; h q[0]; h q[1]; {gate};"
    ).lower())

    _assert_state_up_to_global_phase(
        state.amplitudes,
        [0.5, 0.5, 0.5, 0.5 * marked_phase],
    )


def test_cry_lowering_rotates_only_when_the_control_is_one():
    angle = math.pi / 3
    state = simulate(parse_qasm(
        f"qubit[2] q; x q[0]; cry({angle}) q[0], q[1];"
    ).lower())

    _assert_state_up_to_global_phase(
        state.amplitudes,
        [0, math.cos(angle / 2), 0, math.sin(angle / 2)],
    )


def test_swap_and_ccx_lowerings_have_the_expected_truth_table_actions():
    swapped = simulate(parse_qasm(
        "qubit[2] q; x q[0]; swap q[0], q[1];"
    ).lower())
    toffoli = simulate(parse_qasm(
        "qubit[3] q; x q[0]; x q[1]; ccx q[0], q[1], q[2];"
    ).lower())

    assert swapped.probabilities()[0b10] == pytest.approx(1.0, abs=1e-9)
    assert toffoli.probabilities()[0b111] == pytest.approx(1.0, abs=1e-9)


def test_ccx_lowering_does_not_add_basis_dependent_phase():
    state = simulate(parse_qasm(
        "qubit[3] q; h q[0]; h q[1]; h q[2]; ccx q[0], q[1], q[2];"
    ).lower())

    _assert_state_up_to_global_phase(
        state.amplitudes,
        [1 / math.sqrt(8)] * 8,
    )

def test_the_compiled_bell_circuit_really_is_a_bell_state(profile):
    state = simulate(reconstruct_program(compile_qasm(BELL_QASM, profile), profile))
    probabilities = state.probabilities()
    assert probabilities[0] == pytest.approx(0.5, abs=1e-9)
    assert probabilities[3] == pytest.approx(0.5, abs=1e-9)
    assert probabilities[1] == pytest.approx(0.0, abs=1e-9)
    assert probabilities[2] == pytest.approx(0.0, abs=1e-9)


def test_bit_order_is_q0_least_significant():
    """兩份程式碼各自假設一種位元順序，症狀只是「分佈長得不太一樣」。"""
    state = simulate(parse_qasm("qubit[2] q;\nx q[1];\n").lower())
    assert state.probabilities()[0b10] == pytest.approx(1.0)


def test_sampling_is_deterministic_for_a_given_seed():
    import random

    state = simulate(parse_qasm(BELL_QASM).lower())
    first = sample_counts(state, (0, 1), 500, random.Random(7))
    second = sample_counts(state, (0, 1), 500, random.Random(7))
    assert first == second
    assert sum(first) == 500


def test_the_state_vector_refuses_to_grow_without_bound():
    with pytest.raises(Exception, match="exceeds the cap|must be in 1|12-bit limit"):
        simulate(parse_qasm("qubit[20] q;\nx q[0];\n").lower())


def test_an_ideal_simulation_of_idle_does_nothing_which_is_the_point():
    """真實系統的 idle 會退相干，這裡不會。這是模擬器最重要的限制之一。"""
    program = parse_qasm("qubit[1] q;\nrx(pi/2) q[0];\ndelay[100us] q[0];\n").lower()
    assert simulate(program).marginal(0) == pytest.approx(0.5, abs=1e-9)


def test_native_op_rejects_a_two_qubit_gate_on_one_ion():
    with pytest.raises(CircuitError, match="same qubit twice"):
        NativeOp(kind=XXPHASE, q1=1, q2=1, angle=0.1)


def test_native_op_rejects_a_second_target_on_a_single_qubit_gate():
    with pytest.raises(CircuitError, match="single-qubit"):
        NativeOp(kind=RX, q1=0, q2=1, angle=0.1)
