"""通用 clean-room ARTIQ-like kernel：重播一份編譯好的脈衝排程。

和 :mod:`tisl.kernels.rabi_scan` 的差別是本質的——那支 kernel 知道自己在
掃 Rabi，這支不知道自己在跑什麼。它只認得一張事件表。這正是
「編譯器產生的東西真的可以被執行」這句話需要的東西：如果 kernel 需要
針對每種電路改寫，那就沒有編譯器，只有一堆手寫實驗。

排程從 dataset 讀（見 :mod:`tisl.kernels.program_contract`），
形狀是平行陣列，讓 host runtime 與未來 hardware backend 共用穩定 contract。

## 它證明什麼、不證明什麼

在內部 sequence simulator 裡，它證明：事件表可以被走完、裝置 API 用對、
模擬 RTIO 時間軸上的總長度等於排程宣告的總長度。

它**不**證明任何物理。特別是相位調變（MAGIC 閘的本體）在這裡只被
記錄下來，不被合成——AD9910 的相位調變要靠 RAM profile 或外部
波形產生器，那是硬體工作，不是 kernel 迴圈能做的事。這條限制由
adapter 寫進證據包。
"""

from __future__ import annotations

from .harness import (
    EnvExperiment,
    NumberValue,
    TInt32,
    TInt64,
    TNone,
    at_mu,
    delay_mu,
    kernel,
    now_mu,
    rpc,
    us,
)

from .program_contract import (
    CHANNEL_COOLING,
    CHANNEL_DRIVE,
    CHANNEL_READOUT,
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
    DS_SHOTS,
    DS_START_MU,
    DS_USE_IMPLICIT_COOLING,
)


class ScheduleRunner(EnvExperiment):
    """走一遍事件表，重複 ``shots`` 次。"""

    def build(self) -> None:
        self.setattr_device("core")
        # shots 給一個參數形式的預設，其餘一律從 dataset 讀：
        # 事件表本來就不可能塞進 GUI 的參數欄位。
        self.setattr_argument("fallback_shots", NumberValue(1, precision=0, step=1, min=1, type="int"))

        self.dds = self.get_device("dds_raman")
        self.pmt = self.get_device("pmt0_counter")
        self.cooling = self.get_device("ttl_cooling")
        self.detection = self.get_device("ttl_detection")

    def prepare(self) -> None:
        self.n_ops = int(self.get_dataset(DS_N_OPS, default=0))
        if self.n_ops == 0:
            raise ValueError(
                f"{DS_N_OPS} is empty: no schedule was published for this run. "
                "A kernel that silently runs an empty sequence looks exactly like a "
                "kernel that ran a real one."
            )
        self.channel_code = [int(x) for x in self.get_dataset(DS_CHANNEL_CODE)]
        self.start_mu = [int(x) for x in self.get_dataset(DS_START_MU)]
        self.duration_mu = [int(x) for x in self.get_dataset(DS_DURATION_MU)]
        self.freq_hz = [float(x) for x in self.get_dataset(DS_FREQ_HZ)]
        self.phase_turns = [float(x) for x in self.get_dataset(DS_PHASE_TURNS)]
        self.amplitude = [float(x) for x in self.get_dataset(DS_AMPLITUDE)]

        lengths = {len(self.channel_code), len(self.start_mu), len(self.duration_mu),
                   len(self.freq_hz), len(self.phase_turns), len(self.amplitude), self.n_ops}
        if len(lengths) != 1:
            raise ValueError(
                f"the flattened schedule arrays disagree on length: {sorted(lengths)}. "
                "Parallel arrays that drift are the failure mode this shape trades for speed; "
                "the check is not optional."
            )

        self.n_shots = int(self.get_dataset(DS_SHOTS, default=self.fallback_shots))
        self.cool_s = float(self.get_dataset(DS_COOL_US, default=200.0)) * us
        self.use_implicit_cooling = bool(self.get_dataset(DS_USE_IMPLICIT_COOLING, default=True))
        self.threshold = int(self.get_dataset(DS_PMT_THRESHOLD, default=1))

        self._raw_total = 0
        self._bright_shots = 0
        self._span_mu = 0

    def run(self) -> None:
        self.replay()
        self.set_dataset(DS_RAW_COUNTS, self._raw_total, broadcast=True)
        self.set_dataset(DS_BRIGHT_SHOTS, self._bright_shots, broadcast=True)
        self.set_dataset(DS_SEQUENCE_SPAN_MU, self._span_mu, broadcast=True)

    @kernel
    def replay(self) -> TNone:
        self.core.reset()
        raw_total = 0
        bright_shots = 0
        span_mu = self.core.seconds_to_mu(0.0)

        for _ in range(self.n_shots):
            self.core.break_realtime()

            # 冷卻窗不在排程裡：它是每一發都要做的機器狀態重置，
            # 不是電路的一部分。把它編進電路會讓同一個電路在不同機器上
            # 長得不一樣。
            if self.use_implicit_cooling:
                self.cooling.on()
                delay_mu(self.core.seconds_to_mu(self.cool_s))
                self.cooling.off()

            shot_bright = 0
            sequence_start = now_mu()
            reached_mu = self.core.seconds_to_mu(0.0)
            for index in range(self.n_ops):
                code = self.channel_code[index]
                duration = self.duration_mu[index]

                # 對齊到排程給的絕對起點。編譯器把兩顆離子的讀出排在同一個
                # 偵測窗，累加長度會讓那個窗變成兩倍——所以起點是輸入，
                # 不是算出來的。
                at_mu(sequence_start + self.start_mu[index])

                if code == CHANNEL_DRIVE:
                    if duration > 0:
                        self.dds.set(self.freq_hz[index],
                                     phase=self.phase_turns[index],
                                     amplitude=self.amplitude[index])
                        self.dds.sw.on()
                        delay_mu(duration)
                        self.dds.sw.off()
                    else:
                        # duration = 0 的 drive op 是虛擬 Z：只推進相位，
                        # 不佔時間，也不照任何東西。
                        self.dds.set(self.freq_hz[index],
                                     phase=self.phase_turns[index],
                                     amplitude=0.0)

                elif code == CHANNEL_READOUT:
                    self.detection.on()
                    self.pmt.gate_rising_mu(duration)
                    self.detection.off()
                    counts = self.pmt.fetch_count()
                    raw_total += counts
                    if counts >= self.threshold:
                        shot_bright += 1

                elif code == CHANNEL_COOLING:
                    self.cooling.on()
                    delay_mu(duration)
                    self.cooling.off()

                else:
                    # 這條 lane 不驅動的通道（例如梯度線圈）仍然佔時間。
                    delay_mu(duration)

                # 游標實際走到哪裡。它由上面的 delay_mu / gate_rising_mu 推進，
                # 不是把輸入加總——所以少做一個 op、單位寫錯、長度算錯，
                # 都會讓這個數字對不上排程宣告的總長。
                offset = now_mu() - sequence_start
                if offset > reached_mu:
                    reached_mu = offset

            span_mu = reached_mu
            if shot_bright > 0:
                bright_shots += 1

        self.record(raw_total, bright_shots, span_mu)

    @rpc
    def record(self, raw_total: TInt32, bright_shots: TInt32, span_mu: TInt64) -> TNone:
        self._raw_total = int(raw_total)
        self._bright_shots = int(bright_shots)
        self._span_mu = int(span_mu)
