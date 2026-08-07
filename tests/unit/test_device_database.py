import json
from pathlib import Path

import pytest

from tisl.cli import main
from tisl.core import DEVICE_DATABASE_SCHEMA, DeviceDatabaseError, DeviceRegistry, load_device_database


ROOT = Path(__file__).resolve().parents[2]
REFERENCE = ROOT / "src" / "tisl" / "device_db" / "magic-reference.json"


def load_reference():
    return load_device_database(REFERENCE.read_text(encoding="utf-8"))


def test_reference_database_is_valid_defensive_and_explicitly_non_certified():
    database = load_reference()
    assert database.schema_version == DEVICE_DATABASE_SCHEMA
    assert database.profile == {
        "name": "magic-reference",
        "reference": True,
        "simulated": True,
        "summary": database.profile["summary"],
        "vendor_certified": False,
    }
    assert [spec.device_id for spec in database.device_specs()] == [
        "core",
        "microwave0",
        "detector0",
        "dc_supply0",
        "awg0",
    ]
    assert database.aliases == {
        "dc0": "dc_supply0",
        "mw0": "microwave0",
        "rf0": "microwave0",
    }

    detached = database.to_dict()
    detached["profile"]["name"] = "mutated"
    detached["devices"][0]["arguments"]["simulated"] = False
    assert database.profile["name"] == "magic-reference"
    assert database.device_specs()[0].config["simulated"] is True


def test_round_trip_preserves_the_normalized_database():
    database = load_reference()
    encoded = json.dumps(database.to_dict(), ensure_ascii=False, allow_nan=False)
    assert load_device_database(encoded).to_dict() == database.to_dict()


def test_database_can_feed_a_registry_only_through_explicit_factories():
    class Stub:
        def clock(self):
            return {"clock_us": 0.0}

        def reset(self):
            return {"reset": True}

        def set_frequency(self, value_mhz):
            return {"frequency_mhz": value_mhz}

        def set_amplitude(self, value):
            return {"amplitude": value}

        def set_phase(self, value_turns):
            return {"phase_turns": value_turns}

        def output(self, channel=None, enabled=False):
            return {"channel": channel, "output_enabled": enabled}

        def pulse(self, duration_us):
            return {"duration_us": duration_us}

        def status(self):
            return {"ready": True}

        def sample(self, shots, seed=0):
            return {"shots": shots, "seed": seed}

        def set_voltage(self, channel, value_v):
            return {"channel": channel, "voltage_v": value_v}

        def set_current_limit(self, channel, value_a):
            return {"channel": channel, "current_limit_a": value_a}

        def measure(self, channel):
            return {"channel": channel, "voltage_v": 0.0}

        def safe_state(self):
            return {"safe": True}

        def configure_segments(self, segments):
            return {"segment_count": len(segments)}

        def arm(self):
            return {"armed": True}

        def trigger(self):
            return {"triggered": True}

        def abort(self):
            return {"aborted": True}

    factories = {
        "reference.core": lambda _spec: Stub(),
        "reference.microwave": lambda _spec: Stub(),
        "reference.detector": lambda _spec: Stub(),
        "reference.dc_supply": lambda _spec: Stub(),
        "reference.segmented_awg": lambda _spec: Stub(),
    }
    registry = load_reference().create_registry(factories)
    assert isinstance(registry, DeviceRegistry)
    assert registry.get_device("mw0") is registry.get_device("microwave0")


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda payload: payload.update(schema_version="tisl.device-db/v99"), "schema_version"),
        (lambda payload: payload.update(extra=True), "unknown fields"),
        (lambda payload: payload["profile"].update(simulated="yes"), "must be a boolean"),
        (lambda payload: payload["devices"][0].update(extra=True), "unknown fields"),
        (lambda payload: payload["devices"][0].update(methods="clock"), "must be an array"),
        (lambda payload: payload["profile"].update(vendor_certified=True), "must be false"),
    ],
)
def test_schema_and_types_fail_closed(mutation, message):
    payload = load_reference().to_dict()
    mutation(payload)
    with pytest.raises(DeviceDatabaseError, match=message):
        load_device_database(json.dumps(payload))


def test_huge_json_integer_bound_is_normalized_to_a_database_error():
    payload = load_reference().to_dict()
    payload["devices"][1]["methods"][0]["parameters"][0]["maximum"] = 10**400

    with pytest.raises(DeviceDatabaseError, match="must be a finite number"):
        load_device_database(json.dumps(payload))


def test_duplicates_alias_cycles_and_unknown_targets_fail_closed():
    with pytest.raises(DeviceDatabaseError, match="duplicate JSON field"):
        load_device_database('{"schema_version":"a","schema_version":"b"}')

    payload = load_reference().to_dict()
    payload["devices"].append(dict(payload["devices"][0]))
    with pytest.raises(DeviceDatabaseError, match="duplicate device"):
        load_device_database(json.dumps(payload))

    payload = load_reference().to_dict()
    payload["aliases"] = {"a": "b", "b": "a"}
    with pytest.raises(DeviceDatabaseError, match="alias cycle"):
        load_device_database(json.dumps(payload))

    payload["aliases"] = {"missing": "not_registered"}
    with pytest.raises(DeviceDatabaseError, match="unknown alias target"):
        load_device_database(json.dumps(payload))


@pytest.mark.parametrize(
    ("arguments", "expected_key"),
    [
        (["device-db", "validate", "--path", str(REFERENCE)], "valid"),
        (["device-db", "list", "--path", str(REFERENCE)], "devices"),
        (["device-db", "describe", "mw0", "--path", str(REFERENCE)], "canonical_name"),
    ],
)
def test_device_database_cli_commands_emit_json(arguments, expected_key, capsys):
    assert main(arguments) == 0
    payload = json.loads(capsys.readouterr().out)
    assert expected_key in payload
