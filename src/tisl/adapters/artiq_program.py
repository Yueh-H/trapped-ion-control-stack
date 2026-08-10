"""Fullstack clean-room lane: QASM → compile → scan → compatibility runtime.

``artiq_program`` is a legacy migration name.  This vendor-neutral Python lane
implements an ARTIQ-like experiment/device API shape, but imports neither ARTIQ
nor DAX and does not claim binary, compiler, gateware, or vendor compatibility.

這條 lane 與 :mod:`tisl.adapters.artiq_sim` 的差別，是「一支寫死的實驗」與
「一個編譯器加一個通用執行器」的差別。Clean-room ScheduleRunner
不知道自己在跑什麼電路。

## 執行什麼由**設定**決定，不由建構子決定

``RunConfig.extras`` 必須帶：

``qasm``
    電路原始碼。
``profile``
    裝置設定檔：參考設定的名字（``"magic"`` / ``"raman"``），
    或一份完整的 ``DeviceProfile.to_dict()``。

兩者都是 JSON-safe，所以它們**進得了 ``cfg.sha256()``**。
這不是潔癖：把電路放在 adapter 的建構子裡，證據包就只會記得
「跑了 artiq_program」，而回答不了「跑的是哪個電路、用的是哪組校正值」。

## 掃描什麼由軸的位址決定

``ScanAxis(block, param, ...)`` 直接定址編譯產物：

* ``ScanAxis("gate:rx", "duration_us", 0, 12, 25)`` —— 量 π 時間
* ``ScanAxis("gate:xxphase", "pm_depth", 0.5, 1.0, 11)`` —— 掃 MAGIC 閘的調變深度
* ``ScanAxis("qubit:1", "freq_offset_mhz", 4.2, 4.5, 21)`` —— 掃頻譜定址
* 兩條一起給就是 2 維，順序與其他 lane 的 ``itertools.product`` 一致

打錯的位址在**第一個點之前**就被拒絕（見
:func:`tisl.compiler.scan.validate_axes`）——不會靜默地掃了一個不存在的
東西然後得到一條完美的平線。

## 三個數字，三個來源，不混在一起

============  ================================================================
runner 量到    clean-room compatibility timeline 上的序列總長。
              adapter 拿它跟排程宣告的長度比對，不符即 ``compiler_mismatch``。
runner 讀到    deterministic synthetic counter，**與任何物理量子態無關**。
host 算出      理想狀態向量模擬（:mod:`tisl.simulation`）。有物理意義，但不是量測。
============  ================================================================

``readout_source`` 決定 ``y`` 用哪一個，而**兩者的限制都會被寫進證據包**。
"""

from __future__ import annotations

import random

from .. import __version__
from ..compiler import compile_program
from ..compiler.core import reconstruct_program
from ..compiler.scan import validate_axes
from ..contracts import (
    AdapterCapability,
    ClaimLevel,
    ControlProgramBindingError,
    LivePoint,
    PluginDescriptor,
    RunConfig,
    RunId,
    resolve_control_program_binding,
    sha256_of,
)
from ..contracts.circuit import parse_qasm
from ..contracts.device import DeviceProfile
from ..contracts.schedule import PulseSchedule, apply
from ..core.faults import Fault, FaultKind
from ..core.ports import PointSink
from ..kernels.contract import READOUT_EDGE_COUNTER, READOUT_HOST_MODEL, READOUT_SOURCES
from ..kernels.program_contract import (
    CHANNEL_CODES,
    CHANNEL_INERT,
    DS_AMPLITUDE,
    DS_BRIGHT_SHOTS,
    DS_CHANNEL_CODE,
    DS_COOL_US,
    DS_DURATION_MU,
    DS_FREQ_HZ,
    DS_N_OPS,
    DS_PHASE_TURNS,
    DS_PMT_THRESHOLD,
    DS_RAW_COUNTS,
    DS_SEQUENCE_SPAN_MU,
    DS_SCHEDULE_SHA256,
    DS_SHOTS,
    DS_START_MU,
    DS_USE_IMPLICIT_COOLING,
)
from ..simulation import sample_counts, simulate

#: 序列總長的容許誤差（machine unit）。每個 op 各自四捨五入到 mu，
#: 所以誤差會隨 op 數累積——容許值跟著 op 數走，不是一個定值。
SPAN_TOLERANCE_MU_PER_OP = 2

_COMMON_LIMITS: tuple[str, ...] = (
    "ARTIQ compiler, binary, gateware, or vendor-private protocol compatibility; "
    "this clean-room API-shape runtime does not run the ARTIQ compiler",
    "phase-modulated drive: the schedule carries pm_freq/pm_depth, but this runner only "
    "records them — synthesising a phase-modulated waveform needs DDS RAM profiles or an "
    "external AWG, which this lane does not drive",
    "any gate error: the ideal state-vector model has no decoherence, no crosstalk, "
    "no calibration error and no shot-to-shot drift",
    "cooling block waveform fidelity: the reference runner gates a synthetic cooling TTL; "
    "frequency, phase, and amplitude remain recorded schedule parameters rather than a "
    "physical laser waveform",
)

_READOUT_LIMITS: dict[str, tuple[str, ...]] = {
    READOUT_HOST_MODEL: (
        "that the readout is a measurement — outcome counts come from an ideal state-vector "
        "simulation of the reconstructed circuit, not from the photon counter",
    ),
    READOUT_EDGE_COUNTER: (
        "anything about state discrimination — the clean-room reference counter is a "
        "deterministic constant-rate photon source, independent of any physical qubit state",
    ),
}


def limits_for_readout(readout_source: str) -> tuple[str, ...]:
    return _COMMON_LIMITS + _READOUT_LIMITS[readout_source]


def resolve_profile(spec: object) -> DeviceProfile:
    """``extras['profile']``：``device_id``、參考設定的簡稱，或一份完整的 dict。

    **一律走 :mod:`tisl.compiler.profile_store`**，不自己維護一份名字對照表。
    這條規則來自一個真的踩到的 bug：這裡原本只認得 ``"magic"`` 這種簡稱，
    但介面送過來的是 ``"magic-reference"``（``device_id`` 才是會進證據的東西），
    於是每一次從網頁提交的執行都會被拒絕。兩份名字對照表就會有兩套行為。
    """
    if isinstance(spec, DeviceProfile):
        return spec
    if isinstance(spec, dict):
        return DeviceProfile.from_dict(spec)
    if isinstance(spec, str):
        from ..compiler import profile_store

        try:
            return profile_store.load(spec)
        except profile_store.ProfileStoreError as exc:
            raise Fault(
                kind=FaultKind.CONFIG,
                user_message=str(exc),
                suggested_action="Use a device_id from GET /api/v1/profiles (or `tisl profiles`), "
                                 "or pass the full profile dict so the run's config hash covers "
                                 "the calibration it actually used.",
            ) from exc
    raise Fault(
        kind=FaultKind.CONFIG,
        user_message=f"extras['profile'] must be a name or a profile dict, got {type(spec).__name__}",
        suggested_action="See `tisl profiles` for what exists.",
    )


class ArtiqProgramAdapter:
    """編譯 + 掃描 + clean-room compatibility execution。"""

    name = "artiq_program"

    def __init__(
        self,
        *,
        readout_source: str = READOUT_HOST_MODEL,
        pmt_threshold: int = 1,
    ) -> None:
        if readout_source not in READOUT_SOURCES:
            raise ValueError(
                f"unknown readout_source {readout_source!r}; known: {list(READOUT_SOURCES)}"
            )
        self._readout = readout_source
        self._threshold = int(pmt_threshold)

    @property
    def capability(self) -> AdapterCapability:
        return AdapterCapability(
            adapter=self.name,
            max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
            requires_human_approval=False,
            synthetic=True,
            extra_limits=limits_for_readout(self._readout),
            accepted_program_kinds=("qasm",),
        )

    # ------------------------------------------------------------------ 執行

    def execute(self, cfg: RunConfig, run_id: RunId, sink: PointSink) -> None:
        readout_source = cfg.extras.get("readout_source", self._readout)
        if not isinstance(readout_source, str) or readout_source not in READOUT_SOURCES:
            raise Fault(
                kind=FaultKind.CONFIG,
                user_message=(
                    f"unknown readout_source {readout_source!r}; "
                    f"known: {list(READOUT_SOURCES)}"
                ),
                suggested_action="Choose a declared readout source before submitting the run.",
            )
        # Descriptor admission serializes this stateful singleton. Storing the
        # validated selection keeps execution and evidence capability in agreement.
        self._readout = readout_source
        try:
            program_kind, qasm = resolve_control_program_binding(cfg)
        except ControlProgramBindingError as exc:
            raise Fault(
                kind=FaultKind.CONFIG,
                user_message=f"invalid control-program binding: {exc}",
                suggested_action="Bind exactly one QASM program and resubmit.",
            ) from exc
        if program_kind != "qasm" or not isinstance(qasm, str) or not qasm.strip():
            raise Fault(
                kind=FaultKind.CONFIG,
                user_message="the artiq_program lane accepts exactly one formally bound QASM program.",
                suggested_action="Use program.kind='qasm' so the request and evidence hash the executed circuit.",
            )
        sequence_payload = cfg.extras.get("sequence")
        if sequence_payload is not None and not isinstance(sequence_payload, dict):
            raise Fault(
                kind=FaultKind.CONFIG,
                user_message="extras['sequence'] must be an object when supplied.",
                suggested_action="Submit a typed sequence object or omit it.",
            )
        if isinstance(sequence_payload, dict):
            sequence_qasm = sequence_payload.get("qasm")
            if sequence_qasm is not None and sequence_qasm != qasm:
                raise Fault(
                    kind=FaultKind.CONFIG,
                    user_message=(
                        "extras['sequence'].qasm must exactly match the formally bound QASM; "
                        "a second program source is forbidden."
                    ),
                    suggested_action="Remove sequence.qasm or make it byte-identical to program.source.",
                )
            sequence_payload = {**sequence_payload, "qasm": qasm}
        profile = resolve_profile(cfg.extras.get("profile", "magic"))

        try:
            program = parse_qasm(qasm).lower()
            if self._readout == READOUT_EDGE_COUNTER and len(program.measured_qubits) != 1:
                raise ValueError(
                    "edge_counter readout supports exactly one QASM-measured qubit; "
                    "use host_model for multi-qubit joint results"
                )
            if isinstance(sequence_payload, dict):
                from ..compiler.sequence import compile_sequence
                from ..contracts import SequenceConfig

                sequence = SequenceConfig.from_dict(sequence_payload)
                gate_blocks = [
                    block for block in sequence.blocks if block.block_id == "gate_operation"
                ]
                if len(gate_blocks) != 1 or not gate_blocks[0].enabled:
                    raise ValueError(
                        "a QASM sequence must contain exactly one enabled gate_operation "
                        "block so the formally bound program cannot be omitted"
                    )
                if sequence.qubits != program.measured_qubits:
                    raise ValueError(
                        "QASM sequence qubits must exactly equal the program's measured "
                        f"qubits {list(program.measured_qubits)}, got {list(sequence.qubits)}"
                    )
                base = compile_sequence(sequence, profile)
            else:
                base = compile_program(program, profile)
        except Exception as exc:  # noqa: BLE001
            raise Fault(
                kind=FaultKind.CONFIG,
                user_message=f"the circuit does not compile for {profile.device_id}: {exc}",
                suggested_action="Fix the circuit or the device profile. Nothing was executed.",
                detail=repr(exc),
            ) from exc

        if not base.readout_qubits:
            raise Fault(
                kind=FaultKind.NO_DATA,
                user_message="the circuit measures nothing, so this run can produce no data.",
                suggested_action="Add a measure statement.",
            )

        base = _apply_overrides(base, cfg.extras.get("overrides") or {})

        # 位址驗證在第一個點之前。掃一個不存在的東西的症狀是一條完美的平線。
        try:
            validate_axes(base, cfg.axes)
        except Exception as exc:  # noqa: BLE001
            raise Fault(
                kind=FaultKind.CONFIG,
                user_message=str(exc),
                suggested_action="Scan axes address the compiled schedule; "
                                 "see tisl.contracts.schedule.addresses() for what exists.",
            ) from exc

        from ..kernels.harness import DaxSimUnavailable, require_dax_sim, sim_env

        try:
            require_dax_sim()
            from ..kernels.schedule_runner import ScheduleRunner
        except DaxSimUnavailable as exc:
            raise Fault(
                kind=FaultKind.CONFIG,
                user_message=str(exc),
                suggested_action="Repair the bundled clean-room reference runtime; "
                                 "do not install a vendor runtime for this lane.",
            ) from exc

        rng = random.Random(cfg.seed if cfg.seed is not None else 0)
        coords_grid = _grid(cfg)

        with sim_env(ScheduleRunner) as env:
            for index, coords in enumerate(coords_grid):
                point_schedule = base
                for axis, value in zip(cfg.axes, coords, strict=True):
                    point_schedule = apply(point_schedule, axis.block, axis.param, value)

                self._publish(env, point_schedule, cfg)
                env.prepare()
                env.run()
                self._check_timeline(env, index, point_schedule)

                counts = self._counts(env, point_schedule, profile, cfg, rng)
                if self._readout == READOUT_EDGE_COUNTER:
                    # Reference edge counter only exposes one aggregate discriminator.
                    readout_qubits = (base.readout_qubits[0],)
                    bright = counts[1]
                    marginals = ((cfg.shots - bright, bright),)
                else:
                    readout_qubits = base.readout_qubits
                    marginals = _marginal_counts(counts, len(readout_qubits), cfg.shots)
                    bright = marginals[0][1]
                # y 是「第一顆讀出離子量到亮」的比例；完整的軟體模型
                # marginal 由 typed per_qubit telemetry 另外傳送。
                point = LivePoint(
                    run_id=run_id, index=index,
                    x=coords[0] if coords else 0.0,
                    y=bright / cfg.shots, shots=cfg.shots, counts=counts,
                    readout_qubits=readout_qubits,
                    per_qubit_counts=marginals,
                    coordinates=tuple(float(value) for value in coords),
                    axis_addresses=tuple(axis.address for axis in cfg.axes),
                )
                if not sink(point):
                    return

    # ------------------------------------------------------------------ 內部

    def _publish(self, env: object, schedule: PulseSchedule, cfg: RunConfig) -> None:
        """把排程寫進 dataset。這就是 master 提交時做的事。"""
        codes = []
        for op in schedule.ops:
            role = _role_of(schedule, op.channel)
            codes.append(CHANNEL_CODES.get(role, CHANNEL_INERT))
        flat = schedule.flatten()
        env.set_dataset(DS_N_OPS, len(schedule.ops), broadcast=True)          # type: ignore[attr-defined]
        env.set_dataset(DS_CHANNEL_CODE, codes, broadcast=True)               # type: ignore[attr-defined]
        env.set_dataset(DS_START_MU, flat["start_mu"], broadcast=True)        # type: ignore[attr-defined]
        env.set_dataset(DS_DURATION_MU, flat["duration_mu"], broadcast=True)  # type: ignore[attr-defined]
        env.set_dataset(DS_FREQ_HZ, flat["freq_hz"], broadcast=True)          # type: ignore[attr-defined]
        env.set_dataset(DS_PHASE_TURNS, flat["phase_turns"], broadcast=True)  # type: ignore[attr-defined]
        env.set_dataset(DS_AMPLITUDE, flat["amplitude"], broadcast=True)      # type: ignore[attr-defined]
        env.set_dataset(DS_SHOTS, int(cfg.shots), broadcast=True)             # type: ignore[attr-defined]
        env.set_dataset(DS_COOL_US, schedule.globals.get("cool_us", 200.0), broadcast=True)  # type: ignore[attr-defined]
        env.set_dataset(
            DS_USE_IMPLICIT_COOLING,
            not any(role == "cooling" for role in schedule.channel_roles.values()),
            broadcast=True,
        )  # type: ignore[attr-defined]
        env.set_dataset(DS_PMT_THRESHOLD, self._threshold, broadcast=True)    # type: ignore[attr-defined]
        env.set_dataset(
            DS_SCHEDULE_SHA256,
            sha256_of(schedule.to_dict()),
            broadcast=True,
        )  # type: ignore[attr-defined]

    def _check_timeline(self, env: object, index: int, schedule: PulseSchedule) -> None:
        """Runner 在 compatibility timeline 走完的長度，必須等於排程宣告長度。

        這是軟體內的 deterministic consistency check，也是編譯器與執行器之間
        的閉環；它不是 RTIO/gateware timing measurement。
        """
        span_mu = int(env.get_dataset(DS_SEQUENCE_SPAN_MU))   # type: ignore[attr-defined]
        expected_mu = round(schedule.duration_us * 1000.0)
        tolerance = SPAN_TOLERANCE_MU_PER_OP * max(len(schedule.ops), 1)
        if abs(span_mu - expected_mu) > tolerance:
            raise Fault(
                kind=FaultKind.COMPILER_MISMATCH,
                user_message=(
                    f"Point {index}: the compatibility runner walked {span_mu} mu, "
                    f"but the compiled schedule declares {expected_mu} mu."
                ),
                suggested_action="The executed sequence is not the compiled one. "
                                 "Do not read anything into this run's numbers.",
                detail=f"tolerance={tolerance} mu over {len(schedule.ops)} ops",
            )

    def _counts(
        self, env: object, schedule: PulseSchedule, profile: DeviceProfile,
        cfg: RunConfig, rng: random.Random,
    ) -> tuple[int, ...]:
        if self._readout == READOUT_EDGE_COUNTER:
            bright = int(env.get_dataset(DS_BRIGHT_SHOTS))    # type: ignore[attr-defined]
            _ = env.get_dataset(DS_RAW_COUNTS)                # type: ignore[attr-defined]
            return (cfg.shots - bright, bright)

        # 反推回電路再理想模擬。反推是必要的：掃描改的是排程，
        # 不反推的話模擬器永遠看到同一個電路，曲線會是一條平線。
        effective = reconstruct_program(schedule, profile)
        state = simulate(effective)
        return sample_counts(state, schedule.readout_qubits, cfg.shots, rng)


def _apply_overrides(schedule: PulseSchedule, overrides: dict) -> PulseSchedule:
    """把「這次執行要改的參數」套到編譯產物上。

    位址語法與掃描軸完全相同（``op:3.duration_us``、``global.detect_us`` …），
    所以介面上那張時序表的每一格，和掃描軸指到的東西是同一個位址空間。
    兩套定址方式會讓「我改的那個欄位到底是不是掃描的那個」變成猜謎。

    **覆寫進得了 ``cfg.sha256()``**（它在 extras 裡），所以證據回答得出
    「這次跑的時候第 3 個脈衝多長」。改了表卻沒進 hash，等於改了實驗卻沒留紀錄。
    """
    if not overrides:
        return schedule
    for address in sorted(overrides):
        block, _, param = str(address).rpartition(".")
        if not block or not param:
            raise Fault(
                kind=FaultKind.CONFIG,
                user_message=f"override key {address!r} is not an address; "
                             "it must look like 'op:3.duration_us'",
                suggested_action="See GET /api/v1/programs/compile for the addresses that exist.",
            )
        try:
            schedule = apply(schedule, block, param, float(overrides[address]))
        except Exception as exc:  # noqa: BLE001
            raise Fault(
                kind=FaultKind.CONFIG,
                user_message=f"override {address!r}: {exc}",
                suggested_action="Nothing was executed. Fix the override and resubmit.",
            ) from exc
    return schedule


def _role_of(schedule: PulseSchedule, channel: str) -> str:
    """Use the profile-declared role; unknown plug-in roles execute as inert timing."""
    return schedule.channel_roles.get(channel, "inert")


def _grid(cfg: RunConfig) -> list[tuple[float, ...]]:
    import itertools

    return list(itertools.product(*(axis.values() for axis in cfg.axes)))


def _marginal_counts(
    counts: tuple[int, ...], qubit_count: int, shots: int,
) -> tuple[tuple[int, int], ...]:
    """Marginalise joint computational-basis counts in declared bit order."""
    expected = 1 << qubit_count
    if len(counts) != expected:
        raise Fault(
            kind=FaultKind.INVALID_MAPPING,
            user_message=(
                f"readout produced {len(counts)} outcome bins for {qubit_count} qubits; "
                f"expected {expected}."
            ),
            suggested_action="Reject this point; the readout-qubit mapping is inconsistent.",
        )
    result = []
    for bit in range(qubit_count):
        bright = sum(value for outcome, value in enumerate(counts) if outcome & (1 << bit))
        result.append((shots - bright, bright))
    return tuple(result)


DESCRIPTOR = PluginDescriptor(
    plugin_id="artiq_program",
    capability=AdapterCapability(
        adapter="artiq_program",
        max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
        requires_human_approval=False,
        synthetic=True,
        extra_limits=limits_for_readout(READOUT_HOST_MODEL),
        accepted_program_kinds=("qasm",),
    ),
    make=ArtiqProgramAdapter,
    implementation_version=__version__,
    summary="QASM -> compiler -> arbitrary scan -> clean-room ARTIQ-like compatibility runtime.",
    limits={"max_concurrent_runs": 1},
)
