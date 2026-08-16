"""存起來的掃描設定 —— 「上次那個 MS 閘時間掃描」要能一鍵叫回來。

一個掃描設定就是一份**提交用的文件**：lane、軸、shots、seed、電路、
profile、覆寫。它與 :class:`tisl.contracts.RunConfig` 的欄位一一對應，
所以「載入一個設定」＝把表單填好，不是另一條執行路徑。

## 為什麼是唯讀

內建與檔案來源都是唯讀的。寫入端點需要先想清楚授權——而這個服務
目前**沒有任何認證**（見 capabilities.yaml 的 known_limitations）。
在那之前開一個會寫檔的 API，等於在區網上放一個匿名寫入點。

介面上的「另存」因此存在瀏覽器本機，並提供匯出 JSON——要共用就把
那個檔案放進 ``TISL_SCAN_DIR``（或 repo 的 ``scans/``）並提交。
這條界線是刻意的，不是還沒做完。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

#: 使用者掃描設定目錄的環境變數。
SCAN_DIR_ENV = "TISL_SCAN_DIR"
PARITY_PHASE_SCAN_ID = "18_magic_2q_parity_phase"
PARITY_PHASE_POINT_COUNT = 33

#: 一份掃描設定必須有的欄位。缺任何一個都拒絕——
#: 一個沒有軸的「掃描」不是掃描。
REQUIRED_KEYS = ("id", "title", "adapter", "axes")

_SEQUENCE_QASM = (
    "qubit[2] q;\nrx(pi) q[0];\ncx q[0], q[1];\n"
    "measure q[0];\nmeasure q[1];\n"
)
_PARITY_PHASE_QASM = (
    "OPENQASM 3.0;\n"
    'include "stdgates.inc";\n'
    "qubit[2] q;\n"
    "bit[2] c;\n"
    "h q[0];\n"
    "cx q[0], q[1];\n"
    "rz(0) q[0];\n"
    "h q[0];\n"
    "h q[1];\n"
    "measure q[0] -> c[0];\n"
    "measure q[1] -> c[1];\n"
)
_SEQUENCE_BLOCKS: list[dict[str, Any]] = [
    {"block_id": block_id, "instance_id": block_id, "enabled": True, "parameters": {}}
    for block_id in (
        "precooling", "doppler_cooling", "initialization", "gate_operation", "detection"
    )
]


def _reference_sequence() -> dict[str, Any]:
    return {"qasm": _SEQUENCE_QASM, "qubits": [0, 1], "blocks": _SEQUENCE_BLOCKS}


class ScanStoreError(ValueError):
    """掃描設定找不到、重複，或內容不合法。"""


def _scan(document: dict[str, Any], *, origin: str) -> dict[str, Any]:
    missing = [key for key in REQUIRED_KEYS if not document.get(key)]
    if missing:
        raise ScanStoreError(f"{origin}: scan configuration is missing {missing}")
    for index, axis in enumerate(document["axes"]):
        axis_missing = [k for k in ("block", "param", "start", "stop", "points") if k not in axis]
        if axis_missing:
            raise ScanStoreError(f"{origin}: axis {index} is missing {axis_missing}")
    if "extras" in document and not isinstance(document["extras"], dict):
        raise ScanStoreError(f"{origin}: extras must be an object")
    if "tags" in document and (
        not isinstance(document["tags"], list)
        or any(not isinstance(tag, str) or not tag.strip() for tag in document["tags"])
    ):
        raise ScanStoreError(f"{origin}: tags must be a list of non-empty strings")
    return {**document, "origin": origin}


#: 內建範例。它們的用途是**示範這個平台真的做得到的事**，
#: 所以每一個都對應到一條已經有測試覆蓋的路徑。
_BUILTIN: tuple[dict[str, Any], ...] = (
    {
        "id": "01_rabi_time_sim",
        "title": "Rabi 時間掃描（純 host 模擬）",
        "category": "Coherent control", "tags": ["rabi", "single-qubit", "microwave"],
        "note": "零相依。用來確認整條 pipeline 通了。",
        "adapter": "sim", "analysis": "rabi", "shots": 200, "seed": 20260806,
        "profile": "magic-reference", "qubits": [0, 1],
        "extras": {
            "experiment_model": "rabi",
            "model_parameters": {"t_pi": 4.2, "contrast": 1.0, "offset": 0.0},
        },
        "axes": [{"block": "raman", "param": "time", "start": 0.0, "stop": 12.0, "points": 25}],
    },
    {
        "id": "02_rabi_time_daxsim",
        "title": "Rabi 時間掃描（bundled clean-room ARTIQ-like kernel 模擬）",
        "category": "Coherent control", "tags": ["rabi", "kernel", "compatibility"],
        "note": "vanilla Python、零 vendor runtime 相依；與 01 用同一條 pipeline，只換 adapter。",
        "adapter": "artiq_sim", "analysis": "rabi", "shots": 200, "seed": 20260806,
        "axes": [{"block": "raman", "param": "time", "start": 0.0, "stop": 12.0, "points": 25}],
    },
    {
        "id": "03_magic_single_qubit_rabi",
        "title": "MAGIC 單量子位元 Rabi（掃第一個脈衝長度）",
        "category": "Coherent control", "tags": ["rabi", "MAGIC", "single-qubit"],
        "note": "laser-free profile。半週期應落在 1/(2·94.8 kHz) ≈ 5.27 us。",
        "adapter": "artiq_program", "analysis": "rabi", "shots": 200, "seed": 20260806,
        "qubits": [0, 1],
        "profile": "magic-reference",
        "qasm": "qubit[2] q;\nrx(pi) q[0];\ncx q[0], q[1];\nmeasure q[0];\nmeasure q[1];\n",
        "axes": [{"block": "op:0", "param": "duration_us", "start": 0.0, "stop": 12.0, "points": 25}],
    },
    {
        "id": "04_magic_ms_pm_depth",
        "title": "MAGIC 雙量子位元閘：掃相位調變深度 Ω₂/Ω₁",
        "category": "Two-qubit gates", "tags": ["MS", "MAGIC", "phase modulation"],
        "note": "文獻參考值 0.75（PRX 15, 021079）。這是這個閘的主要校正旋鈕。",
        "adapter": "artiq_program", "analysis": "linear", "shots": 200, "seed": 20260806,
        "qubits": [0, 1],
        "profile": "magic-reference",
        "qasm": "qubit[2] q;\nrx(pi) q[0];\ncx q[0], q[1];\nmeasure q[0];\nmeasure q[1];\n",
        "axes": [{"block": "gate:xxphase", "param": "pm_depth", "start": 0.4, "stop": 1.1, "points": 21}],
    },
    {
        "id": "05_magic_spectral_addressing",
        "title": "MAGIC 頻譜定址：掃 q1 的共振偏移",
        "category": "Spectroscopy", "tags": ["addressing", "frequency", "MAGIC"],
        "note": "梯度造成的離子間頻率差，文獻值 4.342 MHz。這一軸在雷射系統上沒有對應物。",
        "adapter": "artiq_program", "analysis": "linear", "shots": 150, "seed": 20260806,
        "qubits": [0, 1],
        "profile": "magic-reference",
        "qasm": "qubit[2] q;\nrx(pi) q[0];\ncx q[0], q[1];\nmeasure q[0];\nmeasure q[1];\n",
        "axes": [{"block": "qubit:1", "param": "freq_offset_mhz", "start": 3.8, "stop": 4.9, "points": 23}],
    },
    {
        "id": "06_raman_ms_gate_time",
        "title": "Raman MS 閘時間掃描",
        "category": "Two-qubit gates", "tags": ["MS", "Raman", "duration"],
        "note": "雷射 profile 的對照組：同一個電路、不同物理機制。",
        "adapter": "artiq_program", "analysis": "linear", "shots": 200, "seed": 20260806,
        "qubits": [0, 1],
        "profile": "raman-reference",
        "qasm": "qubit[2] q;\nrx(pi) q[0];\ncx q[0], q[1];\nmeasure q[0];\nmeasure q[1];\n",
        "axes": [{"block": "gate:xxphase", "param": "duration_us", "start": 100.0, "stop": 320.0, "points": 23}],
    },
    {
        "id": "07_magic_2d_duration_vs_pm",
        "title": "2 維：脈衝長度 × 調變深度",
        "category": "Two-qubit gates", "tags": ["2D", "MS", "optimization"],
        "note": "軸 2 是內圈，順序與其他 lane 的 itertools.product 一致。",
        "adapter": "artiq_program", "analysis": "snapshot", "shots": 60, "seed": 20260806,
        "qubits": [0, 1],
        "profile": "magic-reference",
        "qasm": "qubit[2] q;\nrx(pi) q[0];\ncx q[0], q[1];\nmeasure q[0];\nmeasure q[1];\n",
        "axes": [
            {"block": "op:0", "param": "duration_us", "start": 0.0, "stop": 10.0, "points": 6},
            {"block": "gate:xxphase", "param": "pm_depth", "start": 0.5, "stop": 1.0, "points": 4},
        ],
    },
    {
        "id": "08_failure_lab_stale_data",
        "title": "故障實驗室：陳舊資料",
        "category": "Diagnostics", "tags": ["failure injection", "stale data"],
        "note": "假硬體 lane。展示的是失敗如何被分類與收斂，不是 happy path。",
        "adapter": "fake_hardware", "analysis": "rabi", "shots": 50, "seed": 1,
        "axes": [{"block": "raman", "param": "time", "start": 0.0, "stop": 12.0, "points": 20}],
    },
    {
        "id": "09_sequence_cooling_frequency",
        "title": "Sequence：Doppler cooling frequency",
        "category": "Cooling & preparation", "tags": ["Doppler", "cooling", "frequency"],
        "note": "Registry-driven five-block sequence; sweep the cooling block frequency.",
        "adapter": "artiq_program", "analysis": "linear", "shots": 100, "seed": 20260806,
        "qubits": [0, 1],
        "profile": "magic-reference", "qasm": _SEQUENCE_QASM,
        "sequence": _reference_sequence(),
        "axes": [
            {"block": "block:doppler_cooling", "param": "freq_mhz",
             "start": -14.0, "stop": -6.0, "points": 9}
        ],
    },
    {
        "id": "10_sequence_gate_duration",
        "title": "Sequence：gate-operation duration",
        "category": "Sequence engineering", "tags": ["gate", "duration", "blocks"],
        "note": "Sweep every pulse produced by the gate-operation block through one block address.",
        "adapter": "artiq_program", "analysis": "rabi", "shots": 100, "seed": 20260806,
        "qubits": [0, 1],
        "profile": "magic-reference", "qasm": _SEQUENCE_QASM,
        "sequence": _reference_sequence(),
        "axes": [
            {"block": "block:gate_operation", "param": "duration_us",
             "start": 1.0, "stop": 12.0, "points": 12}
        ],
    },
    {
        "id": "11_sequence_detection_duration",
        "title": "Sequence：detection duration",
        "category": "Readout", "tags": ["detection", "readout", "duration"],
        "note": "Sweep the readout-window time while preserving the rest of the sequence.",
        "adapter": "artiq_program", "analysis": "linear", "shots": 100, "seed": 20260806,
        "qubits": [0, 1],
        "profile": "magic-reference", "qasm": _SEQUENCE_QASM,
        "sequence": _reference_sequence(),
        "axes": [
            {"block": "block:detection", "param": "duration_us",
             "start": 100.0, "stop": 700.0, "points": 7}
        ],
    },
    {
        "id": "12_ramsey_detuning_sim",
        "title": "Ramsey detuning fringe（synthetic）",
        "category": "Coherent control", "tags": ["Ramsey", "detuning", "phase"],
        "note": "掃 detuning 並擬合 fringe period；不是實機 coherence measurement。",
        "adapter": "sim", "analysis": "ramsey", "shots": 300, "seed": 20260806,
        "profile": "magic-reference", "qubits": [0],
        "extras": {
            "experiment_model": "ramsey",
            "model_parameters": {
                "period": 4.0, "center": 0.65, "contrast": 0.90, "phase_rad": 0.25,
            },
        },
        "axes": [{
            "block": "ramsey", "param": "detuning_khz",
            "start": -6.0, "stop": 6.0, "points": 41,
        }],
    },
    {
        "id": "13_carrier_spectroscopy_sim",
        "title": "Carrier spectroscopy（synthetic Lorentzian）",
        "category": "Spectroscopy", "tags": ["carrier", "Lorentzian", "frequency"],
        "note": "單一 synthetic carrier line；center/FWHM 是宣告參數，不是量測結果。",
        "adapter": "sim", "analysis": "lorentzian", "shots": 300, "seed": 20260806,
        "profile": "magic-reference", "qubits": [0],
        "extras": {
            "experiment_model": "lorentzian",
            "model_parameters": {
                "center": 1.8, "half_width": 2.4, "contrast": 0.90, "offset": 0.03,
            },
        },
        "axes": [{
            "block": "mw_drive", "param": "detuning_khz",
            "start": -12.0, "stop": 12.0, "points": 49,
        }],
    },
    {
        "id": "14_t1_relaxation_sim",
        "title": "T1 relaxation（synthetic decay）",
        "category": "Coherence", "tags": ["T1", "relaxation", "decay"],
        "note": "Synthetic population decay with declared τ=5.2 ms；不代表任何 physical T1。",
        "adapter": "sim", "analysis": "exponential_decay", "shots": 300,
        "seed": 20260806, "profile": "magic-reference", "qubits": [0],
        "extras": {
            "experiment_model": "exponential_decay",
            "model_parameters": {"tau": 5.2, "amplitude": 0.90, "offset": 0.05},
        },
        "axes": [{
            "block": "idle", "param": "duration_ms",
            "start": 0.0, "stop": 16.0, "points": 33,
        }],
    },
    {
        "id": "15_spin_echo_sim",
        "title": "Spin echo coherence（synthetic decay）",
        "category": "Coherence", "tags": ["spin echo", "coherence", "decay"],
        "note": "較長的 declared τ=18 ms，用來測試 echo workflow；不是 physical T2。",
        "adapter": "sim", "analysis": "exponential_decay", "shots": 300,
        "seed": 20260806, "profile": "magic-reference", "qubits": [0],
        "extras": {
            "experiment_model": "exponential_decay",
            "model_parameters": {"tau": 18.0, "amplitude": 0.90, "offset": 0.05},
        },
        "axes": [{
            "block": "spin_echo", "param": "duration_ms",
            "start": 0.0, "stop": 45.0, "points": 37,
        }],
    },
    {
        "id": "16_ms_correlated_population_sim",
        "title": "MS correlated population oscillation（synthetic）",
        "category": "Two-qubit gates", "tags": ["MS", "correlation", "two-qubit"],
        "note": "只模擬相關 population oscillation；不能推出 Bell-state 或 gate fidelity。",
        "adapter": "sim", "analysis": "rabi", "shots": 400, "seed": 20260806,
        "profile": "magic-reference", "qubits": [0, 1],
        "extras": {
            "experiment_model": "ms_population",
            "model_parameters": {
                "inversion_time": 313.0, "contrast": 0.94, "offset": 0.02,
            },
        },
        "axes": [{
            "block": "ms_gate", "param": "duration_us",
            "start": 0.0, "stop": 650.0, "points": 41,
        }],
    },
    {
        "id": "17_red_sideband_spectroscopy_sim",
        "title": "Red-sideband spectroscopy（synthetic Lorentzian）",
        "category": "Motional modes", "tags": ["red sideband", "motion", "Raman"],
        "note": "以 declared COM frequency 形成 synthetic red-sideband line；不是 thermometry。",
        "adapter": "sim", "analysis": "lorentzian", "shots": 350, "seed": 20260806,
        "profile": "raman-reference", "qubits": [0],
        "extras": {
            "experiment_model": "lorentzian",
            "model_parameters": {
                "center": -98.08, "half_width": 1.8, "contrast": 0.86, "offset": 0.04,
            },
        },
        "axes": [{
            "block": "red_sideband", "param": "detuning_khz",
            "start": -108.0, "stop": -88.0, "points": 51,
        }],
    },
    {
        "id": PARITY_PHASE_SCAN_ID,
        "title": "2Q parity phase scan（33-point closed cycle）",
        "category": "Two-qubit validation",
        "tags": ["parity", "phase scan", "Bell", "joint counts", "MAGIC"],
        "note": (
            "Prepare |Φ+⟩, sweep the compiled RZ analysis phase through one full "
            "turn, rotate both qubits into the analysis basis, and compute parity "
            "from typed joint counts. The 33rd point closes the 32-interval cycle; "
            "it is shown and checked but not double-weighted by the fit. Software "
            "counts do not prove physical Bell coherence, fidelity, or entanglement."
        ),
        "adapter": "artiq_program",
        "analysis": "parity_phase",
        "shots": 400,
        "seed": 20260806,
        "qubits": [0, 1],
        "profile": "magic-reference",
        "qasm": _PARITY_PHASE_QASM,
        "axes": [{
            "block": "gate:rz",
            "param": "phase_turns",
            "start": 0.0,
            "stop": 1.0,
            "points": PARITY_PHASE_POINT_COUNT,
        }],
    },
)


def builtin() -> dict[str, dict[str, Any]]:
    return {doc["id"]: _scan(doc, origin="builtin") for doc in _BUILTIN}


def from_directory(path: str | Path) -> dict[str, dict[str, Any]]:
    """讀一個目錄底下所有 ``*.json``。檔名必須等於 ``id``（與 profile 同一條規則）。"""
    directory = Path(path)
    if not directory.is_dir():
        raise ScanStoreError(f"scan directory {directory} does not exist")

    found: dict[str, dict[str, Any]] = {}
    for file in sorted(directory.glob("*.json")):
        try:
            document = json.loads(file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ScanStoreError(f"{file}: not valid JSON: {exc}") from exc
        scan = _scan(document, origin=f"file:{file.name}")
        if scan["id"] != file.stem:
            raise ScanStoreError(
                f"{file.name} declares id {scan['id']!r}; the file name and the id must match"
            )
        if scan["id"] in found:
            raise ScanStoreError(f"duplicate scan id {scan['id']!r} in {directory}")
        found[scan["id"]] = scan
    return found


def available(*, directory: str | Path | None = None) -> dict[str, dict[str, Any]]:
    scans = builtin()
    target = directory if directory is not None else os.environ.get(SCAN_DIR_ENV)
    if not target:
        return scans
    for scan_id, scan in from_directory(target).items():
        if scan_id in scans:
            raise ScanStoreError(
                f"{scan_id!r} exists both as a built-in example and in {target}; rename yours"
            )
        scans[scan_id] = scan
    return scans


def load(scan_id: str, *, directory: str | Path | None = None) -> dict[str, Any]:
    scans = available(directory=directory)
    try:
        return scans[scan_id]
    except KeyError:
        raise ScanStoreError(f"unknown scan {scan_id!r}; available: {sorted(scans)}") from None
