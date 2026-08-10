from __future__ import annotations

import json
import subprocess
import sys


def test_cli_replay_reconstructs_recorded_raw_artifact(tmp_path):
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "tisl.cli",
            "run",
            "--seed",
            "20260806",
            "--out",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert run.returncode == 0, run.stdout + run.stderr

    record_paths = [
        path for path in tmp_path.glob("*.json") if not path.name.endswith(".points.json")
    ]
    assert len(record_paths) == 1
    record = json.loads(record_paths[0].read_text(encoding="utf-8"))
    raw_path = tmp_path / record["evidence"]["raw_data"]["path"]
    raw_payload = json.loads(raw_path.read_text(encoding="utf-8"))
    assert raw_payload["schema"] == "tisl.raw-points/v2"
    assert raw_payload["run_id"] == record["evidence"]["run_id"]
    replay = subprocess.run(
        [sys.executable, "-m", "tisl.cli", "replay", str(record_paths[0])],
        capture_output=True,
        text=True,
        timeout=30,
    )

    if record["evidence"]["traceable"]:
        assert replay.returncode == 0, replay.stdout + replay.stderr
        assert "verdict  : MATCH" in replay.stdout
    else:
        assert record["evidence"]["missing_links"] == ["source_tree_sha256"]
        assert replay.returncode == 2, replay.stdout + replay.stderr
        assert '"admitted": false' in replay.stdout
