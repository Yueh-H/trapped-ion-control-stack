"""HTTP + SSE 邊界。**stdlib only。**

不用 web 框架不是潔癖：這讓「clone 之後三個指令內跑出第一個 demo」
成為可驗證的事實，也讓測試不會因為缺套件而被靜默跳過。
需要的功能就這幾個路由，框架帶來的抽象在這個規模是負債。

路由（**全部都是自己寫的，沒有任何框架自動產生的路由被算進來**——
這一點很重要，因為把框架送的文件頁算進「我實作了 N 個 API」是很常見的灌水）：

    GET  /health
    GET  /devices
    GET  /runs
    POST /runs
    GET  /runs/{id}
    POST /runs/{id}/terminate
    GET  /runs/{id}/stream      (SSE)
    GET  /stream                (SSE, follow-mode)
    GET  /                      (自足 HTML 觀測頁)
"""

from __future__ import annotations

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .. import registry
from ..contracts import RunConfig, ScanAxis
from .runs import RunManager

#: 自己宣告的路由數。由測試斷言，避免這個數字漂移。
ROUTE_COUNT = 9

_PAGE = Path(__file__).with_name("page.html")


def _config_from_payload(payload: dict[str, Any]) -> RunConfig:
    axes = tuple(
        ScanAxis(block=a["block"], param=a["param"], start=float(a["start"]),
                 stop=float(a["stop"]), points=int(a["points"]))
        for a in payload.get("axes", [])
    )
    return RunConfig(
        profile_id=payload.get("profile_id", "adhoc"),
        adapter=payload.get("adapter", "sim"),
        axes=axes,
        shots=int(payload.get("shots", 100)),
        qubits=tuple(payload.get("qubits", [0])),
        seed=payload.get("seed"),
        analysis=payload.get("analysis", "rabi"),
        label=payload.get("label", "run"),
        extras=dict(payload.get("extras", {})),
    )


class Handler(BaseHTTPRequestHandler):
    server_version = "tisl/0.2"
    manager: RunManager
    now_fn = staticmethod(lambda: time.strftime("%Y%m%d-%H%M%S"))

    def log_message(self, fmt: str, *args: Any) -> None:  # 靜音；測試不需要 stderr 噪音
        pass

    # ------------------------------------------------------------------ 工具

    def _json(self, code: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _sse(self, run_id: str | None) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        from ..contracts import RunId

        target = RunId(run_id) if run_id else None
        sub = self.manager.broker.subscribe(target)
        deadline = time.monotonic() + 300.0
        try:
            while time.monotonic() < deadline:
                self.manager.tick()
                events = sub.drain()
                if not events:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    time.sleep(0.05)
                    continue
                for event in events:
                    chunk = f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                    self.wfile.write(chunk.encode("utf-8"))
                self.wfile.flush()
                if any(e["type"] == "terminal" for e in events):
                    return
        except (BrokenPipeError, ConnectionResetError):
            return
        finally:
            self.manager.broker.unsubscribe(sub)

    # ------------------------------------------------------------------ 路由

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/health":
            self._json(200, {"status": "ok", "routes": ROUTE_COUNT, **self.manager.broker.stats()})
        elif path == "/devices":
            self._json(200, [
                {"backend_id": bid, "max_claim_level": d.capability.max_claim_level.value,
                 "synthetic": d.capability.synthetic, "summary": d.summary}
                for bid, d in sorted(registry.all_descriptors().items())
            ])
        elif path == "/runs":
            self._json(200, self.manager.list_runs())
        elif path == "/stream":
            self._sse(None)
        elif path.startswith("/runs/") and path.endswith("/stream"):
            self._sse(path[len("/runs/"):-len("/stream")])
        elif path.startswith("/runs/"):
            handle = self.manager.get(path[len("/runs/"):])
            if handle is None:
                self._json(404, {"error": "unknown run"})
            else:
                self._json(200, handle.to_dict())
        elif path == "/":
            body = _PAGE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError as exc:
            self._json(400, {"error": f"invalid json: {exc}"})
            return

        if path == "/runs":
            try:
                cfg = _config_from_payload(payload)
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"error": str(exc)})
                return
            handle = self.manager.submit(cfg, now=self.now_fn())
            self._json(202, {"run_id": str(handle.run_id)})
        elif path.startswith("/runs/") and path.endswith("/terminate"):
            run_id = path[len("/runs/"):-len("/terminate")]
            ok = self.manager.cancel(run_id)
            self._json(200 if ok else 404, {"cancelled": ok, "run_id": run_id})
        else:
            self._json(404, {"error": "not found"})


def make_server(manager: RunManager, *, host: str = "127.0.0.1", port: int = 8420) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"manager": manager})
    return ThreadingHTTPServer((host, port), handler)


def serve(*, host: str = "127.0.0.1", port: int = 8420, source_commit: str = "unknown") -> None:
    manager = RunManager(source_commit=source_commit)
    server = make_server(manager, host=host, port=port)
    print(f"tisl service on http://{host}:{port}  (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
