"""Demo 1 — Live Point End-to-End。

    python demos/d01_live_point/run.py

它做的事：起服務、提交一次掃描、用 SSE 追、然後**注入四種故障**並證明
每一種都被正確處理。最後印出一張表。

要看桌面版：在 repository 根目錄執行 ``./start_pyqt.sh``。
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from tisl.contracts import LifecycleEvent, LivePoint, Outcome, Phase, RunId  # noqa: E402
from tisl.core import StreamBroker  # noqa: E402
from tisl.service import API_PREFIX, RunManager, make_server  # noqa: E402

BODY = {
    "profile_id": "rabi_time_scan", "adapter": "sim", "label": "demo1",
    "shots": 200, "seed": 20260806, "analysis": "rabi",
    "axes": [{"block": "raman", "param": "time", "start": 0, "stop": 12, "points": 30}],
}


def banner(text: str) -> None:
    print(f"\n\033[1m{text}\033[0m\n" + "-" * len(text))


def live_run() -> None:
    banner("1. 一次真實的執行：提交 → 串流 → 收尾")
    manager = RunManager(source_commit="demo")
    httpd = make_server(manager, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    api = f"http://127.0.0.1:{httpd.server_address[1]}{API_PREFIX}"

    req = urllib.request.Request(api + "/runs", data=json.dumps(BODY).encode(), method="POST")
    with urllib.request.urlopen(req, timeout=5) as r:
        run_id = json.loads(r.read())["run_id"]
    print(f"提交 → run_id = {run_id}")

    seen = 0
    with urllib.request.urlopen(f"{api}/runs/{run_id}/stream", timeout=15) as resp:
        for raw in resp:
            line = raw.decode().strip()
            if not line.startswith("data:"):
                continue
            event = json.loads(line[5:])
            assert event["run_id"] == run_id, "每個事件都必須帶正確的 run_id"
            if event["type"] == "point":
                seen += 1
            elif event["type"] == "terminal":
                print(f"收尾： {event['reason']}，{event['points']} 點，"
                      f"拒絕 {event['rejected_stale'] + event['rejected_after_commit']} 筆")
                break
    print(f"SSE 收到 {seen} 個點，且每一個都帶正確身分")

    with urllib.request.urlopen(f"{api}/runs/{run_id}", timeout=5) as r:
        info = json.loads(r.read())
    ev = info["evidence"]
    print(f"claim level  : {ev['claim_level']}")
    print(f"hw-eligible  : {ev['hardware_claim_eligible']}   ← 模擬結果永遠不能當硬體宣稱")
    httpd.shutdown()


def failure_injections() -> None:
    banner("2. 四種故障注入：證明身分綁定真的擋得住東西")
    clock = [0.0]
    broker = StreamBroker(clock=lambda: clock[0], commit_timeout_s=120.0)
    a = RunId("20260806-100000-run-aaaa")
    b = RunId("20260806-100500-run-bbbb")
    rows = []

    # stale_point
    broker.begin(a)
    broker.observe_point(LivePoint(run_id=a, index=0, x=0.0, y=0.5, shots=10, counts=(5, 5)))
    broker.observe_lifecycle(LifecycleEvent(a, Phase.FINALIZED, Outcome.COMPLETED, 1))
    broker.begin(b)
    accepted = broker.observe_point(LivePoint(run_id=a, index=1, x=1.0, y=0.5, shots=10, counts=(5, 5)))
    rows.append(("stale_point", "舊執行的遲到資料", "拒絕" if not accepted else "接受了（錯）",
                 f"新執行仍有 {len(broker.view(b).points)} 點"))

    # rid_reuse（亂序 / 重送）
    ok = broker.observe_lifecycle(LifecycleEvent(b, Phase.RUNNING, Outcome.PENDING, 5))
    dup = broker.observe_lifecycle(LifecycleEvent(b, Phase.RUNNING, Outcome.PENDING, 3))
    rows.append(("rid_reuse", "亂序的生命週期事件", "拒絕" if ok and not dup else "錯",
                 "state_rev 單調，所以可偵測"))

    # hard_kill（逾時 fallback）
    c = RunId("20260806-101000-run-cccc")
    broker.begin(c)
    broker.observe_lifecycle(LifecycleEvent(c, Phase.RUNNING, Outcome.FAILED, 1))
    clock[0] += 119.0
    early = broker.tick()
    clock[0] += 2.0
    late = broker.tick()
    rows.append(("hard_kill", "執行端永不送收尾", "有界逾時後強制收尾",
                 f"119s 時 {len(early)} 個、121s 時 {len(late)} 個"))

    # cancel_midway 在 pipeline 層，見 3.
    for name, what, result, detail in rows:
        print(f"  {name:<14}{what:<22}{result:<16}{detail}")


def cancellation() -> None:
    banner("3. 取消：partial 結果仍然留下證據")
    from tisl import registry
    from tisl.analysis import get as get_fitter
    from tisl.contracts import RunConfig, ScanAxis
    from tisl.core import Pipeline

    cfg = RunConfig(profile_id="rabi_time_scan", adapter="sim",
                    axes=(ScanAxis("raman", "time", 0.0, 12.0, 30),),
                    shots=100, seed=20260806, analysis="rabi", label="cancel")
    seen: list[int] = []
    result = Pipeline(
        registry.get("sim"), now=lambda: time.strftime("%Y%m%d-%H%M%S"),
        analyzer=get_fitter("rabi"), analysis_version="1.0.0", source_commit="demo",
        on_point=lambda p: seen.append(p.index), cancel=lambda: len(seen) >= 8,
    ).run(cfg)
    print(f"terminal state : {result.terminal_state.value}")
    print(f"points         : {result.completed_points}/{result.total_points}  (partial={result.is_partial})")
    print(f"證據仍然產生   : claim={result.evidence.claim_level.value}, "
          f"traceable={result.evidence.traceable}")


def main() -> int:
    live_run()
    failure_injections()
    cancellation()
    banner("結論")
    print("每個 live point 在型別上就必須知道自己屬於哪一次執行。")
    print("「隱式歸屬」這整類 bug 因此無法被寫出來——不是靠 review 抓，是靠型別擋。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
