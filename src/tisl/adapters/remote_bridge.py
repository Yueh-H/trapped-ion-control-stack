"""Bounded client for an independently deployed synthetic execution gateway.

This ordinary ``ExecutionAdapter`` deliberately cannot authorize physical
execution.  Health must attest ``execution_mode=synthetic``; a real vendor or
hardware gateway belongs behind ``HardwareControlPlane`` instead.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import Any, NoReturn, cast

from ..contracts import AdapterCapability, ClaimLevel, LivePoint, RunConfig, RunId
from ..contracts.bridge import (
    BRIDGE_HEALTH_PATH,
    BRIDGE_PROTOCOL,
    BRIDGE_RUNS_PATH,
    BridgeContractError,
    BridgeLimits,
    BridgeTimeoutError,
    BridgeTransport,
    BridgeTransportError,
)
from ..contracts.device_api import JsonValue, json_safe
from ..core.faults import Fault, FaultKind
from ..core.ports import PointSink
from ..registry import AdapterDescriptor

REMOTE_BRIDGE_CAPABILITY = AdapterCapability(
    adapter="remote_bridge",
    max_claim_level=ClaimLevel.INTEGRATION_TESTED,
    requires_human_approval=False,
    synthetic=True,
    extra_limits=(
        (
            "remote bridge telemetry is integration evidence, not proof that ARTIQ, a "
            "vendor runtime, instruments, or trapped ions executed the request"
        ),
        (
            "this lane requires gateway execution_mode=synthetic and must never be routed "
            "to physical outputs; physical gateways require HardwareControlPlane"
        ),
    ),
)

_REMOTE_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_REMOTE_CONFIG_KEYS = frozenset(
    {"bridge_endpoint", "bridge_url", "bridge_token", "bearer_token"}
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        return None


class HttpBridgeTransport:
    """Strict JSON/HTTP transport with no redirects and bounded I/O."""

    def __init__(
        self,
        endpoint: str,
        *,
        bearer_token: str | None = None,
        limits: BridgeLimits | None = None,
    ) -> None:
        self._endpoint = _validate_endpoint(endpoint)
        self._limits = limits or BridgeLimits()
        self._bearer_token = _validate_bearer(bearer_token, self._endpoint)
        self._opener = urllib.request.build_opener(_NoRedirect())

    @property
    def endpoint(self) -> str:
        """Read-only, server-owned endpoint selected at composition time."""

        return self._endpoint

    def health(self) -> dict[str, JsonValue]:
        return self._request("GET", BRIDGE_HEALTH_PATH)

    def submit(self, request: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return self._request("POST", BRIDGE_RUNS_PATH, request)

    def poll(self, remote_run_id: str, *, after_sequence: int) -> dict[str, JsonValue]:
        _validate_remote_run_id(remote_run_id)
        if type(after_sequence) is not int or after_sequence < -1:
            raise BridgeContractError("after_sequence must be an integer >= -1")
        encoded = urllib.parse.quote(remote_run_id, safe="")
        query = urllib.parse.urlencode({"after": after_sequence})
        return self._request("GET", f"{BRIDGE_RUNS_PATH}/{encoded}/events?{query}")

    def cancel(
        self, remote_run_id: str, request: dict[str, JsonValue]
    ) -> dict[str, JsonValue]:
        _validate_remote_run_id(remote_run_id)
        encoded = urllib.parse.quote(remote_run_id, safe="")
        return self._request("POST", f"{BRIDGE_RUNS_PATH}/{encoded}/cancel", request)

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, JsonValue] | None = None,
    ) -> dict[str, JsonValue]:
        data: bytes | None = None
        if body is not None:
            try:
                data = json.dumps(
                    body,
                    allow_nan=False,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise BridgeContractError(
                    f"bridge request is not strict JSON: {exc}"
                ) from exc
            if len(data) > self._limits.max_request_bytes:
                raise BridgeContractError(
                    f"bridge request exceeds {self._limits.max_request_bytes} bytes"
                )

        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        if self._bearer_token is not None:
            headers["Authorization"] = f"Bearer {self._bearer_token}"
        request = urllib.request.Request(
            _join_endpoint(self._endpoint, path),
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with self._opener.open(
                request, timeout=self._limits.request_timeout_s
            ) as response:
                content_type = response.headers.get_content_type()
                if content_type != "application/json":
                    raise BridgeTransportError(
                        f"bridge response content type must be application/json, got {content_type!r}"
                    )
                declared = response.headers.get("Content-Length")
                if declared is not None:
                    try:
                        declared_bytes = int(declared)
                    except ValueError as exc:
                        raise BridgeTransportError(
                            "bridge sent an invalid Content-Length"
                        ) from exc
                    if declared_bytes > self._limits.max_response_bytes:
                        raise BridgeTransportError(
                            f"bridge response exceeds {self._limits.max_response_bytes} bytes"
                        )
                raw = response.read(self._limits.max_response_bytes + 1)
        except urllib.error.HTTPError as exc:
            try:
                code = exc.code
            finally:
                exc.close()
            if code in _REDIRECT_CODES:
                raise BridgeTransportError(
                    f"bridge redirect refused (HTTP {code}); endpoint is server-owned"
                ) from exc
            raise BridgeTransportError(f"bridge returned HTTP {code}") from exc
        except TimeoutError as exc:
            raise BridgeTimeoutError("bridge request timed out") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise BridgeTimeoutError("bridge request timed out") from exc
            raise BridgeTransportError(
                f"bridge connection failed: {exc.reason}"
            ) from exc
        except OSError as exc:
            raise BridgeTransportError(f"bridge I/O failed: {exc}") from exc

        if len(raw) > self._limits.max_response_bytes:
            raise BridgeTransportError(
                f"bridge response exceeds {self._limits.max_response_bytes} bytes"
            )
        try:
            text = raw.decode("utf-8", errors="strict")
            payload = json.loads(
                text,
                parse_constant=_reject_json_constant,
                object_pairs_hook=_strict_object,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, BridgeContractError) as exc:
            raise BridgeTransportError(
                f"bridge returned invalid strict JSON: {exc}"
            ) from exc
        if not isinstance(payload, dict):
            raise BridgeTransportError("bridge response must be a JSON object")
        try:
            safe = json_safe(payload, path="bridge_response")
        except Exception as exc:  # json_safe supplies the exact rejected path
            raise BridgeTransportError(
                f"bridge response is not portable JSON: {exc}"
            ) from exc
        assert isinstance(safe, dict)
        return safe


class RemoteBridgeAdapter:
    """ExecutionAdapter that consumes a sequence-checked remote event stream."""

    name = "remote_bridge"
    # Submit can create remote side effects before the first point arrives.
    retry_before_first_point = False

    def __init__(
        self,
        *,
        endpoint: str | None = None,
        bearer_token: str | None = None,
        limits: BridgeLimits | None = None,
        transport: BridgeTransport | None = None,
    ) -> None:
        self._limits = limits or BridgeLimits()
        if transport is not None:
            if endpoint is not None or bearer_token is not None:
                raise ValueError(
                    "endpoint/auth and an injected transport are mutually exclusive"
                )
            self._transport = transport
        else:
            if endpoint is None:
                raise ValueError(
                    "remote bridge endpoint must come from server configuration"
                )
            self._transport = HttpBridgeTransport(
                endpoint,
                bearer_token=bearer_token,
                limits=self._limits,
            )

    @property
    def capability(self) -> AdapterCapability:
        return REMOTE_BRIDGE_CAPABILITY

    def execute(self, cfg: RunConfig, run_id: RunId, sink: PointSink) -> None:
        forbidden = sorted(_REMOTE_CONFIG_KEYS.intersection(cfg.extras))
        if forbidden:
            raise Fault(
                kind=FaultKind.CONFIG,
                user_message=f"run config cannot set server-owned bridge fields {forbidden}.",
                suggested_action="Configure endpoint and credentials in the service composition root.",
            )

        try:
            self._execute(cfg, run_id, sink)
        except Fault:
            raise
        except BridgeTimeoutError as exc:
            raise Fault(
                kind=FaultKind.TIMEOUT,
                user_message="The remote execution bridge did not respond before its bounded deadline.",
                suggested_action="Check gateway health before retrying; do not assume the remote run stopped.",
                detail=str(exc),
            ) from exc
        except BridgeContractError as exc:
            raise Fault(
                kind=FaultKind.INVALID_MAPPING,
                user_message="The remote execution bridge returned data that violates its protocol.",
                suggested_action="Reject the run and redeploy matching bridge protocol versions.",
                detail=str(exc),
            ) from exc
        except BridgeTransportError as exc:
            raise Fault(
                kind=FaultKind.INFRA,
                user_message="The remote execution bridge could not provide a valid response.",
                suggested_action="Check the separately deployed gateway, TLS, and network path.",
                detail=str(exc),
            ) from exc

    def _execute(self, cfg: RunConfig, run_id: RunId, sink: PointSink) -> None:
        cancellation_probe = getattr(sink, "cancelled", None)
        if callable(cancellation_probe) and cancellation_probe():
            return
        _validate_health(self._transport.health())
        request_value = json_safe(
            {
                "protocol": BRIDGE_PROTOCOL,
                "run_id": str(run_id),
                "config_sha256": cfg.sha256(),
                "config": cfg.to_dict(),
            },
            path="bridge_submit",
        )
        assert isinstance(request_value, dict)
        submitted = self._transport.submit(request_value)
        remote_run_id = _validate_submit(submitted, run_id)

        expected_sequence = 0
        expected_point_index = 0
        deadline = time.monotonic() + self._limits.execution_timeout_s
        while True:
            if callable(cancellation_probe) and cancellation_probe():
                self._cancel(remote_run_id, run_id, expected_sequence - 1)
                return
            if time.monotonic() >= deadline:
                try:
                    self._cancel(remote_run_id, run_id, expected_sequence - 1)
                except (BridgeContractError, BridgeTransportError) as exc:
                    raise BridgeTimeoutError(
                        "remote run exceeded execution timeout and cancellation "
                        "was not acknowledged"
                    ) from exc
                raise BridgeTimeoutError(
                    "remote run exceeded execution timeout; cancellation was acknowledged"
                )
            response = self._transport.poll(
                remote_run_id,
                after_sequence=expected_sequence - 1,
            )
            events = _validate_poll_envelope(
                response,
                run_id=run_id,
                remote_run_id=remote_run_id,
                max_events=self._limits.max_events_per_poll,
                max_event_bytes=self._limits.max_event_bytes,
            )
            for position, raw_event in enumerate(events):
                event = _require_object(raw_event, "event")
                _validate_event_identity(
                    event,
                    run_id=run_id,
                    remote_run_id=remote_run_id,
                    expected_sequence=expected_sequence,
                )
                event_type = event["type"]
                if event_type == "point":
                    _exact_keys(
                        event,
                        {"type", "sequence", "run_id", "remote_run_id", "point"},
                        "point event",
                    )
                    point = _parse_point(
                        event["point"],
                        cfg=cfg,
                        run_id=run_id,
                        expected_index=expected_point_index,
                    )
                    expected_point_index += 1
                    expected_sequence += 1
                    if not sink(point):
                        self._cancel(remote_run_id, run_id, expected_sequence - 1)
                        return
                    continue
                if event_type == "fault":
                    _exact_keys(
                        event,
                        {"type", "sequence", "run_id", "remote_run_id", "fault"},
                        "fault event",
                    )
                    raise _parse_remote_fault(event["fault"])
                if event_type == "terminal":
                    _exact_keys(
                        event,
                        {
                            "type",
                            "sequence",
                            "run_id",
                            "remote_run_id",
                            "state",
                            "completed_points",
                        },
                        "terminal event",
                    )
                    if position != len(events) - 1:
                        raise BridgeContractError(
                            "terminal event must be the final event in a poll"
                        )
                    _validate_terminal(
                        event, cfg=cfg, completed_points=expected_point_index
                    )
                    state = event["state"]
                    if state == "completed":
                        return
                    if state == "interrupted":
                        raise Fault(
                            kind=FaultKind.STOPPED,
                            user_message="The remote gateway interrupted the run.",
                            suggested_action="Inspect the gateway audit log before resubmitting.",
                        )
                    raise Fault(
                        kind=FaultKind.INFRA,
                        user_message="The remote gateway failed without a typed fault event.",
                        suggested_action="Inspect the gateway logs and return a typed fault on the next run.",
                    )
                raise BridgeContractError(
                    f"event.type must be point, fault, or terminal, got {event_type!r}"
                )
            if not events:
                if callable(cancellation_probe) and cancellation_probe():
                    self._cancel(remote_run_id, run_id, expected_sequence - 1)
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    try:
                        self._cancel(remote_run_id, run_id, expected_sequence - 1)
                    except (BridgeContractError, BridgeTransportError) as exc:
                        raise BridgeTimeoutError(
                            "remote run exceeded execution timeout and cancellation "
                            "was not acknowledged"
                        ) from exc
                    raise BridgeTimeoutError(
                        "remote run exceeded execution timeout; cancellation was acknowledged"
                    )
                time.sleep(min(self._limits.poll_interval_s, remaining))

    def _cancel(self, remote_run_id: str, run_id: RunId, after_sequence: int) -> None:
        request: dict[str, JsonValue] = {
            "protocol": BRIDGE_PROTOCOL,
            "run_id": str(run_id),
            "after_sequence": after_sequence,
        }
        response = self._transport.cancel(remote_run_id, request)
        _exact_keys(
            response,
            {"protocol", "run_id", "remote_run_id", "cancelled"},
            "cancel response",
        )
        _validate_protocol(response)
        _same(response.get("run_id"), str(run_id), "cancel.run_id")
        _same(response.get("remote_run_id"), remote_run_id, "cancel.remote_run_id")
        if response.get("cancelled") is not True:
            raise BridgeContractError("cancel response must acknowledge cancelled=true")


def _validate_endpoint(endpoint: object) -> str:
    if (
        not isinstance(endpoint, str)
        or not endpoint.strip()
        or endpoint != endpoint.strip()
    ):
        raise ValueError(
            "bridge endpoint must be a non-empty URL without surrounding whitespace"
        )
    parsed = urllib.parse.urlsplit(endpoint)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("bridge endpoint must use HTTPS or numeric loopback HTTP")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("bridge endpoint must not contain URL credentials")
    if not parsed.hostname or parsed.query or parsed.fragment:
        raise ValueError(
            "bridge endpoint needs a host and must not contain query or fragment"
        )
    try:
        parsed_port = parsed.port
    except ValueError as exc:
        raise ValueError("bridge endpoint contains an invalid port") from exc
    del parsed_port
    if parsed.scheme == "http":
        try:
            address = ipaddress.ip_address(parsed.hostname)
        except ValueError as exc:
            raise ValueError(
                "plain HTTP bridge endpoints require a numeric loopback address"
            ) from exc
        if not address.is_loopback:
            raise ValueError(
                "plain HTTP bridge endpoints require a numeric loopback address"
            )
    return endpoint.rstrip("/")


def _validate_bearer(token: object, endpoint: str) -> str | None:
    if token is None:
        return None
    if not isinstance(token, str) or not token or len(token) > 4096:
        raise ValueError(
            "bearer token must be a non-empty string of at most 4096 characters"
        )
    if any(ord(char) < 0x21 or ord(char) == 0x7F for char in token):
        raise ValueError(
            "bearer token must not contain whitespace or control characters"
        )
    parsed = urllib.parse.urlsplit(endpoint)
    if parsed.scheme != "https":
        assert parsed.hostname is not None
        if not ipaddress.ip_address(parsed.hostname).is_loopback:
            raise ValueError("bearer authentication requires HTTPS or numeric loopback")
    return token


def _join_endpoint(endpoint: str, path: str) -> str:
    parsed = urllib.parse.urlsplit(endpoint)
    base_path = parsed.path.rstrip("/")
    joined = f"{base_path}/{path.lstrip('/')}"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, joined, "", ""))


def _reject_json_constant(value: str) -> NoReturn:
    raise BridgeContractError(f"non-finite JSON constant {value!r} is forbidden")


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise BridgeContractError(f"duplicate JSON field {key!r}")
        result[key] = value
    return result


def _validate_health(response: Mapping[str, object]) -> None:
    _exact_keys(
        response,
        {"protocol", "status", "execution_mode"},
        "health response",
    )
    _validate_protocol(response)
    _same(response.get("status"), "ok", "health.status")
    _same(response.get("execution_mode"), "synthetic", "health.execution_mode")


def _validate_submit(response: Mapping[str, object], run_id: RunId) -> str:
    _exact_keys(
        response,
        {"protocol", "run_id", "remote_run_id", "next_sequence"},
        "submit response",
    )
    _validate_protocol(response)
    _same(response.get("run_id"), str(run_id), "submit.run_id")
    _same(response.get("next_sequence"), 0, "submit.next_sequence")
    remote_run_id = response.get("remote_run_id")
    _validate_remote_run_id(remote_run_id)
    return cast(str, remote_run_id)


def _validate_poll_envelope(
    response: Mapping[str, object],
    *,
    run_id: RunId,
    remote_run_id: str,
    max_events: int,
    max_event_bytes: int,
) -> list[JsonValue]:
    _exact_keys(
        response, {"protocol", "run_id", "remote_run_id", "events"}, "poll response"
    )
    _validate_protocol(response)
    _same(response.get("run_id"), str(run_id), "poll.run_id")
    _same(response.get("remote_run_id"), remote_run_id, "poll.remote_run_id")
    events = response.get("events")
    if not isinstance(events, list):
        raise BridgeContractError("poll.events must be an array")
    if len(events) > max_events:
        raise BridgeContractError(f"poll returned more than {max_events} events")
    for position, event in enumerate(events):
        encoded = json.dumps(
            event, allow_nan=False, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        if len(encoded) > max_event_bytes:
            raise BridgeContractError(
                f"poll.events[{position}] exceeds {max_event_bytes} bytes"
            )
    return cast(list[JsonValue], events)


def _validate_event_identity(
    event: Mapping[str, object],
    *,
    run_id: RunId,
    remote_run_id: str,
    expected_sequence: int,
) -> None:
    for key in ("type", "sequence", "run_id", "remote_run_id"):
        if key not in event:
            raise BridgeContractError(f"event is missing {key!r}")
    _same(event.get("run_id"), str(run_id), "event.run_id")
    _same(event.get("remote_run_id"), remote_run_id, "event.remote_run_id")
    sequence = event.get("sequence")
    if type(sequence) is not int:
        raise BridgeContractError("event.sequence must be an integer")
    if sequence != expected_sequence:
        reason = "replayed" if sequence < expected_sequence else "skipped"
        raise BridgeContractError(
            f"event sequence {sequence} {reason}; expected {expected_sequence}"
        )
    if not isinstance(event.get("type"), str):
        raise BridgeContractError("event.type must be a string")


def _parse_point(
    raw: object, *, cfg: RunConfig, run_id: RunId, expected_index: int
) -> LivePoint:
    point = _require_object(raw, "point")
    required = {
        "index",
        "x",
        "y",
        "shots",
        "counts",
        "readout_qubits",
        "per_qubit_counts",
    }
    optional = {
        "per_qubit_photon_histograms",
        "photon_count_threshold",
        "coordinates",
        "acquired_at_s",
        "backend_sequence",
    }
    _keys(point, required=required, optional=optional, context="point")
    index = point["index"]
    if type(index) is not int or index != expected_index or index >= cfg.total_points:
        raise BridgeContractError(
            f"point.index must be the next configured index {expected_index}, got {index!r}"
        )
    shots = point["shots"]
    if type(shots) is not int or shots != cfg.shots:
        raise BridgeContractError(f"point.shots must equal requested shots {cfg.shots}")
    x = _finite(point["x"], "point.x")
    y = _finite(point["y"], "point.y")
    counts = _integer_tuple(point["counts"], "point.counts")
    qubits = _integer_tuple(point["readout_qubits"], "point.readout_qubits")
    if any(qubit not in cfg.qubits for qubit in qubits):
        raise BridgeContractError(
            "point.readout_qubits must be a subset of requested qubits"
        )
    raw_marginals = point["per_qubit_counts"]
    if not isinstance(raw_marginals, list):
        raise BridgeContractError("point.per_qubit_counts must be an array")
    marginals = tuple(
        _integer_tuple(item, f"point.per_qubit_counts[{position}]")
        for position, item in enumerate(raw_marginals)
    )
    raw_histograms = point.get("per_qubit_photon_histograms", [])
    if not isinstance(raw_histograms, list):
        raise BridgeContractError("point.per_qubit_photon_histograms must be an array")
    histograms = tuple(
        _integer_tuple(item, f"point.per_qubit_photon_histograms[{position}]")
        for position, item in enumerate(raw_histograms)
    )
    threshold = point.get("photon_count_threshold")
    if threshold is not None and type(threshold) is not int:
        raise BridgeContractError(
            "point.photon_count_threshold must be integer or null"
        )
    raw_coordinates = point.get("coordinates")
    coordinates: tuple[float, ...] = ()
    axis_addresses: tuple[str, ...] = ()
    if raw_coordinates is None and cfg.dimensionality > 1:
        raise BridgeContractError(
            "point.coordinates is required for multi-dimensional scans"
        )
    if raw_coordinates is not None:
        coordinate_map = _require_object(raw_coordinates, "point.coordinates")
        expected_addresses = tuple(axis.address for axis in cfg.axes)
        if set(coordinate_map) != set(expected_addresses):
            raise BridgeContractError(
                "point.coordinates keys must exactly match the configured scan axes"
            )
        axis_addresses = expected_addresses
        coordinates = tuple(
            _finite(
                coordinate_map[address],
                f"point.coordinates.{address}",
            )
            for address in expected_addresses
        )
    acquired_at_s = point.get("acquired_at_s")
    if acquired_at_s is not None:
        acquired_at_s = _finite(acquired_at_s, "point.acquired_at_s")
        if acquired_at_s < 0.0:
            raise BridgeContractError("point.acquired_at_s must be non-negative")
    backend_sequence = point.get("backend_sequence")
    if backend_sequence is not None and (
        type(backend_sequence) is not int or backend_sequence < 0
    ):
        raise BridgeContractError(
            "point.backend_sequence must be a non-negative integer or null"
        )
    try:
        return LivePoint(
            run_id=run_id,
            index=index,
            x=x,
            y=y,
            shots=shots,
            counts=counts,
            readout_qubits=qubits,
            per_qubit_counts=cast(tuple[tuple[int, int], ...], marginals),
            per_qubit_photon_histograms=histograms,
            photon_count_threshold=threshold,
            coordinates=coordinates,
            axis_addresses=axis_addresses,
            acquired_at_s=acquired_at_s,
            backend_sequence=backend_sequence,
        )
    except (TypeError, ValueError) as exc:
        raise BridgeContractError(f"invalid point telemetry: {exc}") from exc


def _validate_terminal(
    event: Mapping[str, object], *, cfg: RunConfig, completed_points: int
) -> None:
    state = event.get("state")
    if state not in {"completed", "interrupted", "failed"}:
        raise BridgeContractError(f"terminal.state is invalid: {state!r}")
    reported = event.get("completed_points")
    if type(reported) is not int or reported != completed_points:
        raise BridgeContractError(
            f"terminal.completed_points {reported!r} != received points {completed_points}"
        )
    if state == "completed" and completed_points != cfg.total_points:
        raise BridgeContractError(
            f"completed run returned {completed_points}/{cfg.total_points} points"
        )


def _parse_remote_fault(raw: object) -> Fault:
    fault = _require_object(raw, "fault")
    _keys(
        fault,
        required={"kind", "user_message", "suggested_action"},
        optional={"detail"},
        context="fault",
    )
    kind_raw = fault["kind"]
    try:
        kind = FaultKind(kind_raw)
    except (TypeError, ValueError) as exc:
        raise BridgeContractError(f"fault.kind is unknown: {kind_raw!r}") from exc
    user_message = fault["user_message"]
    action = fault["suggested_action"]
    detail = fault.get("detail", "")
    if not all(isinstance(value, str) for value in (user_message, action, detail)):
        raise BridgeContractError("fault messages and detail must be strings")
    try:
        return Fault(
            kind=kind,
            user_message=f"Remote backend reported classified fault {kind.value!r}.",
            suggested_action=(
                "Inspect trusted gateway diagnostics and reconcile remote state before retrying."
            ),
            detail=cast(str, detail),
        )
    except ValueError as exc:
        raise BridgeContractError(f"invalid remote fault: {exc}") from exc


def _validate_protocol(response: Mapping[str, object]) -> None:
    _same(response.get("protocol"), BRIDGE_PROTOCOL, "protocol")


def _validate_remote_run_id(value: object) -> None:
    if not isinstance(value, str) or not _REMOTE_RUN_ID.fullmatch(value):
        raise BridgeContractError(f"malformed remote run id: {value!r}")


def _require_object(value: object, context: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise BridgeContractError(f"{context} must be a JSON object")
    return cast(dict[str, JsonValue], value)


def _exact_keys(value: Mapping[str, object], expected: set[str], context: str) -> None:
    actual = set(value)
    if actual != expected:
        raise BridgeContractError(
            f"{context} fields must be {sorted(expected)}; got {sorted(actual)}"
        )


def _keys(
    value: Mapping[str, object], *, required: set[str], optional: set[str], context: str
) -> None:
    actual = set(value)
    missing = sorted(required - actual)
    unknown = sorted(actual - required - optional)
    if missing or unknown:
        raise BridgeContractError(
            f"{context} fields invalid; missing={missing}, unknown={unknown}"
        )


def _same(actual: object, expected: object, path: str) -> None:
    if type(actual) is not type(expected) or actual != expected:
        raise BridgeContractError(f"{path} must equal {expected!r}, got {actual!r}")


def _finite(value: object, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BridgeContractError(f"{path} must be numeric")
    number = float(value)
    if not math.isfinite(number):
        raise BridgeContractError(f"{path} must be finite")
    return number


def _integer_tuple(value: object, path: str) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise BridgeContractError(f"{path} must be an array")
    if any(type(item) is not int for item in value):
        raise BridgeContractError(f"{path} must contain only integers")
    return tuple(value)


def _make_from_environment() -> RemoteBridgeAdapter:
    """Composition root for built-in discovery; requests never choose this URL."""

    endpoint = os.environ.get("TISL_REMOTE_BRIDGE_URL")
    if not endpoint:
        raise ValueError("TISL_REMOTE_BRIDGE_URL must configure the remote_bridge lane")
    return RemoteBridgeAdapter(
        endpoint=endpoint,
        bearer_token=os.environ.get("TISL_REMOTE_BRIDGE_TOKEN"),
    )


DESCRIPTOR = AdapterDescriptor(
    backend_id="remote_bridge",
    capability=REMOTE_BRIDGE_CAPABILITY,
    make=_make_from_environment,
    summary="Bounded vendor-neutral client for a separately deployed execution gateway.",
)


__all__ = [
    "DESCRIPTOR",
    "REMOTE_BRIDGE_CAPABILITY",
    "HttpBridgeTransport",
    "RemoteBridgeAdapter",
]
