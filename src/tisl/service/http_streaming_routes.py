"""Bounded SSE routes separated from request/response transport."""

from __future__ import annotations

import json
import time
from typing import Any, Protocol, cast

from ..contracts import RunId
from ..core import StreamCapacityError
from .http_runtime import _ClientError


SSE_MAX_SECONDS = 300.0


class _HTTPResponseTransport(Protocol):
    def send_response(self, code: int, message: str | None = None) -> None: ...

    def send_header(self, keyword: str, value: str) -> None: ...

    def end_headers(self) -> None: ...


class StreamingRoutes:
    """Run-specific and follow-mode SSE route family."""

    manager: Any
    observability: Any
    wfile: Any
    _request_context: Any
    _response_bytes: int
    sse_lock: Any
    sse_active: dict[str, int]

    def _h_stream_run(self, params: dict[str, str], _payload: dict[str, Any]) -> None:
        try:
            target = RunId(params["run_id"])
        except ValueError as exc:
            raise _ClientError(str(exc), 400) from exc
        handle = self.manager.get(str(target))
        if handle is None:
            raise _ClientError("unknown run", 404)
        if self.manager.broker.view(target) is None:
            raise _ClientError(
                "live stream is unavailable for this recovered run; use the durable events endpoint",
                409,
            )
        if handle.observation_context is not None:
            linked = handle.observation_context.link_request(
                self._request_context.request_id,
            )
            self._request_context = linked
            with self.observability.activate(linked):
                self._sse(target)
            return
        self._sse(target)

    def _h_stream_follow(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        self._sse(None)

    # ------------------------------------------------------------------ 工具

    def _sse(self, target: RunId | None) -> None:
        # Resolve/validate every run-specific input before committing the 200
        # response.  Once SSE headers are sent, a later JSON error would corrupt
        # the HTTP stream and leave the client waiting on a phantom run.
        mode = "run" if target is not None else "follow"
        stream_started_s = time.monotonic()
        try:
            sub = self.manager.broker.subscribe(target)
        except StreamCapacityError as exc:
            self.observability.increment(
                "tisl_sse_connections_total",
                labels={"mode": mode, "outcome": "capacity"},
            )
            raise _ClientError(str(exc), 429) from exc
        stream_outcome = "timeout"
        transport = cast(_HTTPResponseTransport, self)
        with self.sse_lock:
            self.sse_active[mode] += 1
            active = self.sse_active[mode]
        self.observability.set_gauge(
            "tisl_sse_connections_active", float(active), labels={"mode": mode},
        )
        try:
            transport.send_response(200)
            transport.send_header("Content-Type", "text/event-stream; charset=utf-8")
            transport.send_header("Cache-Control", "no-cache")
            transport.send_header("Connection", "close")
            transport.end_headers()
            deadline = time.monotonic() + SSE_MAX_SECONDS
            while time.monotonic() < deadline:
                self.manager.tick()
                events = sub.drain()
                if not events:
                    keepalive = b": keepalive\n\n"
                    self.wfile.write(keepalive)
                    self._response_bytes += len(keepalive)
                    self.wfile.flush()
                    time.sleep(0.05)
                    continue
                for event in events:
                    chunk = (
                        f"event: {event['type']}\n"
                        f"data: {json.dumps(event, ensure_ascii=False, allow_nan=False)}\n\n"
                    )
                    encoded = chunk.encode("utf-8")
                    self.wfile.write(encoded)
                    self._response_bytes += len(encoded)
                    self.observability.increment(
                        "tisl_sse_events_sent_total", labels={"mode": mode},
                    )
                    self.observability.increment(
                        "tisl_sse_bytes_sent_total",
                        float(len(encoded)),
                        labels={"mode": mode},
                    )
                self.wfile.flush()
                if any(e["type"] == "terminal" for e in events):
                    stream_outcome = "terminal"
                    return
        except (BrokenPipeError, ConnectionResetError):
            stream_outcome = "disconnected"
            return
        finally:
            self.manager.broker.unsubscribe(sub)
            with self.sse_lock:
                self.sse_active[mode] = max(0, self.sse_active[mode] - 1)
                active = self.sse_active[mode]
            self.observability.set_gauge(
                "tisl_sse_connections_active", float(active), labels={"mode": mode},
            )
            self.observability.increment(
                "tisl_sse_connections_total",
                labels={"mode": mode, "outcome": stream_outcome},
            )
            self.observability.event(
                "sse.connection",
                component="sse",
                operation="stream",
                outcome=stream_outcome,
                severity="warning" if stream_outcome == "disconnected" else "info",
                context=self._request_context,
                duration_s=max(0.0, time.monotonic() - stream_started_s),
                attributes={"mode": mode},
            )



__all__ = ["SSE_MAX_SECONDS", "StreamingRoutes"]
