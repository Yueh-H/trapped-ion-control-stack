"""電路 → 脈衝排程。

    Circuit ──lower()──▶ NativeProgram ──compile()──▶ PulseSchedule

編譯器本身**不知道任何物理**。它做的是三件事：走訪原生原語、
呼叫 modality 把每個原語降成脈衝、把時間軸接起來。
「一個 RX(π/2) 長什麼樣」完全由 modality 決定——
那是雷射系統與微波系統唯一該分岔的地方。

新增一種 modality = 在 ``tisl/compiler/modalities/`` 放一個新檔案並宣告
``MODALITY``。既有檔案的修改數是 0，與新增一條 adapter lane 同一個機制、
同一個理由（見 :mod:`tisl.registry`）。
"""

from .core import CompileError, compile_program, compile_qasm
from .describe import describe_abstract_circuit
from .modalities import all_modalities, get_modality, modality_ids
from .sequence import SequenceCompileError, compile_sequence, default_sequence, describe_sequence

__all__ = [
    "CompileError",
    "all_modalities",
    "compile_program",
    "compile_qasm",
    "compile_sequence",
    "default_sequence",
    "describe_abstract_circuit",
    "describe_sequence",
    "get_modality",
    "modality_ids",
    "SequenceCompileError",
]
