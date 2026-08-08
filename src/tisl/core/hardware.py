"""Shared, side-effect-bounded admission for future physical execution lanes."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable
from dataclasses import dataclass

from ..contracts import (
    AdapterCapability,
    ApprovalToken,
    DeviceCapabilities,
    HardwareNotReadyError,
    HardwareReadiness,
    HardwareSafetyDocuments,
    RunConfig,
)
from .faults import Fault, FaultKind
from .ports import ExecutionAdapter, HardwareExecutionAdapter
from .preflight import PreflightReport, run_all


@dataclass(frozen=True, slots=True)
class HardwareAdmission:
    """One fresh, server-admitted hardware snapshot.

    This remains software evidence.  It authorizes neither physical output nor
    an electrical claim; the caller still needs a plan-bound approval and
    controller lease.
    """

    adapter: HardwareExecutionAdapter
    adapter_capability: AdapterCapability
    capabilities: DeviceCapabilities
    safety_documents: HardwareSafetyDocuments
    readiness: HardwareReadiness
    preflight: PreflightReport
    resources: tuple[str, ...]
    execution_timeout_s: float
    config_sha256: str


_AUTHORITY_SEAL = object()


class _HardwareExecutionAuthority:
    """Process-local, one-shot authority for one exact admitted execution.

    This is deliberately private and cannot be created through the public
    contracts package.  It is a software control boundary, not a substitute
    for process isolation or a physical interlock.
    """

    __slots__ = ("_admission", "_consumed", "_lock", "_plan_sha256", "_seal")

    def __init__(
        self,
        *,
        seal: object,
        admission: HardwareAdmission,
        plan_sha256: str,
    ) -> None:
        if seal is not _AUTHORITY_SEAL:
            raise TypeError("hardware execution authority is internal")
        self._seal = seal
        self._admission = admission
        self._plan_sha256 = plan_sha256
        self._consumed = False
        self._lock = threading.Lock()


def _validate_hardware_execution_authority(
    authority: object,
    *,
    adapter: ExecutionAdapter,
    cfg: RunConfig,
) -> HardwareAdmission:
    if (
        type(authority) is not _HardwareExecutionAuthority
        or authority._seal is not _AUTHORITY_SEAL
    ):
        raise Fault(
            kind=FaultKind.CONFIG,
            user_message=(
                "Physical execution requires an internal one-shot authority from "
                "HardwareControlPlane."
            ),
            suggested_action="Use the authenticated prepare/approve/start control path.",
        )
    admission = authority._admission
    if authority._consumed:
        raise Fault(
            kind=FaultKind.CONFIG,
            user_message="Hardware execution authority was already consumed.",
            suggested_action="Prepare and approve a new exact hardware plan.",
        )
    if admission.adapter is not adapter:
        raise Fault(
            kind=FaultKind.INVALID_MAPPING,
            user_message="Hardware authority belongs to a different adapter instance.",
            suggested_action="Resolve and execute the exact admitted adapter instance.",
        )
    if adapter.capability != admission.adapter_capability:
        raise Fault(
            kind=FaultKind.INVALID_MAPPING,
            user_message="Hardware adapter capability changed after admission.",
            suggested_action="Prepare and approve a new exact hardware plan.",
        )
    if cfg.sha256() != admission.config_sha256:
        raise Fault(
            kind=FaultKind.INVALID_MAPPING,
            user_message="Hardware authority belongs to a different run configuration.",
            suggested_action="Prepare and approve this exact configuration.",
        )
    return admission


def _issue_hardware_execution_authority(
    admission: HardwareAdmission,
    *,
    cfg: RunConfig,
    plan_sha256: str,
    approval: ApprovalToken,
) -> object:
    """Bind consumed human approval to one exact admitted execution."""

    if cfg.sha256() != admission.config_sha256:
        raise Fault(
            kind=FaultKind.INVALID_MAPPING,
            user_message="Cannot authorize an admission for a different configuration.",
            suggested_action="Repeat prepare/start for the exact configuration.",
        )
    approval.consume(plan_sha256)
    return _HardwareExecutionAuthority(
        seal=_AUTHORITY_SEAL,
        admission=admission,
        plan_sha256=plan_sha256,
    )


def _consume_hardware_execution_authority(
    authority: object,
    *,
    adapter: ExecutionAdapter,
    cfg: RunConfig,
    now_s: Callable[[], float],
) -> HardwareAdmission:
    """Consume authority and recheck freshness without another adapter read."""

    admission = _validate_hardware_execution_authority(
        authority, adapter=adapter, cfg=cfg,
    )
    assert type(authority) is _HardwareExecutionAuthority
    with authority._lock:
        if authority._consumed:
            raise Fault(
                kind=FaultKind.CONFIG,
                user_message="Hardware execution authority was already consumed.",
                suggested_action="Prepare and approve a new exact hardware plan.",
            )
        try:
            admission.readiness.assert_ready(now_s())
        except HardwareNotReadyError as exc:
            raise Fault(
                kind=FaultKind.UNSUPPORTED_CAPABILITY,
                user_message=f"Authorized hardware readiness is no longer usable: {exc}",
                suggested_action="Capture, prepare, and approve a fresh hardware plan.",
                detail=repr(exc),
            ) from exc
        authority._consumed = True
    return admission


def admit_hardware_execution(
    adapter: ExecutionAdapter,
    cfg: RunConfig,
    *,
    now_s: Callable[[], float],
) -> HardwareAdmission:
    """Fail before output unless every server-owned physical gate is satisfied."""

    capability = adapter.capability
    if capability.synthetic:
        raise Fault(
            kind=FaultKind.UNSUPPORTED_CAPABILITY,
            user_message="Synthetic adapters do not use the physical-control admission path.",
            suggested_action="Submit this lane through the ordinary non-physical run path.",
        )
    if not isinstance(adapter, HardwareExecutionAdapter):
        raise Fault(
            kind=FaultKind.UNSUPPORTED_CAPABILITY,
            user_message=(
                "A non-synthetic adapter must implement HardwareExecutionAdapter; "
                "nothing was sent to hardware."
            ),
            suggested_action="Implement the readiness, resource, deadline, and stop contracts first.",
        )
    if not capability.requires_human_approval:
        raise Fault(
            kind=FaultKind.UNSUPPORTED_CAPABILITY,
            user_message=(
                "A non-synthetic adapter must require single-use human approval; "
                "nothing was sent to hardware."
            ),
            suggested_action="Declare requires_human_approval=True for the physical lane.",
        )
    if capability.adapter != adapter.name or cfg.adapter != adapter.name:
        raise Fault(
            kind=FaultKind.INVALID_MAPPING,
            user_message="Hardware adapter identity does not match its capability or run config.",
            suggested_action="Use one server-owned adapter identity throughout the request.",
            detail=(
                f"adapter.name={adapter.name!r}, capability.adapter={capability.adapter!r}, "
                f"config.adapter={cfg.adapter!r}"
            ),
        )
    capabilities = adapter.device_capabilities
    if not isinstance(capabilities, DeviceCapabilities) or not capabilities.device_id.strip():
        raise Fault(
            kind=FaultKind.UNSUPPORTED_CAPABILITY,
            user_message="Hardware adapter did not provide a valid device capability document.",
            suggested_action="Provide server-owned DeviceCapabilities before hardware preflight.",
        )
    resources = adapter.resource_ids
    if (
        type(resources) is not tuple
        or not resources
        or any(type(resource) is not str or not resource.strip() for resource in resources)
        or len(set(resources)) != len(resources)
    ):
        raise Fault(
            kind=FaultKind.UNSUPPORTED_CAPABILITY,
            user_message="Hardware adapter resource_ids must be non-empty, unique strings.",
            suggested_action="Declare every exclusive hardware resource before execution.",
        )
    timeout_s = adapter.execution_timeout_s(cfg)
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(float(timeout_s))
        or float(timeout_s) <= 0.0
        or float(timeout_s) > 86_400.0
    ):
        raise Fault(
            kind=FaultKind.UNSUPPORTED_CAPABILITY,
            user_message="Hardware execution timeout must be in (0, 86400] seconds.",
            suggested_action="Declare a finite server-owned adapter timeout before execution.",
        )

    preflight = run_all(cfg, capabilities)
    try:
        safety_documents = adapter.hardware_safety_documents(cfg)
    except Fault:
        raise
    except Exception as exc:  # noqa: BLE001 - adapter boundary must classify failures
        raise Fault(
            kind=FaultKind.INFRA,
            user_message=f"Hardware safety-document lookup failed: {exc}",
            suggested_action="Repair the server-registered document provider.",
            detail=repr(exc),
        ) from exc
    if not isinstance(safety_documents, HardwareSafetyDocuments):
        raise Fault(
            kind=FaultKind.UNSUPPORTED_CAPABILITY,
            user_message=(
                "Hardware adapter did not return a HardwareSafetyDocuments contract."
            ),
            suggested_action="Register immutable safety documents before hardware preflight.",
        )
    if safety_documents.device_id != capabilities.device_id:
        raise Fault(
            kind=FaultKind.INVALID_MAPPING,
            user_message="Hardware safety documents belong to a different device.",
            suggested_action="Register documents for the selected server-owned device.",
        )
    config_sha256 = cfg.sha256()
    if safety_documents.config_sha256 != config_sha256:
        raise Fault(
            kind=FaultKind.INVALID_MAPPING,
            user_message="Hardware safety documents belong to a different run configuration.",
            suggested_action="Generate documents for this exact effective config.",
        )
    try:
        readiness = adapter.hardware_preflight(cfg)
    except Fault:
        raise
    except Exception as exc:  # noqa: BLE001 - adapter boundary must classify failures
        raise Fault(
            kind=FaultKind.INFRA,
            user_message=f"Hardware preflight failed: {exc}",
            suggested_action="Resolve device readiness before resubmitting.",
            detail=repr(exc),
        ) from exc
    if not isinstance(readiness, HardwareReadiness):
        raise Fault(
            kind=FaultKind.UNSUPPORTED_CAPABILITY,
            user_message="Hardware preflight did not return a HardwareReadiness contract.",
            suggested_action="Return a strictly validated HardwareReadiness snapshot.",
        )
    if readiness.adapter != adapter.name or readiness.device_id != capabilities.device_id:
        raise Fault(
            kind=FaultKind.INVALID_MAPPING,
            user_message="Hardware readiness belongs to a different adapter or device.",
            suggested_action="Discard the snapshot and preflight the selected device again.",
        )
    if readiness.capability_sha256 != capabilities.sha256():
        raise Fault(
            kind=FaultKind.INVALID_MAPPING,
            user_message="Hardware readiness was produced for a different capability document.",
            suggested_action="Discard the snapshot and preflight the active capability again.",
        )
    document_hashes = {
        "limits_sha256": safety_documents.limits_sha256,
        "calibration_sha256": safety_documents.calibration_sha256,
        "command_manifest_sha256": safety_documents.command_manifest_sha256,
    }
    mismatched_documents = [
        name for name, expected in document_hashes.items()
        if getattr(readiness, name) != expected
    ]
    if mismatched_documents:
        raise Fault(
            kind=FaultKind.INVALID_MAPPING,
            user_message=(
                "Hardware readiness hashes do not match the server-owned safety "
                f"documents ({mismatched_documents})."
            ),
            suggested_action="Discard forged or stale readiness and repeat admission.",
        )
    try:
        readiness.assert_ready(now_s())
    except HardwareNotReadyError as exc:
        raise Fault(
            kind=FaultKind.UNSUPPORTED_CAPABILITY,
            user_message=f"Hardware readiness blocked execution: {exc}",
            suggested_action="Restore readiness and capture a fresh snapshot before resubmitting.",
            detail=repr(exc),
        ) from exc
    return HardwareAdmission(
        adapter=adapter,
        adapter_capability=capability,
        capabilities=capabilities,
        safety_documents=safety_documents,
        readiness=readiness,
        preflight=preflight,
        resources=tuple(sorted(resources)),
        execution_timeout_s=float(timeout_s),
        config_sha256=config_sha256,
    )


__all__ = ["HardwareAdmission", "admit_hardware_execution"]
