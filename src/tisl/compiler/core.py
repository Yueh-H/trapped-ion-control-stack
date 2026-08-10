"""編譯：原生程式 + 裝置設定檔 → 脈衝排程。

**這個檔案不知道任何物理。** 它只做三件事：

1. 先驗證 profile 能滿足這個 modality（在產生任何脈衝之前）
2. 逐個原生原語呼叫 modality 降階
3. 把時間軸接起來，並把 modality 的限制寫進排程

第 1 步的順序很重要：如果驗證發生在降階過程中，錯誤訊息會變成
「第 47 個閘失敗」而不是「這台機器沒有梯度設定」。前者要 debug，後者要修設定。
"""

from __future__ import annotations

from ..contracts.circuit import IDLE, MEASURE, XXPHASE, NativeOp, NativeProgram, parse_qasm
from ..contracts.device import DeviceProfile
from ..contracts.schedule import PulseOp, PulseSchedule, resequence
from .modalities import get_modality


class CompileError(ValueError):
    """電路無法在這台機器上被編譯。**不降級、不忽略。**"""


def compile_program(program: NativeProgram, profile: DeviceProfile) -> PulseSchedule:
    modality = get_modality(profile.modality)
    modality.validate(profile)

    if program.n_qubits > profile.n_qubits:
        raise CompileError(
            f"circuit needs {program.n_qubits} qubits but {profile.device_id} has "
            f"{profile.n_qubits}. This is refused rather than truncated."
        )

    # 降階只負責「一個原語長什麼樣」；時間軸交給 schedule.resequence——
    # 掃描改過參數之後走的是同一個函式，所以編譯出來的排程與掃描到一半的
    # 排程不可能有兩套時間模型。
    ops: list[PulseOp] = []
    for index, native in enumerate(program.ops):
        try:
            ops.extend(modality.lower(native, index, profile))
        except Exception as exc:  # noqa: BLE001 —— 一律轉成有上下文的編譯錯誤
            raise CompileError(
                f"op {index} ({native.kind} on q{list(native.qubits)}) cannot be lowered for "
                f"modality {profile.modality!r} on {profile.device_id}: {exc}"
            ) from exc

    return resequence(PulseSchedule(
        ops=tuple(ops),
        modality=profile.modality,
        device_id=profile.device_id,
        globals=dict(profile.globals),
        qubit_params={entry.qubit: dict(entry.values) for entry in profile.qubits},
        channel_params={
            spec.name: {"max_amplitude": spec.max_amplitude, "carrier_hz": spec.carrier_hz}
            for spec in profile.channels
        },
        channel_roles={spec.name: spec.role for spec in profile.channels},
        readout_qubits=tuple(sorted({op.q1 for op in program.ops if op.kind == MEASURE})),
        notes=tuple(profile.notes) + modality.limitations(profile),
    ))


def compile_qasm(qasm: str, profile: DeviceProfile) -> PulseSchedule:
    return compile_program(parse_qasm(qasm).lower(), profile)


def reconstruct_program(schedule: PulseSchedule, profile: DeviceProfile) -> NativeProgram:
    """排程 → 原生程式。**編譯的反方向。**

    存在的理由是掃描：掃描改的是排程（例如把所有 RX 拉長 20%），
    而理想模擬器吃的是電路。沒有這條反向路徑，掃描就掃不到模擬器，
    得到的會是一條平線——而平線看起來就像「這個電路對這個參數不敏感」。

    它也讓編譯器變成可檢查的：``compile → reconstruct`` 必須回到原來的角度。
    單向的編譯器沒有任何東西能證明它算對了。
    """
    modality = get_modality(profile.modality)
    ops: list[NativeOp] = []
    seen_origin: set[int] = set()

    for pulse in sorted(schedule.ops, key=lambda p: (p.origin_index, p.channel)):
        if pulse.origin_index in seen_origin or not pulse.origin_kind:
            # 一個原生原語可能降出多個脈衝（MS 的紅藍邊帶、XX 的兩顆離子）。
            # 反推只看第一個——它們共用同一個角度，多算一次會變成兩個閘。
            continue
        seen_origin.add(pulse.origin_index)

        if pulse.origin_kind == MEASURE:
            ops.append(NativeOp(kind=MEASURE, q1=pulse.qubits[0]))
        elif pulse.origin_kind == IDLE:
            ops.append(NativeOp(kind=IDLE, q1=pulse.qubits[0], angle=pulse.duration_us * 1e-6))
        elif pulse.origin_kind == XXPHASE:
            ops.append(NativeOp(kind=XXPHASE, q1=pulse.qubits[0], q2=pulse.qubits[1],
                                angle=modality.effective_angle(pulse, profile)))
        else:
            ops.append(NativeOp(kind=pulse.origin_kind, q1=pulse.qubits[0],
                                angle=modality.effective_angle(pulse, profile)))

    n_qubits = max((max(op.qubits) for op in ops), default=0) + 1
    return NativeProgram(ops=tuple(ops), n_qubits=max(n_qubits, 1),
                         source=f"reconstructed:{schedule.device_id}")
