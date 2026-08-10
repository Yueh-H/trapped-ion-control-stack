"""證據包的落盤與讀回。

刻意把設定與證據存在同一個檔案裡：**replay 需要知道當初跑的是什麼**。
把設定存在別處（或不存）的系統，事後只能靠人回想，那不叫可重現。

Run record 與 raw artifact 各自以 atomic replace 落盤，但兩個檔案不是一個
跨檔 transaction。若程序在兩次 replace 之間中止，record verification 會以
缺少 artifact 或 hash 不符的方式 fail closed，不會假裝整組已提交。
"""

from __future__ import annotations

import copy
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from .atomic_io import atomic_write_json
from .contracts import Artifact, LivePoint, RunConfig, RunId, RunResult, ScanAxis, sha256_of
from .core.ports import ArtifactWriter

RECORD_SCHEMA = "tisl.run-record/v1"
RAW_POINTS_SCHEMA = "tisl.raw-points/v2"


def record_dict(cfg: RunConfig, result: RunResult) -> dict[str, Any]:
    return {
        "schema": RECORD_SCHEMA,
        "config": cfg.to_dict(),
        "result": {
            "terminal_state": result.terminal_state.value,
            "completed_points": result.completed_points,
            "total_points": result.total_points,
            "is_partial": result.is_partial,
            "fit": result.fit,
        },
        "evidence": result.evidence.to_dict(),
        "evidence_sha256": result.evidence.content_sha256(),
    }


def save(cfg: RunConfig, result: RunResult, out_dir: Path) -> Path:
    path = out_dir / f"{result.run_id}.json"
    atomic_write_json(
        path,
        record_dict(cfg, result),
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    return path


def raw_writer(out_dir: Path) -> ArtifactWriter:
    """產生一個把原始點寫成檔案、並回傳 :class:`Artifact` 的 writer。

    注入給 :class:`~tisl.core.Pipeline`，讓 core 保持不碰檔案系統。
    路徑刻意存**相對檔名**而不是絕對路徑：絕對路徑會洩漏開發機的目錄結構，
    而且換一台機器就失效。
    """

    def write(run_id: RunId, points: list[LivePoint]) -> Artifact:
        name = f"{run_id}.points.json"
        rows: list[dict[str, Any]] = []
        for point in points:
            to_event = getattr(point, "to_event", None)
            if callable(to_event):
                rows.append(to_event())
            else:  # read-only compatibility for pre-typed test/embedding points
                rows.append(
                    {
                        "index": point.index,
                        "x": point.x,
                        "y": point.y,
                        "coordinates": {},
                        "acquired_at_s": None,
                        "backend_sequence": None,
                        "shots": point.shots,
                        "counts": list(point.counts),
                    }
                )
        payload = {
            "schema": RAW_POINTS_SCHEMA,
            "run_id": str(run_id),
            "points": rows,
        }
        atomic_write_json(out_dir / name, payload, indent=2, sort_keys=True)
        return Artifact(path=name, sha256=sha256_of(payload), kind="raw_points")

    return write


def raw_point_rows(payload: Any) -> list[dict[str, Any]]:
    """Return point rows from a v2 envelope or a legacy bare-list artifact.

    New artifacts are always written as :data:`RAW_POINTS_SCHEMA`.  Accepting
    the old list shape here is read-only compatibility for records created
    before the envelope was introduced; it is not a second write format.
    """

    rows: Any
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict) and payload.get("schema") == RAW_POINTS_SCHEMA:
        rows = payload.get("points")
    else:
        raise ValueError(f"raw points must be a {RAW_POINTS_SCHEMA} envelope or a legacy list")
    if not isinstance(rows, list):
        raise ValueError("raw points field must be a list")
    typed_rows: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"raw point at index {index} must be an object")
        typed_rows.append(row)
    return typed_rows


def load(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("schema") != RECORD_SCHEMA:
        raise ValueError(f"{path}: not a {RECORD_SCHEMA} record")
    return payload


def config_from_record(payload: dict[str, Any]) -> RunConfig:
    if not isinstance(payload, dict):
        raise ValueError("record must be an object")
    raw = payload.get("config")
    if not isinstance(raw, dict):
        raise ValueError("record config must be an object")
    expected_fields = {
        "profile_id",
        "adapter",
        "axes",
        "shots",
        "qubits",
        "seed",
        "analysis",
        "label",
        "extras",
    }
    if set(raw) != expected_fields:
        missing = sorted(expected_fields - set(raw))
        unknown = sorted(set(raw) - expected_fields)
        raise ValueError(f"record config fields differ: missing={missing}, unknown={unknown}")
    if not isinstance(raw["axes"], (list, tuple)):
        raise ValueError("record config axes must be an array")
    if not isinstance(raw["qubits"], (list, tuple)):
        raise ValueError("record config qubits must be an array")
    if not isinstance(raw["extras"], dict):
        raise ValueError("record config extras must be an object")
    try:
        return RunConfig(
            profile_id=raw["profile_id"],
            adapter=raw["adapter"],
            axes=tuple(ScanAxis.from_dict(a) for a in raw["axes"]),
            shots=raw["shots"],
            qubits=tuple(raw["qubits"]),
            seed=raw["seed"],
            analysis=raw["analysis"],
            label=raw["label"],
            extras=raw["extras"],
        )
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"record config cannot be reconstructed: {exc}") from exc


#: 溯源鏈的十一個環節。
#:
#: 第三欄是「什麼時候這個環節是必要的」：
#:
#: * ``always``      —— 永遠必要，缺了就不可溯源。
#: * ``if_data``     —— 只要產生過資料點就必要（沒跑出點的執行沒有原始資料，這很合理）。
#: * ``if_declared`` —— 只有當這次執行真的用到該資源時才必要。
#:
#: **這個區分很重要。** 把「不適用」通報成「缺失」，會讓 MISSING 這個訊號變得廉價，
#: 最後沒有人會認真看它——那比不檢查更糟。
TRACE_LINKS: tuple[tuple[str, str, str], ...] = (
    ("run_id", "這是哪一次執行", "always"),
    ("source_commit", "用哪版程式碼", "always"),
    ("effective_config_sha256", "用什麼設定", "always"),
    ("profile_id", "哪個 profile", "always"),
    ("profile_sha256", "profile 內容是什麼", "always"),
    ("calibration", "當時的校正基準", "if_declared"),
    ("raw_data", "原始資料在哪", "if_data"),
    ("analysis_version", "用哪版分析", "always"),
    ("acceptance", "依什麼規則驗收", "always"),
    ("terminal_state", "最終狀態", "always"),
    ("artifacts", "產出了什麼", "if_data"),
)

STATUS_OK = "ok"
STATUS_NA = "n/a"
STATUS_MISSING = "MISSING"


@dataclass(frozen=True, slots=True)
class RecordVerification:
    """Fail-closed verification result for one persisted run record.

    ``admitted`` is derived exclusively from ``reasons`` so consumers cannot
    construct a contradictory result such as ``admitted=True`` with a bad hash.
    """

    missing_links: tuple[str, ...]
    evidence_sha256_expected: str | None
    evidence_sha256_actual: str | None
    evidence_hash_match: bool
    raw_artifact_status: str
    raw_artifact_path: str | None
    raw_sha256_expected: str | None
    raw_sha256_actual: str | None
    source_commit_expected: str | None
    source_commit_actual: str | None
    source_commit_match: bool | None
    reasons: tuple[str, ...]

    @property
    def admitted(self) -> bool:
        return not self.reasons

    def to_dict(self) -> dict[str, Any]:
        return {
            "admitted": self.admitted,
            "missing_links": list(self.missing_links),
            "evidence": {
                "expected_sha256": self.evidence_sha256_expected,
                "actual_sha256": self.evidence_sha256_actual,
                "match": self.evidence_hash_match,
            },
            "raw_artifact": {
                "status": self.raw_artifact_status,
                "path": self.raw_artifact_path,
                "expected_sha256": self.raw_sha256_expected,
                "actual_sha256": self.raw_sha256_actual,
                "match": self.raw_artifact_status in {STATUS_OK, STATUS_NA},
            },
            "source_commit": {
                "expected": self.source_commit_expected,
                "actual": self.source_commit_actual,
                "match": self.source_commit_match,
            },
            "reasons": list(self.reasons),
        }


def trace(payload: dict[str, Any]) -> list[dict[str, Any]]:
    ev = payload["evidence"]
    prov = ev["provenance"]
    completed = payload.get("result", {}).get("completed_points", 0)
    lookup: dict[str, Any] = {
        "run_id": ev.get("run_id"),
        "source_commit": prov.get("source_commit"),
        "effective_config_sha256": prov.get("effective_config_sha256"),
        "profile_id": prov.get("profile_id"),
        "profile_sha256": prov.get("profile_sha256"),
        "calibration": prov.get("calibration") or None,
        "raw_data": ev.get("raw_data"),
        "analysis_version": prov.get("analysis_version"),
        "acceptance": ev.get("acceptance"),
        "terminal_state": ev.get("terminal_state"),
        "artifacts": ev.get("artifacts") or None,
    }
    applicable = {
        "always": True,
        "if_data": completed > 0,
        "if_declared": bool(prov.get("calibration")),
    }
    out: list[dict[str, Any]] = []
    for key, question, requirement in TRACE_LINKS:
        value = lookup.get(key)
        if key == "source_commit":
            present = (
                isinstance(value, str)
                and bool(value.strip())
                and value.strip().lower() != "unknown"
            )
        else:
            present = bool(value)
        if present:
            status = STATUS_OK
        elif not applicable[requirement]:
            status = STATUS_NA
        else:
            status = STATUS_MISSING
        out.append(
            {
                "link": key,
                "question": question,
                "requirement": requirement,
                "status": status,
                "value": value if value else status,
            }
        )
    return out


def missing_links(links: list[dict[str, Any]]) -> list[str]:
    return [x["link"] for x in links if x["status"] == STATUS_MISSING]


def evidence_content_sha256(evidence: dict[str, Any]) -> str:
    """Recompute the canonical content hash from persisted evidence JSON.

    This mirrors :meth:`EvidenceBundle.content_sha256` without reconstructing a
    typed bundle.  Identity/location fields are excluded, while artifact content
    hashes remain covered.
    """

    payload = copy.deepcopy(evidence)
    payload.pop("run_id", None)
    provenance = payload.get("provenance")
    if not isinstance(provenance, dict):
        raise ValueError("evidence provenance must be an object")
    provenance.pop("scheduler_rid", None)
    artifacts = payload.get("artifacts") or []
    if not isinstance(artifacts, list):
        raise ValueError("evidence artifacts must be a list")
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            raise ValueError("each evidence artifact must be an object")
        artifact.pop("path", None)
    raw_data = payload.get("raw_data")
    if raw_data is not None:
        if not isinstance(raw_data, dict):
            raise ValueError("evidence raw_data must be an object or null")
        raw_data.pop("path", None)
    return sha256_of(payload)


def verify_record(
    payload: dict[str, Any],
    *,
    artifact_root: Path,
    expected_source_commit: str | None = None,
) -> RecordVerification:
    """Verify trace links, record hash, raw artifact, and deployment freshness.

    The raw artifact path is resolved beneath ``artifact_root`` and path escape
    is rejected.  ``expected_source_commit`` is supplied by the executing or
    deployed side; a request body cannot self-approve its own deployment hash.
    Every failed check contributes a reason and therefore makes ``admitted``
    false.
    """

    reasons: list[str] = []
    if not isinstance(payload, dict) or payload.get("schema") != RECORD_SCHEMA:
        reasons.append(f"record schema must be {RECORD_SCHEMA}")
    if not isinstance(payload, dict):
        payload = {}

    config: RunConfig | None = None
    try:
        config = config_from_record(payload)
    except (TypeError, ValueError) as exc:
        reasons.append(f"record config is invalid: {exc}")

    try:
        missing = tuple(missing_links(trace(payload)))
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        missing = ("record_structure",)
        reasons.append(f"record structure invalid: {exc}")
    else:
        reasons.extend(f"trace link missing: {link}" for link in missing)

    expected_evidence = payload.get("evidence_sha256")
    if not isinstance(expected_evidence, str) or not expected_evidence:
        expected_evidence = None
    evidence = payload.get("evidence")
    actual_evidence: str | None = None
    if isinstance(evidence, dict):
        if evidence.get("traceable") is not True:
            reasons.append("evidence traceable flag must be true")
        declared_missing = evidence.get("missing_links")
        if not isinstance(declared_missing, list):
            reasons.append("evidence missing_links must be an array")
        elif declared_missing:
            reasons.append("evidence declares non-empty missing_links")
            declared_links = tuple(
                link for link in declared_missing if isinstance(link, str) and link
            )
            if len(declared_links) != len(declared_missing):
                reasons.append("evidence missing_links entries must be non-empty strings")
            missing = tuple(dict.fromkeys((*missing, *declared_links)))
        try:
            actual_evidence = evidence_content_sha256(evidence)
        except (TypeError, ValueError) as exc:
            reasons.append(f"evidence content is invalid: {exc}")
    else:
        reasons.append("evidence object is missing")
    evidence_match = (
        expected_evidence is not None
        and actual_evidence is not None
        and expected_evidence == actual_evidence
    )
    if not evidence_match:
        reasons.append("evidence content hash mismatch")

    provenance = evidence.get("provenance") if isinstance(evidence, dict) else None
    if not isinstance(provenance, dict):
        provenance = None
    if config is not None and provenance is not None:
        recorded_config_hash = provenance.get("effective_config_sha256")
        if recorded_config_hash != config.sha256():
            reasons.append("record config hash does not match evidence effective_config_sha256")
        if provenance.get("profile_id") != config.profile_id:
            reasons.append("record config profile_id does not match evidence provenance")
        lane = evidence.get("lane") if isinstance(evidence, dict) else None
        if not isinstance(lane, dict) or lane.get("adapter") != config.adapter:
            reasons.append("record config adapter does not match evidence lane")

    result = payload.get("result")
    if not isinstance(result, dict):
        reasons.append("record result must be an object")
    elif isinstance(evidence, dict):
        terminal_state = result.get("terminal_state")
        completed_points = result.get("completed_points")
        total_points = result.get("total_points")
        is_partial = result.get("is_partial")
        fit = result.get("fit")
        fit_valid = type(fit) is dict and all(
            type(key) is str
            and bool(key)
            and type(value) in {int, float}
            and math.isfinite(float(value))
            for key, value in fit.items()
        )
        if not fit_valid:
            reasons.append("record result fit must be a finite numeric plain object")
        if terminal_state not in {"completed", "interrupted", "failed"}:
            reasons.append("record result terminal_state is invalid")
        elif terminal_state != evidence.get("terminal_state"):
            reasons.append("record result terminal_state does not match evidence")
        counts_valid = (
            type(completed_points) is int
            and type(total_points) is int
            and 0 <= completed_points <= total_points
        )
        if not counts_valid:
            reasons.append("record result completed_points/total_points are invalid")
        else:
            completed_count = cast(int, completed_points)
            total_count = cast(int, total_points)
            if config is not None and total_count != config.total_points:
                reasons.append("record result total_points does not match config")
            if terminal_state == "completed" and completed_count != total_count:
                reasons.append("completed record must contain all requested points")
            if type(is_partial) is not bool or is_partial != (completed_count < total_count):
                reasons.append("record result is_partial is inconsistent")
            metrics = evidence.get("metrics")
            if not isinstance(metrics, dict):
                reasons.append("evidence metrics must be an object")
            else:
                metrics_valid = all(
                    type(key) is str
                    and bool(key)
                    and type(value) in {int, float}
                    and math.isfinite(float(value))
                    for key, value in metrics.items()
                )
                if not metrics_valid:
                    reasons.append("evidence metrics must be a finite numeric plain object")
                for key, expected in (
                    ("completed_points", completed_count),
                    ("total_points", total_count),
                ):
                    value = metrics.get(key)
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(float(value))
                        or float(value) != float(expected)
                    ):
                        reasons.append(f"evidence metric {key} does not match record result")
                if fit_valid and metrics_valid:
                    assert isinstance(fit, dict)
                    evidence_fit = {
                        key: value
                        for key, value in metrics.items()
                        if key not in {"completed_points", "total_points"}
                    }
                    fit_matches = set(fit) == set(evidence_fit) and all(
                        type(fit[key]) is type(evidence_fit[key]) and fit[key] == evidence_fit[key]
                        for key in fit
                    )
                    if not fit_matches:
                        reasons.append("record result fit does not exactly match evidence metrics")

    raw_status = STATUS_NA
    raw_path_text: str | None = None
    raw_expected: str | None = None
    raw_actual: str | None = None
    raw_ref = evidence.get("raw_data") if isinstance(evidence, dict) else None
    if raw_ref is not None:
        raw_status = STATUS_MISSING
        if not isinstance(raw_ref, dict):
            reasons.append("raw artifact reference is invalid")
        else:
            candidate_path = raw_ref.get("path")
            candidate_hash = raw_ref.get("sha256")
            raw_path_text = candidate_path if isinstance(candidate_path, str) else None
            raw_expected = candidate_hash if isinstance(candidate_hash, str) else None
            if not raw_path_text or not raw_expected:
                reasons.append("raw artifact path or hash is missing")
            else:
                root = artifact_root.resolve()
                raw_path = (root / raw_path_text).resolve()
                if Path(raw_path_text).is_absolute() or not raw_path.is_relative_to(root):
                    raw_status = "invalid_path"
                    reasons.append("raw artifact path escapes artifact_root")
                elif not raw_path.is_file():
                    reasons.append("raw artifact file is missing")
                else:
                    try:
                        raw_payload = json.loads(raw_path.read_text(encoding="utf-8"))
                        raw_actual = sha256_of(raw_payload)
                    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                        raw_status = "invalid_json"
                        reasons.append(f"raw artifact cannot be verified: {exc}")
                    else:
                        raw_status = STATUS_OK if raw_actual == raw_expected else "MISMATCH"
                        if raw_status != STATUS_OK:
                            reasons.append("raw artifact content hash mismatch")
                        try:
                            raw_rows = raw_point_rows(raw_payload)
                        except ValueError as exc:
                            reasons.append(f"raw artifact structure is invalid: {exc}")
                        else:
                            if (
                                isinstance(result, dict)
                                and type(result.get("completed_points")) is int
                                and len(raw_rows) != result["completed_points"]
                            ):
                                reasons.append(
                                    "raw artifact point count does not match record result"
                                )
                            if (
                                isinstance(raw_payload, dict)
                                and raw_payload.get("schema") == RAW_POINTS_SCHEMA
                                and isinstance(evidence, dict)
                                and raw_payload.get("run_id") != evidence.get("run_id")
                            ):
                                reasons.append("raw artifact run_id does not match record evidence")

    actual_commit = provenance.get("source_commit") if isinstance(provenance, dict) else None
    if (
        not isinstance(actual_commit, str)
        or not actual_commit.strip()
        or actual_commit.strip().lower() == "unknown"
    ):
        actual_commit = None
    commit_match: bool | None = None
    if expected_source_commit is not None:
        trusted_commit = (
            expected_source_commit.strip() if isinstance(expected_source_commit, str) else ""
        )
        if not trusted_commit or trusted_commit.lower() == "unknown":
            commit_match = False
            reasons.append("deployed source commit is unavailable")
        else:
            commit_match = actual_commit == trusted_commit
        if trusted_commit and trusted_commit.lower() != "unknown" and not commit_match:
            reasons.append("record source commit does not match deployed source commit")

    return RecordVerification(
        missing_links=missing,
        evidence_sha256_expected=expected_evidence,
        evidence_sha256_actual=actual_evidence,
        evidence_hash_match=evidence_match,
        raw_artifact_status=raw_status,
        raw_artifact_path=raw_path_text,
        raw_sha256_expected=raw_expected,
        raw_sha256_actual=raw_actual,
        source_commit_expected=expected_source_commit,
        source_commit_actual=actual_commit,
        source_commit_match=commit_match,
        reasons=tuple(reasons),
    )
