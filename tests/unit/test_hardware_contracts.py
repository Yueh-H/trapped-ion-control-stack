from __future__ import annotations

from dataclasses import FrozenInstanceError, replace

import pytest

from tisl.contracts import (
    AdapterCapability,
    ClaimLevel,
    DeviceCapabilities,
    HardwareContractError,
    HardwareNotReadyError,
    HardwareReadiness,
    HardwareSafetyDocuments,
    HardwareStopReport,
    RunConfig,
    RunId,
)
from tisl.core import HardwareExecutionAdapter


def safety_documents(**overrides: object) -> HardwareSafetyDocuments:
    values: dict[str, object] = {
        "device_id": "trap-controller",
        "config_sha256": "e" * 64,
        "limits": {"max_amplitude": 0.1, "units": "normalized"},
        "calibration": {"revision": 4, "source": "test-fixture"},
        "command_manifest": {"commands": ["set", "measure"]},
    }
    values.update(overrides)
    return HardwareSafetyDocuments(**values)  # type: ignore[arg-type]


def test_safety_documents_are_immutable_canonical_and_content_addressed():
    documents = safety_documents(
        limits={"units": "normalized", "max_amplitude": 0.1},
    )
    same = safety_documents(
        limits={"max_amplitude": 0.1, "units": "normalized"},
    )

    assert documents == same
    assert documents.sha256() == same.sha256()
    assert documents.to_dict()["limits_sha256"] == documents.limits_sha256
    detached = documents.limits
    detached["max_amplitude"] = 999
    assert documents.limits["max_amplitude"] == 0.1
    with pytest.raises(FrozenInstanceError):
        documents.device_id = "changed"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("device_id", ""),
        ("config_sha256", "x" * 64),
        ("limits", {}),
        ("limits", {"bad": float("nan")}),
        ("calibration", []),
        ("command_manifest", {1: "non-string key"}),
    ],
)
def test_safety_documents_strictly_validate_json(field: str, value: object):
    with pytest.raises(HardwareContractError):
        safety_documents(**{field: value})


def readiness(**overrides: object) -> HardwareReadiness:
    values: dict[str, object] = {
        "adapter": "mock-hardware",
        "device_id": "trap-controller",
        "device_serial": "SERIAL-001",
        "firmware_version": "1.2.3",
        "state_revision": 7,
        "acquired_at_s": 100.0,
        "max_age_s": 5.0,
        "capability_sha256": "a" * 64,
        "limits_sha256": "b" * 64,
        "calibration_sha256": "c" * 64,
        "command_manifest_sha256": "d" * 64,
        "interlock_ok": True,
        "safe_state_ok": True,
        "readback_ok": True,
        "issues": (),
    }
    values.update(overrides)
    return HardwareReadiness(**values)  # type: ignore[arg-type]


def test_readiness_is_frozen_deterministic_and_requires_explicit_freshness_check():
    report = readiness()

    assert report.ready is True
    assert report.assert_ready(105.0) is None
    assert report.to_dict()["issues"] == []
    assert report.to_dict()["ready"] is True
    assert len(report.sha256()) == 64
    assert report.sha256() == readiness().sha256()
    with pytest.raises(FrozenInstanceError):
        report.device_id = "changed"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("adapter", ""),
        ("device_id", None),
        ("device_serial", "  "),
        ("firmware_version", 3),
        ("state_revision", True),
        ("state_revision", -1),
        ("acquired_at_s", float("nan")),
        ("acquired_at_s", -0.1),
        ("max_age_s", 0.0),
        ("max_age_s", float("inf")),
        ("capability_sha256", "A" * 64),
        ("limits_sha256", "a" * 63),
        ("calibration_sha256", 123),
        ("command_manifest_sha256", "z" * 64),
        ("interlock_ok", 1),
        ("safe_state_ok", "yes"),
        ("readback_ok", None),
        ("issues", ["not immutable"]),
        ("issues", ("",)),
        ("issues", ("duplicate", "duplicate")),
    ],
)
def test_readiness_strictly_validates_every_field(field: str, value: object):
    with pytest.raises(HardwareContractError):
        readiness(**{field: value})


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"interlock_ok": False}, "interlock"),
        ({"safe_state_ok": False}, "safe state"),
        ({"readback_ok": False}, "readback"),
        ({"issues": ("operator hold",)}, "operator hold"),
    ],
)
def test_readiness_flags_and_issues_fail_closed(changes: dict[str, object], message: str):
    report = readiness(**changes)

    assert report.ready is False
    with pytest.raises(HardwareNotReadyError, match=message):
        report.assert_ready(101.0)


def test_readiness_rejects_stale_future_dated_and_invalid_clock_values():
    report = readiness()

    with pytest.raises(HardwareNotReadyError, match="stale"):
        report.assert_ready(105.000001)
    with pytest.raises(HardwareNotReadyError, match="future-dated"):
        report.assert_ready(99.999999)
    with pytest.raises(HardwareContractError, match="now_s"):
        report.assert_ready(float("nan"))


def test_stop_report_is_frozen_serializable_and_strictly_validated():
    report = HardwareStopReport(
        adapter="mock-hardware",
        device_id="trap-controller",
        inhibited=True,
        safe_state_confirmed=False,
        completed_at_s=123.5,
        detail="software stop reported; physical verification is separate",
    )

    assert report.to_dict() == {
        "adapter": "mock-hardware",
        "device_id": "trap-controller",
        "inhibited": True,
        "safe_state_confirmed": False,
        "completed_at_s": 123.5,
        "detail": "software stop reported; physical verification is separate",
    }
    with pytest.raises(HardwareContractError):
        replace(report, inhibited=1)  # type: ignore[arg-type]
    with pytest.raises(HardwareContractError):
        replace(report, completed_at_s=-1.0)
    with pytest.raises(HardwareContractError):
        replace(report, detail="")


def test_hardware_adapter_protocol_requires_the_extended_boundary():
    class CompleteAdapter:
        name = "mock-hardware"
        resource_ids = ("trap-controller",)
        capability = AdapterCapability(
            adapter=name,
            max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
            requires_human_approval=True,
            synthetic=True,
        )
        device_capabilities = DeviceCapabilities(device_id="trap-controller")

        def execute(self, cfg, run_id, sink):
            return None

        def hardware_preflight(self, cfg):
            return readiness()

        def hardware_safety_documents(self, cfg):
            return safety_documents(config_sha256=cfg.sha256())

        def execution_timeout_s(self, cfg):
            return 30.0

        def safe_state(self, reason):
            return HardwareStopReport(self.name, "trap-controller", True, True, 1.0, reason)

        def emergency_stop(self, reason):
            return self.safe_state(reason)

    class ExecutionOnlyAdapter:
        name = "sim"
        capability = CompleteAdapter.capability

        def execute(self, cfg: RunConfig, run_id: RunId, sink):
            return None

    assert isinstance(CompleteAdapter(), HardwareExecutionAdapter)
    assert not isinstance(ExecutionOnlyAdapter(), HardwareExecutionAdapter)
