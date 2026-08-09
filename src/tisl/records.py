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
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .atomic_io import atomic_write_json
from .contracts import Artifact, LivePoint, RunConfig, RunId, RunResult, ScanAxis, sha256_of
from .core.ports import ArtifactWriter

RECORD_SCHEMA = "tisl.run-record/v1"


def record_dict(cfg: RunConfig, result: RunResult) -> dict[str, Any]:
    return {
        "schema": RECORD_SCHEMA,
        "config": asdict(cfg),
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
        payload = [
            {"index": p.index, "x": p.x, "y": p.y, "shots": p.shots, "counts": list(p.counts)}
            for p in points
        ]
        atomic_write_json(out_dir / name, payload, indent=2, sort_keys=True)
        return Artifact(path=name, sha256=sha256_of(payload), kind="raw_points")

    return write


def load(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("schema") != RECORD_SCHEMA:
        raise ValueError(f"{path}: not a {RECORD_SCHEMA} record")
    return payload


def config_from_record(payload: dict[str, Any]) -> RunConfig:
    raw = payload["config"]
    return RunConfig(
        profile_id=raw["profile_id"],
        adapter=raw["adapter"],
        axes=tuple(ScanAxis(**a) for a in raw["axes"]),
        shots=raw["shots"],
        qubits=tuple(raw["qubits"]),
        seed=raw["seed"],
        analysis=raw["analysis"],
        label=raw["label"],
        extras=dict(raw.get("extras", {})),
    )


#: 溯源鏈的十個環節。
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
        if value:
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
    try:
        missing = tuple(missing_links(trace(payload)))
    except (KeyError, TypeError, ValueError) as exc:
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

    provenance = evidence.get("provenance") if isinstance(evidence, dict) else None
    actual_commit = provenance.get("source_commit") if isinstance(provenance, dict) else None
    if not isinstance(actual_commit, str) or not actual_commit:
        actual_commit = None
    commit_match: bool | None = None
    if expected_source_commit is not None:
        commit_match = actual_commit == expected_source_commit
        if not commit_match:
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
