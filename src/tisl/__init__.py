"""tisl — trapped-ion systems engineering.

一個參考控制/驗證平台。它的主張不是「這是一台高保真度的量子電腦」，
而是「這是一套能誠實區分證據等級、並在制度上拒絕讓軟體綠燈冒充物理結果的平台」。

核心不變式（由型別系統與測試共同強制）：

    產出一個沒有標明 claim level 的結果，在型別上不可能。

套件命名說明：目錄叫 ``tisl`` 而不是 ``platform``，因為 ``platform`` 是 Python
標準函式庫的模組名，用它當頂層套件名會遮蔽 stdlib。
"""

__version__ = "0.3.0"
