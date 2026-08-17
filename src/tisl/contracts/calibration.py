"""校正資料契約。

這裡只有一個真正重要的東西：``DataSource``。

一個校正值如果來自模擬器，它就不是校正值，是一個好看的數字。
讓它進入校正基準的後果不是「有點不準」，而是**所有下游實驗都建立在一個假參數上**，
而且不會拋任何例外——你會在幾週後才發現。

所以 ``DataSource`` 不是註解，是型別，而且寫入 gate 檢查它。
"""

from __future__ import annotations

import enum
import math
import operator
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .evidence import CalibrationRef


class DataSource(enum.Enum):
    """這個數字是哪裡來的。"""

    REAL = "real"
    SOFTWARE_SIM = "software_sim"
    PHOTON_SIM = "photon_sim"
    MANUAL = "manual"

    def __str__(self) -> str:
        return self.value

    @property
    def may_persist(self) -> bool:
        """只有真實硬體量出來的值可以寫進校正基準。"""
        return self is DataSource.REAL


class CalibrationRejected(RuntimeError):
    """校正寫入被拒絕。這是設計上的正常路徑，不是意外。"""


@dataclass(frozen=True, slots=True)
class CalibrationEntry:
    """一筆待寫入的校正值。

    provenance 三件套（``r_squared`` / ``measured_by_run`` / ``valid_hours``）
    在 ``CalibrationRef`` 那邊就是必填，這裡沿用。
    """

    key: str
    value: float
    data_source: DataSource
    r_squared: float
    measured_by_run: str
    valid_hours: float
    #: 建立時間（小時為單位的單調時鐘值，由呼叫端提供，contracts 不讀時鐘）。
    recorded_at_h: float = 0.0

    def as_ref(self) -> CalibrationRef:
        return CalibrationRef(
            key=self.key,
            value=self.value,
            r_squared=self.r_squared,
            measured_by_run=self.measured_by_run,
            valid_hours=self.valid_hours,
        )

    def is_stale(self, *, now_h: float) -> bool:
        return (now_h - self.recorded_at_h) > self.valid_hours


# --- 宣告語言：scope、scoped key、謂詞、node -----------------------------------
#
# 以下型別是 calibration graph 文件（``tisl.autocal-graph/v1``）的共同語言。
# 它們只做結構驗證，不知道 fitter、model、adapter 是什麼——那些對 registry 的
# 對驗屬於 loader（``tisl.calibration.dag``），不屬於 contracts。


class CalibrationContractError(ValueError):
    """校正宣告本身不合法（結構層級）。"""


#: 嚴格識別字（宣告式圖的 node_id / kind / 參照）。
_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]*$")
#: node_id 在契約層放寬到可含 ``.``：舊式圖以產出的 key（如 ``raman.t_pi_us``）當
#: node id；宣告式 loader 對新圖另外要求嚴格識別字。
_NODE_ID = re.compile(r"^[a-z][a-z0-9_.]*$")
_PLACEHOLDER_QUBIT = "{q}"
_PLACEHOLDER_PAIR = ("{i}", "{j}")
#: A key that already names one concrete qubit (``qubit:3.t_pi_us``) cannot be scoped
#: again — scoping it would silently calibrate the wrong ion for every other instance.
_LITERAL_QUBIT_ADDRESS = re.compile(r"(^|[^a-z_{])qubit:\d+\.")


class Scope(enum.Enum):
    """一個校正 node 的實例化範圍。

    ``rank`` 定義 scope 單調性：依賴的 rank 不得高於節點自身
    （global 不能依賴 per_qubit；per_qubit 不能依賴 per_pair）。
    """

    GLOBAL = "global"
    PER_QUBIT = "per_qubit"
    PER_PAIR = "per_pair"

    def __str__(self) -> str:
        return self.value

    @property
    def rank(self) -> int:
        return _SCOPE_RANK[self]


_SCOPE_RANK: dict[Scope, int] = {Scope.GLOBAL: 0, Scope.PER_QUBIT: 1, Scope.PER_PAIR: 2}


def _has_pair_placeholder(key: str) -> bool:
    return any(token in key for token in _PLACEHOLDER_PAIR)


def _has_both_pair_placeholders(key: str) -> bool:
    return all(token in key for token in _PLACEHOLDER_PAIR)


def has_literal_qubit_address(key: str) -> bool:
    """True when ``key`` names one concrete qubit (``qubit:0.…``) instead of a ``{q}`` template."""
    return _LITERAL_QUBIT_ADDRESS.search(key) is not None


def scoped_key(
    base_key: str, *, qubit: int | None = None, pair: tuple[int, int] | None = None,
) -> str:
    """把 base key 模板綁定到具體 scope。**這是唯一的 scope 命名規則。**

    * 模板含 ``{q}``（per_qubit）或 ``{i}``/``{j}``（per_pair）→ 直接代入，
      因為位址本身已經帶了 scope（如 ``qubit:{q}.t_pi_us``）。
    * 模板不含佔位 → 加後綴 ``.q{n}`` 或 ``.q{i}_q{j}``（i < j 正規化）。
    * 沒有 scope 時模板不得含佔位。
    """
    if not isinstance(base_key, str) or not base_key.strip():
        raise CalibrationContractError("base key must be a non-empty string")
    if qubit is not None and pair is not None:
        raise CalibrationContractError("scoped_key: pass qubit or pair, not both")
    if (qubit is not None or pair is not None) and has_literal_qubit_address(base_key):
        raise CalibrationContractError(
            f"{base_key!r} already names one concrete qubit; a scoped key must use the {{q}} template"
        )
    if qubit is not None:
        if isinstance(qubit, bool) or qubit < 0:
            raise CalibrationContractError(f"qubit index must be a non-negative integer, got {qubit!r}")
        if _has_pair_placeholder(base_key):
            raise CalibrationContractError(f"{base_key!r} carries a pair placeholder but was scoped to a qubit")
        if _PLACEHOLDER_QUBIT in base_key:
            return base_key.replace(_PLACEHOLDER_QUBIT, str(int(qubit)))
        return f"{base_key}.q{int(qubit)}"
    if pair is not None:
        first, second = pair
        if isinstance(first, bool) or isinstance(second, bool) or first < 0 or second < 0:
            raise CalibrationContractError(f"pair members must be non-negative integers, got {pair!r}")
        low, high = sorted((int(first), int(second)))
        if low == high:
            raise CalibrationContractError(f"pair members must differ, got {pair!r}")
        if _PLACEHOLDER_QUBIT in base_key:
            raise CalibrationContractError(f"{base_key!r} carries a qubit placeholder but was scoped to a pair")
        if _has_pair_placeholder(base_key):
            if not _has_both_pair_placeholders(base_key):
                raise CalibrationContractError(
                    f"{base_key!r} names only one pair member; a pair-scoped key must carry both "
                    "{i} and {j} or neither (then the .qI_qJ suffix identifies the pair)"
                )
            return base_key.replace(_PLACEHOLDER_PAIR[0], str(low)).replace(_PLACEHOLDER_PAIR[1], str(high))
        return f"{base_key}.q{low}_q{high}"
    if _PLACEHOLDER_QUBIT in base_key or _has_pair_placeholder(base_key):
        raise CalibrationContractError(f"{base_key!r} carries a scope placeholder but no scope was given")
    return base_key


def is_strict_identifier(value: str) -> bool:
    """宣告式圖用的嚴格識別字規則（``^[a-z][a-z0-9_]*$``）。"""
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


PREDICATE_OPS: dict[str, Callable[[float, float], bool]] = {
    ">": operator.gt,
    "<": operator.lt,
    ">=": operator.ge,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
}


def _finite(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CalibrationContractError(f"{what} must be numeric, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise CalibrationContractError(f"{what} must be finite, got {value!r}")
    return number


def _reject_unknown(payload: Mapping[str, Any], known: frozenset[str], what: str) -> None:
    unknown = sorted(set(payload) - known)
    if unknown:
        raise CalibrationContractError(f"{what}: unknown fields {unknown}; known: {sorted(known)}")


@dataclass(frozen=True, slots=True)
class Predicate:
    """對 quantities 的一個有界比較。缺欄位 → False（fail-closed）。"""

    field: str
    op: str
    value: float

    def __post_init__(self) -> None:
        if not isinstance(self.field, str) or not self.field.strip():
            raise CalibrationContractError("predicate field must be a non-empty string")
        if self.op not in PREDICATE_OPS:
            raise CalibrationContractError(
                f"predicate op {self.op!r} is not one of {sorted(PREDICATE_OPS)}"
            )
        object.__setattr__(self, "value", _finite(self.value, f"predicate {self.field} value"))

    def evaluate(self, quantities: Mapping[str, float]) -> bool:
        actual = quantities.get(self.field)
        if actual is None or isinstance(actual, bool) or not isinstance(actual, (int, float)):
            return False
        if not math.isfinite(float(actual)):
            return False
        return PREDICATE_OPS[self.op](float(actual), self.value)

    def to_dict(self) -> dict[str, Any]:
        return {"field": self.field, "op": self.op, "value": self.value}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "Predicate":
        if not isinstance(payload, Mapping):
            raise CalibrationContractError("predicate must be a JSON object")
        _reject_unknown(payload, frozenset({"field", "op", "value"}), "predicate")
        return cls(
            str(payload.get("field", "")),
            str(payload.get("op", "")),
            _finite(payload.get("value"), "predicate value"),
        )


def predicates_from(payload: Any, what: str) -> tuple[Predicate, ...]:
    """單一 predicate 或陣列（AND）。"""
    if payload is None:
        return ()
    if isinstance(payload, Mapping):
        return (Predicate.from_dict(payload),)
    if isinstance(payload, (list, tuple)):
        return tuple(Predicate.from_dict(item) for item in payload)
    raise CalibrationContractError(f"{what} must be a predicate object or an array of them")


@dataclass(frozen=True, slots=True)
class UpdateSpec:
    """quantities → parameter 的一條映射，含安全界限。"""

    target: str
    strategy: str
    source: str
    bounds: tuple[float, float]
    max_delta: float
    drift_threshold: float | None = None
    parameters: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("target", "strategy", "source"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise CalibrationContractError(f"update {name} must be a non-empty string")
        if not isinstance(self.bounds, (list, tuple)) or len(self.bounds) != 2:
            raise CalibrationContractError(f"update {self.target}: bounds must be [low, high]")
        low, high = (_finite(v, f"update {self.target} bounds") for v in self.bounds)
        if not low < high:
            raise CalibrationContractError(f"update {self.target}: bounds low must be < high")
        object.__setattr__(self, "bounds", (low, high))
        max_delta = _finite(self.max_delta, f"update {self.target} max_delta")
        if max_delta <= 0:
            raise CalibrationContractError(f"update {self.target}: max_delta must be positive")
        object.__setattr__(self, "max_delta", max_delta)
        if self.drift_threshold is not None:
            drift = _finite(self.drift_threshold, f"update {self.target} drift_threshold")
            if drift <= 0:
                raise CalibrationContractError(f"update {self.target}: drift_threshold must be positive")
            object.__setattr__(self, "drift_threshold", drift)
        if not isinstance(self.parameters, Mapping):
            raise CalibrationContractError(f"update {self.target}: parameters must be an object")
        object.__setattr__(
            self,
            "parameters",
            {str(k): _finite(v, f"update {self.target} parameter {k}") for k, v in self.parameters.items()},
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "target": self.target, "strategy": self.strategy, "source": self.source,
            "bounds": list(self.bounds), "max_delta": self.max_delta,
        }
        if self.drift_threshold is not None:
            payload["drift_threshold"] = self.drift_threshold
        if self.parameters:
            payload["parameters"] = dict(self.parameters)
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "UpdateSpec":
        if not isinstance(payload, Mapping):
            raise CalibrationContractError("update must be a JSON object")
        _reject_unknown(
            payload,
            frozenset({"target", "strategy", "source", "bounds", "max_delta", "drift_threshold", "parameters"}),
            "update",
        )
        parameters = payload.get("parameters")
        if parameters is not None and not isinstance(parameters, Mapping):
            raise CalibrationContractError("update parameters must be a JSON object")
        return cls(
            target=str(payload.get("target", "")),
            strategy=str(payload.get("strategy", "")),
            source=str(payload.get("source", "")),
            bounds=payload.get("bounds", ()),
            max_delta=_finite(payload.get("max_delta"), "update max_delta"),
            drift_threshold=payload.get("drift_threshold"),
            parameters=dict(parameters or {}),
        )


MAX_PROCEDURE_ATTEMPTS = 5
MAX_LOOP_ITERATIONS = 10


@dataclass(frozen=True, slots=True)
class ProcedureSpec:
    """node 的身體。``kind`` 決定哪些欄位有意義；kind 專屬語意由 procedure registry 驗證。"""

    kind: str
    run: dict[str, Any] = field(default_factory=dict)
    analysis: str | None = None
    updates: tuple[UpdateSpec, ...] = ()
    accept_when: tuple[Predicate, ...] = ()
    max_attempts: int = 1
    synthetic_truth: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or not _IDENTIFIER.fullmatch(self.kind):
            raise CalibrationContractError(f"procedure kind {self.kind!r} is not a valid identifier")
        if not isinstance(self.run, Mapping):
            raise CalibrationContractError(f"procedure {self.kind}: run must be an object")
        object.__setattr__(self, "run", dict(self.run))
        if self.analysis is not None and (not isinstance(self.analysis, str) or not self.analysis.strip()):
            raise CalibrationContractError(f"procedure {self.kind}: analysis must be a non-empty string")
        object.__setattr__(self, "updates", tuple(self.updates))
        object.__setattr__(self, "accept_when", tuple(self.accept_when))
        if (
            isinstance(self.max_attempts, bool)
            or not isinstance(self.max_attempts, int)
            or not 1 <= self.max_attempts <= MAX_PROCEDURE_ATTEMPTS
        ):
            raise CalibrationContractError(
                f"procedure {self.kind}: retry.max_attempts must be an integer in [1, {MAX_PROCEDURE_ATTEMPTS}]"
            )
        if not isinstance(self.synthetic_truth, Mapping):
            raise CalibrationContractError(f"procedure {self.kind}: synthetic_truth must be an object")
        object.__setattr__(
            self,
            "synthetic_truth",
            {str(k): _finite(v, f"synthetic_truth {k}") for k, v in self.synthetic_truth.items()},
        )
        targets = [update.target for update in self.updates]
        if len(set(targets)) != len(targets):
            raise CalibrationContractError(f"procedure {self.kind}: duplicate update targets {targets}")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"kind": self.kind}
        if self.run:
            payload["run"] = dict(self.run)
        if self.analysis is not None:
            payload["analysis"] = self.analysis
        if self.updates:
            payload["updates"] = [update.to_dict() for update in self.updates]
        if self.accept_when:
            payload["accept_when"] = [predicate.to_dict() for predicate in self.accept_when]
        if self.max_attempts != 1:
            payload["retry"] = {"max_attempts": self.max_attempts}
        if self.synthetic_truth:
            payload["synthetic_truth"] = dict(self.synthetic_truth)
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ProcedureSpec":
        if not isinstance(payload, Mapping):
            raise CalibrationContractError("procedure must be a JSON object")
        _reject_unknown(
            payload,
            frozenset({"kind", "run", "analysis", "updates", "accept_when", "retry", "synthetic_truth"}),
            "procedure",
        )
        retry = payload.get("retry")
        if retry is None:
            retry = {}
        if not isinstance(retry, Mapping):
            raise CalibrationContractError("procedure retry must be an object")
        _reject_unknown(retry, frozenset({"max_attempts"}), "procedure retry")
        raw_updates = payload.get("updates")
        if raw_updates is None:
            raw_updates = []
        if not isinstance(raw_updates, (list, tuple)):
            raise CalibrationContractError("procedure updates must be an array")
        run = payload.get("run")
        if run is not None and not isinstance(run, Mapping):
            raise CalibrationContractError("procedure run must be a JSON object")
        truth = payload.get("synthetic_truth")
        if truth is not None and not isinstance(truth, Mapping):
            raise CalibrationContractError("procedure synthetic_truth must be a JSON object")
        return cls(
            kind=str(payload.get("kind", "")),
            run=dict(run or {}),
            analysis=payload.get("analysis"),
            updates=tuple(UpdateSpec.from_dict(item) for item in raw_updates),
            accept_when=predicates_from(payload.get("accept_when"), "accept_when"),
            max_attempts=retry.get("max_attempts", 1),
            synthetic_truth=dict(truth or {}),
        )


@dataclass(frozen=True, slots=True)
class SkipIf:
    """跳過條件：對同一次 maintain 中某祖先實例的 quantities 做謂詞。"""

    node: str
    predicate: Predicate

    def __post_init__(self) -> None:
        if not isinstance(self.node, str) or not _IDENTIFIER.fullmatch(self.node):
            raise CalibrationContractError(f"skip_if node {self.node!r} is not a valid identifier")

    def to_dict(self) -> dict[str, Any]:
        return {"node": self.node, **self.predicate.to_dict()}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "SkipIf":
        if not isinstance(payload, Mapping):
            raise CalibrationContractError("skip_if must be a JSON object")
        _reject_unknown(payload, frozenset({"node", "field", "op", "value"}), "skip_if")
        rest = {k: v for k, v in payload.items() if k != "node"}
        return cls(node=str(payload.get("node", "")), predicate=Predicate.from_dict(rest))


@dataclass(frozen=True, slots=True)
class LoopSpec:
    """有界回跳：不滿足 ``exit_when`` 就回到 ``back_to``，最多 ``max_iterations`` 次。"""

    back_to: str
    exit_when: tuple[Predicate, ...]
    max_iterations: int = 3

    def __post_init__(self) -> None:
        if not isinstance(self.back_to, str) or not _IDENTIFIER.fullmatch(self.back_to):
            raise CalibrationContractError(f"loop back_to {self.back_to!r} is not a valid identifier")
        object.__setattr__(self, "exit_when", tuple(self.exit_when))
        if not self.exit_when:
            raise CalibrationContractError("loop exit_when must not be empty")
        if (
            isinstance(self.max_iterations, bool)
            or not isinstance(self.max_iterations, int)
            or not 1 <= self.max_iterations <= MAX_LOOP_ITERATIONS
        ):
            raise CalibrationContractError(
                f"loop max_iterations must be an integer in [1, {MAX_LOOP_ITERATIONS}]"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "back_to": self.back_to,
            "exit_when": [predicate.to_dict() for predicate in self.exit_when],
            "max_iterations": self.max_iterations,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "LoopSpec":
        if not isinstance(payload, Mapping):
            raise CalibrationContractError("loop must be a JSON object")
        _reject_unknown(payload, frozenset({"back_to", "exit_when", "max_iterations"}), "loop")
        return cls(
            back_to=str(payload.get("back_to", "")),
            exit_when=predicates_from(payload.get("exit_when"), "loop exit_when"),
            max_iterations=payload.get("max_iterations", 3),
        )


@dataclass(frozen=True, slots=True)
class NodeSpec:
    """一個邏輯校正 node：外殼（相依／新鮮度）＋ 可選的 procedure（身體）。

    ``produces`` 就是它產出的 key，沒有隱含 fallback：check / verify 節點的
    ``produces=()`` 是明確宣告「不產生 parameter」。舊式以 key 當 id 的節點由
    ``tisl.calibration.graph.CalibrationNode`` 建構時把 ``produces`` 填為 ``(node_id,)``。
    """

    node_id: str
    depends_on: tuple[str, ...] = ()
    valid_hours: float | None = None
    scope: Scope = Scope.GLOBAL
    produces: tuple[str, ...] = ()
    title: str = ""
    procedure: ProcedureSpec | None = None
    skip_if: SkipIf | None = None
    loop: LoopSpec | None = None
    evidence: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.node_id, str) or not _NODE_ID.fullmatch(self.node_id):
            raise CalibrationContractError(f"node_id {self.node_id!r} is not a valid identifier")
        if not isinstance(self.scope, Scope):
            raise CalibrationContractError(f"{self.node_id}: scope must be a Scope")
        object.__setattr__(self, "depends_on", tuple(self.depends_on))
        object.__setattr__(self, "produces", tuple(self.produces))
        for name in ("depends_on", "produces"):
            values = getattr(self, name)
            if any(not isinstance(v, str) or not v.strip() for v in values):
                raise CalibrationContractError(f"{self.node_id}: {name} entries must be non-empty strings")
            if len(set(values)) != len(values):
                raise CalibrationContractError(f"{self.node_id}: duplicate {name} entries {list(values)}")
        if self.node_id in self.depends_on:
            raise CalibrationContractError(f"{self.node_id}: a node cannot depend on itself")
        if self.valid_hours is not None:
            hours = _finite(self.valid_hours, f"{self.node_id} valid_hours")
            if hours <= 0:
                raise CalibrationContractError(f"{self.node_id}: valid_hours must be positive")
            object.__setattr__(self, "valid_hours", hours)
        if not isinstance(self.title, str):
            raise CalibrationContractError(f"{self.node_id}: title must be a string")
        if not isinstance(self.evidence, Mapping) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in self.evidence.items()
        ):
            raise CalibrationContractError(f"{self.node_id}: evidence must map strings to strings")
        object.__setattr__(self, "evidence", dict(self.evidence))

    @property
    def is_check_only(self) -> bool:
        """純驗證節點：不產出任何 parameter。"""
        return not self.produces

    @property
    def produced_keys(self) -> tuple[str, ...]:
        """Alias kept for readability at call sites; identical to ``produces``."""
        return self.produces

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "node_id": self.node_id,
            "scope": self.scope.value,
            "produces": list(self.produces),
            "depends_on": list(self.depends_on),
        }
        if self.title:
            payload["title"] = self.title
        if self.valid_hours is not None:
            payload["valid_hours"] = self.valid_hours
        if self.procedure is not None:
            payload["procedure"] = self.procedure.to_dict()
        if self.skip_if is not None:
            payload["skip_if"] = self.skip_if.to_dict()
        if self.loop is not None:
            payload["loop"] = self.loop.to_dict()
        if self.evidence:
            payload["evidence"] = dict(self.evidence)
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "NodeSpec":
        if not isinstance(payload, Mapping):
            raise CalibrationContractError("node must be a JSON object")
        _reject_unknown(
            payload,
            frozenset({
                "node_id", "title", "scope", "produces", "depends_on", "valid_hours",
                "procedure", "skip_if", "loop", "evidence",
            }),
            "node",
        )
        raw_scope = payload.get("scope", Scope.GLOBAL.value)
        try:
            scope = Scope(raw_scope)
        except ValueError:
            raise CalibrationContractError(
                f"{payload.get('node_id', '?')}: scope {raw_scope!r} must be one of "
                f"{[s.value for s in Scope]}"
            ) from None
        procedure = payload.get("procedure")
        skip_if = payload.get("skip_if")
        loop = payload.get("loop")
        lists: dict[str, tuple[str, ...]] = {}
        for name in ("depends_on", "produces"):
            raw = payload.get(name)
            if raw is None:
                raw = ()
            if not isinstance(raw, (list, tuple)) or any(not isinstance(item, str) for item in raw):
                raise CalibrationContractError(
                    f"{payload.get('node_id', '?')}: {name} must be an array of strings"
                )
            lists[name] = tuple(raw)
        evidence = payload.get("evidence")
        if evidence is not None and not isinstance(evidence, Mapping):
            raise CalibrationContractError(f"{payload.get('node_id', '?')}: evidence must be a JSON object")
        return cls(
            node_id=str(payload.get("node_id", "")),
            depends_on=lists["depends_on"],
            valid_hours=payload.get("valid_hours"),
            scope=scope,
            produces=lists["produces"],
            title=str(payload.get("title", "")),
            procedure=None if procedure is None else ProcedureSpec.from_dict(procedure),
            skip_if=None if skip_if is None else SkipIf.from_dict(skip_if),
            loop=None if loop is None else LoopSpec.from_dict(loop),
            evidence=dict(evidence or {}),
        )


# --- 值的 tier 狀態機（持久化）與 node 新鮮度（派生）------------------------------


class Tier(enum.Enum):
    """一筆值的可信層與生命週期狀態（§3.2 值的 tier FSM；持久化）。"""

    PROPOSED = "proposed"
    REJECTED = "rejected"
    STAGED = "staged"
    BASELINE = "baseline"
    SUPERSEDED = "superseded"

    def __str__(self) -> str:
        return self.value


class View(enum.Enum):
    """評估新鮮度時看哪一層：staged view = staged 若有否則 baseline；baseline view 只看 baseline。"""

    STAGED = "staged"
    BASELINE = "baseline"

    def __str__(self) -> str:
        return self.value


class NodeState(enum.Enum):
    """node 新鮮度（§3.1；永遠派生、不落盤）。"""

    FRESH = "fresh"
    STALE = "stale"
    UNVERIFIED = "unverified"
    CHECK_ONLY = "check_only"

    def __str__(self) -> str:
        return self.value


#: 由 base key 尾綴推得的單位（文件性質，不做換算）。
_UNIT_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("_us", "us"), ("_ns", "ns"), ("_ms", "ms"), ("_mhz", "MHz"), ("_khz", "kHz"), ("_hz", "Hz"),
    ("_turns", "turns"), ("_rad", "rad"), ("amplitude", "1"), ("_eta", "1"),
)


def unit_of_key(key: str) -> str:
    """Unit implied by a parameter key's suffix (``qubit:0.t_pi_us`` → ``us``); ``""`` if unknown."""
    base = key.split(".q", 1)[0] if ".q" in key and key.rsplit(".q", 1)[-1].replace("_q", "").isdigit() else key
    for suffix, unit in _UNIT_SUFFIXES:
        if base.endswith(suffix):
            return unit
    return ""


@dataclass(frozen=True, slots=True)
class ProposalGuards:
    """Numeric guards the store applies before staging (T2-1 / T2-2), all optional."""

    bounds: tuple[float, float] | None = None
    max_delta: float | None = None
    drift_threshold: float | None = None
    min_quality: float | None = None


@dataclass(frozen=True, slots=True)
class Proposal:
    """A value a procedure wants staged: what, where it came from, and its upstream snapshot."""

    key: str
    value: float
    data_source: DataSource
    valid_hours: float
    unit: str = ""
    r_squared: float | None = None
    measured_by_run: str | None = None
    procedure_kind: str | None = None
    analysis: str | None = None
    node_id: str | None = None
    graph_sha256: str | None = None
    maintain_id: str | None = None
    upstream_hashes: tuple[tuple[str, str], ...] = ()
    scope_kind: str = "global"
    scope_label: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key.strip():
            raise CalibrationContractError("proposal key must be a non-empty string")
        object.__setattr__(self, "value", _finite(self.value, f"proposal {self.key} value"))
        hours = _finite(self.valid_hours, f"proposal {self.key} valid_hours")
        if hours <= 0:
            raise CalibrationContractError(f"proposal {self.key}: valid_hours must be positive")
        object.__setattr__(self, "valid_hours", hours)
        if not isinstance(self.data_source, DataSource):
            raise CalibrationContractError(f"proposal {self.key}: data_source must be a DataSource")
        if self.r_squared is not None:
            quality = _finite(self.r_squared, f"proposal {self.key} r_squared")
            if not 0.0 <= quality <= 1.0:
                raise CalibrationContractError(f"proposal {self.key}: r_squared must be within [0, 1]")
            object.__setattr__(self, "r_squared", quality)
        if self.scope_kind not in {"global", "qubit", "pair"}:
            raise CalibrationContractError(f"proposal {self.key}: scope_kind {self.scope_kind!r} is invalid")
        object.__setattr__(self, "upstream_hashes", tuple((str(k), str(v)) for k, v in self.upstream_hashes))
        if not self.unit:
            object.__setattr__(self, "unit", unit_of_key(self.key))


@dataclass(frozen=True, slots=True)
class ValueRecord:
    """One persisted row of ``parameter_values`` (see AUTOCAL_DESIGN §4.2)."""

    value_id: int
    key: str
    tier: Tier
    value: float
    unit: str
    data_source: DataSource
    r_squared: float | None
    measured_by_run: str | None
    procedure_kind: str | None
    analysis: str | None
    node_id: str | None
    graph_sha256: str | None
    maintain_id: str | None
    recorded_at: float
    valid_hours: float
    content_hash: str
    upstream_hashes: tuple[tuple[str, str], ...]
    reason: str = ""
    scope_kind: str = "global"
    scope_label: str = ""

    @property
    def recorded_at_h(self) -> float:
        return self.recorded_at / 3600.0

    def is_expired(self, *, now: float) -> bool:
        return (now - self.recorded_at) / 3600.0 > self.valid_hours

    def to_dict(self) -> dict[str, Any]:
        return {
            "value_id": self.value_id,
            "key": self.key,
            "tier": self.tier.value,
            "value": self.value,
            "unit": self.unit,
            "data_source": self.data_source.value,
            "r_squared": self.r_squared,
            "measured_by_run": self.measured_by_run,
            "procedure_kind": self.procedure_kind,
            "analysis": self.analysis,
            "node_id": self.node_id,
            "graph_sha256": self.graph_sha256,
            "maintain_id": self.maintain_id,
            "recorded_at": self.recorded_at,
            "valid_hours": self.valid_hours,
            "content_hash": self.content_hash,
            "upstream_hashes": {k: v for k, v in self.upstream_hashes},
            "reason": self.reason,
            "scope_kind": self.scope_kind,
            "scope_label": self.scope_label,
        }


@dataclass(frozen=True, slots=True)
class NodeStatus:
    """Derived freshness of one node instance under one view (never persisted)."""

    instance_id: str
    node_id: str
    state: NodeState
    view: View
    reasons: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    keys: tuple[str, ...] = ()

    @property
    def is_stale(self) -> bool:
        return self.state is NodeState.STALE

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id,
            "node_id": self.node_id,
            "state": self.state.value,
            "view": self.view.value,
            "reasons": list(self.reasons),
            "notes": list(self.notes),
            "keys": list(self.keys),
        }


# --- node 執行狀態機（journal）、計畫與報告 -----------------------------------------


class NodeExecPhase(enum.Enum):
    PLANNED = "planned"
    RUNNING = "running"
    FINALIZED = "finalized"

    def __str__(self) -> str:
        return self.value


class NodeExecOutcome(enum.Enum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    STOPPED = "stopped"

    def __str__(self) -> str:
        return self.value


#: 合法的 phase 轉移（§3.3）。FINALIZED 沒有出邊。
NODE_EXEC_TRANSITIONS: dict[NodeExecPhase, frozenset[NodeExecPhase]] = {
    NodeExecPhase.PLANNED: frozenset({NodeExecPhase.RUNNING, NodeExecPhase.FINALIZED}),
    NodeExecPhase.RUNNING: frozenset({NodeExecPhase.FINALIZED, NodeExecPhase.RUNNING}),
    NodeExecPhase.FINALIZED: frozenset(),
}


def derive_node_exec_status(phase: NodeExecPhase, outcome: NodeExecOutcome) -> str:
    """對外狀態字串的**唯一**產生公式（同 lifecycle.derive_public_status 慣例）。"""
    if phase is not NodeExecPhase.FINALIZED:
        return str(phase.value)
    return str(outcome.value)


@dataclass(frozen=True, slots=True)
class Verdict:
    accepted: bool
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"accepted": self.accepted, "reasons": list(self.reasons)}


@dataclass(frozen=True, slots=True)
class NodeOutcome:
    """What one procedure execution produced.  Same shape for every kind."""

    quantities: dict[str, float] = field(default_factory=dict)
    proposals: tuple[Proposal, ...] = ()
    verdict: Verdict = Verdict(True)
    run_ids: tuple[str, ...] = ()
    claim_level: str = "planned_only"
    fault_kind: str | None = None
    fault_message: str = ""
    notes: tuple[str, ...] = ()
    planned_runs: tuple[dict[str, Any], ...] = ()

    @property
    def failed(self) -> bool:
        return self.fault_kind is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "quantities": dict(self.quantities),
            "proposals": [p.key for p in self.proposals],
            "verdict": self.verdict.to_dict(),
            "run_ids": list(self.run_ids),
            "claim_level": self.claim_level,
            "fault_kind": self.fault_kind,
            "fault_message": self.fault_message,
            "notes": list(self.notes),
            "planned_runs": [dict(item) for item in self.planned_runs],
        }


@dataclass(frozen=True, slots=True)
class MaintainBudget:
    """Bounded work per maintain; the planner refuses before execution when exceeded."""

    max_runs: int = 200
    max_wall_s: float = 3600.0
    max_shots: int = 2_000_000

    def __post_init__(self) -> None:
        if self.max_runs < 1 or self.max_wall_s <= 0 or self.max_shots < 1:
            raise CalibrationContractError("maintain budget limits must be positive")

    def to_dict(self) -> dict[str, Any]:
        return {"max_runs": self.max_runs, "max_wall_s": self.max_wall_s, "max_shots": self.max_shots}


@dataclass(frozen=True, slots=True)
class PlannedNode:
    instance_id: str
    node_id: str
    reasons: tuple[str, ...]
    scope_kind: str = "global"
    scope_label: str = ""
    role: str = "calibrate"  # calibrate | check

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id, "node_id": self.node_id, "reasons": list(self.reasons),
            "scope_kind": self.scope_kind, "scope_label": self.scope_label, "role": self.role,
        }


@dataclass(frozen=True, slots=True)
class MaintainPlan:
    target: str
    scope_label: str
    view: View
    graph_id: str
    graph_sha256: str
    now: float
    planned: tuple[PlannedNode, ...] = ()
    skipped_fresh: tuple[str, ...] = ()
    skipped_unverified: tuple[str, ...] = ()
    skipped_check_only: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    estimated_runs: int = 0
    estimated_shots: int = 0
    budget: MaintainBudget = MaintainBudget()

    @property
    def is_empty(self) -> bool:
        return not self.planned

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "tisl.autocal-plan/v1",
            "target": self.target,
            "scope_label": self.scope_label,
            "view": self.view.value,
            "graph_id": self.graph_id,
            "graph_sha256": self.graph_sha256,
            "now": self.now,
            "planned": [item.to_dict() for item in self.planned],
            "skipped_fresh": list(self.skipped_fresh),
            "skipped_unverified": list(self.skipped_unverified),
            "skipped_check_only": list(self.skipped_check_only),
            "warnings": list(self.warnings),
            "estimated_runs": self.estimated_runs,
            "estimated_shots": self.estimated_shots,
            "budget": self.budget.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class NodeExecutionRecord:
    instance_id: str
    node_id: str
    attempt: int
    iteration: int
    phase: NodeExecPhase
    outcome: NodeExecOutcome
    fault_kind: str | None
    fault_message: str
    run_ids: tuple[str, ...]
    quantities: dict[str, float]
    verdict: Verdict
    staged_keys: tuple[str, ...]
    rejected_keys: tuple[str, ...]
    started_at: float
    ended_at: float | None
    notes: tuple[str, ...] = ()
    planned_runs: tuple[dict[str, Any], ...] = ()

    @property
    def status(self) -> str:
        return derive_node_exec_status(self.phase, self.outcome)

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id, "node_id": self.node_id,
            "attempt": self.attempt, "iteration": self.iteration,
            "phase": self.phase.value, "outcome": self.outcome.value, "status": self.status,
            "fault_kind": self.fault_kind, "fault_message": self.fault_message,
            "run_ids": list(self.run_ids), "quantities": dict(self.quantities),
            "verdict": self.verdict.to_dict(),
            "staged_keys": list(self.staged_keys), "rejected_keys": list(self.rejected_keys),
            "started_at": self.started_at, "ended_at": self.ended_at,
            "notes": list(self.notes), "planned_runs": [dict(item) for item in self.planned_runs],
        }


MAINTAIN_DOES_NOT_PROVE: tuple[str, ...] = (
    "the true value of any physical calibration parameter",
    "that a staged value is safe to promote to the calibration baseline",
    "gate or state fidelity on any physical apparatus",
)


@dataclass(frozen=True, slots=True)
class MaintainReport:
    maintain_id: str
    plan: MaintainPlan
    dry_run: bool
    started_at: float
    ended_at: float
    outcome: str  # completed | failed | interrupted (stop-wins)
    claim_level: str
    records: tuple[NodeExecutionRecord, ...]
    runs_used: int
    shots_used: int
    staged: tuple[str, ...] = ()
    rejected: tuple[str, ...] = ()
    not_started: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    does_not_prove: tuple[str, ...] = MAINTAIN_DOES_NOT_PROVE

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "tisl.autocal-report/v1",
            "notes": list(self.notes),
            "maintain_id": self.maintain_id,
            "plan": self.plan.to_dict(),
            "dry_run": self.dry_run,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "outcome": self.outcome,
            "claim_level": self.claim_level,
            "records": [record.to_dict() for record in self.records],
            "runs_used": self.runs_used,
            "shots_used": self.shots_used,
            "staged": list(self.staged),
            "rejected": list(self.rejected),
            "not_started": list(self.not_started),
            "does_not_prove": list(self.does_not_prove),
        }
