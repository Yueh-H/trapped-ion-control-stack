"""Clean-room ARTIQ-like 單量子位元 Rabi 時間掃描。

本模組只依賴 :mod:`tisl.kernels.harness` 的內部 experiment/device/timeline
contract，在 vanilla Python 執行；不載入 ARTIQ、DAX 或 vendor driver。
它證明的是：

* 裝置取得與 API 使用正確（打錯方法名、對 ``TTLOut`` 呼叫 ``.input()`` 這類
  錯誤會當場失敗）
* 脈衝序列的**結構**與時間軸推進正確——``now_mu()`` 的差值是模擬 RTIO
  時間軸上真正量到的數，不是我們自己回填的常數
* 資料流：從 kernel 到 dataset 到 host 的整條路徑

它**不**證明：

* 程式能被任何真實硬體 toolchain 編譯或下發
* 真實 RTIO 時序、underflow、SPI 匯流排延遲
* 任何離子物理

最後一條特別容易被誤讀，所以讀出來源被做成一個**明示的參數**而不是隱含行為。

## readout_source：兩個來源，一條序列

無論選哪一個，上面那段 RTIO 序列都**完整執行**——差別只在 bright 的數字
從哪裡來：

``edge_counter``
    讀內部 ``pmt0_counter``。它是一個**固定速率**
    的模擬光子源（與量子態無關），所以掃出來的曲線是平的。
    這是誠實的預設值：它顯示 sequence simulator 能證明什麼——接線通了，物理沒有。

``host_model``
    bright 由一個宣告在本檔的 host-side 物理模型抽樣（與
    :mod:`tisl.adapters.sim` 用同一條公式，兩條 lane 才可比）。
    曲線會振盪，但那是**我們自己設的真值**，不是量到的。

選 ``host_model`` 不會讓證據等級變高：兩者都是 ``software_simulated``，
而且 ``tisl.adapters.artiq_sim`` 會把「讀數來自 host model」寫進
``does_not_prove``。
"""

from __future__ import annotations

import math
import random

from .harness import (
    EnumerationValue,
    EnvExperiment,
    NumberValue,
    TFloat,
    TInt32,
    TInt64,
    TNone,
    delay,
    kernel,
    now_mu,
    rpc,
    MHz,
    us,
)

# 契約字串與預設值的單一真相源。adapter 讀同一個檔案，所以 dataset key
# 改名時只有一處要改，而且改錯會是 ImportError 而不是「讀到預設值」。
from .contract import (
    DEFAULT_COOL_US,
    DEFAULT_DETECT_US,
    DEFAULT_PMT_THRESHOLD,
    DEFAULT_RAMAN_AMP,
    DEFAULT_RAMAN_ATT_DB,
    DEFAULT_RAMAN_FREQ_MHZ,
    DS_BRIGHT,
    DS_PULSE_SPAN_MU,
    DS_RAW_COUNTS,
    DS_READOUT_SOURCE,
    DS_SHOTS,
    DS_X_US,
    MODEL_READOUT_FIDELITY,
    MODEL_T_PI_US,
    READOUT_EDGE_COUNTER,
    READOUT_HOST_MODEL,
    READOUT_SOURCES,
)


class RabiScan(EnvExperiment):
    """單量子位元 Rabi 時間掃描。

    參數一律用**微秒的純量**（``*_us``）而不是 ARTIQ 的 ``unit=`` 標註。
    理由是很實際的：``NumberValue(unit="us")`` 的值在 GUI 路徑會被 scale 過，
    在程式化提交的路徑不會——同一個欄位有兩種語意是很好的踩雷點。
    純量 + 在 :meth:`prepare` 乘上單位，只有一種語意。
    """

    def build(self) -> None:
        self.setattr_device("core")

        self.setattr_argument("start_us", NumberValue(0.0, min=0.0, step=0.1))
        self.setattr_argument("stop_us", NumberValue(12.0, min=0.0, step=0.1))
        self.setattr_argument("points", NumberValue(25, precision=0, step=1, min=1, type="int"))
        self.setattr_argument("shots", NumberValue(200, precision=0, step=1, min=1, type="int"))

        self.setattr_argument("cool_us", NumberValue(DEFAULT_COOL_US, min=0.0, step=1.0))
        self.setattr_argument("detect_us", NumberValue(DEFAULT_DETECT_US, min=1.0, step=1.0))
        self.setattr_argument("raman_freq_mhz", NumberValue(DEFAULT_RAMAN_FREQ_MHZ, min=1.0, step=1.0))
        self.setattr_argument("raman_amp", NumberValue(DEFAULT_RAMAN_AMP, min=0.0, max=1.0, step=0.01))
        self.setattr_argument("raman_att_db", NumberValue(DEFAULT_RAMAN_ATT_DB, min=0.0, max=31.5, step=0.5))
        self.setattr_argument(
            "pmt_threshold",
            NumberValue(DEFAULT_PMT_THRESHOLD, precision=0, step=1, min=0, type="int"),
        )

        self.setattr_argument(
            "readout_source", EnumerationValue(list(READOUT_SOURCES), READOUT_EDGE_COUNTER)
        )
        self.setattr_argument("model_t_pi_us", NumberValue(MODEL_T_PI_US, min=1e-3, step=0.1))
        self.setattr_argument(
            "model_readout_fidelity", NumberValue(MODEL_READOUT_FIDELITY, min=0.5, max=1.0, step=1e-3)
        )
        self.setattr_argument("seed", NumberValue(0, precision=0, step=1, min=0, type="int"))

        # get_device 而非 setattr_device：名字集中在 device_db_sim.REQUIRED_DEVICES，
        # adapter 用同一份清單做 preflight。
        self.dds = self.get_device("dds_raman")
        self.pmt = self.get_device("pmt0_counter")
        self.cooling = self.get_device("ttl_cooling")
        self.detection = self.get_device("ttl_detection")

    def prepare(self) -> None:
        if self.readout_source not in READOUT_SOURCES:
            raise ValueError(
                f"readout_source {self.readout_source!r} is not one of {list(READOUT_SOURCES)}"
            )

        self.n_points = int(self.points)
        self.n_shots = int(self.shots)
        self.threshold = int(self.pmt_threshold)
        self.use_host_model = self.readout_source == READOUT_HOST_MODEL

        self.grid_s = _linspace(float(self.start_us), float(self.stop_us), self.n_points)
        self.cool_s = float(self.cool_us) * us
        self.detect_s = float(self.detect_us) * us
        self.raman_hz = float(self.raman_freq_mhz) * MHz
        self.model_t_pi_s = float(self.model_t_pi_us) * us

        # 所有隨機性都來自這一個 Random，而且抽樣順序完全由點的順序決定：
        # 相同 seed + 相同設定 ⇒ 逐 byte 相同的結果。
        self._rng = random.Random(int(self.seed))
        self._bright: list[int] = [0] * self.n_points
        self._raw: list[int] = [0] * self.n_points
        self._span_mu: list[int] = [0] * self.n_points

    def run(self) -> None:
        for index in range(self.n_points):
            self.scan_point(index, self.grid_s[index])

        self.set_dataset(DS_X_US, [t / us for t in self.grid_s], broadcast=True)
        self.set_dataset(DS_BRIGHT, self._bright, broadcast=True)
        self.set_dataset(DS_RAW_COUNTS, self._raw, broadcast=True)
        self.set_dataset(DS_PULSE_SPAN_MU, self._span_mu, broadcast=True)
        self.set_dataset(DS_SHOTS, self.n_shots, broadcast=True)
        # 讀出來源跟著資料走。放在報告開頭的免責聲明會被略過，
        # 跟著 dataset 走的欄位不會。
        self.set_dataset(DS_READOUT_SOURCE, self.readout_source, broadcast=True)

    # ------------------------------------------------------------------ kernel

    @kernel
    def scan_point(self, index: TInt32, pulse_s: TFloat) -> TNone:
        """一個掃描點：``n_shots`` 次「冷卻 → 相干脈衝 → 偵測」。"""
        self.core.reset()
        bright = 0
        raw_total = 0
        span_mu = self.core.seconds_to_mu(0.0)

        for _ in range(self.n_shots):
            self.core.break_realtime()

            # Doppler 冷卻窗
            self.cooling.on()
            delay(self.cool_s)
            self.cooling.off()

            # 相干脈衝。t_start/now_mu 的差值是這條 lane 唯一真正「量到」的數：
            # 它來自模擬 RTIO 時間軸，不是我們回填的常數。adapter 會拿它跟
            # 請求的脈衝長度比對——序列寫錯單位會在這裡被抓到，而不是在
            # 一條看起來很漂亮的曲線裡被放過。
            self.dds.set(self.raman_hz, amplitude=self.raman_amp)
            self.dds.set_att(self.raman_att_db)
            t_start = now_mu()
            self.dds.sw.on()
            delay(pulse_s)
            self.dds.sw.off()
            span_mu = now_mu() - t_start

            # 偵測窗
            self.detection.on()
            self.pmt.gate_rising(self.detect_s)
            self.detection.off()
            counts = self.pmt.fetch_count()

            raw_total += counts
            if counts >= self.threshold:
                bright += 1

        # 序列已經跑完；只有「bright 從哪來」這一件事分岔。
        if self.use_host_model:
            bright = self.sample_host_model(pulse_s)

        self.record_point(index, bright, raw_total, span_mu)

    # --------------------------------------------------------------------- rpc

    @rpc
    def sample_host_model(self, pulse_s: TFloat) -> TInt32:
        """用宣告在本檔的模型抽 bright 數。**這不是量測。**"""
        p = self._p_bright(pulse_s)
        # n 只有幾百，直接抽 n 次比引入 numpy 划算，而且抽樣順序完全確定，
        # 這是「同 seed ⇒ 逐 byte 相同」的前提。
        return sum(1 for _ in range(self.n_shots) if self._rng.random() < p)

    @rpc
    def record_point(self, index: TInt32, bright: TInt32, raw_total: TInt32,
                     span_mu: TInt64) -> TNone:
        self._bright[index] = int(bright)
        self._raw[index] = int(raw_total)
        self._span_mu[index] = int(span_mu)

    # ------------------------------------------------------------- host access

    def point_result(self, index: int) -> tuple[int, int, int]:
        """``(bright, raw_total, pulse_span_mu)``。

        給 host 端逐點取用——``run()`` 是一次跑完整條掃描，但 adapter 要能
        逐點串流並支援取消，所以它自己驅動 :meth:`scan_point` 再從這裡收結果。
        兩條路徑讀的是同一組陣列，不會有第二份狀態。
        """
        return self._bright[index], self._raw[index], self._span_mu[index]

    # ------------------------------------------------------------------- model

    def _p_bright(self, t: float) -> float:
        """與 :mod:`tisl.adapters.sim` 同一條公式，兩條 lane 才可比。"""
        ideal = math.sin(math.pi * t / (2.0 * self.model_t_pi_s)) ** 2
        f = float(self.model_readout_fidelity)
        # 讀出誤差壓縮對比，但不改變週期——這是真實系統的行為。
        return (1.0 - f) + (2.0 * f - 1.0) * ideal


def _linspace(start: float, stop: float, points: int) -> list[float]:
    """與 :meth:`tisl.contracts.ScanAxis.values` 相同的語意（單位：秒）。

    兩邊必須一致，否則 adapter 送出的 x 與 kernel 實際掃的 x 會差一格，
    而且差得很小、很難看出來。
    """
    if points < 1:
        raise ValueError("points must be >= 1")
    if points == 1:
        return [start * us]
    step = (stop - start) / (points - 1)
    return [(start + step * i) * us for i in range(points)]
