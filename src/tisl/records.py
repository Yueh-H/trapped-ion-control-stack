"""證據包的落盤與讀回。

刻意把設定與證據存在同一個檔案裡：**replay 需要知道當初跑的是什麼**。
把設定存在別處（或不存）的系統，事後只能靠人回想，那不叫可重現。
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .contracts import Artifact, LivePoint, RunConfig, RunId, RunResult, ScanAxis, sha256_of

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
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{result.run_id}.json"
    path.write_text(
        json.dumps(record_dict(cfg, result), indent=2, sort_keys=True, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def raw_writer(out_dir: Path):
    """產生一個把原始點寫成檔案、並回傳 :class:`Artifact` 的 writer。

    注入給 :class:`~tisl.core.Pipeline`，讓 core 保持不碰檔案系統。
    路徑刻意存**相對檔名**而不是絕對路徑：絕對路徑會洩漏開發機的目錄結構，
    而且換一台機器就失效。
    """

    def write(run_id: RunId, points: list[LivePoint]) -> Artifact:
        out_dir.mkdir(parents=True, exist_ok=True)
        name = f"{run_id}.points.json"
        payload = [
            {"index": p.index, "x": p.x, "y": p.y, "shots": p.shots, "counts": list(p.counts)}
            for p in points
        ]
        (out_dir / name).write_text(
            json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8"
        )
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
