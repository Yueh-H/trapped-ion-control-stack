"""HTTP / SSE 邊界的真實測試——實際起一個 server，不是 mock。

刻意用真的 socket：SSE 的行為（串流、事件邊界、連線關閉）在 mock 底下
測不出來，而那正是最容易寫壞的部分。
"""

import json
import threading
import time
import urllib.request

import pytest

from tisl.service import ROUTE_COUNT, RunManager, make_server


@pytest.fixture()
def server():
    manager = RunManager(source_commit="0" * 40)
    httpd = make_server(manager, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield base, manager
    finally:
        httpd.shutdown()
        httpd.server_close()


def _get(base: str, path: str):
    with urllib.request.urlopen(base + path, timeout=5) as r:
        return r.status, json.loads(r.read())


def _post(base: str, path: str, payload: dict | None = None):
    data = json.dumps(payload or {}).encode()
    req = urllib.request.Request(base + path, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, json.loads(r.read())


BODY = {
    "profile_id": "rabi_time_scan", "adapter": "sim", "label": "http",
    "shots": 50, "seed": 7, "analysis": "rabi",
    "axes": [{"block": "raman", "param": "time", "start": 0, "stop": 12, "points": 8}],
}


def test_health(server):
    base, _ = server
    status, payload = _get(base, "/health")
    assert status == 200 and payload["status"] == "ok"


def test_declared_route_count_matches_reality(server):
    """把框架自動產生的路由算成自己的 API，是很常見的灌水。這裡只算自己寫的。"""
    base, _ = server
    _, payload = _get(base, "/health")
    assert payload["routes"] == ROUTE_COUNT == 9


def test_devices_expose_their_claim_ceiling(server):
    base, _ = server
    _, payload = _get(base, "/devices")
    by_id = {d["backend_id"]: d for d in payload}
    assert by_id["sim"]["max_claim_level"] == "software_simulated"
    assert by_id["sim"]["synthetic"] is True


def test_submit_then_poll_until_done(server):
    base, _ = server
    status, payload = _post(base, "/runs", BODY)
    assert status == 202
    run_id = payload["run_id"]

    for _ in range(100):
        _, info = _get(base, f"/runs/{run_id}")
        if info["done"]:
            break
        time.sleep(0.05)
    else:
        pytest.fail("run did not finish in time")

    assert info["terminal_state"] == "completed"
    assert info["evidence"]["claim_level"] == "software_simulated"
    assert info["evidence"]["hardware_claim_eligible"] is False
    assert info["evidence"]["does_not_prove"]


def test_unknown_run_is_404(server):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(base, "/runs/20260806-000000-nope-0000")
    assert exc.value.code == 404


def test_invalid_config_is_rejected_with_400(server):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, "/runs", {**BODY, "axes": []})
    assert exc.value.code == 400


def test_terminate_unknown_run_is_404(server):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base, "/runs/20260806-000000-nope-0000/terminate")
    assert exc.value.code == 404


def test_sse_stream_carries_run_id_on_every_event(server):
    """這是 Demo 1 的核心驗收：每個事件都帶身分。"""
    base, _ = server
    _, payload = _post(base, "/runs", {**BODY, "axes": [
        {"block": "raman", "param": "time", "start": 0, "stop": 12, "points": 20}]})
    run_id = payload["run_id"]

    events = []
    with urllib.request.urlopen(f"{base}/runs/{run_id}/stream", timeout=10) as resp:
        buf = ""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            chunk = resp.readline().decode()
            if not chunk:
                break
            buf += chunk
            if chunk == "\n" and "data:" in buf:
                for line in buf.splitlines():
                    if line.startswith("data:"):
                        events.append(json.loads(line[5:].strip()))
                buf = ""
                if events and events[-1].get("type") == "terminal":
                    break

    assert events, "no SSE events received"
    assert all(e["run_id"] == run_id for e in events), "每個事件都必須帶正確的 run_id"
    assert any(e["type"] == "point" for e in events)
    assert events[-1]["type"] == "terminal"


def test_cancellation_produces_a_partial_run(server):
    base, manager = server
    # 每點 10 ms 的模擬採集耗時：讓「執行中」是一段真實存在的時間，
    # 否則這個測試會退化成一場賽跑（而賽跑的測試遲早會 flaky）。
    big = {**BODY, "shots": 20,
           "axes": [{"block": "raman", "param": "time", "start": 0, "stop": 12, "points": 60}],
           "extras": {"point_delay_s": 0.01}}
    _, payload = _post(base, "/runs", big)
    run_id = payload["run_id"]

    # 等第一個點出現，確定它真的在跑，再取消。
    for _ in range(200):
        view = manager.broker.view(run_id)
        if view and view.points:
            break
        time.sleep(0.01)
    status, body = _post(base, f"/runs/{run_id}/terminate")
    assert status == 200 and body["cancelled"] is True

    for _ in range(200):
        _, info = _get(base, f"/runs/{run_id}")
        if info["done"]:
            break
        time.sleep(0.05)
    assert info["terminal_state"] == "interrupted"
    assert info["is_partial"] is True
