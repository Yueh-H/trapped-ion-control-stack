from __future__ import annotations

import dataclasses
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tisl.adapters.subprocess_script import SubprocessScriptAdapter
from tisl.contracts import (
    AdapterCapability,
    ClaimLevel,
    RunConfig,
    RunId,
    ScanAxis,
    ScriptLimits,
    ScriptSpec,
)
from tisl.core.faults import Fault, FaultKind


WORKER = Path(__file__).parents[1] / "fixtures" / "subprocess_script_worker.py"
RUN_ID = RunId("20260808-120000-script-test-abcd")


def pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_pid_gone(pid: int, *, timeout_s: float = 0.5) -> bool:
    deadline = time.monotonic() + timeout_s
    while pid_exists(pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    return not pid_exists(pid)


def cleanup_pid(pid: int) -> None:
    if not pid_exists(pid):
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.monotonic() + 0.5
    while pid_exists(pid) and time.monotonic() < deadline:
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
        time.sleep(0.01)


def make_config(
    mode: str = "happy",
    *,
    axes: tuple[ScanAxis, ...] | None = None,
    **extras: object,
) -> RunConfig:
    return RunConfig(
        profile_id="reference",
        adapter="trusted_worker",
        axes=axes or (ScanAxis("rabi", "duration", 0.0, 0.0, 1),),
        shots=4,
        qubits=(3,),
        extras={"worker_mode": mode, **extras},
    )


def make_adapter(**limits: object) -> SubprocessScriptAdapter:
    return SubprocessScriptAdapter(
        ScriptSpec(
            script_id="trusted_worker",
            argv=(sys.executable, str(WORKER)),
            cwd=str(WORKER.parent),
            env=(("PYTHONIOENCODING", "utf-8"),),
            limits=ScriptLimits(**limits),
        )
    )


def assert_fault(mode: str, kind: FaultKind, **limits: object) -> Fault:
    with pytest.raises(Fault) as caught:
        make_adapter(**limits).execute(make_config(mode), RUN_ID, lambda _point: True)
    assert caught.value.kind is kind
    return caught.value


def test_script_spec_is_immutable_and_environment_is_detached() -> None:
    spec = make_adapter().spec
    with pytest.raises(dataclasses.FrozenInstanceError):
        spec.cwd = "/tmp"  # type: ignore[misc]
    environment = spec.environment()
    environment["UNLISTED"] = "value"
    assert spec.environment() == {"PYTHONIOENCODING": "utf-8"}


def test_adapter_uses_the_exact_server_owned_capability() -> None:
    capability = AdapterCapability(
        adapter="trusted_worker",
        max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
        synthetic=True,
        accepted_program_kinds=("none", "installed_script"),
        min_dimensions=1,
        max_dimensions=1,
        supports_explicit_axes=False,
    )
    base = make_adapter().spec
    adapter = SubprocessScriptAdapter(base, capability=capability)

    assert adapter.capability is capability


def test_adapter_rejects_a_capability_for_another_script() -> None:
    capability = AdapterCapability(
        adapter="other_worker",
        max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
    )

    with pytest.raises(ValueError, match="must match the trusted script id"):
        SubprocessScriptAdapter(make_adapter().spec, capability=capability)


def test_happy_path_reconstructs_exact_livepoint_and_parent_injects_run_id() -> None:
    points = []
    make_adapter().execute(make_config(), RUN_ID, lambda point: points.append(point) or True)

    assert len(points) == 1
    point = points[0]
    assert point.run_id is RUN_ID
    assert point.index == 0
    assert point.x == 0.25
    assert point.y == 0.25
    assert point.shots == 4
    assert point.counts == (3, 1)
    assert point.readout_qubits == (3,)
    assert point.per_qubit_counts == ((3, 1),)
    assert point.per_qubit_photon_histograms == ((3, 1),)
    assert point.photon_count_threshold == 1


def test_subprocess_protocol_requires_coordinates_for_multi_axis_points() -> None:
    axes = (
        ScanAxis("rabi", "duration", 0.0, 1.0, 2),
        ScanAxis("rabi", "phase", -1.0, 1.0, 2),
    )
    with pytest.raises(Fault) as caught:
        make_adapter().execute(
            make_config(axes=axes),
            RUN_ID,
            lambda _point: True,
        )

    assert caught.value.kind is FaultKind.INCOMPLETE_DATA
    assert "coordinates is required" in caught.value.detail


def test_child_cannot_supply_or_spoof_run_id() -> None:
    fault = assert_fault("spoof_run_id", FaultKind.INCOMPLETE_DATA)
    assert "run_id" in fault.detail


@pytest.mark.parametrize("mode", ["malformed", "nonfinite"])
def test_malformed_or_nonfinite_json_is_rejected(mode: str) -> None:
    fault = assert_fault(mode, FaultKind.INCOMPLETE_DATA)
    assert "invalid JSONL" in fault.user_message


def test_stdout_line_limit_is_enforced() -> None:
    assert_fault(
        "oversize_line",
        FaultKind.INCOMPLETE_DATA,
        max_stdout_line_bytes=128,
        max_stdout_bytes=20_000,
    )


def test_total_stdout_limit_is_enforced_independently() -> None:
    assert_fault(
        "oversize_total",
        FaultKind.INCOMPLETE_DATA,
        max_stdout_line_bytes=1_000,
        max_stdout_bytes=1_200,
    )


def test_event_count_limit_is_enforced() -> None:
    assert_fault("too_many", FaultKind.INCOMPLETE_DATA, max_events=2)


def test_terminal_event_is_mandatory() -> None:
    fault = assert_fault("missing_terminal", FaultKind.INCOMPLETE_DATA)
    assert "without a terminal event" in fault.user_message


def test_timeout_terminates_process_group_within_bound() -> None:
    started = time.monotonic()
    assert_fault(
        "timeout",
        FaultKind.TIMEOUT,
        timeout_s=0.1,
        terminate_grace_s=0.1,
    )
    assert time.monotonic() - started < 1.0


def test_sink_cancellation_terminates_process_group_and_returns() -> None:
    points = []
    started = time.monotonic()
    make_adapter(timeout_s=5.0, terminate_grace_s=0.1).execute(
        make_config("cancel"),
        RUN_ID,
        lambda point: points.append(point) and False,
    )
    assert len(points) == 1
    assert time.monotonic() - started < 1.0


def test_base_exception_from_sink_terminates_and_reaps_child() -> None:
    child_pid: int | None = None

    def abort(point) -> bool:
        nonlocal child_pid
        child_pid = int(point.x)
        raise KeyboardInterrupt("test callback abort")

    try:
        with pytest.raises(KeyboardInterrupt, match="test callback abort"):
            make_adapter(timeout_s=5.0, terminate_grace_s=0.05).execute(
                make_config("report_pid_then_sleep"),
                RUN_ID,
                abort,
            )
        assert child_pid is not None
        assert wait_pid_gone(child_pid), "subprocess survived BaseException cleanup"
    finally:
        if child_pid is not None:
            cleanup_pid(child_pid)


def test_termination_kills_descendant_after_group_leader_exits() -> None:
    descendant_pid: int | None = None

    def cancel(point) -> bool:
        nonlocal descendant_pid
        descendant_pid = int(point.x)
        return False

    try:
        make_adapter(timeout_s=5.0, terminate_grace_s=0.05).execute(
            make_config("descendant_ignores_term"),
            RUN_ID,
            cancel,
        )
        assert descendant_pid is not None
        assert wait_pid_gone(descendant_pid), (
            "SIGTERM-ignoring descendant survived process-group cleanup"
        )
    finally:
        if descendant_pid is not None:
            cleanup_pid(descendant_pid)


def test_stderr_limit_is_enforced_without_pipe_deadlock() -> None:
    started = time.monotonic()
    assert_fault(
        "stderr_oversize",
        FaultKind.INCOMPLETE_DATA,
        max_stderr_bytes=128,
        timeout_s=2.0,
        terminate_grace_s=0.1,
    )
    assert time.monotonic() - started < 1.0


def test_nonzero_exit_fault_never_contains_raw_stderr() -> None:
    fault = assert_fault("failure_secret", FaultKind.INFRA)
    assert "SECRET_TOKEN" not in fault.detail
    assert "must-not-enter-fault" not in fault.detail
    assert "returncode=2" in fault.detail
    assert "stderr_bytes=" in fault.detail


def test_process_group_termination_never_uses_unbounded_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    class StuckProcess:
        pid = 12345

        def __init__(self) -> None:
            self.wait_timeouts: list[float | None] = []
            self.kill_calls = 0

        def poll(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> None:
            self.wait_timeouts.append(timeout)
            raise subprocess.TimeoutExpired("trusted-worker", timeout)

        def kill(self) -> None:
            self.kill_calls += 1

    signals: list[int] = []
    monkeypatch.setattr(
        "tisl.adapters.subprocess_script.os.killpg",
        lambda _pid, sig: signals.append(sig),
    )
    process = StuckProcess()
    make_adapter(terminate_grace_s=0.01)._terminate_process_group(process)  # type: ignore[arg-type]

    assert signals
    assert process.kill_calls == 1
    assert process.wait_timeouts
    assert all(timeout is not None for timeout in process.wait_timeouts)


@pytest.mark.parametrize(
    "key", ["argv", "command", "cwd", "env", "executable", "script_path"]
)
def test_request_cannot_override_server_owned_execution(key: str) -> None:
    with pytest.raises(Fault) as caught:
        make_adapter().execute(make_config(**{key: "/tmp/attacker.py"}), RUN_ID, lambda _: True)
    assert caught.value.kind is FaultKind.CONFIG
