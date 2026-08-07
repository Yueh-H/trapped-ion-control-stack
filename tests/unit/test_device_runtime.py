import json
import threading

import pytest

from tisl.contracts import (
    DeviceMethodSpec,
    DeviceParameterSpec,
    DeviceSpec,
    DeviceTransport,
    TerminalState,
    ValueKind,
)
from tisl.core import DeviceRegistry, DeviceRegistryError, Experiment, ExperimentRuntime


class GainDriver:
    def __init__(self, gain: float) -> None:
        self.gain = gain

    def set_gain(self, value: float) -> dict[str, float]:
        self.gain = value
        return {"gain": self.gain}

    def hidden_reset(self) -> None:
        self.gain = 0.0


def gain_factory(spec: DeviceSpec) -> GainDriver:
    return GainDriver(float(spec.config.get("gain", 1.0)))


SET_GAIN = DeviceMethodSpec(
    "set_gain",
    parameters=(DeviceParameterSpec("value", ValueKind.FLOAT),),
    returns=ValueKind.JSON,
)


def spec(
    device_id: str = "drive0", transport: DeviceTransport = DeviceTransport.LOCAL
) -> DeviceSpec:
    return DeviceSpec(
        device_id=device_id,
        driver_id="gain",
        transport=transport,
        methods=(SET_GAIN,),
        config={"gain": 0.25},
    )


def registry() -> DeviceRegistry:
    devices = DeviceRegistry({"gain": gain_factory})
    devices.register(spec())
    return devices


@pytest.mark.parametrize("transport", list(DeviceTransport))
def test_local_remote_and_simulated_specs_are_json_describable(transport):
    devices = DeviceRegistry({"gain": gain_factory})
    devices.register(spec(transport=transport))
    payload = devices.describe("drive0")
    assert payload["spec"]["transport"] == transport.value
    json.dumps(payload, allow_nan=False)


def test_registration_rejects_duplicates_and_unknown_drivers():
    devices = DeviceRegistry({"gain": gain_factory})
    devices.register(spec())
    with pytest.raises(DeviceRegistryError, match="duplicate"):
        devices.register(spec())
    with pytest.raises(DeviceRegistryError, match="unknown driver"):
        devices.register(
            DeviceSpec("other", "module.Class", DeviceTransport.LOCAL, methods=(SET_GAIN,))
        )
    with pytest.raises(DeviceRegistryError, match="resource_group"):
        devices.register(DeviceSpec(
            "bad_group", "gain", DeviceTransport.SIMULATED,
            methods=(SET_GAIN,), config={"resource_group": ""},
        ))
    devices.register(DeviceSpec(
        "bad_group", "gain", DeviceTransport.SIMULATED, methods=(SET_GAIN,),
    ))


def test_aliases_resolve_to_one_instance_and_detect_unknowns_and_cycles():
    devices = registry()
    devices.register_alias("drive", "drive0")
    devices.register_alias("main", "drive")
    assert devices.get_device("main") is devices.get_device("drive0")
    assert devices.describe("main")["alias_chain"] == ["main", "drive"]

    devices.register_alias("missing", "not_registered")
    with pytest.raises(DeviceRegistryError, match="unknown device"):
        devices.get_device("missing")

    cycle = DeviceRegistry({"gain": gain_factory})
    cycle.register_alias("a", "b")
    cycle.register_alias("b", "a")
    with pytest.raises(DeviceRegistryError, match="alias cycle"):
        cycle.validate()


def test_only_declared_typed_methods_can_be_called():
    device = registry().get_device("drive0")
    result = device.set_gain(0.75)
    assert result.to_dict() == {
        "device_id": "drive0",
        "method": "set_gain",
        "value": {"gain": 0.75},
    }
    json.dumps(result.to_dict(), allow_nan=False)
    with pytest.raises(AttributeError):
        device.hidden_reset()
    with pytest.raises(DeviceRegistryError, match="must be float"):
        device.call("set_gain", "high")
    with pytest.raises(DeviceRegistryError, match="does not declare"):
        device.call("hidden_reset")


def test_get_device_and_setattr_device_match_experiment_usage():
    class Holder:
        pass

    devices = registry()
    holder = Holder()
    bound = devices.setattr_device(holder, "drive0", "drive")
    assert holder.drive is bound
    assert devices.get_device("drive0") is bound


def test_devices_in_one_resource_group_share_a_lock():
    entered = threading.Event()
    release = threading.Event()
    contender_entered = threading.Event()

    class SharedDriver:
        def hold(self):
            entered.set()
            assert release.wait(timeout=2.0)
            return {"held": True}

        def touch(self):
            contender_entered.set()
            return {"touched": True}

    devices = DeviceRegistry({"shared": lambda _spec: SharedDriver()})
    devices.register(DeviceSpec(
        "first", "shared", DeviceTransport.SIMULATED,
        methods=(DeviceMethodSpec("hold", returns=ValueKind.JSON),),
        config={"resource_group": "shared-state"},
    ))
    devices.register(DeviceSpec(
        "second", "shared", DeviceTransport.SIMULATED,
        methods=(DeviceMethodSpec("touch", returns=ValueKind.JSON),),
        config={"resource_group": "shared-state"},
    ))

    holder = threading.Thread(target=lambda: devices.call("first", "hold"), daemon=True)
    holder.start()
    assert entered.wait(timeout=1.0)
    contender = threading.Thread(
        target=lambda: devices.call("second", "touch"), daemon=True,
    )
    contender.start()
    assert not contender_entered.wait(timeout=0.1)
    release.set()
    holder.join(timeout=2.0)
    contender.join(timeout=2.0)
    assert contender_entered.is_set()


def test_runtime_orders_hooks_and_uses_the_existing_lifecycle():
    calls = []

    class Demo(Experiment):
        def build(self):
            calls.append("build")
            self.setattr_device("drive0", "drive")

        def prepare(self):
            calls.append("prepare")

        def run(self):
            calls.append("run")
            self.drive.set_gain(value=0.5)

        def analyze(self):
            calls.append("analyze")
            return {"calls": tuple(calls)}

    result = ExperimentRuntime(registry(), now=lambda: "20260806-160000").execute(Demo())
    assert calls == ["build", "prepare", "run", "analyze"]
    assert [entry.status for entry in result.trace] == ["completed"] * 4
    assert [event.phase.value for event in result.events] == [
        "created",
        "preparing",
        "prepared",
        "running",
        "finalizing",
        "finalized",
    ]
    assert result.terminal_state is TerminalState.COMPLETED
    assert result.analysis == {"calls": calls}
    json.dumps(result.to_dict(), allow_nan=False)


def test_hook_failure_settles_failed_and_leaves_an_inspectable_trace():
    class Broken(Experiment):
        def prepare(self):
            raise RuntimeError("interlock open")

    result = ExperimentRuntime(registry(), now=lambda: "20260806-160000").execute(Broken())
    assert result.terminal_state is TerminalState.FAILED
    assert [(entry.stage, entry.status) for entry in result.trace] == [
        ("build", "completed"),
        ("prepare", "failed"),
        ("run", "skipped"),
        ("analyze", "skipped"),
    ]
    assert result.error == {
        "type": "RuntimeError",
        "message": "interlock open",
        "stage": "prepare",
    }
    assert result.events[-1].phase.value == "finalized"
    assert result.events[-1].outcome.value == "failed"
