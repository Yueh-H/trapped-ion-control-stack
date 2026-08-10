"""Compile and execute device-block automation with locks and compensation."""

from __future__ import annotations

import math
import time
import threading
from dataclasses import dataclass
from typing import Any

from ..contracts.automation import (
    ActionPhase,
    AutomationContractError,
    AutomationPlan,
    AutomationProfile,
    DeviceAction,
    resolve_arguments,
    resolve_parameter_values,
    split_device_block_id,
)
from ..contracts.device_api import DeviceTransport, JsonValue, json_safe
from ..core.device_registry import DeviceRegistry, DeviceRegistryError


class AutomationError(RuntimeError):
    """A plan is invalid, unsafe for this executor, or failed during execution."""


MAX_PLAN_RETURN_BUDGET_S = 1_800.0


@dataclass(frozen=True, slots=True)
class ActionTrace:
    action_id: str
    device_id: str
    method: str
    phase: str
    status: str
    value: JsonValue = None
    error: str = ""

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "action_id": self.action_id,
            "device_id": self.device_id,
            "method": self.method,
            "phase": self.phase,
            "status": self.status,
            "value": json_safe(self.value),
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class AutomationRunResult:
    plan_sha256: str
    status: str
    trace: tuple[ActionTrace, ...]
    resources: tuple[str, ...]
    synthetic: bool
    error: str = ""

    @property
    def succeeded(self) -> bool:
        return self.status == "completed"

    def to_dict(self) -> dict[str, JsonValue]:
        limitations: list[JsonValue] = (
            [
                "any command was sent to a physical instrument",
                "physical RF, DC, or AWG output",
                "real-time trigger alignment or waveform fidelity",
            ]
            if self.synthetic else [
                "that a device acknowledgement proves the commanded physical output",
                "electrical waveform accuracy or real-time trigger alignment",
                "a measured value without an independent evidence provider",
            ]
        )
        if self.status == "indeterminate":
            limitations.append(
                "whether the timed-out action changed device state; affected resources "
                "remain quarantined until controller restart and operator safe-state confirmation"
            )
        return {
            "plan_sha256": self.plan_sha256,
            "status": self.status,
            "claim_level": "software_simulated" if self.synthetic else "implemented",
            "resources": list(self.resources),
            "synthetic": self.synthetic,
            "trace": [item.to_dict() for item in self.trace],
            "error": self.error,
            "does_not_prove": limitations,
        }


def block_catalog(devices: DeviceRegistry) -> list[dict[str, JsonValue]]:
    """Expose every allowlisted device method as one composable block."""
    result: list[dict[str, JsonValue]] = []
    payload = devices.describe_all()
    device_values = payload.get("devices")
    if not isinstance(device_values, list):
        raise AutomationError("device registry catalog has no device list")
    for device_value in device_values:
        if not isinstance(device_value, dict):
            raise AutomationError("device registry catalog contains a non-object device")
        device_id = device_value.get("device_id")
        transport = device_value.get("transport")
        method_values = device_value.get("methods")
        if not isinstance(device_id, str) or not isinstance(transport, str):
            raise AutomationError("device registry catalog contains an invalid device identity")
        if not isinstance(method_values, list):
            raise AutomationError(f"device {device_id!r} catalog has no method list")
        for method_value in method_values:
            if not isinstance(method_value, dict):
                raise AutomationError(f"device {device_id!r} catalog contains a non-object method")
            method_name = method_value.get("name")
            summary = method_value.get("summary")
            parameters = method_value.get("parameters")
            if not isinstance(method_name, str) or not isinstance(summary, str):
                raise AutomationError(f"device {device_id!r} catalog has invalid method metadata")
            if not isinstance(parameters, list):
                raise AutomationError(
                    f"device {device_id!r} method {method_name!r} has no parameter list"
                )
            result.append({
                "block_id": f"device:{device_id}.{method_name}",
                "device_id": device_id,
                "method": method_name,
                "transport": transport,
                "label": f"{device_id} · {method_name}",
                "description": summary,
                "parameters": parameters,
            })
    return sorted(result, key=lambda item: str(item["block_id"]))


def compile_profile(
    profile: AutomationProfile,
    devices: DeviceRegistry,
    parameters: dict[str, Any] | None = None,
    *,
    allow_physical: bool = False,
) -> AutomationPlan:
    """Resolve bindings without constructing a driver or authorizing output.

    ``allow_physical`` is retained only to reject the former boolean bypass.
    Compilation is side-effect free for every transport; execution policy is a
    separate boundary.
    """
    if allow_physical:
        raise AutomationError(
            "allow_physical boolean authorization was removed; physical output needs "
            "the authenticated, approval-gated hardware control boundary"
        )
    try:
        values = resolve_parameter_values(profile, parameters)
        actions: list[DeviceAction] = []
        resources: set[str] = set()
        for step in profile.steps:
            action = _compile_action(
                step.instance_id, step.block_id, step.arguments, step.phase,
                step.timeout_s, devices, values,
            )
            compensation = None
            if step.compensation is not None:
                compensation = _compile_action(
                    f"{step.instance_id}_compensation",
                    step.compensation.block_id,
                    step.compensation.arguments,
                    ActionPhase.FINALIZE,
                    step.timeout_s,
                    devices,
                    values,
                )
                resources.add(compensation.device_id)
            action = DeviceAction(
                action_id=action.action_id,
                device_id=action.device_id,
                method=action.method,
                kwargs=action.kwargs,
                phase=action.phase,
                timeout_s=action.timeout_s,
                compensation=compensation,
            )
            actions.append(action)
            resources.add(action.device_id)
    except (AutomationContractError, DeviceRegistryError) as exc:
        raise AutomationError(str(exc)) from exc
    return AutomationPlan(
        profile_id=profile.profile_id,
        profile_sha256=profile.sha256(),
        parameters=values,
        actions=tuple(actions),
        resources=tuple(sorted(resources)),
    )


def _compile_action(
    action_id: str,
    block_id: str,
    arguments: dict[str, JsonValue],
    phase: ActionPhase,
    timeout_s: float,
    devices: DeviceRegistry,
    parameters: dict[str, JsonValue],
) -> DeviceAction:
    device_name, method = split_device_block_id(block_id)
    resolved = resolve_arguments(arguments, parameters)
    if not isinstance(resolved, dict):
        raise AutomationContractError(f"{action_id}: resolved arguments must be an object")
    canonical, bound = devices.validate_call(device_name, method, **resolved)
    return DeviceAction(action_id, canonical, method, bound, phase, timeout_s)


class AutomationEngine:
    """Execute a compiled plan while serialising shared resources and compensating failures."""

    def __init__(self, devices: DeviceRegistry, *, allow_physical: bool = False) -> None:
        if allow_physical:
            raise AutomationError(
                "allow_physical boolean authorization was removed; use the hardware "
                "prepare/approval/start boundary"
            )
        self.devices = devices

    def compile(
        self, profile: AutomationProfile, parameters: dict[str, Any] | None = None,
    ) -> AutomationPlan:
        return compile_profile(
            profile, self.devices, parameters,
        )

    def execute(self, plan: AutomationPlan, *, dry_run: bool = False) -> AutomationRunResult:
        action_resources = {
            item.device_id
            for action in plan.actions
            for item in (action, action.compensation)
            if item is not None
        }
        if tuple(sorted(action_resources)) != plan.resources:
            raise AutomationError(
                "automation plan resource manifest does not match its actions"
            )
        phase_order = {phase: index for index, phase in enumerate(ActionPhase)}
        phases = [phase_order[action.phase] for action in plan.actions]
        if phases != sorted(phases):
            raise AutomationError("automation plan phases are not ordered")
        physical_resources = [
            name
            for name in plan.resources
            if self.devices.transport(name) is not DeviceTransport.SIMULATED
        ]
        if physical_resources and not dry_run:
            raise AutomationError(
                "physical automation execution is disabled; validate with dry_run and "
                "use the authenticated hardware control boundary when a hardware adapter "
                f"is installed: {physical_resources}"
            )
        for action in plan.actions:
            self.devices.validate_call(action.device_id, action.method, **action.kwargs)
            if action.compensation is not None:
                self.devices.validate_call(
                    action.compensation.device_id,
                    action.compensation.method,
                    **action.compensation.kwargs,
                )
        synthetic = not physical_resources
        try:
            return_budget_s = math.fsum(
                action.timeout_s
                + (0.0 if action.compensation is None else action.compensation.timeout_s)
                for action in plan.actions
            )
        except (OverflowError, ValueError) as exc:
            raise AutomationError("automation plan return budget must be finite") from exc
        if (
            not math.isfinite(return_budget_s)
            or return_budget_s <= 0.0
            or return_budget_s > MAX_PLAN_RETURN_BUDGET_S
        ):
            raise AutomationError(
                "automation plan aggregate return budget must be in "
                f"(0, {MAX_PLAN_RETURN_BUDGET_S}] seconds, got {return_budget_s}"
            )
        if dry_run:
            return AutomationRunResult(
                plan_sha256=plan.sha256(), status="validated",
                trace=tuple(
                    ActionTrace(
                        item.action_id, item.device_id, item.method,
                        item.phase.value, "validated",
                    )
                    for item in plan.actions
                ),
                resources=plan.resources,
                synthetic=synthetic,
            )

        quarantined = {
            name: reason
            for name in plan.resources
            if (reason := self.devices.quarantine_status(name)) is not None
        }
        if quarantined:
            raise AutomationError(f"automation resources are quarantined: {quarantined}")

        trace: list[ActionTrace] = []
        trace_lock = threading.Lock()
        in_flight: list[DeviceAction] = []
        result_box: list[AutomationRunResult] = []
        settled = threading.Event()

        def target() -> None:
            try:
                result_box.append(self._execute_locked(
                    plan, synthetic, trace, trace_lock, in_flight,
                ))
            except Exception as exc:  # noqa: BLE001 -- thread boundary must settle
                with trace_lock:
                    snapshot = tuple(trace)
                result_box.append(AutomationRunResult(
                    plan.sha256(), "failed", snapshot, plan.resources,
                    synthetic=synthetic, error=f"{type(exc).__name__}: {exc}",
                ))
            finally:
                settled.set()

        worker = threading.Thread(
            target=target,
            name=f"automation-{plan.profile_id}",
            daemon=True,
        )
        worker.start()
        try:
            settled_in_budget = settled.wait(timeout=return_budget_s)
        except Exception as exc:  # noqa: BLE001 -- a started worker makes state unknown
            settled_in_budget = False
            wait_error = f"controller wait failed: {type(exc).__name__}: {exc}; "
        else:
            wait_error = ""
        if not settled_in_budget:
            reason = (
                f"{wait_error}plan exceeded its {return_budget_s:.6g}s aggregate return budget; "
                "the in-process driver may still be running"
            )
            self.devices.quarantine_resources(list(plan.resources), reason=reason)
            with trace_lock:
                snapshot = list(trace)
                active = in_flight[-1] if in_flight else None
            if active is not None:
                snapshot.append(ActionTrace(
                    active.action_id,
                    active.device_id,
                    active.method,
                    active.phase.value,
                    "indeterminate",
                    error=reason,
                ))
            return AutomationRunResult(
                plan.sha256(), "indeterminate", tuple(snapshot), plan.resources,
                synthetic=synthetic, error=reason,
            )
        return result_box[0]

    def _execute_locked(
        self,
        plan: AutomationPlan,
        synthetic: bool,
        trace: list[ActionTrace],
        trace_lock: threading.Lock,
        in_flight: list[DeviceAction],
    ) -> AutomationRunResult:
        def set_in_flight(action: DeviceAction | None) -> None:
            with trace_lock:
                in_flight[:] = [] if action is None else [action]

        def record(item: ActionTrace) -> None:
            with trace_lock:
                trace.append(item)

        attempted: list[DeviceAction] = []
        with self.devices.acquire_resources(list(plan.resources)):
            try:
                for action in plan.actions:
                    attempted.append(action)
                    set_in_flight(action)
                    started = time.monotonic()
                    result = self.devices.call(action.device_id, action.method, **action.kwargs)
                    elapsed = time.monotonic() - started
                    if elapsed > action.timeout_s:
                        raise AutomationError(
                            f"action {action.action_id!r} exceeded timeout {action.timeout_s}s"
                        )
                    record(ActionTrace(
                        action.action_id, action.device_id, action.method,
                        action.phase.value, "completed", result.value,
                    ))
                    set_in_flight(None)
            except Exception as exc:  # noqa: BLE001 -- compensate every device failure
                error = str(exc)
                failed = attempted[-1] if attempted else None
                if failed is not None and not any(
                    item.action_id == failed.action_id for item in trace
                ):
                    record(ActionTrace(
                        failed.action_id, failed.device_id, failed.method,
                        failed.phase.value, "failed", error=error,
                    ))
                for action in reversed(attempted):
                    compensation = action.compensation
                    if compensation is None:
                        continue
                    try:
                        set_in_flight(compensation)
                        compensation_started = time.monotonic()
                        result = self.devices.call(
                            compensation.device_id,
                            compensation.method,
                            **compensation.kwargs,
                        )
                        compensation_elapsed = time.monotonic() - compensation_started
                        if compensation_elapsed > compensation.timeout_s:
                            raise AutomationError(
                                f"compensation {compensation.action_id!r} exceeded timeout "
                                f"{compensation.timeout_s}s"
                            )
                        record(ActionTrace(
                            compensation.action_id,
                            compensation.device_id,
                            compensation.method,
                            "compensation",
                            "completed",
                            result.value,
                        ))
                        set_in_flight(None)
                    except Exception as compensation_error:  # noqa: BLE001
                        record(ActionTrace(
                            compensation.action_id,
                            compensation.device_id,
                            compensation.method,
                            "compensation",
                            "failed",
                            error=str(compensation_error),
                        ))
                        set_in_flight(None)
                with trace_lock:
                    snapshot = tuple(trace)
                return AutomationRunResult(
                    plan.sha256(), "failed", snapshot, plan.resources,
                    synthetic=synthetic, error=error,
                )

        set_in_flight(None)
        with trace_lock:
            snapshot = tuple(trace)
        return AutomationRunResult(
            plan.sha256(), "completed", snapshot, plan.resources,
            synthetic=synthetic,
        )


__all__ = [
    "ActionTrace", "AutomationEngine", "AutomationError", "AutomationRunResult",
    "block_catalog", "compile_profile",
]
