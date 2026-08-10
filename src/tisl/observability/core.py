"""Bounded structured logs, metrics, traces, and alert-policy evaluation.

This module is intentionally standard-library only.  It is the stable seam for
future OpenTelemetry, Prometheus, JSONL, or lab-specific exporters; none of
those integrations are allowed to leak into the execution pipeline.
"""

from __future__ import annotations

import contextlib
import contextvars
import enum
import json
import math
import queue
import resource
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Protocol, TextIO, runtime_checkable


OBSERVATION_SCHEMA = "tisl.observation/v1"
OBSERVABILITY_SNAPSHOT_SCHEMA = "tisl.observability-snapshot/v1"
DEFAULT_MAX_RECENT_EVENTS = 2_048
DEFAULT_MAX_METRIC_SERIES = 4_096
DEFAULT_MAX_ACTIVE_ALERTS = 256
DEFAULT_EXPORT_QUEUE_CAPACITY = 1_024
_MAX_ATTRIBUTE_ITEMS = 64
_MAX_SEQUENCE_ITEMS = 64
_MAX_TEXT_LENGTH = 512
_MAX_ATTRIBUTE_DEPTH = 8
_SENSITIVE_KEY_PARTS = frozenset({
    "authorization",
    "credential",
    "password",
    "secret",
    "token",
    "api_key",
    "apikey",
    "raw_payload",
    "request_payload",
    "qasm",
    "calibration_value",
})


def _identifier(nbytes: int) -> str:
    return secrets.token_hex(nbytes)


def _validate_hex_identifier(value: str, *, name: str, length: int) -> str:
    if (
        type(value) is not str
        or len(value) != length
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError(f"{name} must be {length} lowercase hexadecimal characters")
    return value


def _normalize_value(
    value: Any,
    *,
    key: str = "",
    depth: int = 0,
    ancestors: set[int] | None = None,
) -> Any:
    lowered = key.lower()
    if any(part in lowered for part in _SENSITIVE_KEY_PARTS):
        return "[redacted]"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        return value[:_MAX_TEXT_LENGTH]
    if isinstance(value, Mapping):
        if depth >= _MAX_ATTRIBUTE_DEPTH:
            return "[truncated]"
        active = ancestors if ancestors is not None else set()
        identity = id(value)
        if identity in active:
            return "[cycle]"
        active.add(identity)
        try:
            normalized: dict[str, Any] = {}
            for index, (item_key, item_value) in enumerate(value.items()):
                if index >= _MAX_ATTRIBUTE_ITEMS:
                    normalized["_truncated"] = True
                    break
                text_key = str(item_key)[:128]
                normalized[text_key] = _normalize_value(
                    item_value,
                    key=text_key,
                    depth=depth + 1,
                    ancestors=active,
                )
            return normalized
        finally:
            active.remove(identity)
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        if depth >= _MAX_ATTRIBUTE_DEPTH:
            return "[truncated]"
        active = ancestors if ancestors is not None else set()
        identity = id(value)
        if identity in active:
            return "[cycle]"
        active.add(identity)
        try:
            normalized_items = [
                _normalize_value(
                    item,
                    key=key,
                    depth=depth + 1,
                    ancestors=active,
                )
                for item in value[:_MAX_SEQUENCE_ITEMS]
            ]
            if len(value) > _MAX_SEQUENCE_ITEMS:
                normalized_items.append("[truncated]")
            return normalized_items
        finally:
            active.remove(identity)
    return f"<{type(value).__name__}>"


def _normalize_attributes(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
    normalized = _normalize_value(dict(attributes or {}))
    if not isinstance(normalized, dict):
        raise RuntimeError("normalized observation attributes must remain an object")
    return normalized


def _freeze_normalized(value: Any) -> Any:
    """Make normalized telemetry immutable before it reaches any sink."""

    if isinstance(value, dict):
        return MappingProxyType({
            key: _freeze_normalized(item) for key, item in value.items()
        })
    if isinstance(value, list):
        return tuple(_freeze_normalized(item) for item in value)
    return value


@dataclass(frozen=True, slots=True)
class ObservationContext:
    """Correlation identity explicitly propagated across service threads."""

    request_id: str
    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    run_id: str | None = None

    def __post_init__(self) -> None:
        _validate_hex_identifier(self.request_id, name="request_id", length=16)
        _validate_hex_identifier(self.trace_id, name="trace_id", length=32)
        _validate_hex_identifier(self.span_id, name="span_id", length=16)
        if self.parent_span_id is not None:
            _validate_hex_identifier(
                self.parent_span_id, name="parent_span_id", length=16,
            )
        if self.run_id is not None and not self.run_id.strip():
            raise ValueError("run_id must be non-empty when supplied")

    @classmethod
    def root(cls) -> "ObservationContext":
        return cls(
            request_id=_identifier(8),
            trace_id=_identifier(16),
            span_id=_identifier(8),
        )

    def child(self, *, run_id: str | None = None) -> "ObservationContext":
        return ObservationContext(
            request_id=self.request_id,
            trace_id=self.trace_id,
            span_id=_identifier(8),
            parent_span_id=self.span_id,
            run_id=self.run_id if run_id is None else run_id,
        )

    def bind_run(self, run_id: str) -> "ObservationContext":
        if not run_id.strip():
            raise ValueError("run_id must be non-empty")
        return ObservationContext(
            request_id=self.request_id,
            trace_id=self.trace_id,
            span_id=self.span_id,
            parent_span_id=self.parent_span_id,
            run_id=run_id,
        )

    def link_request(self, request_id: str) -> "ObservationContext":
        """Create a new request span linked to this run's existing trace."""

        return ObservationContext(
            request_id=request_id,
            trace_id=self.trace_id,
            span_id=_identifier(8),
            parent_span_id=self.span_id,
            run_id=self.run_id,
        )

    def to_dict(self) -> dict[str, str | None]:
        return {
            "request_id": self.request_id,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "run_id": self.run_id,
        }


@dataclass(frozen=True, slots=True)
class Observation:
    schema_version: str
    event_id: str
    event_name: str
    component: str
    operation: str
    outcome: str
    severity: str
    occurred_at_s: float
    duration_s: float | None
    context: ObservationContext
    attributes: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.schema_version != OBSERVATION_SCHEMA:
            raise ValueError(f"unsupported observation schema {self.schema_version!r}")
        _validate_hex_identifier(self.event_id, name="event_id", length=32)
        for name, value in (
            ("event_name", self.event_name),
            ("component", self.component),
            ("operation", self.operation),
            ("outcome", self.outcome),
            ("severity", self.severity),
        ):
            if type(value) is not str or not value.strip():
                raise ValueError(f"{name} must be non-empty")
        if not math.isfinite(self.occurred_at_s):
            raise ValueError("occurred_at_s must be finite")
        if self.duration_s is not None and (
            not math.isfinite(self.duration_s) or self.duration_s < 0.0
        ):
            raise ValueError("duration_s must be finite and non-negative")
        # ObservationSink receives the object itself, not only ``to_dict()``.
        # Canonicalize, redact, detach, and freeze at the trust boundary so a
        # direct ``hub.emit(Observation(...))`` cannot bypass redaction or let a
        # caller mutate data after it has entered the exporter queue.
        object.__setattr__(
            self,
            "attributes",
            _freeze_normalized(_normalize_attributes(self.attributes)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "event_name": self.event_name,
            "component": self.component,
            "operation": self.operation,
            "outcome": self.outcome,
            "severity": self.severity,
            "occurred_at_s": self.occurred_at_s,
            "duration_s": self.duration_s,
            **self.context.to_dict(),
            "attributes": _normalize_attributes(self.attributes),
        }


def _canonicalize_observation(value: object) -> Observation:
    """Detach an externally supplied observation from caller-controlled objects."""

    if type(value) is not Observation:
        raise TypeError("emit accepts only an exact Observation")
    context = value.context
    if type(context) is not ObservationContext:
        raise TypeError("observation context must be an exact ObservationContext")
    canonical_context = ObservationContext(
        request_id=context.request_id,
        trace_id=context.trace_id,
        span_id=context.span_id,
        parent_span_id=context.parent_span_id,
        run_id=context.run_id,
    )
    return Observation(
        schema_version=value.schema_version,
        event_id=value.event_id,
        event_name=value.event_name,
        component=value.component,
        operation=value.operation,
        outcome=value.outcome,
        severity=value.severity,
        occurred_at_s=value.occurred_at_s,
        duration_s=value.duration_s,
        context=canonical_context,
        attributes=value.attributes,
    )


@runtime_checkable
class ObservationSink(Protocol):
    def emit(self, observation: Observation) -> None:
        """Accept one already-normalized operational observation."""


class MetricKind(enum.Enum):
    COUNTER = "counter"
    GAUGE = "gauge"
    HISTOGRAM = "histogram"


@dataclass(frozen=True, slots=True)
class MetricSpec:
    name: str
    kind: MetricKind
    unit: str
    description: str
    allowed_labels: tuple[str, ...] = ()
    buckets: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        if not self.name.startswith("tisl_"):
            raise ValueError("metric names must use the tisl_ namespace")
        if not self.unit or not self.description:
            raise ValueError("metric unit and description are required")
        if len(set(self.allowed_labels)) != len(self.allowed_labels):
            raise ValueError(f"metric {self.name!r} has duplicate labels")
        if self.kind is MetricKind.HISTOGRAM:
            if not self.buckets or tuple(sorted(set(self.buckets))) != self.buckets:
                raise ValueError("histogram buckets must be unique and increasing")
        elif self.buckets:
            raise ValueError("only histograms may declare buckets")


@dataclass(slots=True)
class _Histogram:
    buckets: tuple[float, ...]
    counts: list[int]
    count: int = 0
    total: float = 0.0
    minimum: float | None = None
    maximum: float | None = None

    @classmethod
    def create(cls, buckets: tuple[float, ...]) -> "_Histogram":
        return cls(buckets=buckets, counts=[0] * len(buckets))

    def observe(self, value: float) -> None:
        self.count += 1
        self.total += value
        self.minimum = value if self.minimum is None else min(self.minimum, value)
        self.maximum = value if self.maximum is None else max(self.maximum, value)
        for index, bound in enumerate(self.buckets):
            if value <= bound:
                self.counts[index] += 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "sum": self.total,
            "min": self.minimum,
            "max": self.maximum,
            "buckets": [
                {"le": bound, "count": count}
                for bound, count in zip(self.buckets, self.counts, strict=True)
            ],
        }


class MetricsRegistry:
    """Thread-safe bounded metric registry with explicit label contracts."""

    def __init__(self, *, max_series: int = DEFAULT_MAX_METRIC_SERIES) -> None:
        if max_series <= 0:
            raise ValueError("max_series must be positive")
        self._max_series = max_series
        self._specs: dict[str, MetricSpec] = {}
        self._series: dict[tuple[str, tuple[tuple[str, str], ...]], float | _Histogram] = {}
        self._lock = threading.RLock()

    def register(self, spec: MetricSpec) -> None:
        with self._lock:
            existing = self._specs.get(spec.name)
            if existing is not None and existing != spec:
                raise ValueError(f"metric {spec.name!r} is already registered differently")
            self._specs[spec.name] = spec

    def _key(
        self, name: str, labels: Mapping[str, str] | None,
    ) -> tuple[MetricSpec, tuple[str, tuple[tuple[str, str], ...]]]:
        try:
            spec = self._specs[name]
        except KeyError:
            raise KeyError(f"unregistered metric {name!r}") from None
        normalized = tuple(sorted((str(key), str(value)) for key, value in (labels or {}).items()))
        supplied = {key for key, _value in normalized}
        unknown = supplied - set(spec.allowed_labels)
        if unknown:
            raise ValueError(f"metric {name!r} received unknown labels {sorted(unknown)}")
        return spec, (name, normalized)

    def _admit(self, key: tuple[str, tuple[tuple[str, str], ...]]) -> None:
        if key not in self._series and len(self._series) >= self._max_series:
            raise OverflowError("metric series capacity is exhausted")

    def increment(
        self, name: str, amount: float = 1.0, *, labels: Mapping[str, str] | None = None,
    ) -> None:
        if not math.isfinite(amount) or amount < 0.0:
            raise ValueError("counter increments must be finite and non-negative")
        with self._lock:
            spec, key = self._key(name, labels)
            if spec.kind is not MetricKind.COUNTER:
                raise TypeError(f"metric {name!r} is not a counter")
            self._admit(key)
            current = self._series.get(key, 0.0)
            if isinstance(current, _Histogram):
                raise TypeError(f"metric {name!r} has incompatible histogram state")
            self._series[key] = float(current) + amount

    def set_gauge(
        self, name: str, value: float, *, labels: Mapping[str, str] | None = None,
    ) -> None:
        if not math.isfinite(value):
            raise ValueError("gauge values must be finite")
        with self._lock:
            spec, key = self._key(name, labels)
            if spec.kind is not MetricKind.GAUGE:
                raise TypeError(f"metric {name!r} is not a gauge")
            self._admit(key)
            self._series[key] = float(value)

    def observe(
        self, name: str, value: float, *, labels: Mapping[str, str] | None = None,
    ) -> None:
        if not math.isfinite(value) or value < 0.0:
            raise ValueError("histogram observations must be finite and non-negative")
        with self._lock:
            spec, key = self._key(name, labels)
            if spec.kind is not MetricKind.HISTOGRAM:
                raise TypeError(f"metric {name!r} is not a histogram")
            self._admit(key)
            histogram = self._series.get(key)
            if histogram is None:
                histogram = _Histogram.create(spec.buckets)
                self._series[key] = histogram
            assert isinstance(histogram, _Histogram)
            histogram.observe(value)

    def value(
        self, name: str, *, labels: Mapping[str, str] | None = None,
    ) -> float | dict[str, Any] | None:
        with self._lock:
            _spec, key = self._key(name, labels)
            value = self._series.get(key)
            if isinstance(value, _Histogram):
                return value.to_dict()
            return value

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            rows: list[dict[str, Any]] = []
            for (name, label_items), value in sorted(self._series.items()):
                spec = self._specs[name]
                rows.append({
                    "name": name,
                    "kind": spec.kind.value,
                    "unit": spec.unit,
                    "description": spec.description,
                    "labels": dict(label_items),
                    "value": value.to_dict() if isinstance(value, _Histogram) else value,
                })
            return {
                "series": rows,
                "series_count": len(rows),
                "series_capacity": self._max_series,
            }


class AlertSeverity(enum.Enum):
    P0 = "P0"
    P1 = "P1"
    P2 = "P2"


@dataclass(frozen=True, slots=True)
class AlertRule:
    rule_id: str
    severity: AlertSeverity
    summary: str
    component: str | None = None
    operation_prefix: str | None = None
    outcomes: frozenset[str] = frozenset({"error"})
    attribute_equals: tuple[tuple[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if not self.rule_id or not self.summary or not self.outcomes:
            raise ValueError("alert rule id, summary, and outcomes are required")

    def matches(self, observation: Observation) -> bool:
        if self.component is not None and observation.component != self.component:
            return False
        if (
            self.operation_prefix is not None
            and not observation.operation.startswith(self.operation_prefix)
        ):
            return False
        if observation.outcome not in self.outcomes:
            return False
        attributes = _normalize_attributes(observation.attributes)
        return all(attributes.get(key) == value for key, value in self.attribute_equals)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity.value,
            "summary": self.summary,
            "component": self.component,
            "operation_prefix": self.operation_prefix,
            "outcomes": sorted(self.outcomes),
            "attribute_equals": dict(self.attribute_equals),
        }


@dataclass(slots=True)
class AlertRecord:
    alert_key: str
    rule_id: str
    severity: AlertSeverity
    summary: str
    first_seen_s: float
    last_seen_s: float
    occurrences: int
    event_id: str
    component: str
    operation: str
    run_id: str | None
    trace_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "alert_key": self.alert_key,
            "rule_id": self.rule_id,
            "severity": self.severity.value,
            "summary": self.summary,
            "first_seen_s": self.first_seen_s,
            "last_seen_s": self.last_seen_s,
            "occurrences": self.occurrences,
            "event_id": self.event_id,
            "component": self.component,
            "operation": self.operation,
            "run_id": self.run_id,
            "trace_id": self.trace_id,
        }


class AlertPolicy:
    """Central registry that converts observations into bounded active alerts."""

    def __init__(self, *, max_active_alerts: int = DEFAULT_MAX_ACTIVE_ALERTS) -> None:
        if max_active_alerts <= 0:
            raise ValueError("max_active_alerts must be positive")
        self._max_active_alerts = max_active_alerts
        self._rules: dict[str, AlertRule] = {}
        self._alerts: dict[str, AlertRecord] = {}
        self._dropped_alerts = 0
        self._reported_dropped_alerts = 0
        self._lock = threading.RLock()

    def register(self, rule: AlertRule) -> None:
        with self._lock:
            existing = self._rules.get(rule.rule_id)
            if existing is not None and existing != rule:
                raise ValueError(f"alert rule {rule.rule_id!r} is already registered differently")
            self._rules[rule.rule_id] = rule

    def evaluate(self, observation: Observation) -> tuple[AlertRecord, ...]:
        triggered: list[AlertRecord] = []
        with self._lock:
            for rule in self._rules.values():
                if not rule.matches(observation):
                    continue
                scope = observation.context.run_id or str(
                    _normalize_attributes(observation.attributes).get("device_id", "global")
                )
                alert_key = f"{rule.rule_id}:{scope}"
                existing = self._alerts.get(alert_key)
                if existing is None:
                    if len(self._alerts) >= self._max_active_alerts:
                        rank = {
                            AlertSeverity.P0: 0,
                            AlertSeverity.P1: 1,
                            AlertSeverity.P2: 2,
                        }
                        # Capacity pressure may replace an equally or less
                        # important record, but a P2 can never hide a P0/P1.
                        victim = max(
                            self._alerts.values(),
                            key=lambda item: (rank[item.severity], -item.last_seen_s),
                        )
                        if rank[rule.severity] > rank[victim.severity]:
                            self._dropped_alerts += 1
                            continue
                        self._alerts.pop(victim.alert_key, None)
                        self._dropped_alerts += 1
                    existing = AlertRecord(
                        alert_key=alert_key,
                        rule_id=rule.rule_id,
                        severity=rule.severity,
                        summary=rule.summary,
                        first_seen_s=observation.occurred_at_s,
                        last_seen_s=observation.occurred_at_s,
                        occurrences=1,
                        event_id=observation.event_id,
                        component=observation.component,
                        operation=observation.operation,
                        run_id=observation.context.run_id,
                        trace_id=observation.context.trace_id,
                    )
                    self._alerts[alert_key] = existing
                else:
                    existing.last_seen_s = observation.occurred_at_s
                    existing.occurrences += 1
                    existing.event_id = observation.event_id
                    existing.operation = observation.operation
                    existing.trace_id = observation.context.trace_id
                triggered.append(existing)
        return tuple(triggered)

    def take_new_dropped(self) -> int:
        """Return newly dropped/evicted alert records exactly once."""

        with self._lock:
            delta = self._dropped_alerts - self._reported_dropped_alerts
            self._reported_dropped_alerts = self._dropped_alerts
            return delta

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            alerts = sorted(
                self._alerts.values(),
                key=lambda item: (item.severity.value, -item.last_seen_s),
            )
            return {
                "rules": [self._rules[key].to_dict() for key in sorted(self._rules)],
                "active": [alert.to_dict() for alert in alerts],
                "active_count": len(alerts),
                "capacity": self._max_active_alerts,
                "dropped_records": self._dropped_alerts,
            }


def default_alert_policy() -> AlertPolicy:
    policy = AlertPolicy()
    for rule in (
        AlertRule(
            "hardware_safety_failure", AlertSeverity.P0,
            "A hardware safety or inhibit operation failed; require operator recovery.",
            component="hardware", outcomes=frozenset({"error", "unsafe"}),
        ),
        AlertRule(
            "audit_integrity_failure", AlertSeverity.P0,
            "Audit integrity is unavailable or invalid; physical control must remain inhibited.",
            component="persistence", operation_prefix="audit.",
            outcomes=frozenset({"error", "invalid"}),
        ),
        AlertRule(
            "persistence_failure", AlertSeverity.P1,
            "A durable control-store operation failed.",
            component="persistence", outcomes=frozenset({"error"}),
        ),
        AlertRule(
            "persistence_capacity", AlertSeverity.P1,
            "Durable storage reached a declared capacity boundary.",
            component="persistence", operation_prefix="capacity",
            outcomes=frozenset({"capacity"}),
        ),
        AlertRule(
            "stream_capacity_failure", AlertSeverity.P1,
            "A stream subscriber overflowed or an in-memory capacity limit was reached.",
            component="broker", outcomes=frozenset({"overflow", "capacity"}),
        ),
        AlertRule(
            "run_stuck", AlertSeverity.P1,
            "A run required timeout fallback or stopped making lifecycle progress.",
            component="run", operation_prefix="lifecycle.timeout",
            outcomes=frozenset({"error", "degraded"}),
        ),
        AlertRule(
            "run_capacity", AlertSeverity.P1,
            "The bounded run manager rejected new work at its admission limit.",
            component="run", operation_prefix="admission",
            outcomes=frozenset({"capacity"}),
        ),
        AlertRule(
            "http_server_error", AlertSeverity.P1,
            "An HTTP request completed with a server-side error.",
            component="http", outcomes=frozenset({"error"}),
        ),
        AlertRule(
            "http_connection_capacity", AlertSeverity.P1,
            "The bounded HTTP worker pool rejected an accepted connection.",
            component="http", operation_prefix="connection.admission",
            outcomes=frozenset({"capacity"}),
        ),
        AlertRule(
            "data_quality_rejection", AlertSeverity.P2,
            "A stale, late, or invalid telemetry item was rejected.",
            component="telemetry", outcomes=frozenset({"rejected"}),
        ),
        AlertRule(
            "hardware_cleanup_degraded", AlertSeverity.P2,
            "A post-terminal hardware lease close reported an ambiguous OS error.",
            component="hardware", operation_prefix="lease.release",
            outcomes=frozenset({"degraded"}),
        ),
        AlertRule(
            "controller_ownership_close_degraded", AlertSeverity.P1,
            "Controller ownership close is ambiguous; the old plane is fail-stopped.",
            component="hardware", operation_prefix="controller.close",
            outcomes=frozenset({"degraded"}),
        ),
    ):
        policy.register(rule)
    return policy


_DURATION_BUCKETS = (0.0001, 0.001, 0.01, 0.1, 1.0, 10.0, 60.0, 300.0)
_SIZE_BUCKETS = (128.0, 1_024.0, 16_384.0, 262_144.0, 1_048_576.0, 16_777_216.0)


def default_metric_specs() -> tuple[MetricSpec, ...]:
    return (
        MetricSpec(
            "tisl_operations_total", MetricKind.COUNTER, "operations",
            "Completed operations by bounded component, operation, and outcome labels.",
            ("component", "operation", "outcome"),
        ),
        MetricSpec(
            "tisl_operation_duration_seconds", MetricKind.HISTOGRAM, "seconds",
            "Operation latency measured with a monotonic clock.",
            ("component", "operation", "outcome"), _DURATION_BUCKETS,
        ),
        MetricSpec(
            "tisl_observations_total", MetricKind.COUNTER, "observations",
            "Structured observations emitted by component, severity, and outcome.",
            ("component", "severity", "outcome"),
        ),
        MetricSpec(
            "tisl_alerts_total", MetricKind.COUNTER, "alerts",
            "Alert-policy matches by rule and severity.", ("rule", "severity"),
        ),
        MetricSpec(
            "tisl_observations_dropped_total", MetricKind.COUNTER, "observations",
            "Observations that could not be retained or exported.", ("reason",),
        ),
        MetricSpec(
            "tisl_alert_records_dropped_total", MetricKind.COUNTER, "alerts",
            "Alert records rejected or evicted at bounded alert capacity.",
        ),
        MetricSpec(
            "tisl_observability_export_queue_depth", MetricKind.GAUGE, "observations",
            "Operational observations waiting in the isolated exporter queue.",
        ),
        MetricSpec(
            "tisl_observability_export_queue_capacity", MetricKind.GAUGE, "observations",
            "Hard capacity of the isolated exporter queue.",
        ),
        MetricSpec(
            "tisl_http_request_bytes", MetricKind.HISTOGRAM, "bytes",
            "HTTP request-body sizes by method and route id.",
            ("method", "route"), _SIZE_BUCKETS,
        ),
        MetricSpec(
            "tisl_http_response_bytes", MetricKind.HISTOGRAM, "bytes",
            "HTTP response sizes by method and route id.",
            ("method", "route"), _SIZE_BUCKETS,
        ),
        MetricSpec(
            "tisl_http_connections_active", MetricKind.GAUGE, "connections",
            "Accepted HTTP connections currently occupying bounded workers.",
        ),
        MetricSpec(
            "tisl_http_connections_rejected_total", MetricKind.COUNTER, "connections",
            "Accepted HTTP connections closed because worker capacity was exhausted.",
        ),
        MetricSpec(
            "tisl_broker_subscribers", MetricKind.GAUGE, "subscribers",
            "Current live stream subscribers.",
        ),
        MetricSpec(
            "tisl_broker_queue_depth", MetricKind.GAUGE, "events",
            "Total queued subscriber events.",
        ),
        MetricSpec(
            "tisl_broker_retained_runs", MetricKind.GAUGE, "runs",
            "Run views retained in memory.",
        ),
        MetricSpec(
            "tisl_broker_retained_points", MetricKind.GAUGE, "points",
            "LivePoints retained by all in-memory run views.",
        ),
        MetricSpec(
            "tisl_broker_evicted_runs_total", MetricKind.COUNTER, "runs",
            "Committed run views evicted by retention policy.",
        ),
        MetricSpec(
            "tisl_broker_dropped_events_total", MetricKind.COUNTER, "events",
            "Subscriber events dropped with an explicit gap notification.", ("reason",),
        ),
        MetricSpec(
            "tisl_runs_active", MetricKind.GAUGE, "runs",
            "Currently executing runs by adapter.", ("adapter",),
        ),
        MetricSpec(
            "tisl_runs_retained", MetricKind.GAUGE, "runs",
            "Run handles retained by RunManager.",
        ),
        MetricSpec(
            "tisl_livepoints_total", MetricKind.COUNTER, "points",
            "Accepted LivePoints by adapter.", ("adapter",),
        ),
        MetricSpec(
            "tisl_sse_connections_active", MetricKind.GAUGE, "connections",
            "Current SSE connections by mode.", ("mode",),
        ),
        MetricSpec(
            "tisl_sse_connections_total", MetricKind.COUNTER, "connections",
            "SSE connection attempts by mode and outcome.", ("mode", "outcome"),
        ),
        MetricSpec(
            "tisl_sse_events_sent_total", MetricKind.COUNTER, "events",
            "SSE events written by stream mode.", ("mode",),
        ),
        MetricSpec(
            "tisl_sse_bytes_sent_total", MetricKind.COUNTER, "bytes",
            "SSE payload bytes written by stream mode.", ("mode",),
        ),
        MetricSpec(
            "tisl_persistence_database_bytes", MetricKind.GAUGE, "bytes",
            "SQLite main database size.",
        ),
        MetricSpec(
            "tisl_persistence_wal_bytes", MetricKind.GAUGE, "bytes",
            "SQLite write-ahead-log size when present.",
        ),
        MetricSpec(
            "tisl_persistence_runs", MetricKind.GAUGE, "runs",
            "Durable run rows.",
        ),
        MetricSpec(
            "tisl_persistence_events", MetricKind.GAUGE, "events",
            "Durable run-event rows.",
        ),
        MetricSpec(
            "tisl_persistence_audit_entries", MetricKind.GAUGE, "entries",
            "Append-only durable safety-audit entries.",
        ),
        MetricSpec(
            "tisl_process_uptime_seconds", MetricKind.GAUGE, "seconds",
            "Observability-hub process uptime.",
        ),
        MetricSpec(
            "tisl_process_rss_bytes", MetricKind.GAUGE, "bytes",
            "Maximum resident set size reported by the host runtime.",
        ),
        MetricSpec(
            "tisl_process_threads", MetricKind.GAUGE, "threads",
            "Current Python thread count.",
        ),
        MetricSpec(
            "tisl_process_cpu_seconds", MetricKind.GAUGE, "seconds",
            "Process CPU time by user/system mode.", ("mode",),
        ),
    )


_CURRENT_CONTEXT: contextvars.ContextVar[ObservationContext | None] = contextvars.ContextVar(
    "tisl_observation_context", default=None,
)


class ObservabilityHub(ObservationSink):
    """One bounded, injectable observation point for a service composition."""

    def __init__(
        self,
        *,
        metrics: MetricsRegistry | None = None,
        alerts: AlertPolicy | None = None,
        max_recent_events: int = DEFAULT_MAX_RECENT_EVENTS,
        export_queue_capacity: int = DEFAULT_EXPORT_QUEUE_CAPACITY,
        log_stream: TextIO | None = None,
        sinks: Sequence[ObservationSink] = (),
        wall_clock: Callable[[], float] = time.time,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        if max_recent_events <= 0:
            raise ValueError("max_recent_events must be positive")
        if type(export_queue_capacity) is not int or export_queue_capacity <= 0:
            raise ValueError("export_queue_capacity must be a positive integer")
        self.metrics = metrics or MetricsRegistry()
        for spec in default_metric_specs():
            self.metrics.register(spec)
        self.alerts = alerts or default_alert_policy()
        self._recent: deque[Observation] = deque(maxlen=max_recent_events)
        self._recent_capacity = max_recent_events
        self._log_stream = log_stream
        self._sinks = tuple(sinks)
        self._wall_clock = wall_clock
        self._monotonic_ns = monotonic_ns
        self._started_ns = monotonic_ns()
        self._lock = threading.RLock()
        self._log_lock = threading.Lock()
        self._export_capacity = export_queue_capacity
        self._export_queue: queue.Queue[Observation | object] | None = None
        self._export_thread: threading.Thread | None = None
        self._export_sentinel = object()
        self._export_condition = threading.Condition()
        self._export_enqueued = 0
        self._export_completed = 0
        self._export_closed = False
        if self._log_stream is not None or self._sinks:
            self._export_queue = queue.Queue(maxsize=export_queue_capacity)
            self._export_thread = threading.Thread(
                target=self._export_loop,
                name="tisl-observation-exporter",
                daemon=True,
            )
            self._export_thread.start()
        self.set_gauge(
            "tisl_observability_export_queue_capacity",
            float(export_queue_capacity),
        )
        self.set_gauge("tisl_observability_export_queue_depth", 0.0)

    @staticmethod
    def root_context() -> ObservationContext:
        return ObservationContext.root()

    @staticmethod
    def current_context() -> ObservationContext | None:
        return _CURRENT_CONTEXT.get()

    @contextlib.contextmanager
    def activate(self, context: ObservationContext) -> Iterator[ObservationContext]:
        token = _CURRENT_CONTEXT.set(context)
        try:
            yield context
        finally:
            _CURRENT_CONTEXT.reset(token)

    @contextlib.contextmanager
    def span(
        self,
        operation: str,
        *,
        component: str,
        context: ObservationContext | None = None,
        attributes: Mapping[str, Any] | None = None,
        record_success: bool = True,
    ) -> Iterator[ObservationContext]:
        parent = context or self.current_context() or self.root_context()
        child = parent.child()
        started = self._monotonic_ns()
        outcome = "ok"
        severity = "info"
        error_type: str | None = None
        token = _CURRENT_CONTEXT.set(child)
        try:
            yield child
        except BaseException as exc:
            outcome = "error"
            severity = "error"
            error_type = type(exc).__name__
            raise
        finally:
            duration_s = max(0.0, (self._monotonic_ns() - started) / 1_000_000_000.0)
            _CURRENT_CONTEXT.reset(token)
            event_attributes = dict(attributes or {})
            if error_type is not None:
                event_attributes["error_type"] = error_type
            if record_success or outcome != "ok":
                self.event(
                    f"{component}.{operation}",
                    component=component,
                    operation=operation,
                    outcome=outcome,
                    severity=severity,
                    context=child,
                    duration_s=duration_s,
                    attributes=event_attributes,
                )
            else:
                labels = {
                    "component": component,
                    "operation": operation,
                    "outcome": outcome,
                }
                self.increment("tisl_operations_total", labels=labels)
                self.observe(
                    "tisl_operation_duration_seconds", duration_s, labels=labels,
                )

    def event(
        self,
        event_name: str,
        *,
        component: str,
        operation: str,
        outcome: str = "ok",
        severity: str = "info",
        context: ObservationContext | None = None,
        duration_s: float | None = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> Observation:
        observation = Observation(
            schema_version=OBSERVATION_SCHEMA,
            event_id=_identifier(16),
            event_name=event_name,
            component=component,
            operation=operation,
            outcome=outcome,
            severity=severity,
            occurred_at_s=float(self._wall_clock()),
            duration_s=duration_s,
            context=context or self.current_context() or self.root_context(),
            attributes=_normalize_attributes(attributes),
        )
        self.emit(observation)
        return observation

    def emit(self, observation: Observation) -> None:
        """Keep failures in optional telemetry from changing control behavior."""

        try:
            observation = _canonicalize_observation(observation)
        except BaseException:
            self._record_drop("invalid_observation")
            return

        try:
            with self._lock:
                self._recent.append(observation)
        except Exception:
            self._record_drop("retention_error")
        try:
            self.metrics.increment(
                "tisl_observations_total",
                labels={
                    "component": observation.component,
                    "severity": observation.severity,
                    "outcome": observation.outcome,
                },
            )
            if observation.duration_s is not None:
                labels = {
                    "component": observation.component,
                    "operation": observation.operation,
                    "outcome": observation.outcome,
                }
                self.metrics.increment("tisl_operations_total", labels=labels)
                self.metrics.observe(
                    "tisl_operation_duration_seconds",
                    observation.duration_s,
                    labels=labels,
                )
        except Exception:
            self._record_drop("metric_contract")
        try:
            triggered = self.alerts.evaluate(observation)
            for alert in triggered:
                self.metrics.increment(
                    "tisl_alerts_total",
                    labels={"rule": alert.rule_id, "severity": alert.severity.value},
                )
            dropped_alerts = self.alerts.take_new_dropped()
            if dropped_alerts:
                self.metrics.increment(
                    "tisl_alert_records_dropped_total", float(dropped_alerts),
                )
        except Exception:
            self._record_drop("alert_error")
        export_queue = self._export_queue
        if export_queue is None:
            return
        with self._export_condition:
            if self._export_closed:
                self._record_drop("exporter_closed")
                return
            try:
                export_queue.put_nowait(observation)
            except queue.Full:
                self._record_drop("export_queue_full")
                return
            self._export_enqueued += 1
            depth = export_queue.qsize()
        self.set_gauge("tisl_observability_export_queue_depth", float(depth))

    def _export_loop(self) -> None:
        """Serialize operational exports away from safety/control call paths."""

        export_queue = self._export_queue
        if export_queue is None:  # defensive: worker is only created with a queue
            return
        while True:
            item = export_queue.get()
            try:
                if item is self._export_sentinel:
                    return
                assert isinstance(item, Observation)
                if self._log_stream is not None:
                    try:
                        encoded = json.dumps(
                            item.to_dict(),
                            sort_keys=True,
                            separators=(",", ":"),
                            ensure_ascii=False,
                            allow_nan=False,
                        )
                        with self._log_lock:
                            self._log_stream.write(encoded + "\n")
                            self._log_stream.flush()
                    except Exception:
                        self._record_drop("log_error")
                for sink in self._sinks:
                    try:
                        sink.emit(item)
                    except Exception:
                        self._record_drop("exporter_error")
            finally:
                export_queue.task_done()
                if item is not self._export_sentinel:
                    with self._export_condition:
                        self._export_completed += 1
                        self._export_condition.notify_all()
                self.set_gauge(
                    "tisl_observability_export_queue_depth",
                    float(export_queue.qsize()),
                )

    def flush(self, *, timeout_s: float = 2.0) -> bool:
        """Wait a bounded time for exports queued before this call."""

        if not math.isfinite(timeout_s) or timeout_s < 0.0:
            raise ValueError("timeout_s must be finite and non-negative")
        if self._export_queue is None:
            return True
        deadline = time.monotonic() + timeout_s
        with self._export_condition:
            target = self._export_enqueued
            while self._export_completed < target:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return False
                self._export_condition.wait(timeout=remaining)
        return True

    def close(self, *, timeout_s: float = 2.0) -> bool:
        """Stop the optional exporter worker without unbounded shutdown waits."""

        if not math.isfinite(timeout_s) or timeout_s < 0.0:
            raise ValueError("timeout_s must be finite and non-negative")
        export_queue = self._export_queue
        worker = self._export_thread
        if export_queue is None or worker is None:
            return True
        started = time.monotonic()
        with self._export_condition:
            already_closed = self._export_closed
            self._export_closed = True
        if already_closed:
            remaining = max(0.0, timeout_s - (time.monotonic() - started))
            worker.join(timeout=remaining)
            return not worker.is_alive()
        flushed = self.flush(timeout_s=timeout_s)
        with self._export_condition:
            try:
                export_queue.put_nowait(self._export_sentinel)
            except queue.Full:
                # A blocked third-party sink may own the single daemon
                # worker.  Never make process shutdown or safety depend on it.
                self._record_drop("exporter_close_queue_full")
                try:
                    discarded = export_queue.get_nowait()
                except queue.Empty:
                    pass
                else:
                    export_queue.task_done()
                    if discarded is not self._export_sentinel:
                        self._export_completed += 1
                        self._export_condition.notify_all()
                try:
                    export_queue.put_nowait(self._export_sentinel)
                except queue.Full:  # pragma: no cover - close is serialized
                    pass
        remaining = max(0.0, timeout_s - (time.monotonic() - started))
        worker.join(timeout=remaining)
        return flushed and not worker.is_alive()

    def increment(
        self, name: str, amount: float = 1.0, *, labels: Mapping[str, str] | None = None,
    ) -> None:
        try:
            self.metrics.increment(name, amount, labels=labels)
        except Exception:
            self._record_drop("metric_contract")

    def set_gauge(
        self, name: str, value: float, *, labels: Mapping[str, str] | None = None,
    ) -> None:
        try:
            self.metrics.set_gauge(name, value, labels=labels)
        except Exception:
            self._record_drop("metric_contract")

    def observe(
        self, name: str, value: float, *, labels: Mapping[str, str] | None = None,
    ) -> None:
        try:
            self.metrics.observe(name, value, labels=labels)
        except Exception:
            self._record_drop("metric_contract")

    def _record_drop(self, reason: str) -> None:
        try:
            self.metrics.increment(
                "tisl_observations_dropped_total", labels={"reason": reason},
            )
        except Exception:
            pass

    def record_http_sizes(
        self, *, method: str, route: str, request_bytes: int, response_bytes: int,
    ) -> None:
        labels = {"method": method, "route": route}
        self.observe("tisl_http_request_bytes", float(max(0, request_bytes)), labels=labels)
        self.observe("tisl_http_response_bytes", float(max(0, response_bytes)), labels=labels)

    def refresh_process_metrics(self) -> None:
        uptime = max(0.0, (self._monotonic_ns() - self._started_ns) / 1_000_000_000.0)
        usage = resource.getrusage(resource.RUSAGE_SELF)
        # macOS reports bytes; Linux reports KiB.  This project targets macOS
        # today, but keep the conversion explicit for portable wheel users.
        rss = float(usage.ru_maxrss)
        if rss < 16_777_216:  # a realistic process is unlikely to use <16 MiB
            rss *= 1_024.0
        self.set_gauge("tisl_process_uptime_seconds", uptime)
        self.set_gauge("tisl_process_rss_bytes", rss)
        self.set_gauge("tisl_process_threads", float(threading.active_count()))
        self.set_gauge(
            "tisl_process_cpu_seconds", float(usage.ru_utime), labels={"mode": "user"},
        )
        self.set_gauge(
            "tisl_process_cpu_seconds", float(usage.ru_stime), labels={"mode": "system"},
        )

    def snapshot(
        self,
        *,
        capacity: Mapping[str, Any] | None = None,
        recent_event_limit: int | None = None,
    ) -> dict[str, Any]:
        if recent_event_limit is not None and (
            type(recent_event_limit) is not int or recent_event_limit <= 0
        ):
            raise ValueError("recent_event_limit must be a positive integer")
        self.refresh_process_metrics()
        with self._lock:
            recent = [event.to_dict() for event in list(self._recent)]
        if recent_event_limit is not None:
            recent = recent[-recent_event_limit:]
        return {
            "schema_version": OBSERVABILITY_SNAPSHOT_SCHEMA,
            "metrics": self.metrics.snapshot(),
            "alerts": self.alerts.snapshot(),
            "recent_events": recent,
            "recent_event_count": len(recent),
            "recent_event_capacity": self._recent_capacity,
            "exporter_count": len(self._sinks),
            "export_queue": {
                "depth": self._export_queue.qsize() if self._export_queue is not None else 0,
                "capacity": self._export_capacity,
                "enqueued": self._export_enqueued,
                "completed": self._export_completed,
                "closed": self._export_closed,
            },
            "capacity": _normalize_attributes(capacity),
        }
