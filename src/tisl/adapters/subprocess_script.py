"""Bounded JSONL adapter for server-owned trusted Python scripts.

The server operator constructs :class:`~tisl.contracts.ScriptSpec`; a run
request cannot select an executable, arguments, working directory, or child
environment.  The child receives exactly one strict-JSON input record::

    {"type":"run","config":{...RunConfig...}}

It emits ``point`` records followed by exactly one
``{"type":"terminal","status":"completed"}`` record.  Point ``run_id`` is
intentionally absent from the child protocol and is injected by this parent.

This adapter is **not an OS sandbox**.  A child has the server process's OS
privileges.  It is only suitable for trusted, reviewed scripts installed and
allowlisted by the server operator.
"""

from __future__ import annotations

import json
import math
import os
import selectors
import signal
import subprocess
import time
from typing import Any, NoReturn

from ..contracts import (
    AdapterCapability,
    ClaimLevel,
    LivePoint,
    RunConfig,
    RunId,
    ScriptSpec,
)
from ..core.faults import Fault, FaultKind
from ..core.ports import CancellationAwarePointSink, PointSink

_REQUEST_EXECUTION_KEYS = frozenset(
    {"argv", "command", "cwd", "env", "executable", "script_path"}
)


class _ProtocolError(ValueError):
    pass


def _fault(kind: FaultKind, message: str, *, detail: str = "") -> Fault:
    return Fault(
        kind=kind,
        user_message=message,
        suggested_action=(
            "Inspect the trusted installed script and its JSONL protocol output, "
            "then retry after correcting it."
        ),
        detail=detail,
    )


def _reject_constant(token: str) -> NoReturn:
    raise _ProtocolError(f"non-finite JSON number {token!r} is forbidden")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _ProtocolError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _strict_json(line: bytes) -> dict[str, Any]:
    try:
        text = line.decode("utf-8", errors="strict")
        payload = json.loads(
            text,
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_object,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, _ProtocolError) as exc:
        raise _ProtocolError(f"invalid strict JSON: {exc}") from exc
    if type(payload) is not dict:
        raise _ProtocolError("each JSONL event must be an object")
    return payload


def _exact_keys(
    payload: dict[str, Any], *, required: frozenset[str], optional: frozenset[str] = frozenset()
) -> None:
    keys = frozenset(payload)
    missing = required - keys
    unknown = keys - required - optional
    if missing:
        raise _ProtocolError(f"event is missing keys {sorted(missing)}")
    if unknown:
        raise _ProtocolError(f"event has unknown keys {sorted(unknown)}")


def _integer(value: Any, *, field: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise _ProtocolError(f"{field} must be an integer >= {minimum}")
    return value


def _finite_number(value: Any, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _ProtocolError(f"{field} must be a finite number")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise _ProtocolError(f"{field} must be a finite number") from exc
    if not math.isfinite(number):
        raise _ProtocolError(f"{field} must be a finite number")
    return number


def _integer_tuple(value: Any, *, field: str) -> tuple[int, ...]:
    if type(value) is not list:
        raise _ProtocolError(f"{field} must be an array")
    return tuple(_integer(item, field=f"{field}[{index}]") for index, item in enumerate(value))


def _nested_integer_tuple(value: Any, *, field: str) -> tuple[tuple[int, ...], ...]:
    if type(value) is not list:
        raise _ProtocolError(f"{field} must be an array")
    return tuple(
        _integer_tuple(item, field=f"{field}[{index}]")
        for index, item in enumerate(value)
    )


_POINT_REQUIRED = frozenset({"type", "index", "x", "y", "shots"})
_POINT_OPTIONAL = frozenset(
    {
        "counts",
        "readout_qubits",
        "per_qubit_counts",
        "per_qubit_photon_histograms",
        "photon_count_threshold",
        "coordinates",
        "acquired_at_s",
        "backend_sequence",
    }
)


def _point_from_event(
    payload: dict[str, Any], run_id: RunId, cfg: RunConfig,
) -> LivePoint:
    _exact_keys(payload, required=_POINT_REQUIRED, optional=_POINT_OPTIONAL)
    if payload["type"] != "point":
        raise _ProtocolError("expected a point event")
    threshold = payload.get("photon_count_threshold")
    if threshold is not None:
        threshold = _integer(threshold, field="photon_count_threshold")
    raw_coordinates = payload.get("coordinates")
    coordinates: tuple[float, ...] = ()
    axis_addresses: tuple[str, ...] = ()
    if raw_coordinates is None and cfg.dimensionality > 1:
        raise _ProtocolError(
            "coordinates is required for multi-dimensional scans"
        )
    if raw_coordinates is not None:
        if type(raw_coordinates) is not dict:
            raise _ProtocolError("coordinates must be an object")
        expected_addresses = tuple(axis.address for axis in cfg.axes)
        if set(raw_coordinates) != set(expected_addresses):
            raise _ProtocolError(
                "coordinates keys must exactly match the configured scan axes"
            )
        axis_addresses = expected_addresses
        coordinates = tuple(
            _finite_number(raw_coordinates[address], field=f"coordinates.{address}")
            for address in expected_addresses
        )
    acquired_at_s = payload.get("acquired_at_s")
    if acquired_at_s is not None:
        acquired_at_s = _finite_number(acquired_at_s, field="acquired_at_s")
        if acquired_at_s < 0.0:
            raise _ProtocolError("acquired_at_s must be non-negative")
    backend_sequence = payload.get("backend_sequence")
    if backend_sequence is not None:
        backend_sequence = _integer(
            backend_sequence, field="backend_sequence", minimum=0,
        )
    try:
        return LivePoint(
            run_id=run_id,
            index=_integer(payload["index"], field="index"),
            x=_finite_number(payload["x"], field="x"),
            y=_finite_number(payload["y"], field="y"),
            shots=_integer(payload["shots"], field="shots", minimum=1),
            counts=_integer_tuple(payload.get("counts", []), field="counts"),
            readout_qubits=_integer_tuple(
                payload.get("readout_qubits", []), field="readout_qubits"
            ),
            per_qubit_counts=_nested_integer_tuple(
                payload.get("per_qubit_counts", []), field="per_qubit_counts"
            ),
            per_qubit_photon_histograms=_nested_integer_tuple(
                payload.get("per_qubit_photon_histograms", []),
                field="per_qubit_photon_histograms",
            ),
            photon_count_threshold=threshold,
            coordinates=coordinates,
            axis_addresses=axis_addresses,
            acquired_at_s=acquired_at_s,
            backend_sequence=backend_sequence,
        )
    except ValueError as exc:
        raise _ProtocolError(f"invalid point: {exc}") from exc


class SubprocessScriptAdapter:
    """Execute one immutable, server-owned :class:`ScriptSpec` over JSONL.

    ``capability`` is also server-owned.  Passing the descriptor's exact object
    keeps program-kind and scan-shape admission identical to the catalog; the
    backward-compatible default describes the general JSONL protocol envelope.
    """

    retry_before_first_point = False

    def __init__(
        self,
        spec: ScriptSpec,
        *,
        capability: AdapterCapability | None = None,
    ) -> None:
        if not isinstance(spec, ScriptSpec):
            raise TypeError("spec must be a ScriptSpec")
        self._spec = spec
        self.name = spec.script_id
        if capability is None:
            capability = AdapterCapability(
                adapter=self.name,
                max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
                synthetic=True,
                extra_limits=(
                    "Subprocess execution is not an OS sandbox and only trusted installed "
                    "scripts are allowed.",
                ),
                accepted_program_kinds=("none", "installed_script"),
            )
        if not isinstance(capability, AdapterCapability):
            raise TypeError("capability must be an AdapterCapability")
        if capability.adapter != self.name:
            raise ValueError(
                "capability adapter must match the trusted script id: "
                f"{capability.adapter!r} != {self.name!r}"
            )
        self._capability = capability

    @property
    def capability(self) -> AdapterCapability:
        return self._capability

    @property
    def spec(self) -> ScriptSpec:
        return self._spec

    def execute(self, cfg: RunConfig, run_id: RunId, sink: PointSink) -> None:
        forbidden = sorted(_REQUEST_EXECUTION_KEYS.intersection(cfg.extras))
        if forbidden:
            raise _fault(
                FaultKind.CONFIG,
                "Run requests cannot override a trusted script's execution settings.",
                detail=f"forbidden extras keys: {forbidden}",
            )
        installed_script = cfg.extras.get("installed_script")
        if (
            cfg.extras.get("control_program_kind") == "installed_script"
            and installed_script != self.name
        ):
            raise _fault(
                FaultKind.CONFIG,
                "The installed-script binding does not match the selected adapter.",
                detail=f"selected={self.name!r}, requested={installed_script!r}",
            )
        if cfg.adapter != self.name:
            raise _fault(
                FaultKind.CONFIG,
                "Run configuration selected a different adapter than the trusted script.",
                detail=f"config={cfg.adapter!r}, script={self.name!r}",
            )

        try:
            input_record = json.dumps(
                {"type": "run", "config": cfg.to_dict()},
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8") + b"\n"
        except (TypeError, ValueError) as exc:
            raise _fault(
                FaultKind.CONFIG,
                "Run configuration could not be encoded as strict JSON.",
                detail=str(exc),
            ) from exc
        if len(input_record) > self._spec.limits.max_stdin_bytes:
            raise _fault(
                FaultKind.CONFIG,
                "Run configuration exceeds the trusted script input limit.",
                detail=(
                    f"bytes={len(input_record)}, "
                    f"limit={self._spec.limits.max_stdin_bytes}"
                ),
            )

        try:
            process = subprocess.Popen(
                self._spec.argv,
                cwd=self._spec.cwd,
                env=self._spec.environment(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                start_new_session=True,
                bufsize=0,
            )
        except OSError as exc:
            raise _fault(
                FaultKind.INFRA,
                "The trusted installed script could not be started.",
                detail=repr(exc),
            ) from exc

        try:
            cancelled = self._exchange(process, input_record, cfg, run_id, sink)
            if cancelled:
                self._terminate_process_group(process)
        except Fault:
            self._terminate_process_group(process)
            raise
        except BaseException as exc:
            self._terminate_process_group(process)
            if not isinstance(exc, Exception):
                raise
            raise _fault(
                FaultKind.INFRA,
                "Unexpected failure while communicating with the trusted script.",
                detail=repr(exc),
            ) from exc
        finally:
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()

    def _exchange(
        self,
        process: subprocess.Popen[bytes],
        input_record: bytes,
        cfg: RunConfig,
        run_id: RunId,
        sink: PointSink,
    ) -> bool:
        assert process.stdin is not None
        assert process.stdout is not None
        assert process.stderr is not None
        selector = selectors.DefaultSelector()
        stdin = process.stdin
        stdout = process.stdout
        stderr = process.stderr
        os.set_blocking(stdin.fileno(), False)
        os.set_blocking(stdout.fileno(), False)
        os.set_blocking(stderr.fileno(), False)
        selector.register(stdin, selectors.EVENT_WRITE, "stdin")
        selector.register(stdout, selectors.EVENT_READ, "stdout")
        selector.register(stderr, selectors.EVENT_READ, "stderr")

        pending_input = memoryview(input_record)
        stdout_buffer = bytearray()
        stdout_total = 0
        stderr_buffer = bytearray()
        event_count = 0
        terminal_seen = False
        deadline = time.monotonic() + float(self._spec.limits.timeout_s)

        try:
            while selector.get_map() or process.poll() is None:
                if (
                    isinstance(sink, CancellationAwarePointSink)
                    and sink.cancelled()
                ):
                    raise _fault(
                        FaultKind.STOPPED,
                        "The trusted script run was cancelled.",
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _fault(
                        FaultKind.TIMEOUT,
                        "The trusted script exceeded its execution timeout.",
                        detail=f"timeout_s={self._spec.limits.timeout_s}",
                    )
                for key, _mask in selector.select(min(remaining, 0.05)):
                    stream = key.fileobj
                    if key.data == "stdin":
                        try:
                            written = os.write(stream.fileno(), pending_input)
                        except BrokenPipeError:
                            written = 0
                            pending_input = pending_input[len(pending_input):]
                        else:
                            pending_input = pending_input[written:]
                        if not pending_input:
                            selector.unregister(stream)
                            stream.close()
                        continue

                    try:
                        chunk = os.read(stream.fileno(), 65_536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        selector.unregister(stream)
                        stream.close()
                        if key.data == "stdout" and stdout_buffer:
                            raise _fault(
                                FaultKind.INCOMPLETE_DATA,
                                "The trusted script emitted an unterminated JSONL record.",
                            )
                        continue

                    if key.data == "stderr":
                        stderr_buffer.extend(chunk)
                        if len(stderr_buffer) > self._spec.limits.max_stderr_bytes:
                            raise _fault(
                                FaultKind.INCOMPLETE_DATA,
                                "The trusted script exceeded its stderr limit.",
                                detail=(
                                    f"limit={self._spec.limits.max_stderr_bytes} bytes"
                                ),
                            )
                        continue

                    stdout_total += len(chunk)
                    if stdout_total > self._spec.limits.max_stdout_bytes:
                        raise _fault(
                            FaultKind.INCOMPLETE_DATA,
                            "The trusted script exceeded its total stdout limit.",
                            detail=f"limit={self._spec.limits.max_stdout_bytes} bytes",
                        )
                    stdout_buffer.extend(chunk)
                    while b"\n" in stdout_buffer:
                        line, _, remainder = stdout_buffer.partition(b"\n")
                        stdout_buffer = bytearray(remainder)
                        if len(line) > self._spec.limits.max_stdout_line_bytes:
                            raise _fault(
                                FaultKind.INCOMPLETE_DATA,
                                "The trusted script exceeded its stdout line limit.",
                                detail=(
                                    f"limit={self._spec.limits.max_stdout_line_bytes} bytes"
                                ),
                            )
                        event_count += 1
                        if event_count > self._spec.limits.max_events:
                            raise _fault(
                                FaultKind.INCOMPLETE_DATA,
                                "The trusted script exceeded its event-count limit.",
                                detail=f"limit={self._spec.limits.max_events}",
                            )
                        try:
                            payload = _strict_json(line)
                            if terminal_seen:
                                raise _ProtocolError("terminal must be the final stdout event")
                            event_type = payload.get("type")
                            if event_type == "point":
                                point = _point_from_event(payload, run_id, cfg)
                                if not sink(point):
                                    return True
                            elif event_type == "terminal":
                                _exact_keys(
                                    payload,
                                    required=frozenset({"type", "status"}),
                                )
                                if payload["status"] != "completed":
                                    raise _ProtocolError(
                                        "terminal status must be 'completed'"
                                    )
                                terminal_seen = True
                            else:
                                raise _ProtocolError(
                                    f"unknown event type {event_type!r}"
                                )
                        except _ProtocolError as exc:
                            raise _fault(
                                FaultKind.INCOMPLETE_DATA,
                                "The trusted script emitted invalid JSONL protocol data.",
                                detail=str(exc),
                            ) from exc
                    if len(stdout_buffer) > self._spec.limits.max_stdout_line_bytes:
                        raise _fault(
                            FaultKind.INCOMPLETE_DATA,
                            "The trusted script exceeded its stdout line limit.",
                            detail=f"limit={self._spec.limits.max_stdout_line_bytes} bytes",
                        )

            return_code = process.wait(timeout=0)
            if return_code != 0:
                raise _fault(
                    FaultKind.INFRA,
                    "The trusted script exited unsuccessfully.",
                    # stderr can contain credentials or instrument data.  The
                    # Fault is persisted/user-visible, so retain only bounded
                    # metadata and never the child-provided text itself.
                    detail=(
                        f"returncode={return_code}; stderr_bytes={len(stderr_buffer)}"
                    ),
                )
            if not terminal_seen:
                raise _fault(
                    FaultKind.INCOMPLETE_DATA,
                    "The trusted script exited without a terminal event.",
                )
            return False
        finally:
            selector.close()

    def _terminate_process_group(self, process: subprocess.Popen[bytes]) -> None:
        group_id = process.pid

        def signal_group(sig: signal.Signals) -> bool:
            try:
                os.killpg(group_id, sig)
                return True
            except (ProcessLookupError, PermissionError):
                return False

        def group_exists() -> bool:
            try:
                os.killpg(group_id, 0)
                return True
            except (ProcessLookupError, PermissionError):
                return False

        # Always address the process group, even if its leader already exited:
        # descendants may still be running under the inherited group id.
        signal_group(signal.SIGTERM)
        deadline = time.monotonic() + float(self._spec.limits.terminate_grace_s)
        while group_exists() and time.monotonic() < deadline:
            time.sleep(min(0.01, max(0.0, deadline - time.monotonic())))
        if group_exists():
            signal_group(signal.SIGKILL)
            kill_deadline = (
                time.monotonic() + float(self._spec.limits.terminate_grace_s)
            )
            while group_exists() and time.monotonic() < kill_deadline:
                time.sleep(min(0.01, max(0.0, kill_deadline - time.monotonic())))

        if process.poll() is not None:
            return
        try:
            process.wait(timeout=float(self._spec.limits.terminate_grace_s))
            return
        except subprocess.TimeoutExpired:
            pass
        signal_group(signal.SIGKILL)
        try:
            process.wait(timeout=float(self._spec.limits.terminate_grace_s))
        except subprocess.TimeoutExpired:
            process.kill()
            # Never turn cancellation into an unbounded wait.  A second
            # bounded reap attempt is best-effort; the OS will still enforce
            # the already-issued SIGKILL if an unusual process state delays
            # collection.
            try:
                process.wait(timeout=float(self._spec.limits.terminate_grace_s))
            except subprocess.TimeoutExpired:
                return
