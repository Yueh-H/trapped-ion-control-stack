"""Catalog, profile, and allowlisted-device HTTP routes."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse

from .. import registry
from ..contracts import DeviceTransport
from .api import API_PREFIX, ROUTE_COUNT, descriptor
from .devices import REFERENCE_NOTICE
from .http_runtime import _ClientError
from .http_workspace_routes import WorkspaceRoutes


class CatalogRoutes(WorkspaceRoutes):
    """Read-oriented catalog, status, and device route family."""

    manager: Any
    devices: Any
    observability: Any
    server: Any
    path: str

    def _h_api_descriptor(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        self._json(200, descriptor())

    def _h_health(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        self._json(200, {"status": "ok", "routes": ROUTE_COUNT, **self.manager.broker.stats()})

    def _h_observability(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        try:
            recent_limit = int(query.get("recent_limit", ["256"])[0])
        except (TypeError, ValueError) as exc:
            raise _ClientError("recent_limit must be an integer") from exc
        if not 1 <= recent_limit <= 512:
            raise _ClientError("recent_limit must be between 1 and 512")
        capacity = self.manager.capacity_status()
        server_capacity = getattr(self.server, "capacity_status", None)
        if callable(server_capacity):
            capacity["http_server"] = server_capacity()
        self._json(
            200,
            self.observability.snapshot(
                capacity=capacity,
                recent_event_limit=recent_limit,
            ),
        )


    def _h_lanes(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        self._json(200, [
            {"backend_id": bid, "max_claim_level": d.capability.max_claim_level.value,
             "synthetic": d.capability.synthetic,
             "requires_human_approval": d.capability.requires_human_approval,
             "submission_path": (
                 f"{API_PREFIX}/runs" if d.capability.synthetic
                 and not d.capability.requires_human_approval
                 else f"{API_PREFIX}/hardware/runs/prepare"
             ),
             "summary": d.summary,
             "extra_limits": list(d.capability.extra_limits),
             "accepted_program_kinds": list(d.capability.accepted_program_kinds),
             "min_dimensions": d.capability.min_dimensions,
             "max_dimensions": d.capability.max_dimensions,
             "supports_explicit_axes": d.capability.supports_explicit_axes}
            for bid, d in sorted(registry.all_descriptors().items())
        ])

    def _h_plugins(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        self._json(200, registry.plugin_catalog())

    def _h_profiles(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        from ..compiler import profile_store

        self._json(200, [
            profile_store.describe(profile)
            for _, profile in sorted(profile_store.available().items())
        ])

    def _h_profile(self, params: dict[str, str], _payload: dict[str, Any]) -> None:
        from ..compiler import profile_store

        try:
            profile = profile_store.load(params["profile_id"])
        except profile_store.ProfileStoreError as exc:
            raise _ClientError(str(exc), 404) from exc
        self._json(200, {**profile_store.describe(profile), "profile": profile.to_dict()})

    def _h_devices(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        self._json(200, {**REFERENCE_NOTICE, **self.devices.describe_all()})

    def _h_device(self, params: dict[str, str], _payload: dict[str, Any]) -> None:
        from ..core import DeviceRegistryError

        try:
            resolved = self.devices.describe(params["device_name"])
        except DeviceRegistryError as exc:
            raise _ClientError(str(exc), 404) from exc
        self._json(200, {**REFERENCE_NOTICE, **resolved})

    def _h_call_device(self, params: dict[str, str], payload: dict[str, Any]) -> None:
        from ..core import DeviceRegistryError

        if not isinstance(payload, dict):
            raise _ClientError("request body must be a JSON object")
        args = payload.get("args", [])
        kwargs = payload.get("kwargs", {})
        if not isinstance(args, list):
            raise _ClientError("field 'args' must be a JSON array")
        if not isinstance(kwargs, dict):
            raise _ClientError("field 'kwargs' must be a JSON object")
        try:
            # Resolve first so unknown devices are distinct from rejected calls.
            self.devices.describe(params["device_name"])
        except DeviceRegistryError as exc:
            raise _ClientError(str(exc), 404) from exc
        if self.devices.transport(params["device_name"]) is not DeviceTransport.SIMULATED:
            raise _ClientError(
                "raw physical-device calls are disabled; use an authenticated, "
                "interlocked automation executor",
                403,
            )
        try:
            result = self.devices.call(
                params["device_name"], params["method"], *args, **kwargs
            )
        except DeviceRegistryError as exc:
            raise _ClientError(str(exc)) from exc
        self._json(200, {**REFERENCE_NOTICE, **result.to_dict()})



__all__ = ["CatalogRoutes"]
