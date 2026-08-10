"""Shared, bounded CLI helpers for the two control scripts."""

from __future__ import annotations

import json
import signal
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, TextIO

from ..contracts import RunConfig, TerminalState
from ..contracts.control_event import ControlStage
from .runtime import MAX_INLINE_RESULT_POINTS, ControlRunner, public_rejection_message
from .transports import ControlEventStream, JsonlTransport, MemoryTransport


MAX_INPUT_BYTES = 1_048_576
CONTROL_REJECTION_SCHEMA = "tisl.control-rejection/v1"


class ControlCliError(ValueError):
    pass


def read_bounded_text(path: str, stdin: TextIO) -> str:
    if path == "-":
        value = stdin.read(MAX_INPUT_BYTES + 1)
    else:
        with Path(path).open("r", encoding="utf-8") as handle:
            value = handle.read(MAX_INPUT_BYTES + 1)
    if len(value.encode("utf-8")) > MAX_INPUT_BYTES:
        raise ControlCliError(f"input exceeds {MAX_INPUT_BYTES} UTF-8 bytes")
    return value


def strict_json(text: str) -> Any:
    def object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ControlCliError(f"duplicate JSON key {key!r}")
            result[key] = value
        return result

    def reject_constant(value: str) -> None:
        raise ControlCliError(f"non-standard JSON number {value!r} is not allowed")

    try:
        return json.loads(
            text,
            object_pairs_hook=object_pairs,
            parse_constant=reject_constant,
        )
    except json.JSONDecodeError as exc:
        raise ControlCliError(
            f"invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}"
        ) from exc


def parse_qubits(value: str) -> tuple[int, ...]:
    try:
        qubits = tuple(int(item.strip()) for item in value.split(",") if item.strip())
    except ValueError as exc:
        raise ControlCliError("--qubits must be comma-separated integers") from exc
    if not qubits:
        raise ControlCliError("--qubits must contain at least one integer")
    return qubits


@contextmanager
def _interrupt_sets(event: threading.Event) -> Iterator[None]:
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGINT)

    def request_cancel(_signum: int, _frame: object) -> None:
        event.set()

    signal.signal(signal.SIGINT, request_cancel)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def _rejection(exc: BaseException, *, run_id: str | None) -> dict[str, Any]:
    return {
        "schema": CONTROL_REJECTION_SCHEMA,
        "run_id": run_id,
        "terminal_state": "rejected",
        "error_type": type(exc).__name__,
        "message": public_rejection_message(
            exc,
            additional_safe_types=(ControlCliError,),
        ),
    }


def execute_config(
    cfg: RunConfig,
    *,
    output_format: str,
    timeout_s: float | None,
    output_dir: Path | None = None,
    stdout: TextIO = sys.stdout,
) -> int:
    if output_format not in {"jsonl", "result"}:
        raise ControlCliError("output format must be jsonl or result")
    memory = MemoryTransport()
    transports = (JsonlTransport(stdout), memory) if output_format == "jsonl" else (memory,)
    stream = ControlEventStream(None, *transports)
    # A pre-run validation failure still emits exactly one terminal rejection.
    stream.reserve_events(1)
    cancel_event = threading.Event()
    try:
        if (
            output_format == "result"
            and cfg.total_points > MAX_INLINE_RESULT_POINTS
            and output_dir is None
        ):
            raise ControlCliError(
                f"result output above {MAX_INLINE_RESULT_POINTS} points requires --output-dir; "
                "JSONL always carries every point"
            )
        with _interrupt_sets(cancel_event):
            report = ControlRunner().run(
                cfg,
                stream,
                timeout_s=timeout_s,
                cancel_event=cancel_event,
                output_dir=output_dir,
            )
        if output_format == "result":
            json.dump(
                report.to_dict(),
                stdout,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            stdout.write("\n")
            stdout.flush()
        return 0 if report.run_result.terminal_state is TerminalState.COMPLETED else 1
    except (Exception, KeyboardInterrupt) as exc:
        terminal_event = (
            memory.events[-1]
            if memory.events and memory.events[-1].kind in {"result", "rejection"}
            else None
        )
        if terminal_event is not None and terminal_event.kind == "result":
            if output_format == "result":
                json.dump(
                    terminal_event.payload,
                    stdout,
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                stdout.write("\n")
                stdout.flush()
            return 1
        rejection = _rejection(exc, run_id=stream.run_id)
        if output_format == "jsonl":
            try:
                if not stream.terminal:
                    stream.emit("rejection", ControlStage.AFTER, rejection)
            except Exception:
                # The primary stream itself failed.  A single strict fallback
                # record is preferable to a traceback or mixed plain text.
                stdout.write(
                    json.dumps(
                        rejection,
                        ensure_ascii=False,
                        allow_nan=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    + "\n"
                )
                stdout.flush()
        else:
            json.dump(
                rejection,
                stdout,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            stdout.write("\n")
            stdout.flush()
        return 2
    finally:
        try:
            stream.close()
        except Exception:
            pass


def reject_before_config(
    exc: BaseException,
    *,
    output_format: str,
    stdout: TextIO = sys.stdout,
) -> int:
    rejection = _rejection(exc, run_id=None)
    if output_format == "jsonl":
        stream = ControlEventStream(None, JsonlTransport(stdout))
        stream.reserve_events(1)
        try:
            stream.emit("rejection", ControlStage.AFTER, rejection)
        finally:
            stream.close()
    else:
        json.dump(
            rejection,
            stdout,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        stdout.write("\n")
        stdout.flush()
    return 2


__all__ = [
    "CONTROL_REJECTION_SCHEMA",
    "ControlCliError",
    "MAX_INPUT_BYTES",
    "execute_config",
    "parse_qubits",
    "read_bounded_text",
    "reject_before_config",
    "strict_json",
]
