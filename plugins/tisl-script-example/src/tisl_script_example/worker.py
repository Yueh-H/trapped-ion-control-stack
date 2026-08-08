"""Installed JSONL worker; launched only through the server-owned ScriptSpec."""

from __future__ import annotations

import json
import math
import sys


request = json.loads(sys.stdin.readline())
config = request["config"]
axes = config["axes"]
shots = config["shots"]
qubits = config["qubits"]
contrast = config.get("extras", {}).get("plugin_parameters", {}).get(
    "contrast", 0.8
)

total_points = math.prod(axis["points"] for axis in axes)
first = axes[0]
trailing_points = total_points // first["points"]
outcome_bins = 1 << len(qubits)

for index in range(total_points):
    first_index = index // trailing_points
    if first["points"] == 1:
        x = float(first["start"])
    else:
        x = float(first["start"]) + (
            float(first["stop"]) - float(first["start"])
        ) * first_index / (first["points"] - 1)
    probability = 0.5 + 0.5 * float(contrast) * math.sin(x)
    bright = min(shots, max(0, round(probability * shots)))
    counts = [0] * outcome_bins
    counts[0] = shots - bright
    counts[-1] = bright
    print(json.dumps({
        "type": "point",
        "index": index,
        "x": x,
        "y": bright / shots,
        "shots": shots,
        "counts": counts,
    }, separators=(",", ":")), flush=True)

print('{"type":"terminal","status":"completed"}', flush=True)
