from __future__ import annotations

import io
import json

import pytest

from tisl.control import (
    ArtiqDatasetTransport,
    ControlEventStream,
    JsonlTransport,
    MemoryTransport,
)
from tisl.contracts.control_event import (
    CONTROL_EVENT_SCHEMA,
    ControlEvent,
    ControlEventError,
    ControlStage,
)


class FakeDatasetWriter:
    def __init__(self) -> None:
        self.datasets: dict[str, object] = {}
        self.broadcasts: dict[str, bool] = {}

    def set_dataset(
        self,
        key: str,
        value: object,
        *,
        broadcast: bool = False,
    ) -> None:
        self.datasets[key] = value
        self.broadcasts[key] = broadcast


class FaultingTransport:
    def __init__(
        self,
        *,
        fail_publish_once: bool = False,
        fail_flush: bool = False,
    ) -> None:
        self.fail_publish_once = fail_publish_once
        self.fail_flush = fail_flush
        self.events: list[ControlEvent] = []
        self.flush_calls = 0
        self.close_calls = 0

    def publish(self, item: ControlEvent) -> None:
        if self.fail_publish_once:
            self.fail_publish_once = False
            raise RuntimeError("injected publish failure")
        self.events.append(item)

    def flush(self) -> None:
        self.flush_calls += 1
        if self.fail_flush:
            raise RuntimeError("injected flush failure")

    def close(self) -> None:
        self.close_calls += 1


def event(
    sequence: int,
    *,
    run_id: str = "run-a",
    kind: str = "point",
    stage: ControlStage = ControlStage.DURING,
    payload: dict | None = None,
) -> ControlEvent:
    return ControlEvent(
        schema=CONTROL_EVENT_SCHEMA,
        sequence=sequence,
        emitted_at_s=123.0 + sequence,
        stage=stage,
        kind=kind,
        run_id=run_id,
        payload=dict(payload or {}),
    )


def strict_loads(line: str) -> dict:
    def reject_constant(value: str) -> None:
        raise ValueError(f"non-finite JSON constant {value}")

    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key {key}")
            result[key] = value
        return result

    value = json.loads(
        line,
        parse_constant=reject_constant,
        object_pairs_hook=unique_object,
    )
    assert type(value) is dict
    return value


def bounded_stream(*args, maximum_events: int = 16, **kwargs) -> ControlEventStream:
    stream = ControlEventStream(*args, **kwargs)
    stream.reserve_events(maximum_events)
    return stream


def test_control_event_stream_rejects_publication_without_a_reservation() -> None:
    memory = MemoryTransport()
    stream = ControlEventStream("run-unreserved", memory)

    with pytest.raises(ControlEventError, match="capacity must be reserved"):
        stream.emit("result", ControlStage.AFTER, {"terminal_state": "rejected"})

    assert memory.events == []


def test_memory_transport_requires_and_enforces_a_finite_reservation() -> None:
    memory = MemoryTransport()
    with pytest.raises(ControlEventError, match="capacity must be reserved"):
        memory.publish(event(1))

    memory.reserve_events(1)
    memory.publish(event(1))
    with pytest.raises(ControlEventError, match="budget is exhausted"):
        memory.publish(event(2))


def test_control_event_stream_reserves_its_final_slot_for_terminal() -> None:
    memory = MemoryTransport()
    stream = bounded_stream("run-terminal-slot", memory, maximum_events=2)

    stream.emit("request", ControlStage.BEFORE, {})
    with pytest.raises(ControlEventError, match="reserves its final slot"):
        stream.emit("point", ControlStage.DURING, {"index": 0})
    stream.emit("result", ControlStage.AFTER, {"terminal_state": "completed"})
    with pytest.raises(ControlEventError, match="already terminal"):
        stream.emit("result", ControlStage.AFTER, {"terminal_state": "completed"})


def test_control_event_stream_assigns_gap_free_sequence_to_memory() -> None:
    memory = MemoryTransport()
    clock = iter((10.0, 11.0, 12.0)).__next__
    stream = bounded_stream("run-a", memory, wall_clock=clock)

    stream.emit("request", ControlStage.BEFORE, {"mode": "one_shot"})
    stream.emit("point", ControlStage.DURING, {"index": 0})
    stream.emit("result", ControlStage.AFTER, {"terminal_state": "completed"})

    assert stream.sequence == 3
    assert [item.sequence for item in memory.events] == [1, 2, 3]
    assert [item.emitted_at_s for item in memory.events] == [10.0, 11.0, 12.0]
    assert [item.stage for item in memory.events] == [
        ControlStage.BEFORE,
        ControlStage.DURING,
        ControlStage.AFTER,
    ]
    assert all(item.run_id == "run-a" for item in memory.events)


def test_control_event_stream_rejects_stage_regression_unless_delivery_is_clamped() -> None:
    memory = MemoryTransport()
    stream = bounded_stream("run-stage-order", memory, wall_clock=lambda: 12.5)

    stream.emit("request", ControlStage.BEFORE, {})
    stream.emit("point", ControlStage.DURING, {"index": 0})

    with pytest.raises(ControlEventError, match="cannot regress"):
        stream.emit("late_before", ControlStage.BEFORE, {})
    assert stream.sequence == 2

    delivered = stream.emit(
        "observation",
        ControlStage.BEFORE,
        {"operation": "preflight"},
        clamp_stage_forward=True,
    )
    assert delivered.stage is ControlStage.DURING
    assert [item.stage for item in memory.events] == [
        ControlStage.BEFORE,
        ControlStage.DURING,
        ControlStage.DURING,
    ]


@pytest.mark.parametrize("kind", ["result", "rejection"])
def test_control_event_stream_requires_after_terminal_and_latches(kind: str) -> None:
    memory = MemoryTransport()
    stream = bounded_stream("run-terminal", memory, wall_clock=lambda: 12.75)

    with pytest.raises(ControlEventError, match="must use stage 'after'"):
        stream.emit(kind, ControlStage.DURING, {"terminal_state": "rejected"})
    assert stream.sequence == 0
    assert stream.terminal is False
    assert memory.events == []

    terminal = stream.emit(kind, ControlStage.AFTER, {"terminal_state": "rejected"})
    assert terminal.sequence == 1
    assert stream.terminal is True

    with pytest.raises(ControlEventError, match="already terminal"):
        stream.emit("point", ControlStage.AFTER, {"index": 0})
    assert stream.sequence == 1
    assert memory.events == [terminal]


def test_failed_downstream_publish_consumes_sequence_without_reuse() -> None:
    memory = MemoryTransport()
    downstream = FaultingTransport(fail_publish_once=True)
    stream = bounded_stream(
        "run-partial-write",
        downstream,
        memory,
        wall_clock=lambda: 13.0,
    )

    with pytest.raises(RuntimeError, match="injected publish failure"):
        stream.emit("request", ControlStage.BEFORE, {"attempt": 1})

    # Fanout does not short-circuit: the later memory sink still receives the
    # event.  Its sequence is consumed and the missing acknowledgement remains
    # explicit instead of being hidden behind a duplicate retry.
    assert stream.sequence == 1
    assert [item.sequence for item in memory.events] == [1]
    assert downstream.events == []
    assert stream.delivery_gap is True
    assert stream.partial_delivery is True

    emitted = stream.emit("request", ControlStage.BEFORE, {"attempt": 2})
    assert emitted.sequence == 2
    assert [item.sequence for item in memory.events] == [1, 2]
    assert [item.sequence for item in downstream.events] == [2]


def test_partial_point_is_not_acknowledged_and_terminal_can_report_the_gap() -> None:
    failing = FaultingTransport(fail_publish_once=True)
    memory = MemoryTransport()
    stream = bounded_stream(
        "run-partial-point",
        failing,
        memory,
        wall_clock=lambda: 13.5,
    )

    with pytest.raises(RuntimeError, match="injected publish failure"):
        stream.emit("point", ControlStage.DURING, {"index": 0})

    assert [item.kind for item in memory.events] == ["point"]
    assert stream.sequence == 1
    assert stream.point_count == 0
    assert stream.terminal is False
    assert stream.terminal_attempted is False
    status = stream.delivery_status()
    assert status == {
        "gap_detected": True,
        "partial_delivery": True,
        "last_attempted_sequence": 1,
        "last_all_sinks_acknowledged_sequence": 0,
        "failed_event_count": 1,
        "first_gap_sequence": 1,
        "last_gap_sequence": 1,
    }

    terminal = stream.emit(
        "result",
        ControlStage.AFTER,
        {"terminal_state": "failed", "delivery": status},
    )
    assert terminal.sequence == 2
    assert stream.terminal is True
    assert stream.terminal_attempted is True
    assert [item.kind for item in memory.events] == ["point", "result"]
    assert memory.events[-1].payload["delivery"]["gap_detected"] is True


def test_partial_terminal_is_attempted_once_and_reaches_later_sinks() -> None:
    failing = FaultingTransport(fail_publish_once=True)
    memory = MemoryTransport()
    stream = bounded_stream(
        "run-partial-terminal",
        failing,
        memory,
        wall_clock=lambda: 13.75,
    )

    with pytest.raises(RuntimeError, match="injected publish failure"):
        stream.emit(
            "result",
            ControlStage.AFTER,
            {"terminal_state": "completed"},
        )

    assert stream.sequence == 1
    assert stream.terminal is False
    assert stream.terminal_attempted is True
    assert stream.partial_delivery is True
    assert [item.kind for item in memory.events] == ["result"]
    with pytest.raises(ControlEventError, match="delivery was already attempted"):
        stream.emit(
            "result",
            ControlStage.AFTER,
            {"terminal_state": "failed"},
        )
    assert [item.kind for item in memory.events] == ["result"]


def test_transport_flush_failure_propagates_without_changing_sequence() -> None:
    memory = MemoryTransport()
    downstream = FaultingTransport(fail_flush=True)
    stream = bounded_stream("run-flush", memory, downstream, wall_clock=lambda: 14.0)
    emitted = stream.emit("request", ControlStage.BEFORE, {"mode": "one_shot"})

    with pytest.raises(RuntimeError, match="injected flush failure"):
        stream.flush()

    assert stream.sequence == emitted.sequence == 1
    assert [item.to_dict() for item in memory.events] == [emitted.to_dict()]
    assert [item.to_dict() for item in downstream.events] == [emitted.to_dict()]
    assert downstream.flush_calls == 1


def test_jsonl_is_one_strict_event_object_per_flushed_line() -> None:
    output = io.StringIO()
    memory = MemoryTransport()
    stream = bounded_stream(
        "run-jsonl",
        memory,
        JsonlTransport(output),
        wall_clock=lambda: 20.5,
    )

    stream.emit("request", ControlStage.BEFORE, {"message": "離子", "finite": 1.5})
    stream.emit("point", ControlStage.DURING, {"index": 0, "coordinates": {}})
    stream.emit("result", ControlStage.AFTER, {"terminal_state": "completed"})
    stream.close()

    raw = output.getvalue()
    lines = raw.splitlines()
    assert raw.endswith("\n")
    assert raw.count("\n") == len(lines) == 3
    decoded = [strict_loads(line) for line in lines]
    assert decoded == [item.to_dict() for item in memory.events]
    assert [item["sequence"] for item in decoded] == [1, 2, 3]
    assert all(item["schema"] == CONTROL_EVENT_SCHEMA for item in decoded)

    rejected = bounded_stream("run-rejected", MemoryTransport())
    with pytest.raises(ControlEventError, match="NaN|infinity"):
        rejected.emit("point", ControlStage.DURING, {"value": float("nan")})
    assert rejected.sequence == 0


def test_artiq_dataset_transport_writes_run_scoped_events_and_manifest() -> None:
    writer = FakeDatasetWriter()
    transport = ArtiqDatasetTransport(writer)
    transport.publish(
        event(
            1,
            kind="lifecycle",
            stage=ControlStage.BEFORE,
            payload={"phase": "prepared"},
        )
    )
    transport.publish(event(2, payload={"index": 0, "coordinates": {}}))
    transport.publish(
        event(
            3,
            kind="result",
            stage=ControlStage.AFTER,
            payload={"terminal_state": "completed"},
        )
    )

    base = "tisl.control.run-a"
    assert set(writer.datasets) == {
        f"{base}.events.00000001",
        f"{base}.events.00000002",
        f"{base}.events.00000003",
        f"{base}.latest",
        f"{base}.event_count",
        f"{base}.phase",
        f"{base}.points.00000000",
        f"{base}.result",
        f"{base}.manifest",
    }
    assert all(key.startswith(f"{base}.") for key in writer.datasets)
    assert all(writer.broadcasts.values())
    assert writer.datasets[f"{base}.event_count"] == 3
    assert writer.datasets[f"{base}.phase"] == "prepared"
    assert strict_loads(str(writer.datasets[f"{base}.latest"]))["type"] == "result"
    assert strict_loads(str(writer.datasets[f"{base}.result"]))["sequence"] == 3
    assert strict_loads(str(writer.datasets[f"{base}.points.00000000"]))["sequence"] == 2
    assert strict_loads(str(writer.datasets[f"{base}.manifest"])) == {
        "schema": CONTROL_EVENT_SCHEMA,
        "run_id": "run-a",
        "event_count": 3,
        "terminal": True,
    }

    terminal_snapshot = dict(writer.datasets)
    terminal_broadcasts = dict(writer.broadcasts)
    with pytest.raises(ControlEventError, match="already terminal"):
        transport.publish(event(4, stage=ControlStage.AFTER, payload={"index": 1}))
    assert writer.datasets == terminal_snapshot
    assert writer.broadcasts == terminal_broadcasts
    assert strict_loads(str(writer.datasets[f"{base}.manifest"]))["terminal"] is True


@pytest.mark.parametrize("kind", ["result", "rejection"])
def test_artiq_dataset_transport_requires_after_for_terminal(kind: str) -> None:
    writer = FakeDatasetWriter()
    transport = ArtiqDatasetTransport(writer)

    with pytest.raises(ControlEventError, match="must use stage 'after'"):
        transport.publish(event(1, kind=kind, stage=ControlStage.DURING))

    assert writer.datasets == {}
    assert writer.broadcasts == {}


def test_artiq_dataset_partial_manifest_write_can_be_repaired_idempotently() -> None:
    class FailManifestOnce(FakeDatasetWriter):
        fail = True

        def set_dataset(self, key, value, *, broadcast=False) -> None:
            if self.fail and key.endswith(".manifest"):
                self.fail = False
                raise OSError("injected manifest write failure")
            super().set_dataset(key, value, broadcast=broadcast)

    writer = FailManifestOnce()
    transport = ArtiqDatasetTransport(writer)
    terminal = event(
        1,
        kind="result",
        stage=ControlStage.AFTER,
        payload={"terminal_state": "completed"},
    )

    with pytest.raises(OSError, match="manifest write failure"):
        transport.publish(terminal)
    assert "tisl.control.run-a.events.00000001" in writer.datasets
    assert "tisl.control.run-a.manifest" not in writer.datasets

    transport.publish(terminal)
    manifest = strict_loads(str(writer.datasets["tisl.control.run-a.manifest"]))
    assert manifest["event_count"] == 1
    assert manifest["terminal"] is True
    with pytest.raises(ControlEventError, match="already terminal"):
        transport.publish(event(2, stage=ControlStage.AFTER))


def test_artiq_dataset_transport_rejects_foreign_run_sequence_gap_and_size() -> None:
    foreign_writer = FakeDatasetWriter()
    foreign = ArtiqDatasetTransport(foreign_writer)
    foreign.publish(event(1))
    foreign_datasets = dict(foreign_writer.datasets)
    foreign_broadcasts = dict(foreign_writer.broadcasts)
    with pytest.raises(ControlEventError, match="cannot mix run ids"):
        foreign.publish(event(2, run_id="run-b"))
    assert foreign_writer.datasets == foreign_datasets
    assert foreign_writer.broadcasts == foreign_broadcasts

    sequence_writer = FakeDatasetWriter()
    sequence = ArtiqDatasetTransport(sequence_writer)
    with pytest.raises(ControlEventError, match="sequence 2 != 1"):
        sequence.publish(event(2))
    assert sequence_writer.datasets == {}
    sequence.publish(event(1))
    sequence_datasets = dict(sequence_writer.datasets)
    sequence_broadcasts = dict(sequence_writer.broadcasts)
    with pytest.raises(ControlEventError, match="sequence 3 != 2"):
        sequence.publish(event(3))
    assert sequence_writer.datasets == sequence_datasets
    assert sequence_writer.broadcasts == sequence_broadcasts

    size_writer = FakeDatasetWriter()
    size_limited = ArtiqDatasetTransport(size_writer, max_event_bytes=1024)
    with pytest.raises(ControlEventError, match="maximum is 1024"):
        size_limited.publish(event(1, payload={"blob": "x" * 2048}))
    assert size_writer.datasets == {}


def test_jsonl_and_artiq_dataset_encode_identical_event_dicts() -> None:
    output = io.StringIO()
    writer = FakeDatasetWriter()
    memory = MemoryTransport()
    stream = bounded_stream(
        "run-equivalent",
        memory,
        JsonlTransport(output),
        ArtiqDatasetTransport(writer),
        wall_clock=lambda: 30.0,
    )
    stream.emit("request", ControlStage.BEFORE, {"mode": "scan"})
    stream.emit(
        "point",
        ControlStage.DURING,
        {"index": 0, "coordinates": {"axis.value": 0.5}},
    )
    stream.emit("result", ControlStage.AFTER, {"terminal_state": "completed"})
    stream.flush()

    expected = [item.to_dict() for item in memory.events]
    jsonl = [strict_loads(line) for line in output.getvalue().splitlines()]
    base = "tisl.control.run-equivalent.events"
    datasets = [
        strict_loads(str(writer.datasets[f"{base}.{sequence:08d}"])) for sequence in range(1, 4)
    ]
    assert jsonl == datasets == expected
