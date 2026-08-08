"""Fail-closed physical-run control plane.

The ordinary ``POST /runs`` path is intentionally for non-physical lanes.  A
future physical adapter must use this two-step boundary:

``prepare``
    Server-owned capability admission and a fresh adapter readiness snapshot
    produce a durable, content-addressed plan.  No output is authorized.

``start``
    The server rechecks readiness, acquires the single-host controller lease,
    consumes an out-of-band one-shot approval, reserves an idempotency key and
    only then submits the shared core pipeline.

The software inhibit in this module is persistent and useful, but it is not a
certified physical E-stop or interlock.  That distinction is present in every
status and stop response.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..contracts import (
    HardwareReadiness,
    HardwareStopReport,
    RunConfig,
    sha256_of,
)
from ..core import (
    HardwareAdmission,
    HardwareExecutionAdapter,
    admit_hardware_execution,
)
from ..core.hardware import _issue_hardware_execution_authority
from .persistence import ControlStoreConflict, SqliteControlStore
from .runs import PhysicalRunStartupError, RunHandle, RunManager, _config_from_dict
from .security import (
    ApprovalProvider,
    Authenticator,
    Principal,
    require_role,
)


HARDWARE_PLAN_SCHEMA = "tisl.hardware-plan/v1"
PHYSICAL_OPERATOR_ROLE = "physical_operator"
CONTROL_STORE_PATH_ENV = "TISL_CONTROL_STORE_PATH"
DEFAULT_CONTROL_STORE_PATH = Path("~/.tisl/control.sqlite3")


def default_control_store_path() -> Path:
    configured = os.environ.get(CONTROL_STORE_PATH_ENV)
    if configured is not None and not configured.strip():
        raise ValueError(f"{CONTROL_STORE_PATH_ENV} must not be empty")
    return (
        Path(configured).expanduser()
        if configured is not None
        else DEFAULT_CONTROL_STORE_PATH.expanduser()
    )


def default_lease_path(control_store_path: str | Path) -> Path:
    store_path = Path(control_store_path).expanduser()
    return store_path.with_suffix(store_path.suffix + ".lease")


def controller_instance_lock_path(control_store_path: str | Path) -> Path:
    """Return the process-lifetime lock derived only from the canonical store."""

    resolved = Path(control_store_path).expanduser().resolve()
    return resolved.with_name(resolved.name + ".controller-instance")


class HardwareControlError(RuntimeError):
    """A physical-control request was rejected before output was authorized."""


@dataclass(slots=True)
class HardwareLease:
    """Held cross-process controller lock; releasing it performs no device I/O."""

    path: Path
    owner: str
    _fd: int | None

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None


class HardwareLeaseCoordinator:
    """One non-blocking OS lease shared by controller processes on this host."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def acquire(self, *, owner: str, plan_sha256: str, resources: tuple[str, ...]) -> HardwareLease:
        descriptor = {
            "owner": owner,
            "plan_sha256": plan_sha256,
            "resources": list(resources),
            "acquired_at_s": time.time(),
        }
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise HardwareControlError(
                "another controller process holds the physical resource lease"
            ) from exc
        try:
            encoded = json.dumps(
                descriptor, ensure_ascii=False, allow_nan=False,
                sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")
            os.ftruncate(fd, 0)
            os.write(fd, encoded)
            os.fsync(fd)
        except Exception:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            raise
        return HardwareLease(self.path, owner, fd)


@dataclass(slots=True)
class HardwareControllerInstanceLock:
    """Exclusive process-lifetime ownership of one physical-control namespace."""

    path: Path
    _fd: int | None

    @classmethod
    def acquire(
        cls,
        *,
        control_store_path: str | Path,
        lease_path: str | Path,
    ) -> HardwareControllerInstanceLock:
        store = Path(control_store_path).expanduser().resolve()
        lease = Path(lease_path).expanduser().resolve()
        path = controller_instance_lock_path(store)
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = {
            "pid": os.getpid(),
            "control_store": str(store),
            "lease_path": str(lease),
            "acquired_at_s": time.time(),
        }
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        fd = os.open(path, flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise HardwareControlError(
                "another physical-control instance owns this controller namespace"
            ) from exc
        try:
            encoded = json.dumps(
                descriptor, ensure_ascii=False, allow_nan=False,
                sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")
            os.ftruncate(fd, 0)
            os.write(fd, encoded)
            os.fsync(fd)
        except Exception:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            raise
        return cls(path=path, _fd=fd)

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None


class HardwareControlPlane:
    """Authenticated, approval-gated coordinator for future hardware adapters."""

    def __init__(
        self,
        manager: RunManager,
        *,
        store: SqliteControlStore,
        authenticator: Authenticator,
        approvals: ApprovalProvider,
        lease_path: str | Path,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if manager.control_store is not store:
            raise ValueError(
                "HardwareControlPlane and RunManager must share the same "
                "SqliteControlStore for durable physical run intent/events"
            )
        if not manager.control_recovery_pending:
            raise ValueError(
                "RunManager for physical control must be constructed with "
                "recover_incomplete=False so recovery occurs after controller ownership"
            )
        self.manager = manager
        self.store = store
        self.authenticator = authenticator
        self.approvals = approvals
        self.leases = HardwareLeaseCoordinator(lease_path)
        self._clock = clock
        self._volatile_inhibit_lock = threading.Lock()
        self._volatile_inhibit: dict[str, Any] | None = None
        self._durable_inhibit_failed = threading.Event()
        self._audit_integrity_failed = threading.Event()
        self._lifecycle_lock = threading.RLock()
        self._run_leases_lock = threading.Lock()
        self._open_run_leases: dict[int, HardwareLease] = {}
        self._closed = False
        self.controller_instance = HardwareControllerInstanceLock.acquire(
            control_store_path=store.path,
            lease_path=self.leases.path,
        )
        try:
            self._verify_audit_integrity(action="startup")
            manager._recover_after_controller_lock()
        except Exception:
            # An audit-integrity failure is a sticky process-local inhibit.  Keep
            # canonical ownership when construction fails so a failed durable
            # latch cannot be bypassed by another controller in this process.
            if not self._audit_integrity_failed.is_set():
                self.controller_instance.release()
            raise

    def __enter__(self) -> HardwareControlPlane:
        self._assert_open()
        return self

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        self.close()

    def _assert_open(self) -> None:
        if self._closed:
            raise HardwareControlError("physical-control plane is closed")

    def close(self) -> None:
        """Release lifetime ownership only after every physical run has settled."""

        with self._lifecycle_lock:
            if self._closed:
                return
            if self._audit_integrity_failed.is_set():
                raise HardwareControlError(
                    "cannot close physical-control plane after an audit-integrity "
                    "failure; lifetime controller ownership was retained"
                )
            active = self.manager.active_hardware()
            if active:
                raise HardwareControlError(
                    "cannot close physical-control plane while hardware runs are active; "
                    "lifetime controller ownership was retained"
                )
            with self._run_leases_lock:
                retained = sum(
                    lease._fd is not None
                    for lease in self._open_run_leases.values()
                )
            if retained:
                raise HardwareControlError(
                    "cannot close physical-control plane while per-run leases remain "
                    f"open ({retained}); lifetime controller ownership was retained"
                )
            self.controller_instance.release()
            self._closed = True

    def _track_run_lease(self, lease: HardwareLease) -> None:
        with self._run_leases_lock:
            self._open_run_leases[id(lease)] = lease

    def _release_run_lease(self, lease: HardwareLease) -> None:
        try:
            lease.release()
        finally:
            if lease._fd is None:
                with self._run_leases_lock:
                    self._open_run_leases.pop(id(lease), None)

    def _set_volatile_inhibit(self, *, principal: str, reason: str) -> dict[str, Any]:
        with self._volatile_inhibit_lock:
            if self._volatile_inhibit is None:
                self._volatile_inhibit = {
                    "latched": True,
                    "latched_at_s": float(self._clock()),
                    "latched_by": principal,
                    "reason": reason,
                    "durable": False,
                    "reset": "process_restart_and_out_of_band_recovery_required",
                    "is_physical_interlock": False,
                }
            return dict(self._volatile_inhibit)

    def _latch_audit_integrity_failure(self) -> None:
        """Sticky fail-closed response to an unavailable or invalid audit chain."""

        with self._lifecycle_lock:
            self._audit_integrity_failed.set()
            self._set_volatile_inhibit(
                principal="system:audit-integrity",
                reason="audit integrity verification failed",
            )
            try:
                self.store.latch_inhibit(
                    principal="system:audit-integrity",
                    reason="audit integrity verification failed",
                )
            except Exception:  # noqa: BLE001 - volatile inhibit must remain authoritative
                self._durable_inhibit_failed.set()

    def _verify_audit_integrity(self, *, action: str) -> dict[str, Any]:
        try:
            report = self.store.verify_audit()
            if not isinstance(report, dict) or report.get("valid") is not True:
                raise HardwareControlError("audit verification returned an invalid result")
            return report
        except Exception as exc:  # noqa: BLE001 - audit uncertainty is an inhibit
            self._latch_audit_integrity_failure()
            raise HardwareControlError(
                f"audit integrity verification failed; physical {action} is disabled"
            ) from exc

    def _assert_not_inhibited(self, *, action: str) -> None:
        with self._volatile_inhibit_lock:
            volatile = self._volatile_inhibit
        if volatile is not None:
            raise HardwareControlError(
                f"process-local software inhibit is latched; physical {action} is disabled"
            )
        try:
            durable = self.store.inhibit_status()
        except Exception as exc:  # noqa: BLE001 - persistence loss is an inhibit
            self._durable_inhibit_failed.set()
            self._set_volatile_inhibit(
                principal="system:control-store",
                reason=f"cannot verify durable inhibit state: {type(exc).__name__}: {exc}",
            )
            raise HardwareControlError(
                f"cannot verify persistent inhibit; physical {action} is disabled: {exc}"
            ) from exc
        if durable["latched"]:
            self._set_volatile_inhibit(
                principal=str(durable.get("latched_by", "system:durable-inhibit")),
                reason=str(durable.get("reason", "durable software inhibit is latched")),
            )
            raise HardwareControlError(
                f"software inhibit is latched; physical {action} is disabled"
            )

    def authenticate_role(
        self, authorization: str | None, required_role: str,
    ) -> Principal:
        self._assert_open()
        return require_role(
            self.authenticator.authenticate(authorization),
            required_role,
        )

    def authenticate_operator(self, authorization: str | None) -> Principal:
        """Compatibility wrapper for the original physical-operator boundary."""

        return self.authenticate_role(authorization, PHYSICAL_OPERATOR_ROLE)

    def _admit(self, cfg: RunConfig) -> HardwareAdmission:
        return admit_hardware_execution(
            self.manager.resolve_adapter(cfg.adapter), cfg, now_s=self._clock,
        )

    @staticmethod
    def _capability_payload(admission: HardwareAdmission) -> dict[str, Any]:
        capability = admission.adapter_capability
        return {
            "adapter": capability.adapter,
            "max_claim_level": capability.max_claim_level.value,
            "requires_human_approval": capability.requires_human_approval,
            "synthetic": capability.synthetic,
            "extra_limits": list(capability.extra_limits),
        }

    def prepare(self, cfg: RunConfig, *, principal: Principal) -> dict[str, Any]:
        with self._lifecycle_lock:
            return self._prepare(cfg, principal=principal)

    def _prepare(self, cfg: RunConfig, *, principal: Principal) -> dict[str, Any]:
        require_role(principal, PHYSICAL_OPERATOR_ROLE)
        self._assert_open()
        self._verify_audit_integrity(action="PREPARE")
        self._assert_not_inhibited(action="PREPARE")
        admission = self._admit(cfg)
        adapter = admission.adapter
        readiness = admission.readiness
        safety_documents = admission.safety_documents
        body: dict[str, Any] = {
            "schema": HARDWARE_PLAN_SCHEMA,
            "adapter": adapter.name,
            "config": cfg.to_dict(),
            "config_sha256": admission.config_sha256,
            "resources": list(admission.resources),
            "execution_timeout_s": admission.execution_timeout_s,
            "readiness": readiness.to_dict(),
            "readiness_sha256": readiness.sha256(),
            "readiness_revision": readiness.state_revision,
            "safety_documents": safety_documents.to_dict(),
            "safety_documents_sha256": safety_documents.sha256(),
            "prepared_by": principal.identity,
            "claim_ceiling": admission.adapter_capability.max_claim_level.value,
            "adapter_capability": self._capability_payload(admission),
            "execution_claim": (
                "software contract only until independent electrical artifacts are verified"
            ),
        }
        plan = {**body, "plan_sha256": sha256_of(body)}
        self.store.save_prepared_plan(plan)
        self.store.append_audit(
            principal=principal.identity,
            action="hardware.run.prepared",
            target=plan["plan_sha256"],
            payload={
                "adapter": adapter.name,
                "config_sha256": admission.config_sha256,
                "readiness_sha256": readiness.sha256(),
                "safety_documents_sha256": safety_documents.sha256(),
                "resources": list(admission.resources),
            },
        )
        return plan

    def _load_verified_plan(self, plan_sha256: str) -> dict[str, Any]:
        prepared = self.store.load_prepared_plan(plan_sha256)
        if prepared is None:
            raise HardwareControlError("unknown prepared hardware plan")
        if prepared.get("plan_sha256") != plan_sha256:
            raise HardwareControlError("prepared hardware plan hash mismatch")
        body = dict(prepared)
        body.pop("plan_sha256", None)
        if sha256_of(body) != plan_sha256:
            raise HardwareControlError("prepared hardware plan content hash mismatch")
        readiness = prepared.get("readiness")
        if not isinstance(readiness, dict):
            raise HardwareControlError("prepared readiness document is missing")
        if sha256_of(readiness) != prepared.get("readiness_sha256"):
            raise HardwareControlError("prepared readiness content hash mismatch")
        safety_documents = prepared.get("safety_documents")
        if not isinstance(safety_documents, dict):
            raise HardwareControlError("prepared safety documents are missing")
        if sha256_of(safety_documents) != prepared.get("safety_documents_sha256"):
            raise HardwareControlError("prepared safety-document content hash mismatch")
        if safety_documents.get("device_id") != readiness.get("device_id"):
            raise HardwareControlError("prepared safety documents belong to another device")
        if safety_documents.get("config_sha256") != prepared.get("config_sha256"):
            raise HardwareControlError("prepared safety documents belong to another config")
        for document_name in ("limits", "calibration", "command_manifest"):
            document = safety_documents.get(document_name)
            expected_hash = safety_documents.get(f"{document_name}_sha256")
            if not isinstance(document, dict) or sha256_of(document) != expected_hash:
                raise HardwareControlError(
                    f"prepared {document_name} document hash mismatch"
                )
        return prepared

    @staticmethod
    def _assert_same_safety_state(
        prepared: dict[str, Any], current: HardwareReadiness,
    ) -> None:
        old = prepared.get("readiness")
        if not isinstance(old, dict):
            raise HardwareControlError("prepared readiness document is missing")
        stable_fields = (
            "adapter", "device_id", "device_serial", "firmware_version",
            "state_revision", "max_age_s", "capability_sha256", "limits_sha256",
            "calibration_sha256", "command_manifest_sha256",
            "interlock_ok", "safe_state_ok", "readback_ok", "issues",
        )
        current_payload = current.to_dict()
        changed = [name for name in stable_fields if old.get(name) != current_payload.get(name)]
        if changed:
            raise HardwareControlError(
                f"hardware state changed after prepare ({changed}); prepare a new plan"
            )

    @classmethod
    def _assert_admission_matches_plan(
        cls,
        prepared: dict[str, Any],
        admission: HardwareAdmission,
    ) -> None:
        if prepared.get("adapter") != admission.adapter.name:
            raise HardwareControlError(
                "hardware adapter changed after prepare; prepare a new plan"
            )
        if prepared.get("adapter_capability") != cls._capability_payload(admission):
            raise HardwareControlError(
                "hardware adapter capability changed after prepare; prepare a new plan"
            )
        if prepared.get("config_sha256") != admission.config_sha256:
            raise HardwareControlError(
                "hardware config changed after prepare; prepare a new plan"
            )
        if prepared.get("resources") != list(admission.resources):
            raise HardwareControlError(
                "hardware resources changed after prepare; prepare a new plan"
            )
        if (
            prepared.get("safety_documents")
            != admission.safety_documents.to_dict()
            or prepared.get("safety_documents_sha256")
            != admission.safety_documents.sha256()
        ):
            raise HardwareControlError(
                "hardware safety documents changed after prepare; prepare a new plan"
            )
        cls._assert_same_safety_state(prepared, admission.readiness)
        if prepared.get("execution_timeout_s") != admission.execution_timeout_s:
            raise HardwareControlError(
                "hardware execution timeout changed after prepare; prepare a new plan"
            )

    def start(
        self,
        *,
        plan_sha256: str,
        approval_id: str,
        idempotency_key: str,
        principal: Principal,
        now: str,
    ) -> dict[str, Any]:
        # Serializing START against close() prevents an empty-active-set check
        # from releasing lifetime ownership while a run is being registered.
        with self._lifecycle_lock:
            return self._start(
                plan_sha256=plan_sha256,
                approval_id=approval_id,
                idempotency_key=idempotency_key,
                principal=principal,
                now=now,
            )

    @staticmethod
    def _validate_start_text(value: object, *, field: str, max_length: int) -> str:
        if (
            type(value) is not str
            or not value
            or value != value.strip()
            or len(value) > max_length
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
        ):
            raise HardwareControlError(
                f"{field} must be a non-empty string without surrounding whitespace "
                f"or control characters and at most {max_length} characters"
            )
        return value

    def _start(
        self,
        *,
        plan_sha256: str,
        approval_id: str,
        idempotency_key: str,
        principal: Principal,
        now: str,
    ) -> dict[str, Any]:
        require_role(principal, PHYSICAL_OPERATOR_ROLE)
        self._assert_open()
        if (
            type(plan_sha256) is not str
            or len(plan_sha256) != 64
            or any(character not in "0123456789abcdef" for character in plan_sha256)
        ):
            raise HardwareControlError(
                "plan_sha256 must be 64 lowercase hexadecimal characters"
            )
        self._validate_start_text(approval_id, field="approval_id", max_length=512)
        self._validate_start_text(
            idempotency_key, field="idempotency_key", max_length=200,
        )
        self._validate_start_text(now, field="now", max_length=128)

        request_sha256 = sha256_of({
            "principal": principal.identity,
            "plan_sha256": plan_sha256,
            "idempotency_key": idempotency_key,
        })
        prior = self.store.lookup_idempotency(
            principal=principal.identity,
            request_key=idempotency_key,
            request_sha256=request_sha256,
        )
        if prior is not None:
            assert prior.response is not None
            return {
                "run_id": prior.response["run_id"],
                "plan_sha256": prior.response["plan_sha256"],
                "idempotent_replay": True,
                "execution_timeout_s": prior.response["execution_timeout_s"],
            }

        self._verify_audit_integrity(action="START")
        self._assert_not_inhibited(action="START")
        prepared = self._load_verified_plan(plan_sha256)
        config_payload = prepared.get("config")
        if not isinstance(config_payload, dict):
            raise HardwareControlError("prepared hardware config is missing")
        cfg = _config_from_dict(config_payload)
        if cfg.sha256() != prepared.get("config_sha256"):
            raise HardwareControlError("prepared hardware config hash mismatch")

        admission = self._admit(cfg)
        self._assert_admission_matches_plan(prepared, admission)
        lease = self.leases.acquire(
            owner=principal.identity,
            plan_sha256=plan_sha256,
            resources=admission.resources,
        )
        self._track_run_lease(lease)
        try:
            self._assert_not_inhibited(action="START")
            # The lease closes the resource-ownership race, but adapter state
            # may have changed while the lease was being acquired.  Only this
            # post-lease admission may be authorized or executed.
            admission = self._admit(cfg)
            self._assert_admission_matches_plan(prepared, admission)
            approval = self.approvals.consume(
                approval_id, plan_sha256=plan_sha256, principal=principal,
            )
            authority = _issue_hardware_execution_authority(
                admission,
                cfg=cfg,
                plan_sha256=plan_sha256,
                approval=approval,
            )
            try:
                self.store.append_audit(
                    principal=principal.identity,
                    action="hardware.run.start_authorized",
                    target=plan_sha256,
                    payload={
                        "control_request_sha256": request_sha256,
                        "readiness_sha256": admission.readiness.sha256(),
                        "resources": list(admission.resources),
                        "execution_timeout_s": admission.execution_timeout_s,
                    },
                )
            except Exception as exc:  # noqa: BLE001 - authorization audit is mandatory
                self._latch_audit_integrity_failure()
                raise HardwareControlError(
                    "hardware START authorization audit could not be persisted"
                ) from exc
            self.store.reserve_idempotency(
                principal=principal.identity,
                request_key=idempotency_key,
                request_sha256=request_sha256,
            )

            timers: list[threading.Timer] = []
            completion_seen = threading.Event()
            unsafe_latch_failed = threading.Event()
            launch_gate = threading.Event()

            def latch_unsafe_hardware(reason: str) -> None:
                response = self.software_inhibit(
                    principal=Principal(
                        "system:hardware-safe-state",
                        frozenset({PHYSICAL_OPERATOR_ROLE}),
                    ),
                    reason=f"hardware completion was unsafe: {reason}",
                )
                if not response["durable_latched"]:
                    unsafe_latch_failed.set()
                    raise HardwareControlError(
                        "unsafe hardware completion could not durably latch inhibit: "
                        f"{response['persistence_error']}"
                    )

            def completed(handle: RunHandle) -> None:
                completion_seen.set()
                for timer in timers:
                    timer.cancel()
                settled_audit_succeeded = False
                try:
                    settled_payload = handle.to_dict()
                    settled_payload["done"] = True
                    self.store.append_audit(
                        principal=principal.identity,
                        action="hardware.run.settled",
                        target=str(handle.run_id),
                        payload=settled_payload,
                    )
                    settled_audit_succeeded = True
                except Exception:  # noqa: BLE001 - never release on missing terminal audit
                    handle.result = None
                    handle.error = "hardware settled audit persistence failed"
                    handle.unsafe = True
                    handle.unsafe_reason = handle.error
                    try:
                        handle.durable_finalized = True
                        unsafe_snapshot = handle.durable_snapshot()
                        unsafe_snapshot["done"] = True
                        self.store.record_run_snapshot(
                            run_id=str(handle.run_id),
                            snapshot=unsafe_snapshot,
                            status="error",
                        )
                    except Exception:  # noqa: BLE001 - volatile inhibit remains authoritative
                        handle.durable_finalized = False
                    try:
                        latch_unsafe_hardware(handle.error)
                    except Exception:  # noqa: BLE001 - helper records durable latch failure
                        unsafe_latch_failed.set()
                # Terminal audit success is itself part of safe lease release.
                if (
                    settled_audit_succeeded
                    and handle.durable_finalized
                    and not handle.unsafe
                    and not unsafe_latch_failed.is_set()
                    and not self._durable_inhibit_failed.is_set()
                ):
                    self._release_run_lease(lease)

            try:
                handle = self.manager._submit_authorized_hardware(
                    cfg,
                    now=now,
                    authority=authority,
                    principal=principal.identity,
                    control_request_sha256=request_sha256,
                    control_plan_sha256=plan_sha256,
                    on_complete=completed,
                    on_hardware_unsafe=latch_unsafe_hardware,
                    launch_gate=launch_gate,
                )
            except PhysicalRunStartupError as exc:
                handle = exc.handle
                raise HardwareControlError(str(exc)) from exc

            # This is the final persistent inhibit gate.  The handle is already
            # durable and visible to software_inhibit(), while adapter.execute()
            # remains blocked on launch_gate.
            try:
                self._assert_not_inhibited(action="START launch")
            except HardwareControlError:
                self.manager.cancel(str(handle.run_id))
                launch_gate.set()
                raise

            def watchdog() -> None:
                current_handle = self.manager.get(str(handle.run_id))
                if (
                    current_handle is None
                    or current_handle.result is not None
                    or current_handle.error is not None
                ):
                    return
                watchdog_principal = Principal(
                    "system:hardware-watchdog", frozenset({PHYSICAL_OPERATOR_ROLE}),
                )
                self.software_inhibit(
                    principal=watchdog_principal,
                    reason=(
                        f"run {handle.run_id} exceeded server-owned timeout "
                        f"{admission.execution_timeout_s:g}s"
                    ),
                )

            timer = threading.Timer(admission.execution_timeout_s, watchdog)
            timer.daemon = True
            timers.append(timer)
            if not completion_seen.is_set():
                timer.start()
            response = {
                "run_id": str(handle.run_id),
                "plan_sha256": plan_sha256,
                "idempotent_replay": False,
                "execution_timeout_s": admission.execution_timeout_s,
            }
            self.store.complete_idempotency(
                principal=principal.identity,
                request_key=idempotency_key,
                request_sha256=request_sha256,
                response=response,
            )
            launch_gate.set()
            return response
        except Exception:
            # Once submit succeeds, cancel before opening the gate and let its
            # completion callback release the lease after safe-state handling.
            if "handle" in locals():
                self.manager.cancel(str(handle.run_id))
                launch_gate.set()
            else:
                self._release_run_lease(lease)
            raise

    def software_inhibit(self, *, principal: Principal, reason: str) -> dict[str, Any]:
        # close() must not release cross-process ownership between the volatile
        # latch and durable latch/stop dispatch.
        with self._lifecycle_lock:
            return self._software_inhibit(principal=principal, reason=reason)

    def _software_inhibit(self, *, principal: Principal, reason: str) -> dict[str, Any]:
        require_role(principal, PHYSICAL_OPERATOR_ROLE)
        self._assert_open()
        # Volatile first: even total control-store failure must block all future
        # in-process PREPARE/START attempts before stop dispatch begins.
        volatile = self._set_volatile_inhibit(
            principal=principal.identity,
            reason=reason,
        )
        latch: dict[str, Any] | None = None
        persistence_error: str | None = None
        try:
            latch = self.store.latch_inhibit(
                principal=principal.identity,
                reason=reason,
            )
        except Exception as exc:  # noqa: BLE001 - continue best-effort stopping
            self._durable_inhibit_failed.set()
            persistence_error = f"{type(exc).__name__}: {exc}"
        reports: list[dict[str, Any]] = []
        seen: set[int] = set()
        for run_id, admission in self.manager.active_hardware():
            adapter = admission.adapter
            self.manager.cancel(run_id)
            if id(adapter) in seen:
                continue
            seen.add(id(adapter))
            try:
                report = adapter.emergency_stop(reason)
                if not isinstance(report, HardwareStopReport):
                    raise TypeError("emergency_stop did not return HardwareStopReport")
                identity_matches = (
                    report.adapter == adapter.name
                    and report.device_id == admission.capabilities.device_id
                )
                accepted = (
                    identity_matches
                    and report.inhibited
                    and report.safe_state_confirmed
                )
                reports.append({
                    "run_id": run_id,
                    "report": report.to_dict(),
                    "accepted_as_adapter_contract": accepted,
                    "warning": (
                        None if accepted else
                        "stop report identity or safe-state assertions were not confirmed"
                    ),
                })
            except Exception as exc:  # noqa: BLE001 - all stop failures must be visible
                reports.append({
                    "run_id": run_id,
                    "error": f"{type(exc).__name__}: {exc}",
                })
        response = {
            "software_inhibit": latch or volatile,
            "volatile_inhibit": volatile,
            "durable_latched": latch is not None,
            "persistence_error": persistence_error,
            "adapter_reports": reports,
            "is_physical_interlock": False,
            "physical_interlock_required": True,
        }
        try:
            self.store.append_audit(
                principal=principal.identity,
                action="hardware.software_inhibit.dispatched",
                target="controller",
                payload=response,
            )
        except Exception as exc:  # noqa: BLE001 - response must expose audit loss
            audit_error = f"{type(exc).__name__}: {exc}"
            response["audit_error"] = audit_error
            if persistence_error is None:
                response["persistence_error"] = audit_error
        return response

    def status(self) -> dict[str, Any]:
        with self._lifecycle_lock:
            return self._status()

    def _status(self) -> dict[str, Any]:
        self._assert_open()
        active = [
            {
                "run_id": run_id,
                "adapter": admission.adapter.name,
                "resources": list(admission.resources),
            }
            for run_id, admission in self.manager.active_hardware()
        ]
        try:
            audit = {**self._verify_audit_integrity(action="control"), "verified": True}
            audit_error = None
        except HardwareControlError:
            audit = {"valid": False, "verified": False}
            audit_error = "audit integrity verification failed"
        with self._volatile_inhibit_lock:
            volatile = (
                None if self._volatile_inhibit is None
                else dict(self._volatile_inhibit)
            )
        durable_inhibit_failure = self._durable_inhibit_failed.is_set()
        audit_integrity_failure = self._audit_integrity_failed.is_set()
        with self._run_leases_lock:
            open_run_leases = sum(
                lease._fd is not None
                for lease in self._open_run_leases.values()
            )
        try:
            durable = self.store.inhibit_status()
            persistence_error = None
        except Exception as exc:  # noqa: BLE001 - status must disclose uncertainty
            durable = {"latched": False, "unavailable": True}
            persistence_error = f"{type(exc).__name__}: {exc}"
        return {
            "software_inhibit": durable,
            "volatile_inhibit": volatile,
            "persistence_error": persistence_error,
            "durable_inhibit_failure": durable_inhibit_failure,
            "audit_integrity_failure": audit_integrity_failure,
            "open_run_leases": open_run_leases,
            "active_hardware_runs": active,
            "audit": audit,
            "audit_error": audit_error,
            "degraded": (
                persistence_error is not None
                or audit_error is not None
                or durable_inhibit_failure
                or audit_integrity_failure
            ),
            "approval_provider_configured": True,
            "authentication": getattr(
                self.authenticator, "to_dict", lambda: {"enabled": True}
            )(),
            "is_physical_interlock": False,
            "physical_output_authorized_by_status": False,
            "bringup_gate": "NO-GO until onsite interlock, transport, limits and readback acceptance",
        }


__all__ = [
    "CONTROL_STORE_PATH_ENV",
    "DEFAULT_CONTROL_STORE_PATH",
    "HARDWARE_PLAN_SCHEMA",
    "PHYSICAL_OPERATOR_ROLE",
    "HardwareControlError",
    "HardwareControlPlane",
    "HardwareControllerInstanceLock",
    "HardwareLease",
    "HardwareLeaseCoordinator",
    "default_control_store_path",
    "default_lease_path",
    "controller_instance_lock_path",
]
