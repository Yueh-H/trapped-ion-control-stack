"""「編譯但不執行」——給前端與 CLI 用的唯讀查詢。

**這個檔案存在，是為了讓服務層不必知道編譯這件事。**
架構規則 A3 說服務層不得有業務規則；一個在 HTTP handler 裡呼叫
``parse_qasm`` 然後組排程摘要的實作，違反的不只是那條測試，
而是「HTTP 觸發與 CLI 觸發必須是同一套行為」這個目的。

前端需要它的理由很具體：**掃描軸要指到編譯產物上的位址**，
而那些位址在編譯之前不存在。沒有這個端點，前端只能讓使用者自己打字，
打錯了要等到送出執行才知道。
"""

from __future__ import annotations

from typing import Any

from ..contracts.circuit import GATE_CODE, MEASURE, NATIVE_OPS, Circuit, NativeProgram, parse_qasm
from ..contracts.device import DeviceProfile
from ..contracts.schedule import PulseSchedule, SWEEPABLE_PULSE_FIELDS, addresses, apply
from .core import compile_program


def describe_program(qasm: str, profile: DeviceProfile, *,
                     overrides: dict[str, Any] | None = None,
                     max_addresses: int = 400) -> dict[str, Any]:
    """編譯一份電路，回傳摘要、時序表與可掃描位址。**不執行任何東西。**

    ``overrides`` 與執行時走的是同一個位址空間與同一個 :func:`apply`，
    所以介面上那張時序表**看到的就是會被送去執行的東西**。
    如果預覽走另一條路徑，「我改的那格有沒有生效」就只能靠跑一次來確認。

    ``max_addresses`` 存在的理由：位址數隨脈衝數線性成長，
    一個幾百閘的電路會產生數千個位址。把它們全部塞進一個 JSON 回應
    對前端沒有幫助，而且會讓這個端點變成一個意外的記憶體放大器。
    截斷時會**明說**截了多少（見 ``addresses_truncated``）——
    靜默截斷會讓使用者以為某個位址不存在。
    """
    circuit = parse_qasm(qasm)
    program = circuit.lower()
    schedule = compile_program(program, profile)
    override_values = overrides or {}
    for address in sorted(override_values):
        block, _, param = str(address).rpartition(".")
        if not block or not param:
            raise ValueError(f"override key {address!r} is not an address like 'op:3.duration_us'")
        schedule = apply(schedule, block, param, float(override_values[address]))
    return describe_schedule(
        schedule,
        n_qubits=program.n_qubits,
        native_ops=len(program.ops),
        op_counts=program.counts_by_kind(),
        two_qubit_pairs=program.two_qubit_pairs,
        max_addresses=max_addresses,
        abstract_circuit=_describe_abstract_circuit(circuit),
        primitive_circuit=_describe_primitive_circuit(program),
    )


def _describe_abstract_circuit(circuit: Circuit) -> dict[str, Any]:
    operations = []
    classes: set[str] = set()
    for index, (kind, qubits, angle) in enumerate(circuit.gates):
        gate_class = (
            "measurement" if kind == MEASURE
            else "primitive" if kind in NATIVE_OPS
            else "abstract"
        )
        classes.add(gate_class)
        operations.append({
            "index": index,
            "kind": kind,
            "gate_class": gate_class,
            "qubits": list(qubits),
            "angle": float(angle),
        })
    circuit_class = (
        "empty" if not operations
        else next(iter(classes)) if len(classes) == 1
        else "mixed"
    )
    return {
        "representation": "abstract",
        "name": circuit.name,
        "n_qubits": circuit.n_qubits,
        "operation_count": len(operations),
        "circuit_class": circuit_class,
        "operations": operations,
    }


def describe_abstract_circuit(qasm: str) -> dict[str, Any]:
    """Return the compiler-owned abstract representation without a device profile.

    This is the bounded, read-only seam used by circuit-library previews.  Keeping
    the description here prevents GUI galleries from independently interpreting
    QASM or inventing a second gate-classification rule.
    """

    return _describe_abstract_circuit(parse_qasm(qasm))


def _describe_primitive_circuit(program: NativeProgram) -> dict[str, Any]:
    return {
        "representation": "primitive",
        "source": program.source,
        "n_qubits": program.n_qubits,
        "operation_count": len(program.ops),
        "target_gate_set": list(NATIVE_OPS),
        "operation_counts": program.counts_by_kind(),
        "operations": [
            {
                "index": index,
                "kind": op.kind,
                "gate_class": "measurement" if op.kind == MEASURE else "primitive",
                "qubits": list(op.qubits),
                "angle": float(op.angle),
                "gate_code": GATE_CODE[op.kind],
            }
            for index, op in enumerate(program.ops)
        ],
        "kernel_event_table": program.flatten(),
    }


def describe_schedule(
    schedule: PulseSchedule, *, n_qubits: int, native_ops: int,
    op_counts: dict[str, int], two_qubit_pairs: tuple[tuple[int, int], ...] = (),
    max_addresses: int = 400,
    abstract_circuit: dict[str, Any] | None = None,
    primitive_circuit: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Serialize an already-compiled schedule for every non-HTTP consumer."""
    known = addresses(schedule)
    result = {
        "device_id": schedule.device_id,
        "modality": schedule.modality,
        "n_qubits": n_qubits,
        "native_ops": native_ops,
        "op_counts": op_counts,
        "pulses": len(schedule.ops),
        "duration_us": schedule.duration_us,
        "channels": list(schedule.channels()),
        "readout_qubits": list(schedule.readout_qubits),
        "two_qubit_pairs": [list(pair) for pair in two_qubit_pairs],
        "notes": list(schedule.notes),
        "addresses": list(known[:max_addresses]),
        "addresses_total": len(known),
        "addresses_truncated": max(0, len(known) - max_addresses),
        "sweepable_fields": list(SWEEPABLE_PULSE_FIELDS),
        # 給介面畫時序表用的**逐列**資料。它與 schedule.ops 是同一組東西，
        # 只是每一列都附上自己的位址——這樣表格上的每一格都知道
        # 「改我等於改哪個位址」，而那個位址與掃描軸用的是同一個空間。
        "timing": [
            {
                "index": index,
                "address_prefix": f"op:{index}",
                "origin_kind": op.origin_kind,
                "origin_index": op.origin_index,
                "block_id": op.block_id,
                "qubits": list(op.qubits),
                "channel": op.channel,
                "start_us": op.start_us,
                "duration_us": op.duration_us,
                "freq_mhz": op.freq_mhz,
                "amplitude": op.amplitude,
                "phase_turns": op.phase_turns,
                "pm_freq_mhz": op.pm_freq_mhz,
                "pm_depth": op.pm_depth,
                "detuning_mhz": op.detuning_mhz,
                "envelope": op.envelope,
            }
            for index, op in enumerate(schedule.ops)
        ],
        "gate_groups": sorted({op.origin_kind for op in schedule.ops if op.origin_kind}),
        "globals": dict(sorted(schedule.globals.items())),
        "qubit_params": {str(q): dict(sorted(v.items()))
                         for q, v in sorted(schedule.qubit_params.items())},
        "schedule": schedule.to_dict(),
    }
    if abstract_circuit is not None:
        result["abstract_circuit"] = abstract_circuit
    if primitive_circuit is not None:
        result["primitive_circuit"] = primitive_circuit
    return result
