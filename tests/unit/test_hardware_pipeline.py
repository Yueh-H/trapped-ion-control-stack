from __future__ import annotations


import pytest

from tisl.contracts import (
    AdapterCapability,
    ApprovalToken,
    ClaimLevel,
    DeviceCapabilities,
    HardwareReadiness,
    HardwareSafetyDocuments,
    HardwareStopReport,
    LivePoint,
    RunConfig,
    ScanAxis,
    TerminalState,
)
from tisl.core import (
    Fault,
    FaultKind,
    Pipeline,
    RetryPolicy,
    admit_hardware_execution,
)
from tisl.core.hardware import _issue_hardware_execution_authority
from tisl.service import RunManager


PLAN_SHA256 = "e" * 64
NOW = "20260808-120000"
DEVICE_CAPABILITIES = DeviceCapabilities(
    device_id="trap-controller",
    addressable_qubits=frozenset({0}),
    measurable_qubits=frozenset({0}),
)


def config(**overrides: object) -> RunConfig:
    values: dict[str, object] = {
        "profile_id": "physical-reference",
        "adapter": "physical",
        "axes": (ScanAxis("raman", "time", 0.0, 1.0, 1),),
        "shots": 10,
        "qubits": (0,),
        "seed": 1,
        "analysis": "test",
        "label": "hardware-contract",
    }
    values.update(overrides)
    return RunConfig(**values)  # type: ignore[arg-type]


def safety_documents(
    cfg: RunConfig,
    **overrides: object,
) -> HardwareSafetyDocuments:
    values: dict[str, object] = {
        "device_id": "trap-controller",
        "config_sha256": cfg.sha256(),
        "limits": {"max_amplitude": 0.1},
        "calibration": {"revision": 4},
        "command_manifest": {"commands": ["set", "measure"]},
    }
    values.update(overrides)
    return HardwareSafetyDocuments(**values)  # type: ignore[arg-type]


def ready(
    cfg: RunConfig | None = None,
    documents: HardwareSafetyDocuments | None = None,
    **overrides: object,
) -> HardwareReadiness:
    selected_cfg = cfg or config()
    selected_documents = documents or safety_documents(selected_cfg)
    values: dict[str, object] = {
        "adapter": "physical",
        "device_id": "trap-controller",
        "device_serial": "SERIAL-001",
        "firmware_version": "1.0.0",
        "state_revision": 4,
        "acquired_at_s": 100.0,
        "max_age_s": 5.0,
        "capability_sha256": DEVICE_CAPABILITIES.sha256(),
        "limits_sha256": selected_documents.limits_sha256,
        "calibration_sha256": selected_documents.calibration_sha256,
        "command_manifest_sha256": selected_documents.command_manifest_sha256,
        "interlock_ok": True,
        "safe_state_ok": True,
        "readback_ok": True,
        "issues": (),
    }
    values.update(overrides)
    return HardwareReadiness(**values)  # type: ignore[arg-type]


class PhysicalAdapter:
    name = "physical"
    resource_ids = ("trap-controller",)

    def __init__(
        self,
        *,
        readiness: HardwareReadiness | None = None,
        stop_report: HardwareStopReport | None = None,
        execute_fault: Fault | None = None,
        stop_error: Exception | None = None,
        requires_approval: bool = True,
    ) -> None:
        self._readiness = readiness
        self._stop_report = stop_report or HardwareStopReport(
            adapter=self.name,
            device_id="trap-controller",
            inhibited=True,
            safe_state_confirmed=True,
            completed_at_s=102.0,
            detail="adapter-reported safe state; not independent physical proof",
        )
        self._execute_fault = execute_fault
        self._stop_error = stop_error
        self._requires_approval = requires_approval
        self.preflight_calls = 0
        self.execute_calls = 0
        self.safe_state_calls = 0

    @property
    def capability(self) -> AdapterCapability:
        return AdapterCapability(
            adapter=self.name,
            max_claim_level=ClaimLevel.ELECTRICALLY_VERIFIED,
            requires_human_approval=self._requires_approval,
            synthetic=False,
        )

    @property
    def device_capabilities(self) -> DeviceCapabilities:
        return DEVICE_CAPABILITIES

    def hardware_preflight(self, cfg: RunConfig) -> HardwareReadiness:
        self.preflight_calls += 1
        return self._readiness or ready(cfg, self.hardware_safety_documents(cfg))

    def hardware_safety_documents(self, cfg: RunConfig) -> HardwareSafetyDocuments:
        return safety_documents(cfg)

    def execution_timeout_s(self, cfg: RunConfig) -> float:
        return 30.0

    def execute(self, cfg, run_id, sink) -> None:
        self.execute_calls += 1
        if self._execute_fault is not None:
            raise self._execute_fault
        sink(
            LivePoint(
                run_id=run_id,
                index=0,
                x=0.0,
                y=0.5,
                shots=10,
                counts=(5, 5),
            )
        )

    def safe_state(self, reason: str) -> HardwareStopReport:
        self.safe_state_calls += 1
        if self._stop_error is not None:
            raise self._stop_error
        return self._stop_report

    def emergency_stop(self, reason: str) -> HardwareStopReport:
        return self.safe_state(reason)


def pipeline(
    adapter,
    *,
    token: ApprovalToken | None = None,
    controls: list[tuple[str, dict[str, object]]] | None = None,
    **overrides: object,
) -> Pipeline:
    values: dict[str, object] = {
        "now": lambda: NOW,
        "now_s": lambda: 101.0,
        "analyzer": lambda xs, ys: {"r_squared": 1.0},
        "analysis_version": "test-v1",
        "source_commit": "0" * 40,
        "approval_token": token,
        "approval_plan_sha256": PLAN_SHA256,
        "on_control": None if controls is None else lambda kind, payload: controls.append((kind, payload)),
    }
    values.update(overrides)
    return Pipeline(adapter, **values)  # type: ignore[arg-type]


def approved() -> ApprovalToken:
    return ApprovalToken(plan_sha256=PLAN_SHA256, granted_by="operator")


def authorized_pipeline(
    adapter: PhysicalAdapter,
    cfg: RunConfig,
    *,
    token: ApprovalToken | None = None,
    unsafe: list[str] | None = None,
    **overrides: object,
) -> Pipeline:
    admission = admit_hardware_execution(adapter, cfg, now_s=lambda: 101.0)
    authority = _issue_hardware_execution_authority(
        admission,
        cfg=cfg,
        plan_sha256=PLAN_SHA256,
        approval=token or approved(),
    )
    reasons = unsafe if unsafe is not None else []
    return pipeline(
        adapter,
        hardware_authority=authority,
        on_hardware_unsafe=reasons.append,
        **overrides,
    )


def test_physical_happy_path_enforces_readiness_approval_safe_state_and_evidence_cap():
    adapter = PhysicalAdapter()
    controls: list[tuple[str, dict[str, object]]] = []
    token = approved()
    cfg = config()

    result = authorized_pipeline(
        adapter, cfg, token=token, controls=controls,
    ).run(cfg)

    assert result.terminal_state is TerminalState.COMPLETED
    assert (adapter.preflight_calls, adapter.execute_calls, adapter.safe_state_calls) == (1, 1, 1)
    assert token.consumed == [True]
    assert [kind for kind, _payload in controls] == [
        "hardware_readiness",
        "hardware_safe_state",
    ]
    assert result.evidence.claim_level is ClaimLevel.IMPLEMENTED
    assert result.evidence.lane.max_claim_level is ClaimLevel.ELECTRICALLY_VERIFIED
    assert any("no independent hardware evidence issuer" in item for item in result.evidence.does_not_prove)


@pytest.mark.parametrize("requires_approval", [False])
def test_non_synthetic_lane_must_declare_human_approval(requires_approval: bool):
    adapter = PhysicalAdapter(requires_approval=requires_approval)

    with pytest.raises(Fault, match="must require single-use human approval"):
        admit_hardware_execution(adapter, config(), now_s=lambda: 101.0)

    assert (adapter.preflight_calls, adapter.execute_calls, adapter.safe_state_calls) == (0, 0, 0)


def test_non_synthetic_lane_must_implement_hardware_protocol_before_execute():
    class ExecutionOnly:
        name = "physical"
        capability = AdapterCapability(
            adapter=name,
            max_claim_level=ClaimLevel.IMPLEMENTED,
            requires_human_approval=True,
            synthetic=False,
        )

        def __init__(self) -> None:
            self.execute_calls = 0

        def execute(self, cfg, run_id, sink) -> None:
            self.execute_calls += 1

    adapter = ExecutionOnly()
    with pytest.raises(Fault, match="must implement HardwareExecutionAdapter"):
        admit_hardware_execution(adapter, config(), now_s=lambda: 101.0)

    assert adapter.execute_calls == 0


def test_hardware_generic_admission_uses_adapter_capabilities_before_preflight():
    class RestrictedAdapter(PhysicalAdapter):
        @property
        def device_capabilities(self) -> DeviceCapabilities:
            return DeviceCapabilities(device_id="trap-controller")

    adapter = RestrictedAdapter()
    with pytest.raises(Fault, match="cannot address qubits"):
        admit_hardware_execution(adapter, config(), now_s=lambda: 101.0)

    assert (adapter.preflight_calls, adapter.execute_calls, adapter.safe_state_calls) == (0, 0, 0)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"device_id": "other-device"}, "different device"),
        ({"config_sha256": "f" * 64}, "different run configuration"),
    ],
)
def test_admission_rejects_mismatched_server_safety_documents(overrides, message):
    class MismatchedDocumentsAdapter(PhysicalAdapter):
        def hardware_safety_documents(self, cfg):
            return safety_documents(cfg, **overrides)

    adapter = MismatchedDocumentsAdapter()

    with pytest.raises(Fault, match=message):
        admit_hardware_execution(adapter, config(), now_s=lambda: 101.0)

    assert adapter.preflight_calls == 0
    assert adapter.execute_calls == 0


def test_admission_rejects_forged_readiness_document_hashes():
    forged = ready(limits_sha256="f" * 64)
    adapter = PhysicalAdapter(readiness=forged)

    with pytest.raises(Fault, match="do not match.*safety documents"):
        admit_hardware_execution(adapter, config(), now_s=lambda: 101.0)

    assert adapter.preflight_calls == 1
    assert adapter.execute_calls == 0


@pytest.mark.parametrize(
    "snapshot",
    [
        ready(acquired_at_s=90.0),
        ready(interlock_ok=False),
        ready(adapter="other-adapter"),
        ready(device_id="other-device"),
    ],
)
def test_hardware_readiness_is_fresh_affirmative_and_identity_bound(snapshot: HardwareReadiness):
    adapter = PhysicalAdapter(readiness=snapshot)

    with pytest.raises(Fault):
        admit_hardware_execution(adapter, config(), now_s=lambda: 101.0)

    assert adapter.execute_calls == 0
    assert adapter.safe_state_calls == 0


def test_missing_or_reused_approval_fails_before_execute():
    direct_adapter = PhysicalAdapter()
    public_token = approved()
    direct = pipeline(direct_adapter, token=public_token).run(config())
    assert direct.terminal_state is TerminalState.FAILED
    assert public_token.consumed == [False]
    assert (direct_adapter.preflight_calls, direct_adapter.execute_calls) == (0, 0)

    adapter = PhysicalAdapter()
    token = approved()
    cfg = config()
    p = authorized_pipeline(adapter, cfg, token=token)
    assert p.run(cfg).terminal_state is TerminalState.COMPLETED
    assert p.run(cfg).terminal_state is TerminalState.FAILED
    assert adapter.execute_calls == 1
    assert adapter.safe_state_calls == 1


def test_public_run_manager_rejects_constructible_token_for_physical_adapter():
    adapter = PhysicalAdapter()
    token = approved()
    manager = RunManager(adapter_resolver=lambda _adapter_id: adapter)

    with pytest.raises(RuntimeError, match="public RunManager.submit"):
        manager.submit(
            config(),
            now=NOW,
            approval=token,
            approval_plan_sha256=PLAN_SHA256,
        )

    assert token.consumed == [False]
    assert (adapter.preflight_calls, adapter.execute_calls) == (0, 0)


def test_authority_is_bound_to_exact_config_and_is_not_re_admitted_by_pipeline():
    adapter = PhysicalAdapter()
    admitted_cfg = config()
    admission = admit_hardware_execution(adapter, admitted_cfg, now_s=lambda: 101.0)
    authority = _issue_hardware_execution_authority(
        admission,
        cfg=admitted_cfg,
        plan_sha256=PLAN_SHA256,
        approval=approved(),
    )

    result = pipeline(
        adapter,
        hardware_authority=authority,
        on_hardware_unsafe=lambda _reason: None,
    ).run(config(shots=11))

    assert result.terminal_state is TerminalState.FAILED
    assert adapter.preflight_calls == 1
    assert adapter.execute_calls == 0


def test_authority_rejects_adapter_capability_change_after_admission():
    adapter = PhysicalAdapter()
    cfg = config()
    admission = admit_hardware_execution(adapter, cfg, now_s=lambda: 101.0)
    authority = _issue_hardware_execution_authority(
        admission,
        cfg=cfg,
        plan_sha256=PLAN_SHA256,
        approval=approved(),
    )
    adapter._requires_approval = False

    result = pipeline(
        adapter,
        hardware_authority=authority,
        on_hardware_unsafe=lambda _reason: None,
    ).run(cfg)

    assert result.terminal_state is TerminalState.FAILED
    assert adapter.execute_calls == 0


def test_physical_fault_is_never_retried_and_safe_state_still_runs():
    adapter = PhysicalAdapter(
        execute_fault=Fault(
            kind=FaultKind.TIMEOUT,
            user_message="post-send timeout",
            suggested_action="reconcile before any retry",
        )
    )

    cfg = config()
    result = authorized_pipeline(
        adapter,
        cfg,
        retry=RetryPolicy(max_attempts=5),
    ).run(cfg)

    assert result.terminal_state is TerminalState.FAILED
    assert adapter.execute_calls == 1
    assert adapter.safe_state_calls == 1


def test_prelaunch_cancel_is_checked_before_adapter_execute():
    adapter = PhysicalAdapter()
    cfg = config()

    result = authorized_pipeline(
        adapter,
        cfg,
        cancel=lambda: True,
    ).run(cfg)

    assert result.terminal_state is TerminalState.INTERRUPTED
    assert adapter.execute_calls == 0
    assert adapter.safe_state_calls == 1


@pytest.mark.parametrize(
    "stop_report",
    [
        HardwareStopReport("physical", "trap-controller", False, True, 102.0, "not inhibited"),
        HardwareStopReport("physical", "trap-controller", True, False, 102.0, "not confirmed"),
        HardwareStopReport("other", "trap-controller", True, True, 102.0, "wrong adapter"),
        HardwareStopReport("physical", "other", True, True, 102.0, "wrong device"),
    ],
)
def test_unconfirmed_or_wrong_identity_safe_state_makes_run_fail(stop_report: HardwareStopReport):
    adapter = PhysicalAdapter(stop_report=stop_report)
    unsafe: list[str] = []
    cfg = config()

    result = authorized_pipeline(adapter, cfg, unsafe=unsafe).run(cfg)

    assert result.terminal_state is TerminalState.FAILED
    assert adapter.execute_calls == 1
    assert adapter.safe_state_calls == 1
    assert unsafe


def test_safe_state_exception_is_observable_and_makes_run_fail():
    private_detail = "stop transport unavailable token=synthetic-redaction-probe"
    adapter = PhysicalAdapter(stop_error=RuntimeError(private_detail))
    controls: list[tuple[str, dict[str, object]]] = []
    unsafe: list[str] = []
    cfg = config()

    result = authorized_pipeline(
        adapter, cfg, unsafe=unsafe, controls=controls,
    ).run(cfg)

    assert result.terminal_state is TerminalState.FAILED
    assert adapter.safe_state_calls == 1
    assert unsafe
    assert controls[-1][0] == "hardware_safe_state"
    public_error = str(controls[-1][1]["error"])
    assert public_error == "safe-state request failed (RuntimeError)"
    assert private_detail not in public_error


def test_synthetic_approval_lane_consumes_token_without_requiring_hardware_protocol():
    class ApprovedSynthetic:
        name = "approved-sim"
        capability = AdapterCapability(
            adapter=name,
            max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
            requires_human_approval=True,
            synthetic=True,
        )

        def __init__(self) -> None:
            self.execute_calls = 0

        def execute(self, cfg, run_id, sink) -> None:
            self.execute_calls += 1
            sink(LivePoint(
                run_id=run_id,
                index=0,
                x=0.0,
                y=0.5,
                shots=cfg.shots,
                counts=(cfg.shots // 2, cfg.shots - cfg.shots // 2),
            ))

    adapter = ApprovedSynthetic()
    token = approved()
    result = pipeline(adapter, token=token).run(config(adapter="approved-sim"))

    assert result.terminal_state is TerminalState.COMPLETED
    assert adapter.execute_calls == 1
    assert token.consumed == [True]
