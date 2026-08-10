"""Clean-room ARTIQ-like compatibility lane for a deterministic Rabi sequence.

``artiq_sim`` is retained as a migration-compatible lane name.  The implementation
is vendor-neutral Python and imports neither ARTIQ nor DAX.  It exercises a familiar
experiment/device API shape; it does not claim binary, compiler, gateware, or vendor
compatibility.

和 :mod:`tisl.adapters.sim` 的差別值得說清楚，因為兩條 lane 的證據等級一樣，
但證明的東西不一樣：

============  ==========================================  =============================
              ``sim``                                     ``artiq_sim``
============  ==========================================  =============================
執行的東西    一條 host-side 的機率模型                    clean-room RabiScan sequence
證明          編排、分析、狀態機、契約                     以上全部，**再加上**序列本身：
                                                           裝置 API 用對、時間軸推進正確
不證明        序列、裝置 API                               ARTIQ compiler/binary、真實時序
相依          無                                           無（stdlib clean-room runtime）
============  ==========================================  =============================

``tisl.registry`` 會用 pkgutil 掃描並 import 這個檔案，因此整條 lane 都保持
零 vendor-runtime imports；vanilla Python 可以列出並執行它。

## 這條 lane 自己抓自己的錯

每個點跑完之後，adapter 會把 sequence 在**clean-room compatibility timeline**
量到的脈衝長度拿來跟請求的長度比對。如果序列把單位寫錯、把 delay 放錯位置，
比對會失敗並收斂成 ``compiler_mismatch``——而不是產生一條看起來很漂亮的曲線。
"""

from __future__ import annotations

from .. import __version__
from ..contracts import (
    AdapterCapability,
    ClaimLevel,
    LivePoint,
    PluginDescriptor,
    RunConfig,
    RunId,
)
from ..core.faults import Fault, FaultKind
from ..core.ports import PointSink
from ..kernels.contract import (
    DEFAULT_COOL_US,
    DEFAULT_DETECT_US,
    DEFAULT_PMT_THRESHOLD,
    DEFAULT_RAMAN_AMP,
    DEFAULT_RAMAN_ATT_DB,
    DEFAULT_RAMAN_FREQ_MHZ,
    MODEL_READOUT_FIDELITY,
    MODEL_T_PI_US,
    READOUT_EDGE_COUNTER,
    READOUT_HOST_MODEL,
    READOUT_SOURCES,
    US,
)

#: Clean-room compatibility timeline 可容忍的誤差（machine unit）。
#: 不是 0：``seconds_to_mu`` 會取整，而 0 會讓合法的四捨五入變成失敗。
#: 也不放寬到「差不多就好」：一個 mu 以上的偏差就是序列寫錯了。
SPAN_TOLERANCE_MU = 1

#: 兩種讀出方式共通的盲點。Compatibility runtime 不呼叫 vendor compiler，
#: 因此 API-shape flow 跑通不能被讀成 binary/compiler validation。
_COMMON_LIMITS: tuple[str, ...] = (
    "ARTIQ compiler, binary, gateware, or vendor-private protocol compatibility; "
    "this clean-room API-shape runtime does not run the ARTIQ compiler",
    "RTIO underflow, SPI bus latency, or any timing behaviour of real gateware",
)

_READOUT_LIMITS: dict[str, tuple[str, ...]] = {
    READOUT_HOST_MODEL: (
        "that the readout is a measurement — bright counts come from the host-side model "
        "declared in tisl.kernels.rabi_scan, not from the photon counter",
    ),
    READOUT_EDGE_COUNTER: (
        "anything about state discrimination — the clean-room reference counter is a "
        "deterministic constant-rate photon source, independent of any physical qubit state",
    ),
}


def limits_for_readout(readout_source: str) -> tuple[str, ...]:
    """這條 lane 在 ``software_simulated`` 之上還有什麼不能證明。"""
    return _COMMON_LIMITS + _READOUT_LIMITS[readout_source]


class ArtiqSimAdapter:
    """Execute the clean-room RabiScan compatibility sequence."""

    name = "artiq_sim"

    def __init__(
        self,
        *,
        readout_source: str = READOUT_HOST_MODEL,
        cool_us: float = DEFAULT_COOL_US,
        detect_us: float = DEFAULT_DETECT_US,
        raman_freq_mhz: float = DEFAULT_RAMAN_FREQ_MHZ,
        raman_amp: float = DEFAULT_RAMAN_AMP,
        raman_att_db: float = DEFAULT_RAMAN_ATT_DB,
        pmt_threshold: int = DEFAULT_PMT_THRESHOLD,
        model_t_pi_us: float = MODEL_T_PI_US,
        model_readout_fidelity: float = MODEL_READOUT_FIDELITY,
    ) -> None:
        if readout_source not in READOUT_SOURCES:
            raise ValueError(
                f"unknown readout_source {readout_source!r}; known: {list(READOUT_SOURCES)}"
            )
        self._readout = readout_source
        self._sequence = {
            "cool_us": float(cool_us),
            "detect_us": float(detect_us),
            "raman_freq_mhz": float(raman_freq_mhz),
            "raman_amp": float(raman_amp),
            "raman_att_db": float(raman_att_db),
            "pmt_threshold": int(pmt_threshold),
            "model_t_pi_us": float(model_t_pi_us),
            "model_readout_fidelity": float(model_readout_fidelity),
        }

    @property
    def readout_source(self) -> str:
        return self._readout

    @property
    def capability(self) -> AdapterCapability:
        return AdapterCapability(
            adapter=self.name,
            max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
            requires_human_approval=False,
            synthetic=True,
            extra_limits=limits_for_readout(self._readout),
            min_dimensions=1,
            max_dimensions=1,
            supports_explicit_axes=False,
        )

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
        self._readout = readout_source
        if cfg.dimensionality != 1:
            raise Fault(
                kind=FaultKind.UNSUPPORTED_CAPABILITY,
                user_message=f"The artiq_sim lane scans one axis; this run asks for {cfg.dimensionality}.",
                suggested_action="Submit a 1-D time scan, or use a lane that declares n-D support.",
            )
        if cfg.axes[0].explicit_values is not None:
            raise Fault(
                kind=FaultKind.UNSUPPORTED_CAPABILITY,
                user_message="The artiq_sim lane supports only a linear 1-D scan axis.",
                suggested_action=(
                    "Use a linear axis, or select an adapter that declares explicit-axis support."
                ),
            )

        # Legacy harness symbols remain for migration compatibility; their implementation
        # is clean-room Python and imports no vendor runtime.
        from ..kernels.harness import DaxSimUnavailable, require_dax_sim, sim_env

        try:
            require_dax_sim()
            from ..kernels.rabi_scan import RabiScan
        except DaxSimUnavailable as exc:
            raise Fault(
                kind=FaultKind.CONFIG,
                user_message=str(exc),
                suggested_action="Repair the bundled clean-room reference runtime; "
                                 "do not install a vendor runtime for this lane.",
            ) from exc

        axis = cfg.axes[0]
        xs = axis.values()
        arguments = {
            "start_us": float(axis.start),
            "stop_us": float(axis.stop),
            "points": int(axis.points),
            "shots": int(cfg.shots),
            "seed": int(cfg.seed or 0),
            "readout_source": self._readout,
            **self._sequence,
        }

        with sim_env(RabiScan, arguments=arguments) as env:
            env.prepare()
            self._check_grid(env, xs)
            for index, x_us in enumerate(xs):
                env.scan_point(index, env.grid_s[index])
                bright, _raw, span_mu = env.point_result(index)
                self._check_timeline(env, index, x_us, int(span_mu))
                point = LivePoint(
                    run_id=run_id,
                    index=index,
                    x=x_us,
                    y=bright / cfg.shots,
                    shots=cfg.shots,
                    counts=(cfg.shots - bright, bright),
                    readout_qubits=(cfg.qubits[0],),
                    per_qubit_counts=((cfg.shots - bright, bright),),
                    coordinates=(float(x_us),),
                    axis_addresses=(axis.address,),
                )
                if not sink(point):
                    return

    # ------------------------------------------------------------------ checks

    @staticmethod
    def _check_grid(env: object, xs: list[float]) -> None:
        """kernel 掃的格點必須跟提交的軸是同一組。

        兩邊各自算一次 linspace，差一格是很典型的 off-by-one，而且因為
        差得很小，在圖上完全看不出來。所以它在第一個點之前就被檢查。
        """
        planned = [t / US for t in env.grid_s]  # type: ignore[attr-defined]
        if len(planned) != len(xs) or any(abs(a - b) > 1e-9 for a, b in zip(planned, xs)):
            raise Fault(
                kind=FaultKind.COMPILER_MISMATCH,
                user_message="The kernel's scan grid does not match the submitted axis.",
                suggested_action="Do not trust this run's x values; the two grids must be "
                                 "generated by the same rule.",
                detail=f"submitted={xs[:3]}... kernel={planned[:3]}...",
            )

    @staticmethod
    def _check_timeline(env: object, index: int, x_us: float, span_mu: int) -> None:
        """Compatibility timeline 的脈衝長度必須等於請求的長度。"""
        expected_mu = int(env.core.seconds_to_mu(x_us * US))  # type: ignore[attr-defined]
        if abs(span_mu - expected_mu) > SPAN_TOLERANCE_MU:
            raise Fault(
                kind=FaultKind.COMPILER_MISMATCH,
                user_message=(
                    f"Point {index}: the compatibility sequence held the pulse for {span_mu} mu, "
                    f"but {expected_mu} mu was requested."
                ),
                suggested_action="The executing sequence does not match the submitted plan. "
                                 "Fix the sequence before reading anything into this curve.",
                detail=f"x={x_us} us, tolerance={SPAN_TOLERANCE_MU} mu",
            )


DESCRIPTOR = PluginDescriptor(
    plugin_id="artiq_sim",
    capability=AdapterCapability(
        adapter="artiq_sim",
        max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
        requires_human_approval=False,
        synthetic=True,
        extra_limits=limits_for_readout(READOUT_HOST_MODEL),
        min_dimensions=1,
        max_dimensions=1,
        supports_explicit_axes=False,
    ),
    make=ArtiqSimAdapter,
    implementation_version=__version__,
    summary="Clean-room ARTIQ-like Rabi lane; deterministic, vendor-neutral, and software-only.",
    limits={"max_concurrent_runs": 1},
)
