"""分析層。純函式，不碰 I/O —— 因此同一組資料在任何 lane 上都得到相同結果。"""

from .fits import Fitter, get, names, register

__all__ = ["Fitter", "get", "names", "register"]
