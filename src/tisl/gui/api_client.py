"""Strict, synchronous client for the TISL HTTP/SSE API.

This module intentionally has no Qt dependency.  It is independently testable,
and Qt workers call it off the GUI thread.  It is also the desktop frontend's
single knowledge point for the backend address and API version.
"""

from __future__ import annotations

import ipaddress
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, cast

from ..contracts import (
    API_PREFIX,
    PARAMETER_WORKSPACE_RESOURCE,
    PLUGIN_CATALOG_RESOURCE,
)


PARAMETER_WORKSPACE_PATH = PARAMETER_WORKSPACE_RESOURCE
DEFAULT_API_URL = "http://127.0.0.1:8420"


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    """Turn every redirect response into HTTPError without issuing a follow-up."""

    def redirect_request(
        self,
        req: Any,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_RejectRedirects())


def _is_loopback_hostname(hostname: str | None) -> bool:
    if hostname is None:
        return False
    if hostname.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


class ApiError(RuntimeError):
    """The API rejected a request or returned an invalid response."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _strict_json(raw: bytes) -> Any:
    def reject_constant(value: str) -> None:
        raise ValueError(f"non-standard JSON constant {value}")

    return json.loads(raw, parse_constant=reject_constant)


@dataclass(frozen=True, slots=True)
class SseEvent:
    event: str
    data: dict[str, Any]


class ApiClient:
    """Small typed transport boundary shared by every PyQt screen."""

    def __init__(
        self,
        base_url: str = DEFAULT_API_URL,
        *,
        timeout_s: float = 15.0,
        bearer_token: str | None = None,
    ) -> None:
        normalized = base_url.rstrip("/")
        if normalized.endswith(API_PREFIX):
            normalized = normalized[: -len(API_PREFIX)]
        parsed = urllib.parse.urlparse(normalized)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"invalid API base URL {base_url!r}")
        if bearer_token is not None:
            if not bearer_token or any(char in bearer_token for char in "\r\n"):
                raise ValueError("bearer_token must be a non-empty single-line value")
            if parsed.scheme == "http" and not _is_loopback_hostname(parsed.hostname):
                raise ValueError(
                    "bearer_token requires HTTPS unless the API host is loopback"
                )
        self.base_url = normalized
        self.timeout_s = timeout_s
        self._bearer_token = bearer_token
        self._parsed_base_url = parsed

    @property
    def physical_control_transport_error(self) -> str:
        """Explain why protected physical-control calls would be unsafe."""

        if self._parsed_base_url.scheme == "https" or _is_loopback_hostname(
            self._parsed_base_url.hostname
        ):
            return ""
        return (
            "physical-control requests require HTTPS or a loopback tunnel; "
            "remote plain HTTP is refused"
        )

    def _assert_physical_control_transport(self) -> None:
        error = self.physical_control_transport_error
        if error:
            raise ApiError(error)

    def _url(self, path: str) -> str:
        suffix = path if path.startswith("/") else f"/{path}"
        return f"{self.base_url}{API_PREFIX}{suffix}"

    @staticmethod
    def encode_segment(value: str) -> str:
        return urllib.parse.quote(value, safe="")

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        data = None
        headers = {"Accept": "application/json"}
        if self._bearer_token is not None:
            headers["Authorization"] = f"Bearer {self._bearer_token}"
        if payload is not None:
            data = json.dumps(payload, allow_nan=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self._url(path), data=data, method=method, headers=headers,
        )
        try:
            with _NO_REDIRECT_OPENER.open(request, timeout=self.timeout_s) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read()
                try:
                    document = _strict_json(raw)
                    message = (
                        document.get("error", str(exc))
                        if isinstance(document, dict)
                        else str(exc)
                    )
                except (ValueError, json.JSONDecodeError):
                    message = raw.decode("utf-8", errors="replace") or str(exc)
            finally:
                exc.close()
            raise ApiError(message, status=exc.code) from exc
        except (OSError, TimeoutError) as exc:
            raise ApiError(f"cannot reach {self.base_url}: {exc}") from exc
        try:
            return _strict_json(raw)
        except (ValueError, json.JSONDecodeError) as exc:
            raise ApiError(f"backend returned invalid JSON: {exc}") from exc

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def post(self, path: str, payload: dict[str, Any]) -> Any:
        return self.request("POST", path, payload)

    def put(self, path: str, payload: dict[str, Any]) -> Any:
        return self.request("PUT", path, payload)

    def patch(self, path: str, payload: dict[str, Any]) -> Any:
        return self.request("PATCH", path, payload)

    def bootstrap(self) -> dict[str, Any]:
        """Load all registry/schema data needed to construct both workspaces.

        The derived AutoCal status is deliberately not part of bootstrap: it is a
        best-effort read the workspace requests itself, so a status failure cannot
        mark the whole desktop unavailable.
        """
        profiles = self.get("/profiles")
        profile_details = {
            str(profile["device_id"]): self.get(
                f"/profiles/{self.encode_segment(str(profile['device_id']))}"
            )["profile"]
            for profile in profiles
        }
        return {
            "descriptor": self.get(""),
            "health": self.get("/health"),
            "parameter_workspace": self.get(PARAMETER_WORKSPACE_PATH),
            "lanes": self.get("/lanes"),
            "plugins": self.get(PLUGIN_CATALOG_RESOURCE),
            "profiles": profiles,
            "profile_details": profile_details,
            "scans": self.get("/scans"),
            "blocks": self.get("/blocks"),
            "devices": self.get("/devices"),
            "control_optimizers": self.get("/control-optimizers"),
            "automation_blocks": self.get("/automation/blocks"),
            "automation_profiles": self.get("/automation/profiles"),
            "autocalibration_recipes": self.get("/autocalibration/recipes"),
            "autocalibration_graph": self.get("/autocalibration/graph"),
        }

    @staticmethod
    def _query(path: str, params: dict[str, object]) -> str:
        """Append the non-``None`` params to ``path`` as an encoded query string."""

        present = {key: value for key, value in params.items() if value is not None}
        if not present:
            return path
        return f"{path}?{urllib.parse.urlencode(present)}"

    def autocalibration_status(
        self,
        *,
        view: str | None = None,
        qubit: int | None = None,
        pair: tuple[int, int] | list[int] | None = None,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Read derived node freshness (read-only; nothing is submitted or staged)."""

        if pair is not None:
            first, second = pair
            pair_value: str | None = f"{int(first)},{int(second)}"
        else:
            pair_value = None
        return cast(dict[str, Any], self.get(self._query(
            "/autocalibration/status",
            {"view": view, "qubit": qubit, "pair": pair_value, "target": target},
        )))

    def autocalibration_values(
        self,
        key: str,
        *,
        view: str | None = None,
        history: bool = False,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Read the latest record for one key, or its history (read-only)."""

        if not key:
            raise ValueError("key is required")
        return cast(dict[str, Any], self.get(self._query(
            "/autocalibration/values",
            {"key": key, "view": view, "history": "1" if history else None, "limit": limit},
        )))

    def hardware_status(self) -> dict[str, Any]:
        """Return the authenticated physical-control status document."""

        self._assert_physical_control_transport()
        return cast(dict[str, Any], self.get("/hardware/status"))

    def prepare_hardware_run(self, run_config: dict[str, Any]) -> dict[str, Any]:
        """Prepare a content-addressed plan without causing hardware output."""

        self._assert_physical_control_transport()
        return cast(dict[str, Any], self.post("/hardware/runs/prepare", run_config))

    def start_hardware_run(
        self,
        *,
        plan_sha256: str,
        approval_id: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Start one exact prepared plan with an out-of-band approval."""

        self._assert_physical_control_transport()
        return cast(
            dict[str, Any],
            self.post("/hardware/runs/start", {
                "plan_sha256": plan_sha256,
                "approval_id": approval_id,
                "idempotency_key": idempotency_key,
            }),
        )

    def latch_software_inhibit(self, reason: str) -> dict[str, Any]:
        """Latch the server software inhibit; this is not a physical E-stop."""

        self._assert_physical_control_transport()
        return cast(
            dict[str, Any],
            self.post("/hardware/software-inhibit", {"reason": reason}),
        )

    def run_events(self, run_id: str) -> list[dict[str, Any]]:
        """Read the durable event history for one run."""

        encoded_run_id = self.encode_segment(run_id)
        after_sequence = 0
        events: list[dict[str, Any]] = []
        page_size = 1_000
        while True:
            page = self.get(
                f"/runs/{encoded_run_id}/events"
                f"?after_sequence={after_sequence}&limit={page_size}"
            )
            if not isinstance(page, list):
                raise ApiError("backend returned a non-list durable event page")
            expected = after_sequence + 1
            for event in page:
                if (
                    not isinstance(event, dict)
                    or type(event.get("sequence")) is not int
                    or event["sequence"] != expected
                ):
                    raise ApiError("backend returned a non-contiguous durable event history")
                events.append(event)
                after_sequence = event["sequence"]
                expected += 1
            if len(page) < page_size:
                return events

    def stream_run(
        self,
        run_id: str,
        stop: threading.Event,
    ) -> Iterator[SseEvent]:
        """Yield one run's SSE events until terminal or local cancellation."""
        quoted = self.encode_segment(run_id)
        request = urllib.request.Request(
            self._url(f"/runs/{quoted}/stream"),
            headers={
                "Accept": "text/event-stream",
                **(
                    {"Authorization": f"Bearer {self._bearer_token}"}
                    if self._bearer_token is not None else {}
                ),
            },
        )
        try:
            response = _NO_REDIRECT_OPENER.open(request, timeout=310.0)
        except urllib.error.HTTPError as exc:
            try:
                message = f"cannot open run stream: {exc}"
                status = exc.code
            finally:
                exc.close()
            raise ApiError(message, status=status) from exc
        except (OSError, TimeoutError) as exc:
            raise ApiError(f"cannot open run stream: {exc}") from exc

        event_name = "message"
        data_lines: list[str] = []
        try:
            for raw_line in response:
                if stop.is_set():
                    return
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if line.startswith(":"):
                    continue
                if not line:
                    if not data_lines:
                        event_name = "message"
                        continue
                    try:
                        payload = _strict_json("\n".join(data_lines).encode("utf-8"))
                    except (ValueError, json.JSONDecodeError) as exc:
                        raise ApiError(f"invalid SSE JSON: {exc}") from exc
                    if not isinstance(payload, dict):
                        raise ApiError("SSE data must be a JSON object")
                    yield SseEvent(event_name, payload)
                    if event_name == "terminal":
                        return
                    event_name, data_lines = "message", []
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
        finally:
            response.close()


__all__ = [
    "API_PREFIX", "PARAMETER_WORKSPACE_PATH", "DEFAULT_API_URL",
    "ApiClient", "ApiError", "SseEvent",
]
