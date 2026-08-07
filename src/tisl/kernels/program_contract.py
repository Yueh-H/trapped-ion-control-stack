"""host 與 ``schedule_runner`` kernel 之間的 dataset 契約。單一真相源。

與 :mod:`tisl.kernels.contract` 同樣的理由與同樣的規則：這個檔案
**不 import ARTIQ**，因為 adapter 會在任何機器上載入它。

## 為什麼走 dataset 而不是建構子參數

真實部署裡，實驗是由 master 提交的：host 先把輸入寫進 dataset，
worker 起來之後在 ``prepare()`` 讀。用建構子傳參數會讓「測試裡能跑」
與「master 提交能跑」變成兩條不同的路徑，而只有前者有測試。
"""

from __future__ import annotations

DS_PREFIX = "tisl.program."

DS_N_OPS = DS_PREFIX + "n_ops"
DS_CHANNEL_CODE = DS_PREFIX + "channel_code"
#: 每個脈衝的**絕對**起點（相對序列開頭）。kernel 用 ``at_mu`` 對齊它，
#: 而不是把每段長度累加起來——累加會把「編譯器排成同時發生的兩件事」
#: 變成兩段串接的時間，例如兩顆離子的讀出窗會變成兩倍長。
DS_START_MU = DS_PREFIX + "start_mu"
DS_DURATION_MU = DS_PREFIX + "duration_mu"
DS_FREQ_HZ = DS_PREFIX + "freq_hz"
DS_PHASE_TURNS = DS_PREFIX + "phase_turns"
DS_AMPLITUDE = DS_PREFIX + "amplitude"

DS_SHOTS = DS_PREFIX + "shots"
DS_COOL_US = DS_PREFIX + "cool_us"
DS_USE_IMPLICIT_COOLING = DS_PREFIX + "use_implicit_cooling"
DS_PMT_THRESHOLD = DS_PREFIX + "pmt_threshold"

DS_RAW_COUNTS = DS_PREFIX + "raw_counts"
DS_BRIGHT_SHOTS = DS_PREFIX + "bright_shots"
DS_SEQUENCE_SPAN_MU = DS_PREFIX + "sequence_span_mu"
DS_SCHEDULE_SHA256 = DS_PREFIX + "schedule_sha256"

#: 通道角色 → kernel 認得的整數碼。
#:
#: kernel 不能對字串做 dispatch，所以角色必須先被編碼。**順序即編碼，
#: 不得重排**——重排會讓已落盤的事件表被誤讀，而且不會有錯誤訊息。
#:
#: ``CHANNEL_INERT`` 是給這條 lane 不驅動的通道用的（例如 MAGIC 的梯度線圈：
#: 它是一個真實的控制量，但不是一條 RTIO 輸出）。把它編成「佔時間但不輸出」
#: 而不是直接丟掉，是因為丟掉會讓排程的總長度對不上。
CHANNEL_DRIVE = 0
CHANNEL_READOUT = 1
CHANNEL_INERT = 2
CHANNEL_COOLING = 3

CHANNEL_CODES: dict[str, int] = {
    "drive": CHANNEL_DRIVE,
    "preparation": CHANNEL_DRIVE,
    "readout": CHANNEL_READOUT,
    "cooling": CHANNEL_COOLING,
    "gradient": CHANNEL_INERT,
}
