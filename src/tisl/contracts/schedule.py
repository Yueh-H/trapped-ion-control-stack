"""裝置無關的脈衝排程，以及**讓任意參數都能被掃描**的位址空間。

## 為什麼要有一層 schedule

如果編譯器直接產生 ARTIQ 呼叫，那麼「掃描一個編譯過的電路」就只能靠
重新編譯 N 次，而且沒有任何東西可以在編譯後、執行前被檢查。
中間隔一層純資料的排程之後：

* 掃描 = 對排程做參數替換（不重編譯，也不重跑 parser）
* 等價比對 = 比對兩份排程（見 D3）
* preflight = 在花掉儀器時間之前檢查位址存不存在

## 參數位址：arbitrary scan 的地基

一條掃描軸要能指到排程裡的**任何**一個數。位址語法沿用既有的
``ScanAxis(block, param, ...)``，不需要改契約：

===================  ==============================  ==============================
``block``            ``param``                       指到什麼
===================  ==============================  ==============================
``global``           ``cool_us`` / ``detect_us`` …   排程層級的參數
``qubit:2``          ``t_pi_us`` / ``freq_mhz`` …    第 2 顆離子的校正值
``channel:mw_ind``   ``amp`` / ``att_db`` / …        某條通道的設定
``op:5``             ``duration_us`` / ``phase_turns``  第 5 個脈衝
``gate:rx``          ``duration_us`` / …             所有由 rx 產生的脈衝（一起動）
===================  ==============================  ==============================

``gate:`` 這一列是實務上最常用的：「把所有 RX 的脈衝長度一起掃」正是
在量 π 時間。逐個 ``op:`` 指定會讓一條軸變成三十條。

**位址打錯是 fail-closed 的。** :func:`resolve` 找不到就 raise，
而且訊息會列出最接近的候選——不會靜默地掃了一個不存在的東西然後
得到一條平的曲線。
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field, replace
from typing import Any

#: 包絡形狀。名字是契約的一部分（會進證據包），不是註解。
ENVELOPE_SQUARE = "square"
ENVELOPE_GAUSSIAN = "gaussian"
ENVELOPE_BLACKMAN = "blackman"
ENVELOPES: tuple[str, ...] = (ENVELOPE_SQUARE, ENVELOPE_GAUSSIAN, ENVELOPE_BLACKMAN)


class ScheduleError(ValueError):
    """排程或參數位址不合法。"""


@dataclass(frozen=True, slots=True)
class PulseOp:
    """一段脈衝。**純資料**——它不知道任何裝置驅動的存在。

    ``freq_mhz`` 的意義由 modality 決定：對 Raman 是 AOM 的射頻，
    對微波近場是相對於載波的中頻偏移。這個差別寫在 modality 裡，
    不寫在這裡——否則這個型別就綁死了一種硬體。
    """

    channel: str
    start_us: float
    duration_us: float
    freq_mhz: float = 0.0
    phase_turns: float = 0.0
    amplitude: float = 0.0
    envelope: str = ENVELOPE_SQUARE
    #: 相位調變。``pm_freq_mhz = 0`` 代表沒有調變（一般脈衝）。
    #:
    #: 這兩個欄位不是為了完整性而加的：MAGIC 的雙量子位元閘就是
    #: 「一道相位調變的連續場」，調變深度是它的主要校正量
    #: （PRX 15, 021079：Ω₂/Ω₁ ≈ 0.75）。沒有這兩個欄位，
    #: 那個閘只能被表示成一段沒有內容的方波。
    pm_freq_mhz: float = 0.0
    pm_depth: float = 0.0
    #: 相對通道載波的額外失諧。雙色邊帶（MS）用它表示紅/藍邊帶。
    detuning_mhz: float = 0.0
    #: 這個脈衝是為了哪一個原生原語而生的。掃描位址 ``gate:<kind>`` 靠它。
    origin_kind: str = ""
    #: 產生它的原生原語在程式中的索引。用來回溯「這段波形是哪一行造成的」。
    origin_index: int = -1
    qubits: tuple[int, ...] = ()
    #: 產生這段脈衝的 sequence block instance。與 ``origin_kind`` 分開：
    #: 一個 gate-operation block 內可以同時有 rx、xxphase 等多種原語。
    block_id: str = ""

    def __post_init__(self) -> None:
        if not self.channel:
            raise ScheduleError("a pulse must name its channel")
        if self.duration_us < 0.0:
            raise ScheduleError(f"{self.channel}: negative duration {self.duration_us}")
        if self.start_us < 0.0:
            raise ScheduleError(f"{self.channel}: negative start {self.start_us}")
        if self.envelope not in ENVELOPES:
            raise ScheduleError(f"unknown envelope {self.envelope!r}; known: {list(ENVELOPES)}")

    @property
    def end_us(self) -> float:
        return self.start_us + self.duration_us


#: 可以被掃描的 PulseOp 欄位。不開放 ``channel`` / ``envelope``——
#: 掃描一個離散的通道名不是掃描，是換一個排程。
SWEEPABLE_PULSE_FIELDS: tuple[str, ...] = (
    "start_us", "duration_us", "freq_mhz", "phase_turns", "amplitude",
    "pm_freq_mhz", "pm_depth", "detuning_mhz",
)


@dataclass(frozen=True, slots=True)
class PulseSchedule:
    """一份編譯完成的排程。

    ``globals`` / ``qubit_params`` / ``channel_params`` 是**編譯器解析過的
    校正值**，留在排程裡有兩個理由：掃描要能指到它們，
    而且證據要能回答「這次跑的時候 q2 的 π 時間是多少」。
    """

    ops: tuple[PulseOp, ...]
    modality: str
    device_id: str
    globals: dict[str, float] = field(default_factory=dict)
    qubit_params: dict[int, dict[str, float]] = field(default_factory=dict)
    channel_params: dict[str, dict[str, float]] = field(default_factory=dict)
    #: 通道角色由 profile 明確宣告，runner 不從名稱猜用途。
    channel_roles: dict[str, str] = field(default_factory=dict)
    readout_qubits: tuple[int, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def duration_us(self) -> float:
        return max((op.end_us for op in self.ops), default=0.0)

    def channels(self) -> tuple[str, ...]:
        return tuple(sorted({op.channel for op in self.ops}))

    def ops_for_kind(self, kind: str) -> tuple[int, ...]:
        return tuple(i for i, op in enumerate(self.ops) if op.origin_kind == kind)

    def to_dict(self) -> dict[str, Any]:
        return {
            "modality": self.modality,
            "device_id": self.device_id,
            "globals": dict(sorted(self.globals.items())),
            "qubit_params": {str(q): dict(sorted(v.items())) for q, v in sorted(self.qubit_params.items())},
            "channel_params": {k: dict(sorted(v.items())) for k, v in sorted(self.channel_params.items())},
            "channel_roles": dict(sorted(self.channel_roles.items())),
            "readout_qubits": list(self.readout_qubits),
            "notes": list(self.notes),
            "ops": [
                {
                    "channel": op.channel, "start_us": op.start_us, "duration_us": op.duration_us,
                    "freq_mhz": op.freq_mhz, "phase_turns": op.phase_turns,
                    "amplitude": op.amplitude, "envelope": op.envelope,
                    "pm_freq_mhz": op.pm_freq_mhz, "pm_depth": op.pm_depth,
                    "detuning_mhz": op.detuning_mhz,
                    "origin_kind": op.origin_kind, "origin_index": op.origin_index,
                    "qubits": list(op.qubits), "block_id": op.block_id,
                }
                for op in self.ops
            ],
        }

    def flatten(self) -> dict[str, list[Any]]:
        """平行陣列，給 ARTIQ kernel 用。與 ``NativeProgram.flatten`` 同樣的理由。"""
        return {
            "channel": [op.channel for op in self.ops],
            "start_mu": [round(op.start_us * 1000.0) for op in self.ops],
            "duration_mu": [round(op.duration_us * 1000.0) for op in self.ops],
            "freq_hz": [op.freq_mhz * 1e6 for op in self.ops],
            "phase_turns": [op.phase_turns for op in self.ops],
            "amplitude": [op.amplitude for op in self.ops],
        }


# --- 參數位址 ---------------------------------------------------------------

def addresses(schedule: PulseSchedule) -> tuple[str, ...]:
    """這份排程上**所有**可掃描的位址。preflight 與錯誤訊息都用它。"""
    found: list[str] = [f"global.{name}" for name in sorted(schedule.globals)]
    for qubit, params in sorted(schedule.qubit_params.items()):
        found += [f"qubit:{qubit}.{name}" for name in sorted(params)]
    for channel, params in sorted(schedule.channel_params.items()):
        found += [f"channel:{channel}.{name}" for name in sorted(params)]
    for index in range(len(schedule.ops)):
        found += [f"op:{index}.{name}" for name in SWEEPABLE_PULSE_FIELDS]
    for kind in sorted({op.origin_kind for op in schedule.ops if op.origin_kind}):
        found += [f"gate:{kind}.{name}" for name in SWEEPABLE_PULSE_FIELDS]
    for block_id in sorted({op.block_id for op in schedule.ops if op.block_id}):
        found += [f"block:{block_id}.{name}" for name in SWEEPABLE_PULSE_FIELDS]
    return tuple(found)


def resolve(schedule: PulseSchedule, block: str, param: str) -> None:
    """位址存不存在。不存在就 raise，並附上最接近的候選。"""
    address = f"{block}.{param}"
    known = addresses(schedule)
    if address in known:
        return
    close = difflib.get_close_matches(address, known, n=4, cutoff=0.5)
    raise ScheduleError(
        f"scan axis {address!r} does not address anything in this schedule"
        + (f"; did you mean {close}?" if close else f"; known scopes: {sorted({a.split('.')[0] for a in known})}")
    )


def apply(schedule: PulseSchedule, block: str, param: str, value: float) -> PulseSchedule:
    """把一個位址設成 ``value``，回傳新的排程。**不就地修改。**

    掃描的每個點都是一份獨立的排程；就地修改會讓「第 7 個點跑的是什麼」
    這個問題在事後無法回答。
    """
    resolve(schedule, block, param)

    if block == "global":
        return replace(schedule, globals={**schedule.globals, param: value})

    scope, _, key = block.partition(":")

    if scope == "qubit":
        qubit = int(key)
        params: dict[int, dict[str, float]] = {
            **schedule.qubit_params,
            qubit: {**schedule.qubit_params[qubit], param: value},
        }
        return replace(schedule, qubit_params=params)

    if scope == "channel":
        channel_params: dict[str, dict[str, float]] = {
            **schedule.channel_params,
            key: {**schedule.channel_params[key], param: value},
        }
        return replace(schedule, channel_params=channel_params)

    if scope == "op":
        index = int(key)
        ops = list(schedule.ops)
        ops[index] = _replace_pulse_parameter(ops[index], param, value)
        return resequence(replace(schedule, ops=tuple(ops)))

    if scope == "gate":
        ops = [
            _replace_pulse_parameter(op, param, value) if op.origin_kind == key else op
            for op in schedule.ops
        ]
        return resequence(replace(schedule, ops=tuple(ops)))

    if scope == "block":
        ops = [
            _replace_pulse_parameter(op, param, value) if op.block_id == key else op
            for op in schedule.ops
        ]
        return resequence(replace(schedule, ops=tuple(ops)))

    raise ScheduleError(f"unknown address scope {scope!r}")


def _replace_pulse_parameter(op: PulseOp, param: str, value: float) -> PulseOp:
    """Typed replacement for the closed sweepable PulseOp field set."""

    if param == "start_us":
        return replace(op, start_us=value)
    if param == "duration_us":
        return replace(op, duration_us=value)
    if param == "freq_mhz":
        return replace(op, freq_mhz=value)
    if param == "phase_turns":
        return replace(op, phase_turns=value)
    if param == "amplitude":
        return replace(op, amplitude=value)
    if param == "pm_freq_mhz":
        return replace(op, pm_freq_mhz=value)
    if param == "pm_depth":
        return replace(op, pm_depth=value)
    if param == "detuning_mhz":
        return replace(op, detuning_mhz=value)
    raise ScheduleError(f"pulse parameter {param!r} is not sweepable")


def apply_all(schedule: PulseSchedule, assignments: dict[tuple[str, str], float]) -> PulseSchedule:
    for (block, param), value in assignments.items():
        schedule = apply(schedule, block, param, value)
    return schedule


#: 讀出的 origin_kind。時間模型對它有一條特例（見 :func:`resequence`）。
_MEASURE_KIND = "measure"


def resequence(schedule: PulseSchedule) -> PulseSchedule:
    """依時間模型重算每個脈衝的起點。

    **這是整個平台唯一的時間模型實作。** 編譯器產生排程時呼叫它，
    掃描改過參數之後也呼叫它——兩邊各寫一份是很典型的漂移來源，
    而漂移的症狀是「掃描到某個值之後波形開始重疊」，非常難查。

    規則有三條：

    1. 同一個原生原語產生的脈衝**同時開始**（XX 會同時驅動兩顆離子）。
    2. 不同原語一個接一個。這個平台**沒有**平行閘排程——結構上做得到，
       但沒有測試覆蓋，所以不假裝有。
    3. 例外：**連續的 measure 共用同一個偵測窗**。所有離子的螢光是同一次
       曝光收下來的；把 8 顆離子的讀出串成 8 段會讓總時間差 8 倍。
       這是一條有物理依據的窄規則，不是通用的平行化。
    """
    ops = list(schedule.ops)
    if not ops:
        return schedule

    order = sorted(range(len(ops)), key=lambda i: (ops[i].start_us, i))
    cursor = ops[order[0]].start_us
    group_end = cursor
    previous_key: object = None
    previous_kind = ""

    for index in order:
        op = ops[index]
        key = (op.origin_index, op.origin_kind)
        if key != previous_key:
            merged_measure = op.origin_kind == _MEASURE_KIND and previous_kind == _MEASURE_KIND
            if not merged_measure:
                cursor = group_end
            previous_key = key
            previous_kind = op.origin_kind
        ops[index] = replace(op, start_us=cursor)
        group_end = max(group_end, cursor + op.duration_us)
    return replace(schedule, ops=tuple(ops))
