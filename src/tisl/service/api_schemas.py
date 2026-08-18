"""Machine-readable HTTP contracts for the versioned service API.

The router remains the source of truth for paths and methods.  This module
turns that route metadata into standalone JSON Schema 2020-12 documents for
the complete request envelope, success payload, and error payload of every
route.  It deliberately describes the public boundary; runtime/domain
validation continues to live in the typed contracts that own each value.

Keeping the schemas data-only is important: the catalog is safe to serialize,
cache, inspect from another language, and use for client generation without
exposing Python factories or validators.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Protocol

from ..contracts import API_VERSION, AUTOCAL_VALUES_LIMIT_MAX, PARAMETER_WORKSPACE_SCHEMA
from ..contracts.plugin import (
    EXECUTION_ADAPTER_ENTRY_POINT_GROUP,
    PLUGIN_CATALOG_SCHEMA,
    PLUGIN_CONTRACT_VERSION,
)
from ..contracts.run import MAX_RUN_QUBITS


JSON_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
API_SCHEMA_CATALOG_VERSION = f"tisl.api-schema-catalog/{API_VERSION}"
API_CONTRACT_VERSION = API_VERSION

_NON_EMPTY_STRING: dict[str, Any] = {"type": "string", "minLength": 1}
_SHA256: dict[str, Any] = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
_JSON_OBJECT: dict[str, Any] = {"type": "object"}
_JSON_VALUE: dict[str, Any] = {}
_RUN_ID: dict[str, Any] = {
    "type": "string",
    "pattern": (
        "^\\d{8}-\\d{6}-[a-z0-9-]*-"
        "(?:[0-9a-f]{4}|[0-9a-f]{24})$"
    ),
}
_NON_NEGATIVE_INTEGER: dict[str, Any] = {"type": "integer", "minimum": 0}
_POSITIVE_INTEGER: dict[str, Any] = {"type": "integer", "minimum": 1}


def _strict_object(
    properties: dict[str, dict[str, Any]],
    *,
    required: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Return one closed object schema without sharing mutable child nodes."""

    schema: dict[str, Any] = {
        "type": "object",
        "properties": deepcopy(properties),
        "additionalProperties": False,
    }
    names = tuple(properties) if required is None else required
    if names:
        schema["required"] = list(names)
    return schema


def _optional_object(properties: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return _strict_object(properties, required=())


def _bounded_decimal_pattern(maximum: int) -> str:
    """Build a canonical non-negative decimal regex bounded by *maximum*.

    Query strings remain strings in the normalized request envelope.  Encoding
    the signed-int64 ceiling here prevents the catalog from accepting values
    which the HTTP handler necessarily rejects after ``int()`` conversion.
    """

    text = str(maximum)
    alternatives = ["0", rf"[1-9][0-9]{{0,{len(text) - 2}}}"]
    prefix = ""
    for index, character in enumerate(text):
        digit = int(character)
        lower = 1 if index == 0 else 0
        if digit > lower:
            suffix = len(text) - index - 1
            tail = rf"[0-9]{{{suffix}}}" if suffix else ""
            alternatives.append(f"{prefix}[{lower}-{digit - 1}]{tail}")
        prefix += character
    alternatives.append(text)
    return "^(?:" + "|".join(alternatives) + ")$"


_INT64_QUERY = {
    "type": "string",
    "pattern": _bounded_decimal_pattern(9_223_372_036_854_775_807),
}
_PARAMETER_WORKSPACE_REFERENCE: dict[str, Any] = {
    "type": "object",
    "properties": {
        "schema_version": {"const": PARAMETER_WORKSPACE_SCHEMA},
        "revision": {"type": "integer", "minimum": 0},
        "sha256": _SHA256,
    },
    "required": ["schema_version", "revision", "sha256"],
    "additionalProperties": False,
}
_AXIS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "block": _NON_EMPTY_STRING,
        "param": _NON_EMPTY_STRING,
        "start": {"type": "number"},
        "stop": {"type": "number"},
        "points": {"type": "integer", "minimum": 1},
        "explicit_values": {
            "type": "array",
            "minItems": 1,
            "uniqueItems": True,
            "items": {"type": "number"},
        },
    },
    "required": ["block", "param"],
    "additionalProperties": False,
    "oneOf": [
        {
            "required": ["start", "stop", "points"],
            "not": {"required": ["explicit_values"]},
        },
        {
            "required": ["explicit_values"],
            "anyOf": [
                {
                    "not": {
                        "anyOf": [
                            {"required": ["start"]},
                            {"required": ["stop"]},
                            {"required": ["points"]},
                        ]
                    }
                },
                {"required": ["start", "stop", "points"]},
            ],
        },
    ],
}


# These constraints mirror the public typed contracts.  They are intentionally
# conservative where the runtime accepts lane/plugin-owned extension data.
_BODY_FIELDS: dict[str, dict[str, Any]] = {
    "expected_revision": {"type": "integer", "minimum": 0},
    "expected_sha256": _SHA256,
    "values": {
        "type": "object",
        "propertyNames": {
            "pattern": "^[a-z][a-z0-9_-]*(?:\\.[a-z][a-z0-9_-]*)+$"
        },
    },
    "selection": {
        "type": "object",
        "propertyNames": {
            "pattern": "^[a-z][a-z0-9_-]*(?:\\.[a-z][a-z0-9_-]*)+$"
        },
    },
    "args": {"type": "array"},
    "kwargs": {"type": "object"},
    "profile_id": _NON_EMPTY_STRING,
    "parameters": {"type": "object"},
    "plan_sha256": _SHA256,
    "dry_run": {"type": "boolean"},
    "qasm": _NON_EMPTY_STRING,
    "profile": {"oneOf": [_NON_EMPTY_STRING, {"type": "object"}]},
    "overrides": {
        "type": "object",
        "additionalProperties": {"type": "number"},
    },
    "sequence": {"type": "object"},
    "passes": {
        "type": "array",
        "items": _NON_EMPTY_STRING,
        "uniqueItems": True,
    },
    "seed": {
        "oneOf": [
            {"type": "integer", "minimum": 0},
            {"type": "null"},
        ]
    },
    "optimizer_id": _NON_EMPTY_STRING,
    "recipe_id": _NON_EMPTY_STRING,
    "run_id": _NON_EMPTY_STRING,
    "candidate_id": _NON_EMPTY_STRING,
    "target": _NON_EMPTY_STRING,
    "qubit": {"type": "integer", "minimum": 0},
    "pair": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "integer", "minimum": 0}},
    "view": {"type": "string", "enum": ["staged", "baseline"]},
    "graph": {"type": "string", "pattern": "^[a-z][a-z0-9_-]*$"},
    "force": {"type": "boolean"},
    "budget_runs": {"type": "integer", "minimum": 1},
    "adapter": _NON_EMPTY_STRING,
    "axes": {"type": "array", "items": _AXIS},
    "shots": {"type": "integer", "minimum": 1},
    "analysis": _NON_EMPTY_STRING,
    "label": _NON_EMPTY_STRING,
    "qubits": {
        "type": "array",
        "minItems": 1,
        "maxItems": MAX_RUN_QUBITS,
        "uniqueItems": True,
        "items": {"type": "integer", "minimum": 0},
    },
    "extras": {"type": "object"},
    "approval_id": {
        "type": "string", "minLength": 1, "maxLength": 512,
        "pattern": r"^\S(?:[^\x00-\x1f\x7f]*\S)?$",
    },
    "idempotency_key": {
        "type": "string", "minLength": 1, "maxLength": 200,
        "pattern": r"^\S(?:[^\x00-\x1f\x7f]*\S)?$",
    },
    "reason": _NON_EMPTY_STRING,
    "parameter_workspace": _PARAMETER_WORKSPACE_REFERENCE,
}


_REQUIRED_BODY_FIELDS: dict[str, tuple[str, ...]] = {
    "replace_parameter_workspace": (
        "expected_revision", "expected_sha256", "values", "selection",
    ),
    "patch_parameter_workspace": ("expected_revision", "expected_sha256"),
    "compile_automation_plan": ("profile_id",),
    "execute_automation_plan": ("profile_id", "plan_sha256"),
    "compile_program": ("qasm",),
    "compile_sequence": ("sequence",),
    "optimize_program": ("qasm",),
    "optimize_control": ("optimizer_id",),
    "preview_autocalibration": ("recipe_id", "run_id"),
    "plan_autocalibration": ("target",),
    "submit_run": ("axes",),
    "prepare_hardware_run": ("axes",),
    "start_hardware_run": ("plan_sha256", "approval_id", "idempotency_key"),
    "software_inhibit": ("reason",),
}


_WORKSPACE_AWARE_HANDLERS = frozenset({
    "compile_automation_plan",
    "execute_automation_plan",
    "compile_program",
    "compile_sequence",
    "optimize_program",
    "optimize_control",
    "preview_autocalibration",
    "submit_run",
    "prepare_hardware_run",
})


_QUERY_FIELDS: dict[str, dict[str, dict[str, Any]]] = {
    "observability": {
        "recent_limit": {
            "type": "string",
            "pattern": "^(?:[1-9]|[1-9][0-9]|[1-4][0-9]{2}|5(?:0[0-9]|1[0-2]))$",
        },
    },
    "list_runs": {
        "offset": _INT64_QUERY,
        "limit": {"type": "string", "pattern": "^(?:[1-9][0-9]{0,3}|10000)$"},
    },
    "run_events": {
        "after_sequence": _INT64_QUERY,
        "limit": {"type": "string", "pattern": "^(?:[1-9][0-9]{0,3}|10000)$"},
    },
    "autocalibration_status": {
        "view": {"type": "string", "enum": ["staged", "baseline"]},
        "qubit": {"type": "string", "pattern": "^[0-9]+$"},
        "pair": {"type": "string", "pattern": "^[0-9]+,[0-9]+$"},
        "target": {"type": "string", "pattern": "^[a-z][a-z0-9_]*$"},
        "graph": {"type": "string", "pattern": "^[a-z][a-z0-9_-]*$"},
    },
    "autocalibration_values": {
        "key": {"type": "string", "minLength": 1},
        "view": {"type": "string", "enum": ["staged", "baseline"]},
        "history": {"type": "string", "enum": ["0", "1", "true", "false"]},
        "limit": {"type": "string", "pattern": "^(?:[1-9][0-9]{0,2}|1000)$"},
    },
}


_RESPONSE_FIELDS: dict[str, dict[str, Any]] = {
    "api_version": _NON_EMPTY_STRING,
    "prefix": {"type": "string", "pattern": "^/api/v[0-9]+$"},
    "route_count": {"type": "integer", "minimum": 1},
    "routes": {"type": "array"},
    "schemas": {"type": "object"},
    "schema_catalog": {"type": "object"},
    "status": _NON_EMPTY_STRING,
    "schema_version": _NON_EMPTY_STRING,
    "revision": {"type": "integer", "minimum": 0},
    "values": {"type": "object"},
    "selection": {"type": "object"},
    "sha256": _SHA256,
    "backend_id": _NON_EMPTY_STRING,
    "max_claim_level": _NON_EMPTY_STRING,
    "synthetic": {"type": "boolean"},
    "contract_version": _NON_EMPTY_STRING,
    "entry_point_group": _NON_EMPTY_STRING,
    "plugins": {"type": "array"},
    "device_id": _NON_EMPTY_STRING,
    "profile_id": _NON_EMPTY_STRING,
    "profile": {"type": "object"},
    "devices": {"type": "array"},
    "aliases": {"type": "object"},
    "simulated": {"type": "boolean"},
    "reference": {"type": "boolean"},
    "vendor_certified": {"type": "boolean"},
    "canonical_name": _NON_EMPTY_STRING,
    "spec": {"type": "object"},
    "value": {},
    "block_id": _NON_EMPTY_STRING,
    "method": _NON_EMPTY_STRING,
    "steps": {"type": "array"},
    "plan": {"type": "object"},
    "executed": {"type": "boolean"},
    "pulses": {"type": "integer", "minimum": 0},
    "duration_us": {"type": "number"},
    "addresses": {"type": "array", "items": {"type": "string"}},
    "timing": {"type": "array", "items": {"type": "object"}},
    "blocks": {"type": "array", "items": {"type": "object"}},
    "plan_sha256": _SHA256,
    "claim_level": _NON_EMPTY_STRING,
    "trace": {"type": "array"},
    "does_not_prove": {"type": "array", "items": {"type": "string"}},
    "optimizer_id": _NON_EMPTY_STRING,
    "recipe_id": _NON_EMPTY_STRING,
    "candidate_id": _NON_EMPTY_STRING,
    "provenance": {"type": "object"},
    "graph_id": _NON_EMPTY_STRING,
    "graph_sha256": _SHA256,
    "view": {"type": "string", "enum": ["staged", "baseline"]},
    "summary": {"type": "object", "additionalProperties": {"type": "integer", "minimum": 0}},
    "instances": {"type": "array", "items": {"type": "object"}},
    "key": _NON_EMPTY_STRING,
    "history": {"type": "boolean"},
    "limit": {"type": "integer", "minimum": 1, "maximum": AUTOCAL_VALUES_LIMIT_MAX},
    "records": {"type": "array", "items": {"type": "object"}},
    "target": _NON_EMPTY_STRING,
    "planned": {"type": "array", "items": {"type": "object"}},
    "id": _NON_EMPTY_STRING,
    "run_id": _RUN_ID,
    "sequence": {"type": "integer", "minimum": 1},
    "cancelled": {"type": "boolean"},
    "adapter": _NON_EMPTY_STRING,
    "done": {"type": "boolean"},
    "software_inhibit": {"type": "object"},
    "durable_latched": {"type": "boolean"},
    "valid": {"type": "boolean"},
    "verified": {"type": "boolean"},
    "reachable": {"type": "boolean"},
    "degraded": {"type": "boolean"},
    "kind": _NON_EMPTY_STRING,
}


def _array(*, required_item_fields: tuple[str, ...] = ()) -> dict[str, Any]:
    item: dict[str, Any] = {
        "type": "object",
        "properties": {
            name: deepcopy(_RESPONSE_FIELDS[name])
            for name in required_item_fields
        },
    }
    if required_item_fields:
        item["required"] = list(required_item_fields)
    return {"type": "array", "items": item}


def _object(*required: str) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            name: deepcopy(_RESPONSE_FIELDS[name]) for name in required
        },
    }
    if required:
        schema["required"] = list(required)
    return schema


_PARAMETER_WORKSPACE_RESPONSE: dict[str, Any] = {
    "type": "object",
    "properties": {
        "schema_version": {"const": PARAMETER_WORKSPACE_SCHEMA},
        "revision": {"type": "integer", "minimum": 0},
        "values": {"type": "object"},
        "selection": {"type": "object"},
        "sha256": deepcopy(_SHA256),
    },
    "required": ["schema_version", "revision", "values", "selection", "sha256"],
    "additionalProperties": False,
}

_STRING_ARRAY = {"type": "array", "items": deepcopy(_NON_EMPTY_STRING)}
_INTEGER_ARRAY = {"type": "array", "items": {"type": "integer", "minimum": 0}}
_NUMBER_ARRAY = {"type": "array", "items": {"type": "number"}}
_NULLABLE_STRING = {"oneOf": [{"type": "string"}, {"type": "null"}]}
_NULLABLE_NUMBER = {"oneOf": [{"type": "number"}, {"type": "null"}]}
_NULLABLE_OBJECT = {"oneOf": [{"type": "object"}, {"type": "null"}]}

_CONTRACT_REFERENCE = _strict_object({
    "$ref": {
        "type": "string",
        "pattern": "^urn:tisl:api:[^:]+:[^:]+:[^:]+:(?:request|response|error):[^:]+$",
    },
})
_ROUTE_CONTRACTS = _strict_object({
    "request": _CONTRACT_REFERENCE,
    "response": _CONTRACT_REFERENCE,
    "error": _CONTRACT_REFERENCE,
})
_ROUTE_DESCRIPTOR = _strict_object({
    "method": {"enum": ["GET", "POST", "PUT", "PATCH"]},
    "path": {"type": "string", "pattern": "^/"},
    "summary": deepcopy(_NON_EMPTY_STRING),
    "media": {"enum": ["application/json", "text/event-stream"]},
    "params": _STRING_ARRAY,
    "request_fields": _STRING_ARRAY,
    "effect": {
        "enum": [
            "read", "compute", "configuration", "synthetic_execution",
            "run_control", "physical_control",
        ],
    },
    "required_role": _NULLABLE_STRING,
    "role_policy": {
        "enum": ["public", "required", "required_for_hardware_run"],
    },
    "idempotency": {
        "enum": [
            "not_applicable", "content_addressed", "compare_and_set",
            "required", "latched", "best_effort", "none",
        ],
    },
    "safety_class": {
        "enum": [
            "read_only", "no_device_io", "synthetic_only",
            "conditional_physical_control", "physical_control", "disabled",
        ],
    },
    "contracts": _ROUTE_CONTRACTS,
})

_HEALTH_CAPACITY = _strict_object({
    "max_run_views": deepcopy(_POSITIVE_INTEGER),
    "max_points_per_run": deepcopy(_POSITIVE_INTEGER),
    "subscriber_queue": deepcopy(_POSITIVE_INTEGER),
    "max_subscribers": deepcopy(_POSITIVE_INTEGER),
    "replay_events_per_run": deepcopy(_POSITIVE_INTEGER),
})
_HEALTH_RESPONSE = _strict_object({
    "status": {"const": "ok"},
    "routes": deepcopy(_POSITIVE_INTEGER),
    "runs": deepcopy(_NON_NEGATIVE_INTEGER),
    "pending_run_views": deepcopy(_NON_NEGATIVE_INTEGER),
    "current": _NULLABLE_STRING,
    "subscribers": deepcopy(_NON_NEGATIVE_INTEGER),
    "rejected_stale": deepcopy(_NON_NEGATIVE_INTEGER),
    "rejected_after_commit": deepcopy(_NON_NEGATIVE_INTEGER),
    "retained_points": deepcopy(_NON_NEGATIVE_INTEGER),
    "total_points": deepcopy(_NON_NEGATIVE_INTEGER),
    "dropped_points": deepcopy(_NON_NEGATIVE_INTEGER),
    "subscriber_queue_depth": deepcopy(_NON_NEGATIVE_INTEGER),
    "subscriber_dropped_events": deepcopy(_NON_NEGATIVE_INTEGER),
    "evicted_runs": deepcopy(_NON_NEGATIVE_INTEGER),
    "capacity": _HEALTH_CAPACITY,
})

_LANE_ITEM = _strict_object({
    "backend_id": deepcopy(_NON_EMPTY_STRING),
    "max_claim_level": deepcopy(_NON_EMPTY_STRING),
    "synthetic": {"type": "boolean"},
    "requires_human_approval": {"type": "boolean"},
    "submission_path": {"type": "string", "pattern": "^/api/v[0-9]+/"},
    "summary": deepcopy(_NON_EMPTY_STRING),
    "extra_limits": _STRING_ARRAY,
    "accepted_program_kinds": _STRING_ARRAY,
    "min_dimensions": deepcopy(_NON_NEGATIVE_INTEGER),
    "max_dimensions": {
        "oneOf": [deepcopy(_NON_NEGATIVE_INTEGER), {"type": "null"}],
    },
    "supports_explicit_axes": {"type": "boolean"},
})

_TIMING_ROW = _strict_object({
    "index": deepcopy(_NON_NEGATIVE_INTEGER),
    "address_prefix": deepcopy(_NON_EMPTY_STRING),
    "origin_kind": {"type": "string"},
    "origin_index": deepcopy(_NON_NEGATIVE_INTEGER),
    "block_id": {"type": "string"},
    "qubits": deepcopy(_INTEGER_ARRAY),
    "channel": deepcopy(_NON_EMPTY_STRING),
    "start_us": {"type": "number", "minimum": 0},
    "duration_us": {"type": "number", "minimum": 0},
    "freq_mhz": {"type": "number"},
    "amplitude": {"type": "number"},
    "phase_turns": {"type": "number"},
    "pm_freq_mhz": {"type": "number"},
    "pm_depth": {"type": "number"},
    "detuning_mhz": {"type": "number"},
    "envelope": deepcopy(_NON_EMPTY_STRING),
})

_COMPILED_BASE_PROPERTIES: dict[str, dict[str, Any]] = {
    "device_id": deepcopy(_NON_EMPTY_STRING),
    "modality": deepcopy(_NON_EMPTY_STRING),
    "n_qubits": deepcopy(_POSITIVE_INTEGER),
    "native_ops": deepcopy(_NON_NEGATIVE_INTEGER),
    "op_counts": {"type": "object", "additionalProperties": _NON_NEGATIVE_INTEGER},
    "pulses": deepcopy(_NON_NEGATIVE_INTEGER),
    "duration_us": {"type": "number", "minimum": 0},
    "channels": _STRING_ARRAY,
    "readout_qubits": deepcopy(_INTEGER_ARRAY),
    "two_qubit_pairs": {
        "type": "array",
        "items": {
            "type": "array", "minItems": 2, "maxItems": 2,
            "items": {"type": "integer", "minimum": 0},
        },
    },
    "notes": _STRING_ARRAY,
    "addresses": _STRING_ARRAY,
    "addresses_total": deepcopy(_NON_NEGATIVE_INTEGER),
    "addresses_truncated": deepcopy(_NON_NEGATIVE_INTEGER),
    "sweepable_fields": _STRING_ARRAY,
    "timing": {"type": "array", "items": _TIMING_ROW},
    "gate_groups": _STRING_ARRAY,
    "globals": {"type": "object", "additionalProperties": {"type": "number"}},
    "qubit_params": {"type": "object", "additionalProperties": {"type": "object"}},
    "schedule": {"type": "object"},
}

_METRIC_SNAPSHOT = _strict_object({
    "operations": deepcopy(_NON_NEGATIVE_INTEGER),
    "pulses": deepcopy(_NON_NEGATIVE_INTEGER),
    "duration_us": {"type": "number", "minimum": 0},
    "compile_latency_ms": {"type": "number", "minimum": 0},
    "simulate_latency_ms": {"type": "number", "minimum": 0},
})
_OPTIMIZATION_TRACE = _strict_object({
    "pass_id": deepcopy(_NON_EMPTY_STRING),
    "before_operations": deepcopy(_NON_NEGATIVE_INTEGER),
    "after_operations": deepcopy(_NON_NEGATIVE_INTEGER),
    "changed": {"type": "boolean"},
    "fidelity": {"type": "number", "minimum": 0, "maximum": 1},
})
_CONTROL_OBJECTIVE = _strict_object({
    "name": deepcopy(_NON_EMPTY_STRING),
    "direction": {"enum": ["maximize", "minimize"]},
    "before": {"type": "number"},
    "after": {"type": "number"},
    "improvement": {"type": "number"},
})

_EVIDENCE_SCHEMA = _strict_object(
    {
        "run_id": deepcopy(_RUN_ID),
        "claim_level": deepcopy(_NON_EMPTY_STRING),
        "lane": {"type": "object"},
        "provenance": {"type": "object"},
        "terminal_state": deepcopy(_NON_EMPTY_STRING),
        "does_not_prove": {"type": "array", "minItems": 1, "items": _NON_EMPTY_STRING},
        "acceptance": _NULLABLE_OBJECT,
        "raw_data": _NULLABLE_OBJECT,
        "artifacts": {"type": "array", "items": {"type": "object"}},
        "synthetic": {"type": "boolean"},
        "metrics": {"type": "object", "additionalProperties": {"type": "number"}},
        "schema": deepcopy(_NON_EMPTY_STRING),
        "hardware_claim_eligible": {"type": "boolean"},
        "traceable": {"type": "boolean"},
        "missing_links": _STRING_ARRAY,
    }
)
_RUN_RESPONSE = _strict_object(
    {
        "run_id": deepcopy(_RUN_ID),
        "profile_id": deepcopy(_NON_EMPTY_STRING),
        "adapter": deepcopy(_NON_EMPTY_STRING),
        "total_points": deepcopy(_POSITIVE_INTEGER),
        "done": {"type": "boolean"},
        "durable_finalized": {"type": "boolean"},
        "unsafe": {"type": "boolean"},
        "request_id": deepcopy(_NON_EMPTY_STRING),
        "trace_id": deepcopy(_NON_EMPTY_STRING),
        "unsafe_reason": deepcopy(_NON_EMPTY_STRING),
        "cleanup_warning": deepcopy(_NON_EMPTY_STRING),
        "terminal_evidence_sha256": deepcopy(_SHA256),
        "control_request_sha256": deepcopy(_SHA256),
        "control_plan_sha256": deepcopy(_SHA256),
        "terminal_snapshot_staged": {"type": "boolean"},
        "terminal_audit_complete": {"type": "boolean"},
        "hardware_cleanup_complete": {"type": "boolean"},
        "terminal_state": deepcopy(_NON_EMPTY_STRING),
        "completed_points": deepcopy(_NON_NEGATIVE_INTEGER),
        "is_partial": {"type": "boolean"},
        "fit": {"type": "object", "additionalProperties": {"type": "number"}},
        "evidence": _EVIDENCE_SCHEMA,
        "error": deepcopy(_NON_EMPTY_STRING),
    },
    required=(
        "run_id", "profile_id", "adapter", "total_points", "done",
        "durable_finalized", "unsafe",
    ),
)

_DURABLE_EVENT = _strict_object({
    "sequence": deepcopy(_POSITIVE_INTEGER),
    "event_type": deepcopy(_NON_EMPTY_STRING),
    "payload": {"type": "object"},
    "occurred_at_s": {"type": "number", "minimum": 0},
})

_SSE_EVENT_DATA = {
    "oneOf": [
        {
            "type": "object",
            "properties": {
                "type": {
                    "enum": ["snapshot", "point", "lifecycle", "terminal"],
                },
                "run_id": deepcopy(_RUN_ID),
                "seq": deepcopy(_POSITIVE_INTEGER),
            },
            "required": ["type", "run_id"],
            "additionalProperties": True,
        },
        _strict_object(
            {
                "type": {"const": "gap"},
                "reason": {"const": "subscriber_queue_overflow"},
                "dropped_events": deepcopy(_POSITIVE_INTEGER),
                "resume_required": {"const": True},
            },
            required=("type", "reason", "dropped_events", "resume_required"),
        ),
    ],
}
_SSE_RESPONSE = {
    "type": "string",
    "contentMediaType": "text/event-stream",
    "pattern": (
        r"^(?:(?:: keepalive\n\n)|"
        r"(?:event: [^\r\n]+\ndata: \{[^\r\n]*\}\n\n))*$"
    ),
    "x-tisl-sse": {
        "framing": "event: <type>\\ndata: <JSON object>\\n\\n",
        "keepalive": ": keepalive\\n\\n",
        "event_data_schema": _SSE_EVENT_DATA,
        "terminal_event_type": "terminal",
    },
}

_PROFILE_DESCRIPTION_PROPERTIES: dict[str, dict[str, Any]] = {
    "device_id": deepcopy(_NON_EMPTY_STRING),
    "modality": deepcopy(_NON_EMPTY_STRING),
    "addressing": deepcopy(_NON_EMPTY_STRING),
    "laser_free_scope": deepcopy(_NON_EMPTY_STRING),
    "n_qubits": deepcopy(_POSITIVE_INTEGER),
    "channels": {"type": "array", "items": {"type": "object"}},
    "globals": {"type": "object", "additionalProperties": {"type": "number"}},
    "notes": _STRING_ARRAY,
    "sha256": deepcopy(_SHA256),
    "builtin": {"type": "boolean"},
}
_DEVICE_PROFILE_DOCUMENT = _strict_object({
    "device_id": deepcopy(_NON_EMPTY_STRING),
    "modality": deepcopy(_NON_EMPTY_STRING),
    "addressing": deepcopy(_NON_EMPTY_STRING),
    "laser_free_scope": deepcopy(_NON_EMPTY_STRING),
    "channels": {"type": "array", "items": {"type": "object"}},
    "qubits": {"type": "array", "items": {"type": "object"}},
    "globals": {"type": "object", "additionalProperties": {"type": "number"}},
    "notes": _STRING_ARRAY,
})
_AUTOMATION_PROFILE_DOCUMENT = _strict_object({
    "schema_version": deepcopy(_NON_EMPTY_STRING),
    "profile_id": deepcopy(_NON_EMPTY_STRING),
    "label": deepcopy(_NON_EMPTY_STRING),
    "description": deepcopy(_NON_EMPTY_STRING),
    "parameters": {"type": "array", "items": {"type": "object"}},
    "steps": {"type": "array", "items": {"type": "object"}},
    "notes": _STRING_ARRAY,
    "sha256": deepcopy(_SHA256),
})
_SCAN_DOCUMENT = _strict_object(
    {
        "id": deepcopy(_NON_EMPTY_STRING),
        "title": deepcopy(_NON_EMPTY_STRING),
        "category": deepcopy(_NON_EMPTY_STRING),
        "tags": _STRING_ARRAY,
        "note": deepcopy(_NON_EMPTY_STRING),
        "adapter": deepcopy(_NON_EMPTY_STRING),
        "analysis": deepcopy(_NON_EMPTY_STRING),
        "shots": deepcopy(_POSITIVE_INTEGER),
        "seed": deepcopy(_NON_NEGATIVE_INTEGER),
        "profile": {"oneOf": [_NON_EMPTY_STRING, {"type": "object"}]},
        "qubits": deepcopy(_INTEGER_ARRAY),
        "extras": {"type": "object"},
        "qasm": deepcopy(_NON_EMPTY_STRING),
        "sequence": {"type": "object"},
        "axes": {"type": "array", "items": _AXIS},
        "origin": deepcopy(_NON_EMPTY_STRING),
    },
    required=(
        "id", "title", "category", "tags", "note", "adapter", "analysis",
        "shots", "seed", "axes", "origin",
    ),
)
_SOFTWARE_INHIBIT_RESPONSE = _strict_object(
    {
        "software_inhibit": _NULLABLE_OBJECT,
        "volatile_inhibit": _NULLABLE_OBJECT,
        "durable_latched": {"type": "boolean"},
        "persistence_error": _NULLABLE_STRING,
        "adapter_reports": {"type": "array", "items": {"type": "object"}},
        "is_physical_interlock": {"const": False},
        "physical_interlock_required": {"const": True},
        "audit_error": deepcopy(_NON_EMPTY_STRING),
    },
    required=(
        "software_inhibit", "volatile_inhibit", "durable_latched",
        "persistence_error", "adapter_reports", "is_physical_interlock",
        "physical_interlock_required",
    ),
)


# Top-level response shapes are explicit so adding a handler without a public
# response contract fails at import/descriptor construction time.  Domain
# details remain in their owning registries and versioned result contracts.
_RESPONSE_SHAPES: dict[str, dict[str, Any]] = {
    "api_descriptor": _strict_object({
        "api_version": {"const": API_VERSION},
        "prefix": {"const": f"/api/{API_VERSION}"},
        "route_count": deepcopy(_POSITIVE_INTEGER),
        "api_route_count": deepcopy(_POSITIVE_INTEGER),
        "limits": _strict_object({
            "request_body_bytes": deepcopy(_POSITIVE_INTEGER),
        }),
        "routes": {"type": "array", "items": _ROUTE_DESCRIPTOR},
        "schema_catalog": {"type": "object"},
        "schemas": {"type": "object"},
        "notes": _STRING_ARRAY,
    }),
    "health": _HEALTH_RESPONSE,
    "observability": _strict_object({
        "schema_version": deepcopy(_NON_EMPTY_STRING),
        "metrics": {"type": "object"},
        "alerts": {"type": "object"},
        "recent_events": {"type": "array", "items": {"type": "object"}},
        "recent_event_count": deepcopy(_NON_NEGATIVE_INTEGER),
        "recent_event_capacity": deepcopy(_POSITIVE_INTEGER),
        "exporter_count": deepcopy(_NON_NEGATIVE_INTEGER),
        "export_queue": {"type": "object"},
        "capacity": {"type": "object"},
    }),
    "parameter_workspace": _PARAMETER_WORKSPACE_RESPONSE,
    "replace_parameter_workspace": _PARAMETER_WORKSPACE_RESPONSE,
    "patch_parameter_workspace": _PARAMETER_WORKSPACE_RESPONSE,
    "lanes": {"type": "array", "items": _LANE_ITEM},
    "plugins": {
        "type": "object",
        "properties": {
            "schema_version": {"const": PLUGIN_CATALOG_SCHEMA},
            "contract_version": {"const": PLUGIN_CONTRACT_VERSION},
            "entry_point_group": {"const": EXECUTION_ADAPTER_ENTRY_POINT_GROUP},
            "plugins": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "plugin_id": deepcopy(_NON_EMPTY_STRING),
                        "plugin_kind": deepcopy(_NON_EMPTY_STRING),
                        "contract_version": {"const": PLUGIN_CONTRACT_VERSION},
                        "implementation_version": deepcopy(_NON_EMPTY_STRING),
                        "config_schema": {"type": "object"},
                        "capabilities": {"type": "object"},
                        "limits": {"type": "object"},
                    },
                    "required": [
                        "plugin_id", "plugin_kind", "contract_version",
                        "implementation_version", "config_schema", "capabilities", "limits",
                    ],
                },
            },
        },
        "required": ["schema_version", "contract_version", "entry_point_group", "plugins"],
    },
    "profiles": _array(required_item_fields=("device_id", "sha256")),
    "profile": _object("device_id", "sha256", "profile"),
    "devices": _object("devices", "aliases", "simulated", "reference", "vendor_certified"),
    "device": _object("canonical_name", "spec", "simulated", "reference"),
    "call_device": _object("value", "simulated", "reference"),
    "automation_blocks": _array(required_item_fields=("block_id", "device_id", "method")),
    "automation_profiles": _array(required_item_fields=("profile_id", "schema_version")),
    "automation_profile": _object("profile_id", "schema_version", "steps"),
    "compile_automation_plan": _object("profile", "plan", "executed"),
    "execute_automation_plan": _object(
        "plan_sha256", "status", "claim_level", "synthetic", "trace", "does_not_prove"
    ),
    "compile_program": _strict_object({
        **_COMPILED_BASE_PROPERTIES,
        "abstract_circuit": {"type": "object"},
        "primitive_circuit": {"type": "object"},
    }),
    "blocks": _array(required_item_fields=("block_id",)),
    "compile_sequence": _strict_object({
        **_COMPILED_BASE_PROPERTIES,
        "sequence": {"type": "object"},
        "blocks": {"type": "array", "items": {"type": "object"}},
        "block_catalog": {"type": "array", "items": {"type": "object"}},
    }),
    "optimize_program": _strict_object({
        "schema_version": deepcopy(_NON_EMPTY_STRING),
        "seed": deepcopy(_NON_NEGATIVE_INTEGER),
        "profile_id": deepcopy(_NON_EMPTY_STRING),
        "profile_hash": deepcopy(_SHA256),
        "simulation_model": deepcopy(_NON_EMPTY_STRING),
        "before": _METRIC_SNAPSHOT,
        "after": _METRIC_SNAPSHOT,
        "trace": {"type": "array", "items": _OPTIMIZATION_TRACE},
        "fidelity": {"type": "number", "minimum": 0, "maximum": 1},
        "optimize_latency_ms": {"type": "number", "minimum": 0},
        "readout_qubits": deepcopy(_INTEGER_ARRAY),
        "before_probabilities": deepcopy(_NUMBER_ARRAY),
        "after_probabilities": deepcopy(_NUMBER_ARRAY),
        "does_not_prove": {
            "type": "array", "minItems": 1, "items": deepcopy(_NON_EMPTY_STRING),
        },
    }),
    "control_optimizers": _array(required_item_fields=("optimizer_id",)),
    "optimize_control": _strict_object({
        "schema_version": deepcopy(_NON_EMPTY_STRING),
        "optimizer_id": deepcopy(_NON_EMPTY_STRING),
        "profile_id": deepcopy(_NON_EMPTY_STRING),
        "profile_hash": deepcopy(_SHA256),
        "simulation_model": deepcopy(_NON_EMPTY_STRING),
        "objective": _CONTROL_OBJECTIVE,
        "initial_parameters": {"type": "object"},
        "best_parameters": {"type": "object"},
        "trace": {"type": "array", "items": {"type": "object"}},
        "curves": {"type": "object", "additionalProperties": {"type": "array"}},
        "metrics": {"type": "object", "additionalProperties": {"type": "number"}},
        "scan_bindings": {"type": "array", "items": {"type": "object"}},
        "does_not_prove": {
            "type": "array", "minItems": 1, "items": deepcopy(_NON_EMPTY_STRING),
        },
    }),
    "scans": {"type": "array", "items": _SCAN_DOCUMENT},
    "scan": _SCAN_DOCUMENT,
    "autocalibration_recipes": _array(required_item_fields=("recipe_id", "schema_version")),
    "autocalibration_graph": _object("schema_version"),
    "autocalibration_status": _object("schema_version", "graph_id", "graph_sha256", "view", "summary", "instances"),
    "autocalibration_values": _object("schema_version", "key", "view", "history", "limit", "records"),
    "plan_autocalibration": _object("schema_version", "target", "view", "graph_id", "graph_sha256", "planned"),
    "preview_autocalibration": _object("schema_version", "recipe_id", "provenance"),
    # The endpoint is deliberately disabled; no JSON instance can be a success.
    "commit_autocalibration": {"not": {}},
    "list_runs": {"type": "array", "items": _RUN_RESPONSE},
    "submit_run": _strict_object({
        "run_id": deepcopy(_RUN_ID),
        "request_id": deepcopy(_NON_EMPTY_STRING),
        "trace_id": deepcopy(_NON_EMPTY_STRING),
    }),
    "get_run": _RUN_RESPONSE,
    "run_events": {"type": "array", "items": _DURABLE_EVENT},
    "terminate_run": _strict_object({
        "cancelled": {"const": True},
        "run_id": deepcopy(_RUN_ID),
    }),
    "stream_run": _SSE_RESPONSE,
    "stream_follow": _SSE_RESPONSE,
    "maintenance_control_store_status": {
        "type": "object",
        "properties": {
            "valid": {"type": "boolean"},
            "verified": {"type": "boolean"},
            "reachable": {"type": "boolean"},
            "degraded": {"type": "boolean"},
            "kind": deepcopy(_NON_EMPTY_STRING),
            "schema_version": {
                "oneOf": [{"type": "integer"}, {"type": "null"}],
            },
        },
        "required": [
            "valid", "verified", "reachable", "degraded", "kind", "schema_version",
        ],
    },
    "hardware_status": _strict_object({
        "software_inhibit": {"type": "object"},
        "volatile_inhibit": _NULLABLE_OBJECT,
        "persistence_error": _NULLABLE_STRING,
        "durable_inhibit_failure": {"type": "boolean"},
        "audit_integrity_failure": {"type": "boolean"},
        "lease_release_degraded": {"type": "boolean"},
        "settlement_metadata_failure": {"type": "boolean"},
        "restart_recovery_required": {"type": "boolean"},
        "open_run_leases": deepcopy(_NON_NEGATIVE_INTEGER),
        "active_hardware_runs": {"type": "array", "items": {"type": "object"}},
        "audit": {"type": "object"},
        "audit_error": _NULLABLE_STRING,
        "degraded": {"type": "boolean"},
        "approval_provider_configured": {"type": "boolean"},
        "authentication": {"type": "object"},
        "is_physical_interlock": {"const": False},
        "physical_output_authorized_by_status": {"const": False},
        "bringup_gate": deepcopy(_NON_EMPTY_STRING),
    }),
    "prepare_hardware_run": _strict_object({
        "schema": deepcopy(_NON_EMPTY_STRING),
        "adapter": deepcopy(_NON_EMPTY_STRING),
        "plugin_identity": _NULLABLE_OBJECT,
        "config": {"type": "object"},
        "config_sha256": deepcopy(_SHA256),
        "resources": _STRING_ARRAY,
        "execution_timeout_s": {"type": "number", "exclusiveMinimum": 0},
        "readiness": {"type": "object"},
        "readiness_sha256": deepcopy(_SHA256),
        "readiness_revision": deepcopy(_NON_NEGATIVE_INTEGER),
        "safety_documents": {"type": "object"},
        "safety_documents_sha256": deepcopy(_SHA256),
        "prepared_by": deepcopy(_NON_EMPTY_STRING),
        "claim_ceiling": deepcopy(_NON_EMPTY_STRING),
        "adapter_capability": {"type": "object"},
        "execution_claim": deepcopy(_NON_EMPTY_STRING),
        "plan_sha256": deepcopy(_SHA256),
    }),
    "start_hardware_run": _strict_object({
        "run_id": deepcopy(_RUN_ID),
        "plan_sha256": deepcopy(_SHA256),
        "idempotent_replay": {"type": "boolean"},
        "execution_timeout_s": {"type": "number", "exclusiveMinimum": 0},
    }),
    "software_inhibit": _SOFTWARE_INHIBIT_RESPONSE,
}


_SUCCESS_STATUS: dict[str, tuple[int, ...]] = {
    "submit_run": (202,),
    "start_hardware_run": (202,),
}

_HANDLER_ERROR_STATUSES: dict[str, tuple[int, ...]] = {
    "api_descriptor": (),
    "health": (),
    "observability": (400,),
    "parameter_workspace": (),
    "replace_parameter_workspace": (400, 409, 413),
    "patch_parameter_workspace": (400, 409, 413),
    "lanes": (),
    "plugins": (),
    "profiles": (),
    "profile": (404,),
    "devices": (),
    "device": (404,),
    "call_device": (400, 403, 404, 413),
    "automation_blocks": (),
    "automation_profiles": (),
    "automation_profile": (404,),
    "compile_automation_plan": (400, 404, 409, 413),
    "execute_automation_plan": (400, 404, 409, 413),
    "compile_program": (400, 409, 413),
    "blocks": (),
    "compile_sequence": (400, 409, 413),
    "optimize_program": (400, 409, 413),
    "control_optimizers": (),
    "optimize_control": (400, 409, 413),
    "scans": (),
    "scan": (404,),
    "autocalibration_recipes": (),
    "autocalibration_graph": (),
    "autocalibration_status": (400, 404),
    "autocalibration_values": (400,),
    "plan_autocalibration": (400, 404, 409, 413),
    "preview_autocalibration": (400, 404, 409, 413),
    "commit_autocalibration": (400, 409, 413),
    "list_runs": (400, 409),
    "submit_run": (400, 409, 413),
    "get_run": (404,),
    "run_events": (400, 404, 409, 503),
    "terminate_run": (400, 401, 403, 404, 409, 413, 503),
    "stream_run": (400, 404, 409, 429),
    "stream_follow": (429,),
    "maintenance_control_store_status": (401, 403, 503),
    "hardware_status": (401, 403, 503),
    "prepare_hardware_run": (400, 401, 403, 409, 413, 503),
    "start_hardware_run": (400, 401, 403, 409, 413, 503),
    "software_inhibit": (400, 401, 403, 409, 413, 503),
}

_RESPONSE_HEADERS: dict[str, dict[str, dict[str, Any]]] = {
    "list_runs": {
        "X-Has-More": {"enum": ["true", "false"]},
        "X-Next-Offset": deepcopy(_INT64_QUERY),
    },
    "run_events": {
        "X-Has-More": {"enum": ["true", "false"]},
        "X-Next-Sequence": deepcopy(_INT64_QUERY),
    },
    "stream_run": {
        "Cache-Control": {"const": "no-cache"},
        "Connection": {"const": "close"},
    },
    "stream_follow": {
        "Cache-Control": {"const": "no-cache"},
        "Connection": {"const": "close"},
    },
}


class RouteLike(Protocol):
    """The small route surface needed without importing the router module."""

    method: str
    path: str
    handler: str
    media: str
    request_fields: tuple[str, ...]
    params: tuple[str, ...]
    required_role: str | None
    role_policy: str


def schema_id(method: str, path: str, kind: str) -> str:
    """Return an identity stable across internal handler refactors."""

    if kind not in {"request", "response", "error"}:
        raise ValueError(f"unsupported API schema kind {kind!r}")
    resource = path.removeprefix("/").replace("/", ".").replace("{", "").replace("}", "")
    return (
        f"urn:tisl:api:{API_VERSION}:{method.lower()}:{resource}:"
        f"{kind}:{API_CONTRACT_VERSION}"
    )


def route_schema_refs(method: str, path: str) -> dict[str, dict[str, str]]:
    """Data-only JSON references bound into a serialized route descriptor."""

    return {
        kind: {"$ref": schema_id(method, path, kind)}
        for kind in ("request", "response", "error")
    }


def _document(identity: str, title: str, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "$schema": JSON_SCHEMA_DIALECT,
        "$id": identity,
        "title": title,
        "x-tisl-contract-version": API_CONTRACT_VERSION,
        **deepcopy(body),
    }


def _body_schema(route: RouteLike) -> dict[str, Any]:
    if route.method == "GET":
        return {"type": "null", "description": "GET requests have no JSON body."}

    fields = list(route.request_fields)
    if route.handler in _WORKSPACE_AWARE_HANDLERS:
        fields.append("parameter_workspace")
    missing = sorted(set(fields) - set(_BODY_FIELDS))
    if missing:
        raise ValueError(f"{route.handler}: body fields have no JSON Schema: {missing}")
    properties = {name: deepcopy(_BODY_FIELDS[name]) for name in fields}
    if route.handler == "optimize_program":
        # Run seeds may be null (meaning deliberately unseeded); optimization
        # is deterministic and the runtime requires one concrete integer.
        properties["seed"] = {"type": "integer", "minimum": 0}
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        # Extensibility belongs inside the typed ``extras``/``parameters``
        # objects.  Silently accepting a misspelled top-level safety field is
        # not an extension mechanism.  The disabled commit endpoint is the one
        # exception: every payload is rejected before its contents are used.
        "additionalProperties": route.handler == "commit_autocalibration",
    }
    required = _REQUIRED_BODY_FIELDS.get(route.handler, ())
    if required:
        schema["required"] = list(required)
    if route.handler == "patch_parameter_workspace":
        schema["anyOf"] = [
            {"required": ["values"]},
            {"required": ["selection"]},
        ]
    return schema


def _request_schema(route: RouteLike) -> dict[str, Any]:
    path_properties = {
        name: deepcopy(_RUN_ID if name == "run_id" else _NON_EMPTY_STRING)
        for name in route.params
    }
    path = {
        "type": "object",
        "properties": path_properties,
        "required": list(route.params),
        "additionalProperties": False,
    }
    query_fields = _QUERY_FIELDS.get(route.handler, {})
    query = {
        "type": "object",
        "properties": deepcopy(query_fields),
        "additionalProperties": False,
    }
    header_properties: dict[str, dict[str, Any]] = {
        "authorization": {
            "type": "string",
            "pattern": r"^Bearer [^\x00-\x20\x7f]+$",
        },
    }
    required_headers = (
        ("authorization",) if route.role_policy == "required" else ()
    )
    headers = _strict_object(header_properties, required=required_headers)
    return {
        "type": "object",
        "description": (
            "Normalized HTTP request envelope. Query values are strings as received "
            "on the wire; body is null when this route has no JSON request body."
        ),
        "properties": {
            "path": path,
            "query": query,
            "headers": headers,
            "body": _body_schema(route),
        },
        "required": ["path", "query", "headers", "body"],
        "additionalProperties": False,
        "x-tisl-http-method": route.method,
        "x-tisl-http-path": route.path,
    }


def _response_schema(route: RouteLike) -> dict[str, Any]:
    try:
        shape = _RESPONSE_SHAPES[route.handler]
    except KeyError as exc:
        raise ValueError(f"{route.handler}: route has no response schema") from exc
    return {
        **deepcopy(shape),
        "x-tisl-http-statuses": list(_SUCCESS_STATUS.get(route.handler, (200,))),
        "x-tisl-media-type": route.media,
        "x-tisl-response-headers": deepcopy(_RESPONSE_HEADERS.get(route.handler, {})),
    }


def _error_schema(route: RouteLike) -> dict[str, Any]:
    try:
        handler_statuses = _HANDLER_ERROR_STATUSES[route.handler]
    except KeyError as exc:
        raise ValueError(f"{route.handler}: route has no error-status contract") from exc
    statuses = tuple(sorted({405, 500, *handler_statuses}))
    error_object = {
        "type": "object",
        "properties": {
            "error": {"type": "string", "minLength": 1},
            "max_bytes": {"type": "integer", "minimum": 1},
        },
        "required": ["error"],
        "additionalProperties": route.handler == "software_inhibit",
    }
    return {
        "oneOf": [error_object, {"type": "null"}],
        "x-tisl-http-statuses": list(statuses),
        "x-tisl-json-statuses": [status for status in statuses if status != 405],
        "x-tisl-empty-body-statuses": [405],
        "x-tisl-route": f"{route.method} {route.path}",
    }


def schema_catalog(routes: tuple[RouteLike, ...]) -> dict[str, Any]:
    """Build the complete, deterministic catalog for ``GET /api/v1``."""

    schemas: dict[str, dict[str, Any]] = {}
    route_keys = [(route.method, route.path) for route in routes]
    if len(route_keys) != len(set(route_keys)):
        raise ValueError("method/path pairs must be unique to own stable schema identities")
    for route in routes:
        documents = {
            "request": _request_schema(route),
            "response": _response_schema(route),
            "error": _error_schema(route),
        }
        for kind, body in documents.items():
            identity = schema_id(route.method, route.path, kind)
            if identity in schemas:
                raise ValueError(f"duplicate API schema id {identity}")
            schemas[identity] = _document(
                identity,
                f"{route.method} {route.path} {kind}",
                body,
            )
    return {
        "schema_version": API_SCHEMA_CATALOG_VERSION,
        "contract_version": API_CONTRACT_VERSION,
        "dialect": JSON_SCHEMA_DIALECT,
        "schemas": schemas,
    }
