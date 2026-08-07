"""host 與 :mod:`tisl.kernels.ms_gate_raman` 之間的 dataset 契約。單一真相源。

與本套件的其他 contract 檔一樣：**不 import ARTIQ**，因為 host 端
（測試、demo、未來的 adapter）會在沒有 ARTIQ 的機器上載入它。
"""

from __future__ import annotations

DS_PREFIX = "tisl.ms_gate."

#: 分段
DS_N_SEGMENTS = DS_PREFIX + "n_segments"
DS_SEGMENT_DURATION_MU = DS_PREFIX + "segment_duration_mu"
DS_SEGMENT_PHASE_TURNS = DS_PREFIX + "segment_phase_turns"

#: 雙色驅動
DS_CARRIER_MHZ = DS_PREFIX + "carrier_mhz"
DS_TONE_OFFSET_MHZ = DS_PREFIX + "tone_offset_mhz"
DS_TONE_AMPLITUDE = DS_PREFIX + "tone_amplitude"
DS_SPIN_PHASE_TURNS = DS_PREFIX + "spin_phase_turns"

DS_SHOTS = DS_PREFIX + "shots"

#: kernel 回報
DS_GATE_SPAN_MU = DS_PREFIX + "gate_span_mu"
DS_PROFILE_ORDER = DS_PREFIX + "profile_order"

#: AD9910 的 single-tone profile 數。與 :mod:`tisl.compiler.ms_gate` 的
#: ``MAX_DDS_PROFILES`` 是同一個硬體事實；兩邊都需要它，而 compiler
#: 不該 import kernel 套件，所以這裡重述一次並由測試釘住兩者相等。
MAX_DDS_PROFILES = 8
