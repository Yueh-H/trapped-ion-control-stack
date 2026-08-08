"""Vendor-neutral observability contracts and the bundled in-process hub.

The control core does not depend on an external telemetry vendor.  Components
emit bounded, typed observations through :class:`ObservabilityHub`; optional
exporters can consume the same snapshots later without changing Pipeline or an
execution adapter.

Scientific LivePoints and the safety audit log deliberately remain separate:
operational telemetry may be sampled or coalesced, while control authorization
and safety evidence must keep their existing fail-closed persistence rules.
"""

from .core import (
    AlertPolicy,
    AlertRecord,
    AlertRule,
    AlertSeverity,
    MetricKind,
    MetricSpec,
    MetricsRegistry,
    Observation,
    ObservationContext,
    ObservationSink,
    ObservabilityHub,
    default_alert_policy,
    default_metric_specs,
)

__all__ = [
    "AlertPolicy",
    "AlertRecord",
    "AlertRule",
    "AlertSeverity",
    "MetricKind",
    "MetricSpec",
    "MetricsRegistry",
    "Observation",
    "ObservationContext",
    "ObservationSink",
    "ObservabilityHub",
    "default_alert_policy",
    "default_metric_specs",
]
