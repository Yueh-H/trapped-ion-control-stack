"""理想電路模擬器。它的用途是**當第二個意見**，不是當結果。

編譯器把電路降成脈衝之後，「這個排程還是原來那個電路嗎」這個問題
需要一個獨立的答案。這個套件提供它：對原生程式做理想狀態向量演化，
與脈衝那一路完全不共用程式碼。兩路對不上就是編譯器有問題（D3）。

**它不模擬任何雜訊、退相干、串擾或校正誤差。** 所以它的輸出永遠不是
「這台機器會量到什麼」，只是「這個電路在數學上是什麼」。
"""

from .photon_counts import (
    BRIGHT_MEAN_COUNT,
    DARK_MEAN_COUNT,
    PHOTON_COUNT_THRESHOLD,
    synthetic_photon_histograms,
)
from .experiments import (
    SyntheticExperiment,
    SyntheticExperimentError,
    catalog as experiment_catalog,
    get as get_experiment,
)
from .statevector import SimulationError, StateVector, sample_counts, simulate

__all__ = [
    "BRIGHT_MEAN_COUNT",
    "DARK_MEAN_COUNT",
    "PHOTON_COUNT_THRESHOLD",
    "SyntheticExperiment",
    "SyntheticExperimentError",
    "SimulationError",
    "StateVector",
    "sample_counts",
    "simulate",
    "experiment_catalog",
    "get_experiment",
    "synthetic_photon_histograms",
]
