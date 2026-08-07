from __future__ import annotations

import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_live_point_demo_uses_the_canonical_api_end_to_end():
    completed = subprocess.run(
        [sys.executable, "demos/d01_live_point/run.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "SSE 收到 30 個點" in completed.stdout
    assert "claim level  : software_simulated" in completed.stdout
