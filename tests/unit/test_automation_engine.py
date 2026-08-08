from __future__ import annotations

import json
import threading
import time
from dataclasses import replace

import pytest

from tisl.automation import (
    AutomationEngine,
    AutomationError,
    ProfileStoreError,
    available,
    block_catalog,
    compile_profile,
    load,
)
from tisl.contracts import (
    ActionPhase,
    AutomationParameterSpec,
    AutomationProfile,
    AutomationStepTemplate,
    CompensationTemplate,
    DeviceMethodSpec,
    DeviceParameterSpec,
    DeviceSpec,
    DeviceTransport,
    ValueKind,
)
from tisl.core import DeviceRegistry
from tisl.service.devices import make_reference_registry
from tisl.automation.profile_store import from_directory


def _method(
    name: str,
    *parameters: DeviceParameterSpec,
) -> DeviceMethodSpec:
    return DeviceMethodSpec(
        name=name,
        parameters=tuple(parameters),
        returns=ValueKind.JSON,
        summary=f"Test method {name}.",
    )


def _profile(
    *steps: AutomationStepTemplate,
    profile_id: str = "test-profile",
    parameters: tuple[AutomationParameterSpec, ...] = (),
) -> AutomationProfile:
    return AutomationProfile(
        profile_id=profile_id,
        label="Test profile",
        description="A declarative automation profile used by the engine tests.",
        parameters=parameters,
        steps=tuple(steps),
    )


def _json_profile(profile: AutomationProfile) -> dict[str, object]:
    payload = dict(profile.to_dict())
    payload.pop("sha256")
    return payload


def test_block_catalog_contains_exactly_one_block_for_every_registered_method():
    devices = make_reference_registry()
    description = devices.describe_all()
    expected = {
        f"device:{device['device_id']}.{method['name']}"
        for device in description["devices"]
        for method in device["methods"]
    }

    catalog = block_catalog(devices)

    assert {item["block_id"] for item in catalog} == expected
    assert len(catalog) == len(expected)
    assert all(item["transport"] == "simulated" for item in catalog)
    assert [item["block_id"] for item in catalog] == sorted(expected)


def test_bundled_segmented_awg_profile_compiles_executes_and_finishes_safe():
    devices = make_reference_registry()
    engine = AutomationEngine(devices)
    profile = load("segmented-awg-reference")

    plan = engine.compile(profile)

    assert plan.profile_sha256 == profile.sha256()
    assert plan.resources == ("awg0", "dc_supply0", "microwave0")
    assert {action.phase for action in plan.actions} == {
        ActionPhase.PREPARE,
        ActionPhase.RUN,
        ActionPhase.FINALIZE,
    }
    assert all(action.device_id not in {"dc0", "mw0", "rf0"} for action in plan.actions)
    json.dumps(plan.to_dict(), allow_nan=False)

    result = engine.execute(plan)

    assert result.succeeded
    assert result.status == "completed"
    assert result.synthetic is True
    assert len(result.trace) == len(plan.actions)
    assert all(item.status == "completed" for item in result.trace)
    assert devices.call("rf0", "status").value["output_enabled"] is False
    for channel in range(4):
        dc_state = devices.call("dc0", "measure", channel=channel).value
        assert dc_state["set_voltage_v"] == 0.0
        assert dc_state["output_enabled"] is False
        assert dc_state["interlock_closed"] is True
    awg_state = devices.call("awg0", "status").value
    assert awg_state["configured"] is True
    assert awg_state["armed"] is False
    assert awg_state["triggered"] is False
    assert awg_state["trigger_count"] == 1
    json.dumps(result.to_dict(), allow_nan=False)


def test_compile_is_deterministic_and_does_not_construct_or_call_a_driver():
    calls = {"factory": 0, "driver": 0}

    class Driver:
        def set_value(self, value: float):
            calls["driver"] += 1
            return {"value": value}

    def factory(_spec):
        calls["factory"] += 1
        return Driver()

    devices = DeviceRegistry({"test.driver": factory})
    devices.register(DeviceSpec(
        "probe", "test.driver", DeviceTransport.SIMULATED,
        methods=(_method(
            "set_value", DeviceParameterSpec("value", ValueKind.FLOAT),
        ),),
    ))
    profile = _profile(
        AutomationStepTemplate(
            "set_value", "device:probe.set_value", ActionPhase.RUN,
            arguments={"value": {"$parameter": "value"}},
        ),
        parameters=(AutomationParameterSpec(
            "value", "Value", ValueKind.FLOAT, 0.25, minimum=0.0, maximum=1.0,
        ),),
    )

    first = compile_profile(profile, devices)
    second = compile_profile(profile, devices)

    assert first.to_dict() == second.to_dict()
    assert first.sha256() == second.sha256()
    assert calls == {"factory": 0, "driver": 0}
    changed = compile_profile(profile, devices, {"value": 0.5})
    assert changed.sha256() != first.sha256()
    assert calls == {"factory": 0, "driver": 0}

    result = AutomationEngine(devices).execute(first)
    assert result.succeeded
    assert calls == {"factory": 1, "driver": 1}


def test_unknown_parameter_method_and_parameter_range_fail_before_factory():
    factory_calls = 0

    class Driver:
        def set_value(self, value: float):
            return {"value": value}

    def factory(_spec):
        nonlocal factory_calls
        factory_calls += 1
        return Driver()

    devices = DeviceRegistry({"test.driver": factory})
    devices.register(DeviceSpec(
        "probe", "test.driver", DeviceTransport.SIMULATED,
        methods=(_method(
            "set_value", DeviceParameterSpec("value", ValueKind.FLOAT),
        ),),
    ))
    parameter = AutomationParameterSpec(
        "value", "Value", ValueKind.FLOAT, 0.25, minimum=0.0, maximum=1.0,
    )
    valid = _profile(
        AutomationStepTemplate(
            "set_value", "device:probe.set_value", ActionPhase.RUN,
            arguments={"value": {"$parameter": "value"}},
        ),
        parameters=(parameter,),
    )
    unknown_method = _profile(
        AutomationStepTemplate(
            "missing", "device:probe.not_allowlisted", ActionPhase.RUN,
        ),
        parameters=(parameter,),
    )

    with pytest.raises(AutomationError, match="unknown parameters"):
        compile_profile(valid, devices, {"extra": 1})
    with pytest.raises(AutomationError, match="exceeds maximum"):
        compile_profile(valid, devices, {"value": 1.01})
    with pytest.raises(AutomationError, match="does not declare method"):
        compile_profile(unknown_method, devices)
    assert factory_calls == 0

    literal_out_of_range = _profile(AutomationStepTemplate(
        "bad_dc",
        "device:dc_supply0.set_voltage",
        ActionPhase.RUN,
        arguments={"channel": 99, "value_v": 99.0},
    ))
    with pytest.raises(AutomationError, match="must be <="):
        compile_profile(literal_out_of_range, make_reference_registry())

    invalid_segments = _profile(AutomationStepTemplate(
        "bad_awg",
        "device:awg0.configure_segments",
        ActionPhase.RUN,
        arguments={"segments": [{"duration_us": 1.0}]},
    ))
    with pytest.raises(AutomationError, match="missing fields"):
        compile_profile(invalid_segments, make_reference_registry())


def test_execute_rejects_resource_manifest_and_phase_tampering_before_factory():
    factory_calls = 0

    class Driver:
        def act(self):
            return {"ok": True}

    def factory(_spec):
        nonlocal factory_calls
        factory_calls += 1
        return Driver()

    devices = DeviceRegistry({"test.driver": factory})
    devices.register(DeviceSpec(
        "probe", "test.driver", DeviceTransport.SIMULATED,
        methods=(_method("act"),),
    ))
    profile = _profile(
        AutomationStepTemplate("prepare", "device:probe.act", ActionPhase.PREPARE),
        AutomationStepTemplate("run", "device:probe.act", ActionPhase.RUN),
    )
    engine = AutomationEngine(devices)
    plan = engine.compile(profile)

    with pytest.raises(AutomationError, match="resource manifest"):
        engine.execute(replace(plan, resources=()), dry_run=True)
    with pytest.raises(AutomationError, match="phases are not ordered"):
        engine.execute(replace(plan, actions=tuple(reversed(plan.actions))), dry_run=True)
    assert factory_calls == 0


def test_physical_transport_is_refused_by_default_without_constructing_driver():
    factory_calls = 0

    class Driver:
        def act(self):
            return {"ok": True}

    def factory(_spec):
        nonlocal factory_calls
        factory_calls += 1
        return Driver()

    devices = DeviceRegistry({"test.driver": factory})
    devices.register(DeviceSpec(
        "physical0", "test.driver", DeviceTransport.LOCAL,
        methods=(_method("act"),),
    ))
    profile = _profile(
        AutomationStepTemplate("act", "device:physical0.act", ActionPhase.RUN),
    )

    plan = compile_profile(profile, devices)
    dry_run = AutomationEngine(devices).execute(plan, dry_run=True)
    assert dry_run.status == "validated" and dry_run.synthetic is False
    with pytest.raises(AutomationError, match="physical automation execution is disabled"):
        AutomationEngine(devices).execute(plan)
    with pytest.raises(AutomationError, match="boolean authorization was removed"):
        compile_profile(profile, devices, allow_physical=True)
    with pytest.raises(AutomationError, match="boolean authorization was removed"):
        AutomationEngine(devices, allow_physical=True)
    assert factory_calls == 0


def test_failure_compensates_in_reverse_order_while_alias_resource_stays_locked():
    log: list[str] = []
    compensation_started = threading.Event()
    release_compensation = threading.Event()
    contender_started = threading.Event()
    contender_entered = threading.Event()

    class Driver:
        def step(self, label: str):
            log.append(f"step:{label}")
            return {"label": label}

        def fail(self, label: str):
            log.append(f"fail:{label}")
            raise RuntimeError("planned failure")

        def compensate(self, label: str):
            log.append(f"compensate:{label}")
            if label == "c":
                compensation_started.set()
                if not release_compensation.wait(timeout=2.0):
                    raise RuntimeError("test did not release compensation")
            return {"label": label}

        def contender(self):
            log.append("contender")
            contender_entered.set()
            return {"entered": True}

    devices = DeviceRegistry({"test.driver": lambda _spec: Driver()})
    string_parameter = DeviceParameterSpec("label", ValueKind.STRING)
    devices.register(DeviceSpec(
        "probe", "test.driver", DeviceTransport.SIMULATED,
        methods=(
            _method("step", string_parameter),
            _method("fail", string_parameter),
            _method("compensate", string_parameter),
            _method("contender"),
        ),
    ))
    devices.register_alias("probe_alias", "probe")

    def step(instance_id: str, method: str, phase: ActionPhase):
        return AutomationStepTemplate(
            instance_id,
            f"device:probe_alias.{method}",
            phase,
            arguments={"label": instance_id},
            compensation=CompensationTemplate(
                "device:probe_alias.compensate", {"label": instance_id},
            ),
        )

    plan = AutomationEngine(devices).compile(_profile(
        step("a", "step", ActionPhase.PREPARE),
        step("b", "step", ActionPhase.PREPARE),
        step("c", "fail", ActionPhase.RUN),
    ))
    assert plan.resources == ("probe",)
    assert all(action.device_id == "probe" for action in plan.actions)
    assert all(action.compensation.device_id == "probe" for action in plan.actions)
    changed_compensation = replace(
        plan.actions[0],
        compensation=replace(
            plan.actions[0].compensation,
            timeout_s=plan.actions[0].compensation.timeout_s + 123.0,
        ),
    )
    assert replace(plan, actions=(changed_compensation, *plan.actions[1:])).sha256() != plan.sha256()

    result_holder = []
    runner = threading.Thread(
        target=lambda: result_holder.append(AutomationEngine(devices).execute(plan)),
        daemon=True,
    )
    runner.start()
    assert compensation_started.wait(timeout=1.0)

    def call_contender():
        contender_started.set()
        devices.call("probe", "contender")

    contender = threading.Thread(target=call_contender, daemon=True)
    contender.start()
    assert contender_started.wait(timeout=1.0)
    assert not contender_entered.wait(timeout=0.1)
    release_compensation.set()
    runner.join(timeout=2.0)
    contender.join(timeout=2.0)

    assert not runner.is_alive()
    assert not contender.is_alive()
    assert contender_entered.is_set()
    assert log == [
        "step:a",
        "step:b",
        "fail:c",
        "compensate:c",
        "compensate:b",
        "compensate:a",
        "contender",
    ]
    result = result_holder[0]
    assert result.status == "failed"
    assert "planned failure" in result.error
    assert [item.status for item in result.trace] == [
        "completed", "completed", "failed", "completed", "completed", "completed",
    ]


def test_external_profile_directory_extends_without_shadowing_bundled_profiles(
    tmp_path, monkeypatch,
):
    extension = _profile(
        AutomationStepTemplate(
            "disable_rf", "device:rf0.output", ActionPhase.FINALIZE,
            arguments={"enabled": False},
        ),
        profile_id="lab-extension",
    )
    (tmp_path / "lab-extension.json").write_text(
        json.dumps(_json_profile(extension)), encoding="utf-8",
    )
    monkeypatch.setenv("TISL_AUTOMATION_PROFILE_DIR", str(tmp_path))

    profiles = available()

    assert "segmented-awg-reference" in profiles
    assert profiles["lab-extension"] == extension
    plan = AutomationEngine(make_reference_registry()).compile(profiles["lab-extension"])
    assert plan.resources == ("microwave0",)

    collision_directory = tmp_path / "collision"
    collision_directory.mkdir()
    bundled = load("segmented-awg-reference", directory="")
    (collision_directory / "segmented-awg-reference.json").write_text(
        json.dumps(_json_profile(bundled)), encoding="utf-8",
    )
    with pytest.raises(ProfileStoreError, match="silent shadowing"):
        available(directory=collision_directory)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda payload: payload.update(label=123), "label must be"),
        (lambda payload: payload["steps"][0].update(timeout_s="2"), "timeout_s"),
        (lambda payload: payload["steps"][0].update(timeout_s=1e308), "timeout_s"),
        (lambda payload: payload["parameters"][0].update(maximum=True), "maximum"),
    ],
)
def test_external_automation_profile_types_fail_closed(
    tmp_path, mutation, message,
):
    profile = load("segmented-awg-reference", directory="")
    payload = _json_profile(profile)
    payload["profile_id"] = "strict-profile"
    mutation(payload)
    (tmp_path / "strict-profile.json").write_text(
        json.dumps(payload), encoding="utf-8",
    )
    with pytest.raises(ProfileStoreError, match=message):
        from_directory(tmp_path)


@pytest.mark.parametrize(
    "raw",
    [
        '{"schema_version":"tisl.automation-profile/v1","profile_id":"x","profile_id":"x"}',
        '{"schema_version":"tisl.automation-profile/v1","profile_id":"x","label":NaN}',
    ],
)
def test_external_automation_profile_json_decoder_rejects_duplicates_and_nonfinite(
    tmp_path, raw,
):
    (tmp_path / "x.json").write_text(raw, encoding="utf-8")
    with pytest.raises(ProfileStoreError):
        from_directory(tmp_path)


def test_unbounded_driver_returns_indeterminate_and_quarantines_resources():
    started = threading.Event()
    release = threading.Event()
    compensated = threading.Event()
    contender_entered = threading.Event()

    class HangingDriver:
        def enable(self):
            started.set()
            release.wait(timeout=2.0)
            return {"enabled": True}

        def disable(self):
            compensated.set()
            return {"enabled": False}

        def touch(self):
            contender_entered.set()
            return {"touched": True}

    devices = DeviceRegistry({"hanging": lambda _spec: HangingDriver()})
    devices.register(DeviceSpec(
        "hanging0", "hanging", DeviceTransport.SIMULATED,
        methods=(_method("enable"), _method("disable"), _method("touch")),
    ))
    profile = _profile(AutomationStepTemplate(
        "enable",
        "device:hanging0.enable",
        ActionPhase.RUN,
        timeout_s=0.01,
        compensation=CompensationTemplate("device:hanging0.disable"),
    ))
    engine = AutomationEngine(devices)
    plan = engine.compile(profile)

    results = []
    before = time.monotonic()
    executor = threading.Thread(target=lambda: results.append(engine.execute(plan)), daemon=True)
    executor.start()
    assert started.wait(timeout=0.2)
    contender_errors: list[Exception] = []

    def contend() -> None:
        try:
            devices.call("hanging0", "touch")
        except Exception as exc:  # noqa: BLE001 - assert the quarantine boundary below
            contender_errors.append(exc)

    contender = threading.Thread(target=contend, daemon=True)
    contender.start()
    executor.join(timeout=0.5)
    elapsed = time.monotonic() - before
    assert not executor.is_alive()
    result = results[0]

    assert started.is_set()
    assert elapsed < 0.5
    assert result.status == "indeterminate"
    assert "quarantined" in result.to_dict()["does_not_prove"][-1]
    assert devices.quarantine_status("hanging0")
    assert not compensated.is_set(), "must not claim a compensation that may race the hung call"
    with pytest.raises(AutomationError, match="quarantined"):
        engine.execute(plan)
    release.set()
    contender.join(timeout=0.5)
    assert not contender.is_alive()
    assert not contender_entered.is_set()
    assert contender_errors and "quarantined" in str(contender_errors[0])


def test_aggregate_automation_return_budget_is_bounded_before_driver_construction():
    factory_calls = 0

    class Driver:
        def touch(self):
            return {"touched": True}

    def factory(_spec):
        nonlocal factory_calls
        factory_calls += 1
        return Driver()

    devices = DeviceRegistry({"test.driver": factory})
    devices.register(DeviceSpec(
        "probe", "test.driver", DeviceTransport.SIMULATED,
        methods=(_method("touch"),),
    ))
    profile = _profile(*(
        AutomationStepTemplate(
            f"touch_{index}", "device:probe.touch", ActionPhase.RUN,
            timeout_s=300.0,
        )
        for index in range(7)
    ))
    plan = AutomationEngine(devices).compile(profile)

    with pytest.raises(AutomationError, match="aggregate return budget"):
        AutomationEngine(devices).execute(plan, dry_run=True)
    with pytest.raises(AutomationError, match="aggregate return budget"):
        AutomationEngine(devices).execute(plan)
    assert factory_calls == 0
