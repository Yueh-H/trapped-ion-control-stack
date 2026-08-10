"""Ordered transports for :mod:`tisl` control-script events."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol, TextIO, runtime_checkable

from ..contracts.control_event import (
    CONTROL_EVENT_SCHEMA,
    ControlEvent,
    ControlEventError,
    ControlStage,
)

_STAGE_ORDER = {
    ControlStage.BEFORE: 0,
    ControlStage.DURING: 1,
    ControlStage.AFTER: 2,
}
_TERMINAL_KINDS = frozenset({"result", "rejection"})


@runtime_checkable
class ControlTransport(Protocol):
    def publish(self, event: ControlEvent) -> None: ...

    def flush(self) -> None: ...

    def close(self) -> None: ...


@dataclass(slots=True)
class MemoryTransport:
    """Retain only events admitted by an explicit, finite reservation."""

    events: list[ControlEvent] = field(default_factory=list)
    _event_budget: int | None = field(default=None, init=False, repr=False)

    def reserve_events(self, maximum_events: int) -> None:
        if type(maximum_events) is not int or maximum_events < 1:
            raise ValueError("maximum_events must be a positive integer")
        if self.events:
            raise ControlEventError("memory capacity must be reserved before publication")
        self._event_budget = maximum_events

    def publish(self, event: ControlEvent) -> None:
        if self._event_budget is None:
            raise ControlEventError("memory event capacity must be reserved before publication")
        if len(self.events) >= self._event_budget:
            raise ControlEventError("memory event budget is exhausted")
        self.events.append(event)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None


class JsonlTransport:
    """Write one strict JSON object per line without taking stream ownership."""

    def __init__(self, stream: TextIO) -> None:
        if not callable(getattr(stream, "write", None)):
            raise TypeError("stream must be a writable text stream")
        self._stream = stream
        self._lock = threading.Lock()

    def publish(self, event: ControlEvent) -> None:
        encoded = json.dumps(
            event.to_dict(),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        with self._lock:
            self._stream.write(encoded + "\n")
            self._stream.flush()

    def flush(self) -> None:
        with self._lock:
            self._stream.flush()

    def close(self) -> None:
        self.flush()


@runtime_checkable
class DatasetWriter(Protocol):
    def set_dataset(self, key: str, value: object, *, broadcast: bool = False) -> None: ...


class ArtiqDatasetTransport:
    """Publish the canonical event stream into run-scoped ARTIQ datasets.

    The writer may be a real ``EnvExperiment`` or the bundled compatibility
    harness.  This transport proves dataset binding and event identity only; it
    does not claim ARTIQ compiler, RTIO, gateware, or device execution.
    """

    def __init__(
        self,
        writer: DatasetWriter,
        *,
        prefix: str = "tisl.control",
        broadcast: bool = True,
        max_events: int = 100_000,
        max_event_bytes: int = 1_048_576,
    ) -> None:
        if not callable(getattr(writer, "set_dataset", None)):
            raise TypeError("writer must provide set_dataset")
        if type(prefix) is not str or not prefix.strip("."):
            raise ValueError("dataset prefix must be non-empty")
        if type(broadcast) is not bool:
            raise TypeError("broadcast must be bool")
        if type(max_events) is not int or max_events < 1:
            raise ValueError("max_events must be positive")
        if type(max_event_bytes) is not int or max_event_bytes < 1_024:
            raise ValueError("max_event_bytes must be at least 1024")
        self._writer = writer
        self._prefix = prefix.strip(".")
        self._broadcast = broadcast
        self._max_events = max_events
        self._max_event_bytes = max_event_bytes
        self._run_id: str | None = None
        self._count = 0
        self._terminal = False

    def reserve_events(self, maximum_events: int) -> None:
        if type(maximum_events) is not int or maximum_events < 1:
            raise ValueError("maximum_events must be a positive integer")
        if self._count:
            raise ControlEventError("dataset capacity must be reserved before publication")
        if maximum_events > self._max_events:
            raise ControlEventError(
                f"run requires up to {maximum_events} dataset events; "
                f"configured maximum is {self._max_events}"
            )

    def _set(self, suffix: str, value: object) -> None:
        assert self._run_id is not None
        self._writer.set_dataset(
            f"{self._prefix}.{self._run_id}.{suffix}",
            value,
            broadcast=self._broadcast,
        )

    def publish(self, event: ControlEvent) -> None:
        if self._terminal:
            raise ControlEventError("ARTIQ dataset transport is already terminal")
        terminal = event.kind in _TERMINAL_KINDS
        if terminal and event.stage is not ControlStage.AFTER:
            raise ControlEventError("terminal dataset event must use stage 'after'")
        if event.run_id is None:
            raise ControlEventError("ARTIQ dataset events require a run_id")
        if self._run_id is None:
            self._run_id = event.run_id
        elif event.run_id != self._run_id:
            raise ControlEventError("one ARTIQ dataset transport cannot mix run ids")
        if event.sequence != self._count + 1:
            raise ControlEventError(f"dataset event sequence {event.sequence} != {self._count + 1}")
        if event.sequence > self._max_events:
            raise ControlEventError(
                f"dataset event count exceeds configured maximum {self._max_events}"
            )
        encoded = json.dumps(
            event.to_dict(),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        size = len(encoded.encode("utf-8"))
        if size > self._max_event_bytes:
            raise ControlEventError(
                f"dataset event is {size} bytes; maximum is {self._max_event_bytes}"
            )
        self._set(f"events.{event.sequence:08d}", encoded)
        self._set("latest", encoded)
        self._set("event_count", event.sequence)
        if event.kind == "lifecycle":
            phase = event.payload.get("phase")
            if isinstance(phase, str):
                self._set("phase", phase)
        elif event.kind == "point":
            index = event.payload.get("index")
            if type(index) is int and index >= 0:
                self._set(f"points.{index:08d}", encoded)
        elif terminal:
            self._set("result", encoded)
        self._set(
            "manifest",
            json.dumps(
                {
                    "schema": CONTROL_EVENT_SCHEMA,
                    "run_id": self._run_id,
                    "event_count": event.sequence,
                    "terminal": terminal,
                },
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
        # Commit in-memory state only after every dataset alias and manifest
        # write succeeds.  The immutable ``events.N`` blob is the canonical
        # recovery record; retrying the same event repairs partial aliases.
        self._count = event.sequence
        self._terminal = terminal

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None


class ControlEventStream:
    """Assign one gap-free sequence and fan out to bounded transports."""

    def __init__(
        self,
        run_id: str | None,
        *transports: ControlTransport,
        wall_clock: Any = time.time,
    ) -> None:
        if run_id is not None and (type(run_id) is not str or not run_id.strip()):
            raise ValueError("run_id must be a non-empty string or null")
        if not transports:
            raise ValueError("at least one control transport is required")
        if any(not isinstance(transport, ControlTransport) for transport in transports):
            raise TypeError("all transports must satisfy ControlTransport")
        if not callable(wall_clock):
            raise TypeError("wall_clock must be callable")
        self.run_id = run_id
        self._transports = transports
        self._wall_clock = wall_clock
        self._sequence = 0
        self._last_acknowledged_sequence = 0
        self._point_count = 0
        self._stage: ControlStage | None = None
        self._terminal = False
        self._terminal_attempted = False
        self._delivery_gap = False
        self._partial_delivery = False
        self._failed_event_count = 0
        self._first_delivery_gap_sequence: int | None = None
        self._last_delivery_gap_sequence: int | None = None
        self._event_budget: int | None = None
        self._closed = False
        self._lock = threading.RLock()

    @property
    def sequence(self) -> int:
        with self._lock:
            return self._sequence

    @property
    def stage(self) -> ControlStage | None:
        with self._lock:
            return self._stage

    @property
    def point_count(self) -> int:
        with self._lock:
            return self._point_count

    @property
    def terminal(self) -> bool:
        with self._lock:
            return self._terminal

    @property
    def terminal_attempted(self) -> bool:
        """Whether any terminal event was handed to the transport fanout."""

        with self._lock:
            return self._terminal_attempted

    @property
    def partial_delivery(self) -> bool:
        """Whether an event reached some, but not all, configured transports."""

        with self._lock:
            return self._partial_delivery

    @property
    def delivery_gap(self) -> bool:
        """Whether at least one attempted event lacked all-sink acknowledgement."""

        with self._lock:
            return self._delivery_gap

    def delivery_status(self) -> dict[str, int | bool | None]:
        """Return bounded delivery evidence suitable for a terminal payload."""

        with self._lock:
            return {
                "gap_detected": self._delivery_gap,
                "partial_delivery": self._partial_delivery,
                "last_attempted_sequence": self._sequence,
                "last_all_sinks_acknowledged_sequence": (self._last_acknowledged_sequence),
                "failed_event_count": self._failed_event_count,
                "first_gap_sequence": self._first_delivery_gap_sequence,
                "last_gap_sequence": self._last_delivery_gap_sequence,
            }

    def reserve_events(self, maximum_events: int) -> None:
        """Reserve a bounded stream and leave its last slot for a terminal event."""

        if type(maximum_events) is not int or maximum_events < 1:
            raise ValueError("maximum_events must be a positive integer")
        with self._lock:
            if self._sequence:
                raise ControlEventError("event capacity must be reserved before publication")
            for transport in self._transports:
                reserve = getattr(transport, "reserve_events", None)
                if callable(reserve):
                    reserve(maximum_events)
            self._event_budget = maximum_events

    def bind_run(self, run_id: str) -> None:
        """Bind a pre-run stream exactly once before its first event."""

        if type(run_id) is not str or not run_id.strip():
            raise ValueError("run_id must be a non-empty string")
        with self._lock:
            if self._sequence != 0:
                raise ControlEventError("run_id cannot change after event publication")
            if self.run_id is not None and self.run_id != run_id:
                raise ControlEventError("control event stream is already bound to another run")
            self.run_id = run_id

    def emit(
        self,
        kind: str,
        stage: ControlStage,
        payload: dict[str, Any],
        *,
        clamp_stage_forward: bool = False,
    ) -> ControlEvent:
        with self._lock:
            if self._closed:
                raise ControlEventError("control event stream is closed")
            if self._terminal:
                raise ControlEventError("control event stream is already terminal")
            if self._terminal_attempted:
                raise ControlEventError("terminal control event delivery was already attempted")
            if type(stage) is not ControlStage:
                raise ControlEventError("control event stage must be a ControlStage")
            if self._stage is not None and _STAGE_ORDER[stage] < _STAGE_ORDER[self._stage]:
                if clamp_stage_forward:
                    stage = self._stage
                else:
                    raise ControlEventError(
                        f"control event stage cannot regress from {self._stage.value!r} "
                        f"to {stage.value!r}"
                    )
            terminal = kind in _TERMINAL_KINDS
            if terminal and stage is not ControlStage.AFTER:
                raise ControlEventError("terminal control event must use stage 'after'")
            if self._event_budget is None:
                raise ControlEventError("event capacity must be reserved before publication")
            next_sequence = self._sequence + 1
            if next_sequence > self._event_budget:
                raise ControlEventError("control event budget is exhausted")
            if not terminal and next_sequence == self._event_budget:
                raise ControlEventError("control event budget reserves its final slot for terminal")
            event = ControlEvent(
                schema=CONTROL_EVENT_SCHEMA,
                sequence=self._sequence + 1,
                emitted_at_s=float(self._wall_clock()),
                stage=stage,
                kind=kind,
                run_id=self.run_id,
                payload=payload,
            )
            # Consume the sequence before fanout: one sink may durably publish
            # before another fails, so the sequence can never safely be reused.
            self._sequence = event.sequence
            self._stage = event.stage
            self._terminal_attempted = self._terminal_attempted or terminal
            failures: list[Exception] = []
            acknowledged = 0
            for transport in self._transports:
                try:
                    transport.publish(event)
                except Exception as exc:  # noqa: BLE001 - fanout must try every sink
                    failures.append(exc)
                else:
                    acknowledged += 1
            if failures:
                self._delivery_gap = True
                self._partial_delivery = self._partial_delivery or (
                    0 < acknowledged < len(self._transports)
                )
                self._failed_event_count += 1
                if self._first_delivery_gap_sequence is None:
                    self._first_delivery_gap_sequence = event.sequence
                self._last_delivery_gap_sequence = event.sequence
                raise failures[0]
            self._last_acknowledged_sequence = event.sequence
            self._terminal = terminal
            if kind == "point":
                self._point_count += 1
            return event

    def flush(self) -> None:
        with self._lock:
            for transport in self._transports:
                transport.flush()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self.flush()
            for transport in reversed(self._transports):
                transport.close()
            self._closed = True


__all__ = [
    "ArtiqDatasetTransport",
    "ControlEventStream",
    "ControlTransport",
    "DatasetWriter",
    "JsonlTransport",
    "MemoryTransport",
]
