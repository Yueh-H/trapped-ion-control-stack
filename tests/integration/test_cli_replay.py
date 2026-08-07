from __future__ import annotations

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

    records = [
        path
        for path in tmp_path.glob("*.json")
        if not path.name.endswith(".points.json")
    ]
    assert len(records) == 1
    replay = subprocess.run(
        [sys.executable, "-m", "tisl.cli", "replay", str(records[0])],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert replay.returncode == 0, replay.stdout + replay.stderr
    assert "verdict  : MATCH" in replay.stdout
