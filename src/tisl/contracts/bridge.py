"""Versioned, vendor-neutral remote execution bridge contract.

The bridge is a control-plane seam, not evidence that a vendor runtime or
physical device was exercised.  Concrete transports live outside contracts so
this module remains JSON-only and dependency-free.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from .device_api import JsonValue

BRIDGE_PROTOCOL = "tisl.remote-execution/v1"
BRIDGE_HEALTH_PATH = "/v1/health"
BRIDGE_RUNS_PATH = "/v1/runs"


class BridgeContractError(ValueError):
    """A peer payload violates the frozen bridge protocol."""


class BridgeTransportError(RuntimeError):
    """The bridge transport failed before a valid protocol response arrived."""


class BridgeTimeoutError(BridgeTransportError):
    """A bounded bridge operation exceeded its server-owned deadline."""


@dataclass(frozen=True, slots=True)
class BridgeLimits:
    """Server-owned resource bounds for one bridge adapter instance."""

    request_timeout_s: float = 5.0
    execution_timeout_s: float = 300.0
    poll_interval_s: float = 0.1
    max_request_bytes: int = 1_048_576
    max_response_bytes: int = 1_048_576
    max_event_bytes: int = 262_144
    max_events_per_poll: int = 256

    def __post_init__(self) -> None:
        _bounded_number("request_timeout_s", self.request_timeout_s, 0.01, 60.0)
        _bounded_number("execution_timeout_s", self.execution_timeout_s, 0.05, 86_400.0)
        _bounded_number("poll_interval_s", self.poll_interval_s, 0.001, 5.0)
        _bounded_int("max_request_bytes", self.max_request_bytes, 1_024, 4_194_304)
        _bounded_int("max_response_bytes", self.max_response_bytes, 1_024, 4_194_304)
        _bounded_int("max_event_bytes", self.max_event_bytes, 1_024, 1_048_576)
        _bounded_int("max_events_per_poll", self.max_events_per_poll, 1, 1_000)


def _bounded_number(name: str, value: object, minimum: float, maximum: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BridgeContractError(f"{name} must be numeric")
    if not minimum <= float(value) <= maximum:
        raise BridgeContractError(f"{name} must be between {minimum} and {maximum}")


def _bounded_int(name: str, value: object, minimum: int, maximum: int) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise BridgeContractError(
            f"{name} must be an integer between {minimum} and {maximum}"
        )


@runtime_checkable
class BridgeTransport(Protocol):
    """Transport boundary used by the adapter.

    Endpoint and authentication are intentionally absent from every method:
    they belong to the concrete transport created by the server, so a
    ``RunConfig`` cannot redirect execution or replace deployment credentials.
    """

    def health(self) -> dict[str, JsonValue]: ...

    def submit(self, request: dict[str, JsonValue]) -> dict[str, JsonValue]: ...

    def poll(
        self, remote_run_id: str, *, after_sequence: int
    ) -> dict[str, JsonValue]: ...

    def cancel(
        self, remote_run_id: str, request: dict[str, JsonValue]
    ) -> dict[str, JsonValue]: ...


__all__ = [
    "BRIDGE_HEALTH_PATH",
    "BRIDGE_PROTOCOL",
    "BRIDGE_RUNS_PATH",
    "BridgeContractError",
    "BridgeLimits",
    "BridgeTimeoutError",
    "BridgeTransport",
    "BridgeTransportError",
]
