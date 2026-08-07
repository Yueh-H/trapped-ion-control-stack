"""執行管理：把 pipeline 接到 broker，並提供取消。

**這一層沒有業務規則。** 判定、驗收、狀態轉移全部在 core。
理由很實際：一旦服務層開始做判斷，HTTP 觸發的執行與 CLI 觸發的執行
就會有兩套行為，而兩者的差異只有在出事時才會被發現。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .. import registry
from ..analysis import get as get_fitter
from ..contracts import LifecycleEvent, Outcome, RunConfig, RunId, RunResult
from ..core import Pipeline, StreamBroker


@dataclass
class RunHandle:
    run_id: RunId
    config: RunConfig
    thread: threading.Thread | None = None
    result: RunResult | None = None
    error: str | None = None
    cancel_flag: list[bool] = field(default_factory=lambda: [False])

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "run_id": str(self.run_id),
            "profile_id": self.config.profile_id,
            "adapter": self.config.adapter,
            "total_points": self.config.total_points,
            "done": self.result is not None or self.error is not None,
        }
        if self.result is not None:
            payload.update(
                terminal_state=self.result.terminal_state.value,
                completed_points=self.result.completed_points,
                is_partial=self.result.is_partial,
                fit=self.result.fit,
                evidence=self.result.evidence.to_dict(),
            )
        if self.error is not None:
            payload["error"] = self.error
        return payload


class RunManager:
    """持有 broker 與所有執行。執行緒安全（用一把大鎖，規模不需要更細）。"""

    def __init__(self, *, clock=time.monotonic, source_commit: str = "unknown", commit_timeout_s: float = 120.0) -> None:
        self.broker = StreamBroker(clock=clock, commit_timeout_s=commit_timeout_s)
        self._runs: dict[str, RunHandle] = {}
        self._lock = threading.Lock()
        self._source_commit = source_commit

    def list_runs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [h.to_dict() for h in self._runs.values()]

    def get(self, run_id: str) -> RunHandle | None:
        with self._lock:
            return self._runs.get(run_id)

    def submit(self, cfg: RunConfig, *, now: str, blocking: bool = False) -> RunHandle:
        # Resolve every named extension before minting an id, publishing to the
        # broker, or inserting a handle.  A malformed adapter/analyzer request
        # must be a side-effect-free admission failure.
        adapter = registry.get(cfg.adapter)
        analyzer = get_fitter(cfg.analysis)
        run_id = RunId.mint(cfg.label, now=now)
        handle = RunHandle(run_id=run_id, config=cfg)
        pending_terminal_events: list[LifecycleEvent] = []

        def publish_lifecycle(event: LifecycleEvent) -> None:
            # Pipeline finalizes its lifecycle before it builds evidence.  Delay
            # terminal-outcome events until the handle is queryable as done, so
            # an SSE terminal can never race a GET /runs/{id} response.
            if event.is_terminal or event.outcome is not Outcome.PENDING:
                pending_terminal_events.append(event)
            else:
                self.broker.observe_lifecycle(event)

        pipeline = Pipeline(
            adapter,
            now=lambda: now,
            analyzer=analyzer,
            analysis_version="1.0.0",
            source_commit=self._source_commit,
            on_point=self.broker.observe_point,
            on_event=publish_lifecycle,
            cancel=lambda: handle.cancel_flag[0],
        )
        with self._lock:
            self._runs[str(run_id)] = handle
        self.broker.begin(run_id)

        def target() -> None:
            try:
                handle.result = pipeline.run(cfg, run_id=run_id)
            except Exception as exc:  # noqa: BLE001
                handle.error = f"{type(exc).__name__}: {exc}"
            finally:
                for event in pending_terminal_events:
                    self.broker.observe_lifecycle(event)

        if blocking:
            target()
        else:
            handle.thread = threading.Thread(target=target, name=f"run-{run_id}", daemon=True)
            handle.thread.start()
        return handle

    def cancel(self, run_id: str) -> bool:
        handle = self.get(run_id)
        if handle is None:
            return False
        handle.cancel_flag[0] = True
        return True

    def tick(self) -> list[str]:
        return self.broker.tick()
