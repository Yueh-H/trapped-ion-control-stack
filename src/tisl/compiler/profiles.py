"""參考裝置設定檔 —— 雷射、laser-free 與 8-qubit synthetic context。

**這些數字沒有一個是量出來的。** 它們的來源是公開文獻的參考值，
用途是讓 demo 與測試有一組物理上自洽的輸入。任何用它們跑出來的結果
都是模擬，而且 `notes` 會把這件事一路帶進證據包。

``magic_reference()`` 的數字取自：

* Phys. Rev. X **15**, 021079 (2025) / arXiv:2403.04730 ——
  梯度 19.09(1) T/m、Ω₁ = 2π × 94.8 kHz、Ω₂ = 2π × 71 kHz、
  COM 模 ν = 2π × 98.08 kHz、相鄰離子頻率差 2π × 4.342(1) MHz、
  Bell |Φ⁺⟩ 閘長 313 μs、保真度 98⁺²₋₃ %。
* Nat. Commun. **5**, 4679 (2014) —— 10⁻⁵ 的相鄰串擾。

引用一組別人量到的數字來當模擬的預設值是合理的；把模擬結果說成
「重現了那個保真度」不是。這條界線由 claim level 與 `does_not_prove` 守住，
不靠讀者自律。
"""

from __future__ import annotations

from dataclasses import replace

from ..contracts.device import (
    ADDRESSING_SPATIAL,
    ADDRESSING_SPECTRAL,
    LASER_FREE_GATES,
    LASER_FREE_NONE,
    MODALITY_MICROWAVE_NEARFIELD,
    MODALITY_RAMAN_LASER,
    ChannelSpec,
    DeviceProfile,
    QubitCalibration,
)
from .modalities.microwave_nearfield import (
    REF_COM_MODE_KHZ,
    REF_GRADIENT_T_PER_M,
    REF_NEIGHBOUR_SPACING_MHZ,
    REF_PM_DEPTH_KHZ,
    REF_QUBIT_SPLITTING_HZ,
    REF_RABI_KHZ,
    REF_BELL_GATE_US,
)


def magic_reference(n_qubits: int = 2) -> DeviceProfile:
    """Laser-free（MAGIC）參考機。

    離子的定址頻率是 ``k × 4.342 MHz``——梯度造成的等距 Zeeman 位移。
    這個等距只是參考模型：真實的離子間距不均勻，所以真機的頻率差
    也不會是等距的。
    """
    return DeviceProfile(
        device_id="magic-reference",
        modality=MODALITY_MICROWAVE_NEARFIELD,
        addressing=ADDRESSING_SPECTRAL,
        laser_free_scope=LASER_FREE_GATES,
        channels=(
            ChannelSpec(name="precooling", role="cooling", device="ttl_cooling"),
            ChannelSpec(name="doppler_cooling", role="cooling", device="ttl_cooling"),
            ChannelSpec(name="initialization", role="preparation", device="dds_raman"),
            # 一根天線，全部離子共用。個別定址靠 tone 的頻率，不靠通道。
            ChannelSpec(name="mw_drive", role="drive",
                        carrier_hz=REF_QUBIT_SPLITTING_HZ, device="dds_raman"),
            # 梯度線圈：它不是「一條輸出訊號的通道」，但它是一個會被掃描的
            # 控制量（掃梯度 = 掃定址間距與耦合強度），所以它必須在這裡。
            ChannelSpec(name="gradient_coil", role="gradient", max_amplitude=1.0),
            ChannelSpec(name="detection", role="readout", device="pmt0_counter"),
        ),
        qubits=tuple(
            QubitCalibration(
                qubit=index,
                values={
                    "freq_offset_mhz": index * REF_NEIGHBOUR_SPACING_MHZ,
                    "rabi_khz": REF_RABI_KHZ,
                    "pm_depth": REF_PM_DEPTH_KHZ / REF_RABI_KHZ,
                    "drive_amplitude": 0.4,
                },
            )
            for index in range(n_qubits)
        ),
        globals={
            "gradient_t_per_m": REF_GRADIENT_T_PER_M,
            "com_mode_khz": REF_COM_MODE_KHZ,
            "xx_gate_us": REF_BELL_GATE_US,
            "detect_us": 400.0,
            "cool_us": 200.0,
        },
        notes=(
            "reference profile built from published values (Phys. Rev. X 15, 021079 / "
            "arXiv:2403.04730; Nat. Commun. 5, 4679); no value here was measured by this platform",
            "the equal 4.342 MHz spacing is a modelling convenience — real ion spacings, "
            "and therefore real addressing frequencies, are not uniform",
        ),
    )


def raman_reference(n_qubits: int = 2) -> DeviceProfile:
    """雷射（Raman）參考機。存在的理由是給 laser-free 一個對照組。"""
    return DeviceProfile(
        device_id="raman-reference",
        modality=MODALITY_RAMAN_LASER,
        addressing=ADDRESSING_SPATIAL,
        laser_free_scope=LASER_FREE_NONE,
        channels=(
            ChannelSpec(name="precooling", role="cooling", device="ttl_cooling"),
            ChannelSpec(name="doppler_cooling", role="cooling", device="ttl_cooling"),
            ChannelSpec(name="initialization", role="preparation", device="dds_raman"),
            ChannelSpec(name="raman_global", role="drive", carrier_hz=200e6, device="dds_raman"),
            *(
                # 空間定址：每顆離子有自己的光路。這正是與 MAGIC 相反的地方。
                ChannelSpec(name=f"raman_ind_{index}", role="drive", carrier_hz=200e6)
                for index in range(n_qubits)
            ),
            ChannelSpec(name="detection", role="readout", device="pmt0_counter"),
        ),
        qubits=tuple(
            QubitCalibration(
                qubit=index,
                values={
                    "aod_x_mhz": 200.0 + index * 1.5,
                    "aod_y_mhz": 200.0,
                    "t_pi_us": 4.2,
                    "drive_amplitude": 0.4,
                },
            )
            for index in range(n_qubits)
        ),
        globals={
            "motional_mode_khz": 1000.0,
            "ms_detuning_khz": 5.0,
            # Lamb–Dicke 參數。MS 閘的設計需要它，而且**刻意沒有預設值**
            # （見 tisl.compiler.ms_gate.from_profile）：一台沒被特性化過的
            # 機器不該看起來也能跑糾纏閘。
            "lamb_dicke_eta": 0.1,
            "xx_gate_us": 200.0,
            "detect_us": 400.0,
            "cool_us": 200.0,
        },
        notes=(
            "reference profile of typical magnitude; no value here was measured by this platform",
        ),
    )


def software_reference_8q() -> DeviceProfile:
    """Eight-qubit synthetic compile/simulation context for the circuit catalog.

    This deliberately has a distinct identity from :func:`magic_reference` so
    selecting a larger software-only context never changes the meaning or hash
    of the established two-qubit reference profile.
    """

    base = magic_reference(8)
    return replace(
        base,
        device_id="software-reference-8q",
        notes=base.notes + (
            "q0 through q7 are a synthetic extrapolation for software compilation "
            "and simulation only; this is not evidence of an eight-ion topology, "
            "calibration, hardware capability, or fidelity",
        ),
    )


REFERENCE_PROFILES = {
    "magic": magic_reference,
    "raman": raman_reference,
    "software-8q": software_reference_8q,
}
