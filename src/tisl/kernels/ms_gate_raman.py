"""Clean-room ARTIQ-like Raman Mølmer–Sørensen segmented gate runner。

裝置與 timeline API 由內部 runtime 提供；不載入 ARTIQ、DAX 或 vendor driver。
profile switching 是可檢查的 sequence model，不是 AD9910 hardware verification。

## 為什麼用 profile 而不是每段重下 set()

分段相位調變的每一段都要換相位。兩種做法：

``dds.set(...)`` 逐段重下
    每次都是一串 SPI 交易。SPI 的時間**不是零**，而且它發生在閘的中間——
    相位換好的時刻與程式碼寫的時刻不一樣，段長就不是你以為的段長。
    段越短這件事越嚴重，而分段調變的重點就是段要夠短。

**預先寫進 profile，執行時只切 profile**（本檔的做法）
    AD9910 有 8 組 single-tone profile。閘開始前把每段的
    (頻率, 相位, 振幅) 寫進第 k 組，執行時只呼叫
    ``cpld.set_profile(k)``——那是一次 CFG 寫入，切換由 CPLD 的腳位完成。
    段的邊界是 RTIO 事件，時間確定。

代價是**段數上限 8**。超過就得改用 RAM 模式，那是另一種硬體用法
（波形要先搬進 DDS 的 RAM、用 RAM profile 播放），不是「多幾段」而已。
所以這裡直接拒絕，而不是自動降級。

## 雙色：兩路 DDS

一顆 AD9910 只發得出一個 tone，MS 是雙色的，所以紅、藍邊帶各一路：

    red  = f_carrier − μ,   blue = f_carrier + μ,   μ = ν − ε

兩路共用同一顆 Urukul CPLD ⇒ 共用 profile 腳位 ⇒ 一次 ``set_profile``
兩色同步換相位。這不是巧合，是選這個接法的理由之一。

相位的分工（標準做法）：

    φ_red  = φ_spin − φ_motion,      φ_blue = φ_spin + φ_motion

``φ_motion`` 是相空間軌跡的方向，也就是被調變的那個；
``φ_spin`` 選的是 σx⊗σx 還是 σy⊗σy。

## 這支 kernel 不做的事

它**不驗證閘的設計**。閉合誤差、幾何相位、穩健性都在 host 端算完並
擋在前面（:mod:`tisl.compiler.ms_gate`）——kernel 只負責把一份已經
通過檢查的設計，用時間確定的方式放到硬體上。

在 clean-room runtime 裡它更不證明任何物理：那裡沒有離子，也沒有運動模。
它證明的是**時序與裝置操作的順序**是對的。
"""

from __future__ import annotations

from .harness import (
    EnvExperiment,
    NumberValue,
    TInt32,
    TInt64,
    TNone,
    at_mu,
    delay,
    delay_mu,
    kernel,
    now_mu,
    rpc,
    MHz,
    us,
)

from .ms_gate_contract import (
    DS_CARRIER_MHZ,
    DS_GATE_SPAN_MU,
    DS_N_SEGMENTS,
    DS_PROFILE_ORDER,
    DS_SEGMENT_DURATION_MU,
    DS_SEGMENT_PHASE_TURNS,
    DS_SHOTS,
    DS_SPIN_PHASE_TURNS,
    DS_TONE_OFFSET_MHZ,
    DS_TONE_AMPLITUDE,
    MAX_DDS_PROFILES,
)


class RamanMSGate(EnvExperiment):
    """相位調變 MS 閘，分段以 AD9910 profile 實現。"""

    def build(self) -> None:
        self.setattr_device("core")
        self.setattr_argument("fallback_shots", NumberValue(1, precision=0, step=1, min=1, type="int"))

        # 紅、藍兩色各一路。它們共用 cpld，所以 profile 切換是同步的。
        self.dds_red = self.get_device("dds_raman")
        self.dds_blue = self.get_device("dds_raman_blue")
        self.cooling = self.get_device("ttl_cooling")
        self.detection = self.get_device("ttl_detection")
        self.pmt = self.get_device("pmt0_counter")

    def prepare(self) -> None:
        self.n_segments = int(self.get_dataset(DS_N_SEGMENTS, default=0))
        if self.n_segments == 0:
            raise ValueError(
                f"{DS_N_SEGMENTS} is empty: no MS gate design was published. "
                "A kernel that silently runs a zero-segment gate looks exactly like one "
                "that ran a real gate."
            )
        if self.n_segments > MAX_DDS_PROFILES:
            raise ValueError(
                f"{self.n_segments} segments but an AD9910 has {MAX_DDS_PROFILES} single-tone "
                "profiles. This design needs RAM mode, which is a different hardware path — "
                "refusing rather than silently dropping segments."
            )

        self.segment_duration_mu = [int(x) for x in self.get_dataset(DS_SEGMENT_DURATION_MU)]
        self.segment_phase_turns = [float(x) for x in self.get_dataset(DS_SEGMENT_PHASE_TURNS)]
        if len({len(self.segment_duration_mu), len(self.segment_phase_turns), self.n_segments}) != 1:
            raise ValueError(
                "the segment arrays disagree on length: "
                f"{len(self.segment_duration_mu)} durations, "
                f"{len(self.segment_phase_turns)} phases, n_segments={self.n_segments}"
            )

        self.carrier_hz = float(self.get_dataset(DS_CARRIER_MHZ)) * MHz
        self.tone_offset_hz = float(self.get_dataset(DS_TONE_OFFSET_MHZ)) * MHz
        self.tone_amplitude = float(self.get_dataset(DS_TONE_AMPLITUDE, default=0.4))
        self.spin_phase_turns = float(self.get_dataset(DS_SPIN_PHASE_TURNS, default=0.0))
        self.n_shots = int(self.get_dataset(DS_SHOTS, default=self.fallback_shots))
        self.cool_s = 200.0 * us

        self._span_mu = 0
        self._profile_order: list[int] = []

    def run(self) -> None:
        self.execute_gate()
        self.set_dataset(DS_GATE_SPAN_MU, self._span_mu, broadcast=True)
        # 實際被選過的 profile 順序。它是這支 kernel 唯一能證明
        # 「分段真的分了」的直接證據——段長對得上不代表相位換過。
        self.set_dataset(DS_PROFILE_ORDER, self._profile_order, broadcast=True)

    # ------------------------------------------------------------------ kernel

    @kernel
    def execute_gate(self) -> TNone:
        self.core.reset()
        self.program_profiles()

        span_mu = self.core.seconds_to_mu(0.0)
        for _ in range(self.n_shots):
            self.core.break_realtime()

            self.cooling.on()
            delay(self.cool_s)
            self.cooling.off()

            start_mu = now_mu()
            self.dds_red.sw.on()
            self.dds_blue.sw.on()
            for index in range(self.n_segments):
                # 一次 CFG 寫入換掉兩色的相位。逐段重下 set() 會把 SPI 的
                # 時間塞進閘的中間，段就不是設計的那個長度了。
                self.dds_red.cpld.set_profile(index)
                self.note_profile(index)
                delay_mu(self.segment_duration_mu[index])
            self.dds_red.sw.off()
            self.dds_blue.sw.off()
            span_mu = now_mu() - start_mu

            self.detection.on()
            self.pmt.gate_rising(400.0 * us)
            self.detection.off()
            self.pmt.fetch_count()

        self.record_span(span_mu)

    @kernel
    def program_profiles(self) -> TNone:
        """閘開始前把每段寫進一組 profile。**這段時間不算在閘裡。**"""
        self.dds_red.cpld.init()
        self.dds_red.init()
        self.dds_blue.init()
        for index in range(self.n_segments):
            motion = self.segment_phase_turns[index]
            # φ_red = φ_spin − φ_motion,  φ_blue = φ_spin + φ_motion
            self.dds_red.set(self.carrier_hz - self.tone_offset_hz,
                             phase=self.spin_phase_turns - motion,
                             amplitude=self.tone_amplitude,
                             profile=index)
            self.dds_blue.set(self.carrier_hz + self.tone_offset_hz,
                              phase=self.spin_phase_turns + motion,
                              amplitude=self.tone_amplitude,
                              profile=index)
            # 寫 profile 是 SPI 交易，它需要時間。留在這裡是對的：
            # 它發生在閘之前，不是閘之中。
            delay(20.0 * us)

    # --------------------------------------------------------------------- rpc

    @rpc
    def note_profile(self, index: TInt32) -> TNone:
        # 只記第一發：後面每一發的順序都一樣，記 N 遍只會讓資料變大。
        if len(self._profile_order) < self.n_segments:
            self._profile_order.append(int(index))

    @rpc
    def record_span(self, span_mu: TInt64) -> TNone:
        self._span_mu = int(span_mu)
