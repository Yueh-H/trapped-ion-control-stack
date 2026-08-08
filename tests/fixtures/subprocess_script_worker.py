"""Reference trusted JSONL worker used by SubprocessScriptAdapter tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time


request = json.loads(sys.stdin.readline())
config = request["config"]
mode = config["extras"].get("worker_mode", "happy")
shots = config["shots"]


def point(index: int = 0) -> dict[str, object]:
    bright = min(index + 1, shots)
    return {
        "type": "point",
        "index": index,
        "x": float(index) + 0.25,
        "y": bright / shots,
        "shots": shots,
        "counts": [shots - bright, bright],
        "readout_qubits": [config["qubits"][0]],
        "per_qubit_counts": [[shots - bright, bright]],
        "per_qubit_photon_histograms": [[shots - bright, bright]],
        "photon_count_threshold": 1,
    }


def emit(payload: dict[str, object]) -> None:
    print(json.dumps(payload, separators=(",", ":")), flush=True)


if mode == "malformed":
    print("{not-json}", flush=True)
elif mode == "nonfinite":
    print(
        '{"type":"point","index":0,"x":0,"y":NaN,"shots":1}',
        flush=True,
    )
elif mode == "oversize_line":
    print("x" * 10_000, flush=True)
elif mode == "oversize_total":
    for index in range(100):
        emit(point(index))
elif mode == "too_many":
    emit(point(0))
    emit(point(1))
    emit({"type": "terminal", "status": "completed"})
elif mode == "missing_terminal":
    emit(point())
elif mode == "timeout":
    time.sleep(10)
elif mode == "cancel":
    emit(point())
    time.sleep(10)
elif mode == "report_pid_then_sleep":
    payload = point()
    payload["x"] = os.getpid()
    payload["y"] = 0.0
    emit(payload)
    time.sleep(10)
elif mode == "descendant_ignores_term":
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import signal,time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "print('ready', flush=True); "
                "time.sleep(10)"
            ),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    assert child.stdout is not None
    assert child.stdout.readline().strip() == "ready"
    payload = point()
    payload["x"] = child.pid
    payload["y"] = 0.0
    emit(payload)
    time.sleep(10)
elif mode == "side_effect_then_silence":
    with open(config["extras"]["marker_path"], "a", encoding="utf-8") as marker:
        marker.write("started\n")
        marker.flush()
    time.sleep(10)
elif mode == "stderr_oversize":
    sys.stderr.write("e" * 10_000)
    sys.stderr.flush()
    time.sleep(10)
elif mode == "failure_secret":
    sys.stderr.write("SECRET_TOKEN=must-not-enter-fault")
    sys.stderr.flush()
    raise SystemExit(2)
elif mode == "spoof_run_id":
    payload = point()
    payload["run_id"] = "20260808-120000-attacker-dead"
    emit(payload)
else:
    emit(point())
    emit({"type": "terminal", "status": "completed"})
