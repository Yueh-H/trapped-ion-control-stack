"""kernel 與 host 之間的契約字串與預設值。**單一真相源。**

這個檔案刻意**不 import ``artiq``**，理由是它有兩個讀者：

* :mod:`tisl.kernels.rabi_scan` —— 只在有 ARTIQ 的行程裡載入
* :mod:`tisl.adapters.artiq_sim` —— 會被 registry 在**任何**機器上載入

dataset key 與 readout 模式如果兩邊各打一次字串，改名時只有一邊會被改到，
而症狀是「讀到預設值」而不是錯誤——那種 bug 可以活很久。
"""

from __future__ import annotations

#: dataset key 前綴。
DS_PREFIX = "tisl.artiq_sim."
DS_X_US = DS_PREFIX + "x_us"
DS_BRIGHT = DS_PREFIX + "bright"
DS_RAW_COUNTS = DS_PREFIX + "raw_counts"
DS_SHOTS = DS_PREFIX + "shots"
DS_PULSE_SPAN_MU = DS_PREFIX + "pulse_span_mu"
DS_READOUT_SOURCE = DS_PREFIX + "readout_source"

#: 讀真正的模擬 EdgeCounter。在 dax.sim 底下它是固定速率光子源，與量子態無關。
READOUT_EDGE_COUNTER = "edge_counter"
#: 讀 host-side 物理模型。序列照跑，但 bright 不是量到的。
READOUT_HOST_MODEL = "host_model"
READOUT_SOURCES: tuple[str, ...] = (READOUT_EDGE_COUNTER, READOUT_HOST_MODEL)

#: host-side 模型的「真值」。我們自己設的，所以 R² 高只證明擬合鏈正確。
#: 刻意與 :mod:`tisl.adapters.sim` 同值，兩條 lane 才能直接對比。
MODEL_T_PI_US = 4.2
MODEL_READOUT_FIDELITY = 0.985

#: 序列的預設時間參數（微秒）。純量，單位在 kernel 的 prepare() 才乘上去。
DEFAULT_COOL_US = 200.0
DEFAULT_DETECT_US = 400.0
DEFAULT_RAMAN_FREQ_MHZ = 200.0
DEFAULT_RAMAN_AMP = 0.4
DEFAULT_RAMAN_ATT_DB = 6.0
DEFAULT_PMT_THRESHOLD = 1

#: 微秒，以秒為單位。kernel 之外沒有 ARTIQ 的 ``us`` 可用。
US = 1e-6
