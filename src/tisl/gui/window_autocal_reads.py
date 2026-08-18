"""Window-side dispatch for the read-only AutoCal queries: status, maintain plan, values.

`ControlStudio` stays the only owner of the API client; this mixin routes one
kind-tagged read request from the AutoCal workspace to the matching client call and
hands the response back to the matching `show_*` projection with its request id, so
a late reply for a superseded view/scope is discarded by the workspace.  Nothing here
executes a plan: maintenance runs stay on the CLI (AUTOCAL_DESIGN §9.2, D8).
"""

from __future__ import annotations

from typing import Any


class WindowAutocalReadMixin:
    """Route ``autocalibration_read_requested(kind, payload, request_id)`` to the API."""

    def _wire_autocalibration_reads(self) -> None:
        self.fullstack.autocalibration_read_requested.connect(self._read_autocalibration)

    def _read_autocalibration(
        self, kind: str, payload: dict[str, Any], request_id: int,
    ) -> None:
        fullstack, client = self.fullstack, self.client
        routes = {
            "status": (
                lambda: client.autocalibration_status(**payload),
                fullstack.show_autocalibration_status,
                fullstack.show_autocalibration_status_error,
            ),
            "plan": (
                lambda: client.post("/autocalibration/plans", payload),
                fullstack.show_autocalibration_plan,
                fullstack.show_autocalibration_plan_error,
            ),
            "values": (
                lambda: client.autocalibration_values(**payload),
                fullstack.show_autocalibration_values,
                fullstack.show_autocalibration_values_error,
            ),
        }
        operation, success, error = routes[kind]
        self._request(
            operation,
            lambda result: success(result, request_id=request_id),
            lambda message: error(message, request_id=request_id),
        )


__all__ = ["WindowAutocalReadMixin"]
