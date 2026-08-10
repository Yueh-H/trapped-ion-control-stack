"""Synthetic-run and authenticated hardware-control HTTP routes."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse

from .. import registry
from ..contracts.plugin import PluginContractError
from ..core.faults import Fault
from ..public_errors import public_exception_message
from .hardware import HardwareControlError
from .http_runtime import _ClientError, _config_from_payload
from .http_workspace_routes import WorkspaceRoutes
from .persistence import ControlStoreConflict
from .runs import PublicRunSubmissionError, RunCapacityError
from .security import ApprovalError


class RunRoutes(WorkspaceRoutes):
    """Run history, submission, and physical-control route family."""

    manager: Any
    hardware_control: Any
    observability: Any
    request_principal: Any
    path: str
    now_fn: Any

    def _h_list_runs(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        legacy_unpaged_request = "offset" not in query and "limit" not in query
        try:
            offset = int(query.get("offset", ["0"])[0])
            limit = int(query.get("limit", ["1000"])[0])
        except (TypeError, ValueError) as exc:
            raise _ClientError("offset and limit must be integers") from exc
        if not 0 <= offset <= 9_223_372_036_854_775_807:
            raise _ClientError("offset must fit a non-negative signed 64-bit integer")
        if not 1 <= limit <= 10_000:
            raise _ClientError("limit must be an integer between 1 and 10000")
        runs = self.manager.list_runs(limit=limit + 1, offset=offset)
        has_more = len(runs) > limit
        if legacy_unpaged_request and has_more:
            raise _ClientError(
                "durable run history exceeds the legacy 1000-run response; retry "
                "with offset and limit pagination parameters",
                409,
            )
        self._json(200, runs[:limit], headers={
            "X-Has-More": "true" if has_more else "false",
            "X-Next-Offset": str(offset + min(limit, len(runs))),
        })

    def _h_submit_run(self, _params: dict[str, str], payload: dict[str, Any]) -> None:
        try:
            self._bind_run_workspace(payload)
            cfg = _config_from_payload(payload)
        except _ClientError:
            raise
        except (TypeError, ValueError) as exc:
            # These failures are produced while parsing the client-owned JSON
            # document, before any resolver or extension code is invoked.
            raise _ClientError(str(exc)) from exc
        try:
            handle = self.manager.submit(cfg, now=self.now_fn())
        except PublicRunSubmissionError as exc:
            raise _ClientError(str(exc), 409) from exc
        except RunCapacityError as exc:
            raise _ClientError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            message = public_exception_message(
                exc,
                safe_types=(PluginContractError, registry.UnknownPluginError),
                fallback="",
            )
            if not message:
                raise
            raise _ClientError(message) from exc
        response = {"run_id": str(handle.run_id)}
        if handle.observation_context is not None:
            response.update(
                request_id=handle.observation_context.request_id,
                trace_id=handle.observation_context.trace_id,
            )
        self._json(202, response)

    def _h_get_run(self, params: dict[str, str], _payload: dict[str, Any]) -> None:
        handle = self.manager.get(params["run_id"])
        if handle is None:
            raise _ClientError("unknown run", 404)
        self._json(200, handle.to_dict())

    def _h_run_events(self, params: dict[str, str], _payload: dict[str, Any]) -> None:
        query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        legacy_unpaged_request = "after_sequence" not in query and "limit" not in query
        try:
            after_sequence = int(query.get("after_sequence", ["0"])[0])
            limit = int(query.get("limit", ["1000"])[0])
        except (TypeError, ValueError) as exc:
            raise _ClientError("after_sequence and limit must be integers") from exc
        if not 0 <= after_sequence <= 9_223_372_036_854_775_807:
            raise _ClientError("after_sequence must fit a non-negative signed 64-bit integer")
        try:
            events = self.manager.durable_events(
                params["run_id"],
                after_sequence=after_sequence,
                limit=limit + 1 if 1 <= limit < 10_000 else limit,
            )
        except RuntimeError as exc:
            raise _ClientError(str(exc), 503) from exc
        except ValueError as exc:
            raise _ClientError(str(exc), 400) from exc
        if events is None:
            raise _ClientError("unknown run", 404)
        has_more = len(events) > limit or (limit == 10_000 and len(events) == limit)
        if legacy_unpaged_request and has_more:
            raise _ClientError(
                "durable history exceeds the legacy 1000-event response; retry with "
                "after_sequence and limit pagination parameters",
                409,
            )
        page = events[:limit]
        next_sequence = page[-1]["sequence"] if page else after_sequence
        self._json(200, page, headers={
            "X-Has-More": "true" if has_more else "false",
            "X-Next-Sequence": str(next_sequence),
        })

    def _h_terminate_run(self, params: dict[str, str], _payload: dict[str, Any]) -> None:
        if self.manager.get(params["run_id"]) is None:
            raise _ClientError("unknown run", 404)
        ok = self.manager.cancel(params["run_id"])
        if not ok:
            raise _ClientError("run is already settled and cannot be cancelled", 409)
        self._json(200, {"cancelled": True, "run_id": params["run_id"]})

    def _h_maintenance_control_store_status(
        self, _params: dict[str, str], _payload: dict[str, Any],
    ) -> None:
        assert self.hardware_control is not None and self.request_principal is not None
        try:
            from .control_store_ops import verify_control_store

            report = verify_control_store(self.hardware_control.store.path)
            response = report.to_public_dict()
        except Exception as exc:  # noqa: BLE001 - never expose store inspection details
            raise _ClientError("control store inspection is unavailable", 503) from exc
        self._json(200, response)

    def _h_hardware_status(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        assert self.hardware_control is not None and self.request_principal is not None
        status = self.hardware_control.status()
        inhibited = bool(status.get("software_inhibit", {}).get("latched"))
        degraded = bool(
            status.get("persistence_error")
            or status.get("durable_inhibit_failure")
            or status.get("audit_integrity_failure")
            or status.get("degraded")
        )
        self.observability.event(
            "hardware.status",
            component="hardware",
            operation="status",
            outcome="unsafe" if degraded else ("inhibited" if inhibited else "ok"),
            severity="error" if degraded else ("warning" if inhibited else "info"),
            attributes={
                "software_inhibit_latched": bool(
                    status.get("software_inhibit", {}).get("latched")
                ),
                "degraded": degraded,
            },
        )
        self._json(200, status)

    def _h_prepare_hardware_run(self, _params: dict[str, str], payload: dict[str, Any]) -> None:
        assert self.hardware_control is not None and self.request_principal is not None
        try:
            self._bind_run_workspace(payload)
            cfg = _config_from_payload(payload)
        except _ClientError:
            raise
        except (TypeError, ValueError) as exc:
            raise _ClientError(str(exc)) from exc
        try:
            plan = self.hardware_control.prepare(
                cfg, principal=self.request_principal,
            )
        except (
            Fault,
            HardwareControlError,
            PluginContractError,
            RunCapacityError,
            registry.UnknownPluginError,
        ) as exc:
            raise _ClientError(str(exc), 409) from exc
        self._json(200, plan)

    def _h_start_hardware_run(self, _params: dict[str, str], payload: dict[str, Any]) -> None:
        assert self.hardware_control is not None and self.request_principal is not None
        for field in ("plan_sha256", "approval_id", "idempotency_key"):
            value = payload.get(field)
            if type(value) is not str or not value.strip():
                raise _ClientError(f"field {field!r} is required")
        try:
            response = self.hardware_control.start(
                plan_sha256=payload["plan_sha256"],
                approval_id=payload["approval_id"],
                idempotency_key=payload["idempotency_key"],
                principal=self.request_principal,
                now=self.now_fn(),
            )
        except (
            ApprovalError,
            ControlStoreConflict,
            Fault,
            HardwareControlError,
            PluginContractError,
            RunCapacityError,
            registry.UnknownPluginError,
        ) as exc:
            raise _ClientError(str(exc), 409) from exc
        self._json(202, response)

    def _h_software_inhibit(self, _params: dict[str, str], payload: dict[str, Any]) -> None:
        assert self.hardware_control is not None and self.request_principal is not None
        reason = payload.get("reason")
        if type(reason) is not str or not reason.strip():
            raise _ClientError("field 'reason' is required")
        try:
            response = self.hardware_control.software_inhibit(
                principal=self.request_principal, reason=reason,
            )
        except HardwareControlError as exc:
            raise _ClientError(str(exc), 409) from exc
        if response.get("durable_latched") is not True:
            self._json(503, {
                **response,
                "error": (
                    "software stop was dispatched, but the inhibit was not "
                    "durably persisted"
                ),
            })
            return
        self._json(200, response)



__all__ = ["RunRoutes"]
