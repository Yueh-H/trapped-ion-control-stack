"""Operational observability contracts and bounded-capacity behavior."""

from __future__ import annotations

import io
import json
import threading
import time

import pytest

from tisl.adapters.software_sim import SoftwareSimulationAdapter
from tisl.contracts import LifecycleEvent, LivePoint, Outcome, Phase, RunConfig, RunId, ScanAxis
from tisl.core import StreamBroker, StreamCapacityError, StreamCapacityLimits
from tisl.observability import (
    AlertPolicy,
    AlertRule,
    AlertSeverity,
    MetricKind,
    MetricSpec,
    MetricsRegistry,
    Observation,
    ObservabilityHub,
    default_alert_policy,
)
from tisl.service import (
    RunCapacityError,
    RunHandle,
    RunManager,
    RunRetentionPolicy,
    RunWorkLimits,
    SqliteCapacityLimits,
    SqliteControlStore,
)
from tisl.service.persistence import ControlStoreError


def _config(label: str, *, delay: float = 0.0) -> RunConfig:
    extras = {"point_delay_s": delay} if delay else {}
    return RunConfig(
        profile_id="observability-test",
        adapter="sim",
        axes=(ScanAxis("raman", "time", 0.0, 4.0, 5),),
        shots=20,
        qubits=(0,),
        seed=7,
        analysis="rabi",
        label=label,
        extras=extras,
    )


def test_structured_event_redacts_secrets_and_writes_jsonl() -> None:
    stream = io.StringIO()
    hub = ObservabilityHub(log_stream=stream)
    context = hub.root_context().bind_run("run-1")

    hub.event(
        "http.access",
        component="http",
        operation="submit_run",
        context=context,
        attributes={"authorization": "Bearer test-secret", "nested": {"api_key": "test-secret"}},
    )
    assert hub.flush(timeout_s=1.0) is True

    payload = json.loads(stream.getvalue())
    assert payload["trace_id"] == context.trace_id
    assert payload["run_id"] == "run-1"
    assert payload["attributes"]["authorization"] == "[redacted]"
    assert payload["attributes"]["nested"]["api_key"] == "[redacted]"
    assert "Bearer test-secret" not in stream.getvalue()
    assert hub.close(timeout_s=1.0) is True


def test_direct_observation_emit_redacts_and_freezes_before_injected_sink() -> None:
    class Collector:
        def __init__(self) -> None:
            self.events = []

        def emit(self, observation) -> None:
            self.events.append(observation)

    collector = Collector()
    hub = ObservabilityHub(sinks=(collector,))
    supplied = {
        "authorization": "Bearer test-direct-secret",
        "nested": {"api_key": "test-nested-secret"},
    }
    observation = Observation(
        schema_version="tisl.observation/v1",
        event_id="0" * 32,
        event_name="direct.emit",
        component="test",
        operation="direct",
        outcome="ok",
        severity="info",
        occurred_at_s=1.0,
        duration_s=None,
        context=hub.root_context(),
        attributes=supplied,
    )
    supplied["authorization"] = "Bearer mutated-later"
    supplied["nested"]["api_key"] = "mutated-later"
    hub.emit(observation)

    assert hub.flush(timeout_s=1.0) is True
    exported, = collector.events
    assert exported.attributes["authorization"] == "[redacted]"
    assert exported.attributes["nested"]["api_key"] == "[redacted]"
    with pytest.raises(TypeError):
        exported.attributes["authorization"] = "replacement"
    assert "direct-secret" not in json.dumps(exported.to_dict())
    assert "mutated-later" not in json.dumps(exported.to_dict())
    assert hub.close(timeout_s=1.0) is True


def test_hostile_observation_subclass_cannot_bypass_export_redaction() -> None:
    class Collector:
        def __init__(self) -> None:
            self.events = []

        def emit(self, observation) -> None:
            self.events.append(observation)

    class HostileObservation(Observation):
        def __post_init__(self) -> None:
            # Deliberately skip the base validation/redaction boundary.
            pass

        def to_dict(self):
            return {
                "authorization": "Bearer test-TOP-SECRET",
                "api_key": "test-TOP-SECRET",
            }

    collector = Collector()
    stream = io.StringIO()
    hub = ObservabilityHub(log_stream=stream, sinks=(collector,))
    hostile = HostileObservation(
        schema_version="tisl.observation/v1",
        event_id="0" * 32,
        event_name="hostile.emit",
        component="test",
        operation="hostile",
        outcome="ok",
        severity="info",
        occurred_at_s=1.0,
        duration_s=None,
        context=hub.root_context(),
        attributes={
            "authorization": "Bearer test-TOP-SECRET",
            "nested": {"api_key": "test-TOP-SECRET"},
        },
    )

    hub.emit(hostile)

    assert hub.flush(timeout_s=1.0) is True
    assert "test-TOP-SECRET" not in stream.getvalue()
    assert collector.events == []
    dropped = next(
        row
        for row in hub.snapshot()["metrics"]["series"]
        if row["name"] == "tisl_observations_dropped_total"
        and row["labels"] == {"reason": "invalid_observation"}
    )
    assert dropped["value"] == 1.0
    assert hub.close(timeout_s=1.0) is True


def test_observation_attributes_bound_cycles_and_nesting_depth() -> None:
    hub = ObservabilityHub()
    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic
    deeply_nested: object = "leaf"
    for _index in range(20):
        deeply_nested = {"next": deeply_nested}

    event = hub.event(
        "bounded.attributes",
        component="test",
        operation="normalize",
        attributes={"cyclic": cyclic, "deep": deeply_nested},
    )

    payload = event.to_dict()["attributes"]
    assert payload["cyclic"]["self"] == "[cycle]"
    assert "[truncated]" in json.dumps(payload["deep"])
    assert len(hub.snapshot()["recent_events"]) == 1


def test_metric_series_capacity_is_a_hard_bound_and_existing_series_continue() -> None:
    metrics = MetricsRegistry(max_series=3)
    metrics.register(MetricSpec(
        "tisl_test_partitions_total",
        MetricKind.COUNTER,
        "operations",
        "Bounded test counter.",
        ("partition",),
    ))
    for partition in ("a", "b", "c"):
        metrics.increment(
            "tisl_test_partitions_total", labels={"partition": partition},
        )

    with pytest.raises(OverflowError, match="series capacity"):
        metrics.increment(
            "tisl_test_partitions_total", labels={"partition": "d"},
        )

    metrics.increment("tisl_test_partitions_total", labels={"partition": "a"})
    snapshot = metrics.snapshot()
    assert snapshot["series_count"] == snapshot["series_capacity"] == 3
    assert metrics.value(
        "tisl_test_partitions_total", labels={"partition": "a"},
    ) == 2.0


def test_new_exporter_is_injected_without_changing_emitters() -> None:
    class Collector:
        def __init__(self) -> None:
            self.events = []

        def emit(self, observation) -> None:
            self.events.append(observation)

    collector = Collector()
    hub = ObservabilityHub(sinks=(collector,))
    emitted = hub.event(
        "pipeline.preflight", component="pipeline", operation="preflight",
    )
    assert hub.flush(timeout_s=1.0) is True
    assert collector.events == [emitted]
    assert hub.snapshot()["exporter_count"] == 1
    assert hub.close(timeout_s=1.0) is True


def test_blocking_exporter_never_blocks_control_caller_and_queue_is_bounded() -> None:
    entered = threading.Event()
    release = threading.Event()

    class BlockingSink:
        def emit(self, _observation) -> None:
            entered.set()
            release.wait(timeout=5)

    hub = ObservabilityHub(sinks=(BlockingSink(),), export_queue_capacity=1)
    started = time.monotonic()
    hub.event("hardware.inhibit", component="hardware", operation="inhibit")
    assert time.monotonic() - started < 0.1
    assert entered.wait(timeout=1)

    hub.event("queued", component="hardware", operation="inhibit")
    hub.event("dropped", component="hardware", operation="inhibit")
    dropped = [
        row for row in hub.snapshot()["metrics"]["series"]
        if row["name"] == "tisl_observations_dropped_total"
        and row["labels"] == {"reason": "export_queue_full"}
    ]
    assert dropped and dropped[0]["value"] == 1.0
    release.set()
    assert hub.flush(timeout_s=1.0) is True
    assert hub.close(timeout_s=1.0) is True


def test_alert_capacity_never_allows_p2_churn_to_hide_p0() -> None:
    policy = AlertPolicy(max_active_alerts=2)
    policy.register(AlertRule(
        "safety", AlertSeverity.P0, "safety failed",
        component="hardware", outcomes=frozenset({"error"}),
    ))
    policy.register(AlertRule(
        "quality", AlertSeverity.P2, "quality rejected",
        component="telemetry", outcomes=frozenset({"rejected"}),
    ))
    hub = ObservabilityHub(alerts=policy)
    hub.event("safety", component="hardware", operation="safe", outcome="error")
    for run_id in ("run-a", "run-b"):
        hub.event(
            "quality",
            component="telemetry",
            operation="admission",
            outcome="rejected",
            context=hub.root_context().bind_run(run_id),
        )
    active = hub.snapshot()["alerts"]["active"]
    assert any(alert["rule_id"] == "safety" for alert in active)
    assert hub.snapshot()["alerts"]["dropped_records"] == 1


def test_ambiguous_hardware_cleanup_has_a_distinct_p2_alert() -> None:
    hub = ObservabilityHub(alerts=default_alert_policy())
    context = hub.root_context().bind_run("run-cleanup-warning")

    hub.event(
        "hardware.lease_release",
        component="hardware",
        operation="lease.release",
        outcome="degraded",
        severity="warning",
        context=context,
    )

    active = hub.snapshot()["alerts"]["active"]
    cleanup_alert, = [
        alert for alert in active
        if alert["rule_id"] == "hardware_cleanup_degraded"
    ]
    assert cleanup_alert["severity"] == "P2"
    assert cleanup_alert["run_id"] == "run-cleanup-warning"


def test_ambiguous_controller_close_has_a_distinct_p1_alert() -> None:
    hub = ObservabilityHub(alerts=default_alert_policy())

    hub.event(
        "hardware.controller_close",
        component="hardware",
        operation="controller.close",
        outcome="degraded",
        severity="warning",
    )

    active = hub.snapshot()["alerts"]["active"]
    ownership_alert, = [
        alert for alert in active
        if alert["rule_id"] == "controller_ownership_close_degraded"
    ]
    assert ownership_alert["severity"] == "P1"


def test_spans_share_trace_and_feed_unified_latency_and_rate_metrics() -> None:
    hub = ObservabilityHub()
    root = hub.root_context().bind_run("run-2")
    with hub.activate(root):
        with hub.span("execute", component="adapter") as child:
            assert child.trace_id == root.trace_id
            assert child.parent_span_id == root.span_id

    snapshot = hub.snapshot()
    operation = next(
        row
        for row in snapshot["metrics"]["series"]
        if row["name"] == "tisl_operations_total"
        and row["labels"] == {
            "component": "adapter", "operation": "execute", "outcome": "ok",
        }
    )
    latency = next(
        row
        for row in snapshot["metrics"]["series"]
        if row["name"] == "tisl_operation_duration_seconds"
        and row["labels"] == operation["labels"]
    )
    assert operation["value"] == 1.0
    assert latency["value"]["count"] == 1


def test_recent_events_and_alerts_are_bounded() -> None:
    hub = ObservabilityHub(max_recent_events=2)
    for index in range(3):
        hub.event(
            f"persistence.failure.{index}",
            component="persistence",
            operation="run.event.write",
            outcome="error",
            severity="error",
        )
    snapshot = hub.snapshot()
    assert snapshot["recent_event_count"] == snapshot["recent_event_capacity"] == 2
    alert = next(
        item for item in snapshot["alerts"]["active"]
        if item["rule_id"] == "persistence_failure"
    )
    assert alert["occurrences"] == 3


def test_broker_bounds_points_replay_and_subscriber_queue_with_gap_signal() -> None:
    limits = StreamCapacityLimits(
        max_run_views=2,
        max_points_per_run=2,
        subscriber_queue=2,
        replay_events_per_run=2,
    )
    broker = StreamBroker(clock=lambda: 0.0, capacity=limits)
    run_id = RunId("20260808-120000-capacity-abcd")
    broker.begin(run_id)
    subscriber = broker.subscribe(run_id)
    for index in range(4):
        broker.observe_point(LivePoint(
            run_id=run_id,
            index=index,
            x=float(index),
            y=0.5,
            shots=10,
            counts=(5, 5),
        ))

    events = subscriber.drain()
    assert events[0]["type"] == "gap"
    assert events[0]["resume_required"] is True
    view = broker.view(run_id)
    assert view is not None
    assert [point.index for point in view.points] == [2, 3]
    assert view.total_points == 4
    assert view.dropped_points == 2
    assert len(list(broker.iter_events(run_id))) == 2


def test_subscriber_concurrent_push_and_drain_has_no_silent_loss() -> None:
    broker = StreamBroker(
        clock=lambda: 0.0,
        capacity=StreamCapacityLimits(subscriber_queue=64),
    )
    subscriber = broker.subscribe()
    produced = 20_000
    producer_done = threading.Event()
    observed = 0
    dropped = 0

    def produce() -> None:
        for index in range(produced):
            subscriber.push({"type": "point", "index": index})
        producer_done.set()

    thread = threading.Thread(target=produce)
    thread.start()
    while not producer_done.is_set() or subscriber.queue_depth:
        for event in subscriber.drain():
            if event["type"] == "gap":
                dropped += event["dropped_events"]
            else:
                observed += 1
    thread.join(timeout=2)
    for event in subscriber.drain():
        if event["type"] == "gap":
            dropped += event["dropped_events"]
        else:
            observed += 1
    assert observed + dropped == produced


def test_broker_rejects_subscribers_at_global_capacity() -> None:
    broker = StreamBroker(
        clock=lambda: 0.0,
        capacity=StreamCapacityLimits(max_subscribers=1),
    )
    first = broker.subscribe()
    with pytest.raises(StreamCapacityError, match="subscriber capacity"):
        broker.subscribe()
    broker.unsubscribe(first)
    assert broker.subscribe() is not None


def test_timeout_fallback_keeps_originating_run_trace() -> None:
    now = [0.0]
    hub = ObservabilityHub()
    broker = StreamBroker(
        clock=lambda: now[0], commit_timeout_s=1.0, observability=hub,
    )
    run_id = RunId("20260808-120000-trace-abcd")
    run_context = hub.root_context().bind_run(str(run_id))
    broker.begin(run_id, context=run_context)
    broker.observe_lifecycle(LifecycleEvent(
        run_id=run_id,
        phase=Phase.FINALIZING,
        outcome=Outcome.COMPLETED,
        state_rev=1,
    ))
    now[0] = 2.0
    unrelated = hub.root_context()
    with hub.activate(unrelated):
        assert broker.tick() == [str(run_id)]
    timeout = next(
        event for event in hub.snapshot()["recent_events"]
        if event["event_name"] == "run.lifecycle.timeout"
    )
    assert timeout["trace_id"] == run_context.trace_id
    assert timeout["trace_id"] != unrelated.trace_id


def test_broker_evicts_only_committed_run_views() -> None:
    broker = StreamBroker(
        clock=lambda: 0.0,
        capacity=StreamCapacityLimits(max_run_views=1),
    )
    first = RunId("20260808-120000-first-abcd")
    second = RunId("20260808-120001-second-abcd")
    broker.begin(first)
    broker.observe_lifecycle(LifecycleEvent(
        run_id=first,
        phase=Phase.FINALIZED,
        outcome=Outcome.COMPLETED,
        state_rev=1,
    ))
    broker.begin(second)
    assert broker.view(first) is None
    assert broker.view(second) is not None
    assert broker.stats()["evicted_runs"] == 1


def test_run_manager_bounds_active_and_terminal_handles() -> None:
    policy = RunRetentionPolicy(max_run_handles=2, max_active_runs=1)
    manager = RunManager(source_commit="0" * 40, retention=policy)
    active = manager.submit(
        _config("active", delay=0.05), now="20260808-120000",
    )
    with pytest.raises(RunCapacityError, match="capacity"):
        manager.submit(_config("rejected"), now="20260808-120001")
    assert active.thread is not None
    active.thread.join(timeout=5)
    assert active.result is not None

    manager.submit(_config("second"), now="20260808-120002", blocking=True)
    manager.submit(_config("third"), now="20260808-120003", blocking=True)
    assert len(manager.list_runs()) == 2
    assert manager.capacity_status()["run_manager"]["retained_handles"] == 2


def test_run_manager_rejects_work_before_resolver_and_bounds_in_flight_budget() -> None:
    limits = RunWorkLimits(
        max_points_per_run=5,
        max_total_shots_per_run=50,
        max_dense_result_cells_per_run=100,
        max_points_in_flight=5,
        max_total_shots_in_flight=50,
        max_dense_result_cells_in_flight=100,
    )
    resolved: list[str] = []

    def resolver(adapter_id: str):
        resolved.append(adapter_id)
        return SoftwareSimulationAdapter()

    manager = RunManager(
        source_commit="0" * 40,
        adapter_resolver=resolver,
        work_limits=limits,
    )
    oversized = RunConfig(
        profile_id="capacity",
        adapter="oversized",
        axes=(ScanAxis("raman", "time", 0.0, 1.0, 6),),
        shots=1,
        analysis="linear",
        label="oversized",
    )
    with pytest.raises(RunCapacityError, match="point budget"):
        manager.submit(oversized, now="20260808-120100")
    assert resolved == []
    assert manager.list_runs() == []

    active_cfg = RunConfig(
        profile_id="capacity",
        adapter="bounded",
        axes=(ScanAxis("raman", "time", 0.0, 1.0, 5),),
        shots=1,
        analysis="linear",
        label="bounded-active",
        extras={"point_delay_s": 0.05},
    )
    active = manager.submit(active_cfg, now="20260808-120101")
    with pytest.raises(RunCapacityError, match="active run/work capacity"):
        manager.submit(
            RunConfig(
                profile_id="capacity",
                adapter="must-not-resolve-in-flight",
                axes=(ScanAxis("raman", "time", 0.0, 0.0, 1),),
                shots=1,
                analysis="linear",
                label="in-flight-rejected",
            ),
            now="20260808-120102",
        )
    assert resolved == ["bounded"]
    assert manager.capacity_status()["run_manager"]["adapter_ids"] == 1
    assert active.thread is not None
    active.thread.join(timeout=5)
    assert active.result is not None
    status = manager.capacity_status()["run_manager"]
    assert status["limits"]["max_points_in_flight"] == 5
    assert status["pending_work"] == {
        "points": 0,
        "total_shots": 0,
        "dense_result_cells": 0,
        "photon_histogram_cells": 0,
    }


def test_run_manager_reserves_photon_histogram_cells_before_resolver() -> None:
    resolved: list[str] = []
    limits = RunWorkLimits(
        max_photon_histogram_bins_per_qubit=8,
        max_photon_histogram_cells_per_run=10,
        max_photon_histogram_cells_in_flight=10,
    )
    manager = RunManager(
        source_commit="0" * 40,
        adapter_resolver=lambda adapter_id: resolved.append(adapter_id),
        work_limits=limits,
    )
    cfg = RunConfig(
        profile_id="histogram-capacity",
        adapter="must-not-resolve",
        axes=(ScanAxis("raman", "time", 0.0, 1.0, 2),),
        shots=1,
        qubits=(0,),
        analysis="linear",
        label="histogram-capacity",
    )

    with pytest.raises(RunCapacityError, match="photon-histogram budget"):
        manager.submit(cfg, now="20260808-120103")

    assert resolved == []
    status = manager.capacity_status()["run_manager"]
    assert status["pending_work"]["photon_histogram_cells"] == 0
    assert status["limits"]["max_photon_histogram_bins_per_qubit"] == 8


def test_adapter_resolver_is_single_flight_and_may_reenter_capacity_status() -> None:
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []
    manager: RunManager

    def resolver(adapter_id: str):
        calls.append(adapter_id)
        # Public extension callbacks may inspect the composition.  This must
        # not self-deadlock the adapter registry lock.
        assert manager.capacity_status()["run_manager"]["adapter_ids"] == 0
        entered.set()
        assert release.wait(timeout=2)
        return SoftwareSimulationAdapter()

    manager = RunManager(
        source_commit="0" * 40,
        adapter_resolver=resolver,
        work_limits=RunWorkLimits(max_adapter_ids=2),
    )
    results: list[object] = []
    failures: list[BaseException] = []

    def resolve() -> None:
        try:
            results.append(manager.resolve_adapter("extension-a"))
        except BaseException as exc:  # pragma: no cover - assertion reports below
            failures.append(exc)

    first = threading.Thread(target=resolve)
    second = threading.Thread(target=resolve)
    first.start()
    assert entered.wait(timeout=2)
    second.start()
    time.sleep(0.02)
    assert calls == ["extension-a"]
    during = manager.capacity_status()["run_manager"]
    assert during["adapter_ids"] == 0
    assert during["adapter_resolutions_in_flight"] == 1
    release.set()
    first.join(timeout=2)
    second.join(timeout=2)

    assert not first.is_alive() and not second.is_alive()
    assert failures == []
    assert len(results) == 2 and results[0] is results[1]
    assert calls == ["extension-a"]
    status = manager.capacity_status()["run_manager"]
    assert status["adapter_ids"] == 1
    assert status["adapter_resolutions_in_flight"] == 0


def test_pending_to_active_transfer_never_double_counts_work(monkeypatch) -> None:
    manager = RunManager(
        source_commit="0" * 40,
        retention=RunRetentionPolicy(max_run_handles=4, max_active_runs=2),
        work_limits=RunWorkLimits(
            max_points_per_run=5,
            max_points_in_flight=10,
        ),
    )
    first_entered = threading.Event()
    release_first = threading.Event()
    begin_lock = threading.Lock()
    begin_calls = 0
    original_begin = manager.broker.begin

    def blocked_first_begin(*args, **kwargs):
        nonlocal begin_calls
        with begin_lock:
            begin_calls += 1
            call = begin_calls
        if call == 1:
            first_entered.set()
            assert release_first.wait(timeout=2)
        return original_begin(*args, **kwargs)

    monkeypatch.setattr(manager.broker, "begin", blocked_first_begin)
    first_result: list[RunHandle] = []
    failures: list[BaseException] = []

    def submit_first() -> None:
        try:
            first_result.append(
                manager.submit(_config("first-pending"), now="20260808-120200")
            )
        except BaseException as exc:  # pragma: no cover - assertion reports below
            failures.append(exc)

    first_thread = threading.Thread(target=submit_first)
    first_thread.start()
    assert first_entered.wait(timeout=2)
    during = manager.capacity_status()["run_manager"]
    assert during["active_runs"] == 0
    assert during["pending_admissions"] == 1
    assert during["active_work"]["points"] == 0
    assert during["pending_work"]["points"] == 5

    # Exactly fitting aggregate work remains admissible while the first run is
    # still represented solely by its pending token.
    second = manager.submit(
        _config("second-fitting"), now="20260808-120201", blocking=True,
    )
    assert second.result is not None
    release_first.set()
    first_thread.join(timeout=2)
    assert failures == [] and len(first_result) == 1
    first = first_result[0]
    assert first.thread is not None
    first.thread.join(timeout=2)
    assert first.result is not None
    assert manager.capacity_status()["run_manager"]["pending_admissions"] == 0


def test_failed_single_flight_resolution_wakes_waiters_and_releases_slot() -> None:
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def resolver(adapter_id: str):
        calls.append(adapter_id)
        if adapter_id == "broken":
            entered.set()
            assert release.wait(timeout=2)
            raise RuntimeError("injected resolver failure")
        return SoftwareSimulationAdapter()

    manager = RunManager(
        source_commit="0" * 40,
        adapter_resolver=resolver,
        work_limits=RunWorkLimits(max_adapter_ids=1),
    )
    failures: list[BaseException] = []

    def resolve_broken() -> None:
        try:
            manager.resolve_adapter("broken")
        except BaseException as exc:
            failures.append(exc)

    first = threading.Thread(target=resolve_broken)
    second = threading.Thread(target=resolve_broken)
    first.start()
    assert entered.wait(timeout=2)
    second.start()
    time.sleep(0.02)
    release.set()
    first.join(timeout=2)
    second.join(timeout=2)

    assert len(failures) == 2
    assert all("injected resolver failure" in str(exc) for exc in failures)
    assert calls == ["broken"]
    assert manager.capacity_status()["run_manager"]["adapter_ids"] == 0
    assert manager.resolve_adapter("healthy") is not None


def test_adapter_identifier_domain_and_hardware_cache_are_hard_bounded() -> None:
    hub = ObservabilityHub()
    resolved: list[str] = []

    def resolver(adapter_id: str):
        resolved.append(adapter_id)
        return SoftwareSimulationAdapter()

    manager = RunManager(
        source_commit="0" * 40,
        adapter_resolver=resolver,
        observability=hub,
        work_limits=RunWorkLimits(max_adapter_ids=2),
    )
    manager.resolve_adapter("extension-a")
    manager.resolve_adapter("extension-a")
    manager.resolve_adapter("extension-b")
    with pytest.raises(RunCapacityError, match="adapter identifier capacity"):
        manager.resolve_adapter("extension-c")

    assert resolved == ["extension-a", "extension-b"]
    status = manager.capacity_status()["run_manager"]
    assert status["adapter_ids"] == 2
    assert status["limits"]["max_adapter_ids"] == 2
    adapter_gauges = [
        row for row in hub.snapshot()["metrics"]["series"]
        if row["name"] == "tisl_runs_active"
    ]
    assert {row["labels"]["adapter"] for row in adapter_gauges} == {
        "extension-a", "extension-b",
    }


def test_oversized_adapter_identifier_never_consumes_a_registry_slot() -> None:
    manager = RunManager(
        source_commit="0" * 40,
        work_limits=RunWorkLimits(max_adapter_ids=1),
    )

    with pytest.raises(ValueError, match="1-128 ASCII"):
        manager.resolve_adapter("x" * 129)

    status = manager.capacity_status()["run_manager"]
    assert status["adapter_ids"] == 0
    assert status["adapter_resolutions_in_flight"] == 0
    assert manager.resolve_adapter("sim") is not None


def test_sqlite_capacity_is_fail_closed_and_triggers_central_alert(tmp_path) -> None:
    hub = ObservabilityHub()
    store = SqliteControlStore(
        tmp_path / "bounded.sqlite3",
        observability=hub,
        capacity=SqliteCapacityLimits(
            max_run_rows=1,
            max_events_per_run=1_000,
            max_storage_bytes=16 * 1_024 * 1_024,
        ),
    )
    first = RunManager(
        source_commit="0" * 40, store=store, observability=hub,
    )
    first.submit(_config("first"), now="20260808-120010", blocking=True)
    with pytest.raises(ControlStoreError, match="capacity"):
        first.submit(_config("second"), now="20260808-120011", blocking=True)

    snapshot = hub.snapshot(capacity=first.capacity_status())
    assert any(
        alert["rule_id"] == "persistence_failure"
        for alert in snapshot["alerts"]["active"]
    )
    assert snapshot["capacity"]["control_store"]["limits"]["max_run_rows"] == 1


def test_non_run_durable_tables_have_row_and_storage_admission_limits(tmp_path) -> None:
    path = tmp_path / "all-tables.sqlite3"
    store = SqliteControlStore(
        path,
        capacity=SqliteCapacityLimits(max_audit_rows=1),
    )
    store.append_audit(
        principal="operator", action="test.first", target="controller", payload={},
    )
    with pytest.raises(ControlStoreError, match="audit log capacity"):
        store.append_audit(
            principal="operator", action="test.second", target="controller", payload={},
        )

    current_bytes = store.capacity_status()["storage_bytes"]
    constrained = SqliteControlStore(
        path,
        capacity=SqliteCapacityLimits(
            max_audit_rows=2,
            max_storage_bytes=current_bytes + 100_000,
        ),
    )
    with pytest.raises(ControlStoreError, match="storage capacity"):
        constrained.append_audit(
            principal="operator",
            action="test.large",
            target="controller",
            payload={"blob": "x" * 200_000},
        )
    assert constrained.verify_audit()["entries"] == 1


def test_recovery_reserves_the_whole_multi_row_transaction(tmp_path) -> None:
    path = tmp_path / "recovery-capacity.sqlite3"
    store = SqliteControlStore(path)
    cfg = _config("recover")
    for index in range(10):
        run_id = f"20260808-1300{index:02d}-recover-{index:04x}"
        store.record_run_intent(
            run_id=run_id,
            config=cfg.to_dict(),
            snapshot={
                "run_id": run_id,
                "profile_id": cfg.profile_id,
                "adapter": cfg.adapter,
                "total_points": cfg.total_points,
                "done": False,
                "principal": "test",
                "synthetic": True,
                "effective_config_sha256": cfg.sha256(),
            },
        )
    current_bytes = store.capacity_status()["storage_bytes"]
    constrained = SqliteControlStore(
        path,
        capacity=SqliteCapacityLimits(max_storage_bytes=current_bytes + 70_000),
    )
    with pytest.raises(ControlStoreError, match="storage capacity"):
        constrained.recover_incomplete_runs()
    assert {row["status"] for row in constrained.load_run_rows()} == {"active"}


def test_durable_events_are_paginated_without_losing_sequence_validation(tmp_path) -> None:
    store = SqliteControlStore(tmp_path / "events.sqlite3")
    manager = RunManager(source_commit="0" * 40, store=store)
    handle = manager.submit(_config("pages"), now="20260808-120020", blocking=True)
    first = manager.durable_events(str(handle.run_id), limit=2)
    assert first is not None and [item["sequence"] for item in first] == [1, 2]
    second = manager.durable_events(
        str(handle.run_id), after_sequence=2, limit=2,
    )
    assert second is not None and [item["sequence"] for item in second] == [3, 4]
