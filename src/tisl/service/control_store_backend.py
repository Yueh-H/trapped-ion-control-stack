"""Shared contracts for the SQLite control-store operation modules.

The public ``SqliteControlStore`` facade owns paths, connections, transactions,
and capacity enforcement.  Operation mixins depend only on the hooks declared
here, which keeps the dependency direction toward the facade and prevents a
runtime import back-edge.
"""

from __future__ import annotations

import sqlite3
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Any, Concatenate, ParamSpec, TypeVar, cast

from ..observability import ObservabilityHub


_P = ParamSpec("_P")
_R = TypeVar("_R")


def observed(
    operation: str,
    *,
    record_success: bool = True,
) -> Callable[
    [Callable[Concatenate[Any, _P], _R]],
    Callable[Concatenate[Any, _P], _R],
]:
    """Trace a store operation while preserving its fail-closed semantics."""

    def decorate(
        method: Callable[Concatenate[Any, _P], _R],
    ) -> Callable[Concatenate[Any, _P], _R]:
        @wraps(method)
        def wrapped(self: Any, *args: _P.args, **kwargs: _P.kwargs) -> _R:
            observability = self._observability
            if observability is None:
                return method(self, *args, **kwargs)
            with observability.span(
                operation,
                component="persistence",
                record_success=record_success,
            ):
                return method(self, *args, **kwargs)

        return cast(Callable[Concatenate[Any, _P], _R], wrapped)

    return decorate


@dataclass(frozen=True, slots=True)
class IdempotencyReservation:
    """Result of atomically reserving a principal-scoped request key."""

    reserved: bool
    response: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class SqliteCapacityLimits:
    """Fail-closed logical and admission bounds for every growing table."""

    max_run_rows: int = 100_000
    max_events_per_run: int = 100_000
    max_prepared_plan_rows: int = 100_000
    max_idempotency_rows: int = 100_000
    max_audit_rows: int = 1_000_000
    max_event_bytes: int = 1_048_576
    max_snapshot_bytes: int = 16_777_216
    max_control_record_bytes: int = 16_777_216
    max_storage_bytes: int = 8 * 1_024 * 1_024 * 1_024

    def __post_init__(self) -> None:
        for name, value in (
            ("max_run_rows", self.max_run_rows),
            ("max_events_per_run", self.max_events_per_run),
            ("max_prepared_plan_rows", self.max_prepared_plan_rows),
            ("max_idempotency_rows", self.max_idempotency_rows),
            ("max_audit_rows", self.max_audit_rows),
            ("max_event_bytes", self.max_event_bytes),
            ("max_snapshot_bytes", self.max_snapshot_bytes),
            ("max_control_record_bytes", self.max_control_record_bytes),
            ("max_storage_bytes", self.max_storage_bytes),
        ):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")


class ControlStoreBackend(ABC):
    """Hooks supplied by the public facade to cohesive operation mixins."""

    path: Path
    _observability: ObservabilityHub | None
    _capacity: SqliteCapacityLimits
    _now: Callable[[], float]

    @abstractmethod
    def _storage_bytes(self) -> tuple[int, int]:
        """Return main database and WAL bytes."""

    @abstractmethod
    def _assert_storage_capacity(self, *, additional_bytes: int = 0) -> None:
        """Fail before a write that exceeds the configured storage ceiling."""

    @abstractmethod
    def _assert_new_row_capacity(
        self,
        connection: sqlite3.Connection,
        *,
        table: str,
        maximum: int,
        resource: str,
    ) -> None:
        """Fail before adding a row beyond a table's configured ceiling."""

    @abstractmethod
    def _assert_control_record_size(self, encoded: str, *, resource: str) -> int:
        """Return the encoded size after enforcing the record ceiling."""

    @abstractmethod
    def _connection(self) -> AbstractContextManager[sqlite3.Connection]:
        """Own one connection and its transaction for an operation."""

    @abstractmethod
    def _append_audit_on_connection(
        self,
        connection: sqlite3.Connection,
        *,
        principal: str,
        action: str,
        target: str,
        encoded_payload: str,
        timestamp: float,
    ) -> str:
        """Append an audit row inside the caller-owned transaction."""


__all__ = [
    "ControlStoreBackend",
    "IdempotencyReservation",
    "SqliteCapacityLimits",
    "observed",
]
