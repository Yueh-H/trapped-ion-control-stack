"""Declarative graph loader (V1–V13), procedure kinds, strategies and conformance kits."""

import copy
import json
import pathlib
from importlib.resources import files

import pytest

from tisl.calibration import conformance, dag, procedures, strategies
from tisl.calibration.procedures import ProcedureKindError, ValidationContext, resolve_address
from tisl.contracts import CalibrationContractError, Scope, UpdateSpec


@pytest.fixture(scope="module")
def reference_payload():
    return json.loads(files(dag.BUNDLED_PACKAGE).joinpath("reference.json").read_text(encoding="utf-8"))


@pytest.fixture
def payload(reference_payload):
    return copy.deepcopy(reference_payload)


def _node(payload, node_id):
    return next(node for node in payload["nodes"] if node["node_id"] == node_id)


def _errors(payload):
    with pytest.raises(dag.GraphValidationError) as info:
        dag.parse_graph(payload)
    return info.value.errors


# --- bundled graph -----------------------------------------------------------------

def test_bundled_reference_graph_loads_clean_and_hashes_content(reference_payload):
    loaded = dag.load()
    assert loaded.graph_id == "reference" and loaded.profile_id == "raman-reference"
    assert len(loaded.graph.nodes) == 10 and loaded.warnings == ()
    assert loaded.sha256 == dag.graph_sha256(reference_payload)
    mutated = copy.deepcopy(reference_payload)
    mutated["nodes"][0]["valid_hours"] = 23
    assert dag.parse_graph(mutated).sha256 != loaded.sha256
    assert loaded.to_dict()["nodes"][0]["node_id"] == "detection_freq"
    assert set(dag.available()) == {"reference"}
    report = conformance.check_graph_document(reference_payload)
    assert report["node_count"] == 10 and report["instances_pair_0_1"] == 13


def test_every_bundled_fitter_and_kind_passes_its_conformance_kit():
    from tisl.analysis import names

    for name in names():
        assert conformance.check_fitter(name).declared, name
    assert set(procedures.names()) == {"scan_fit", "check", "derive"}
    for kind in procedures.names():
        assert conformance.check_procedure_kind(kind)["kind"] == kind
    assert [entry["kind"] for entry in procedures.catalog()] == sorted(procedures.names())
    with pytest.raises(ProcedureKindError, match="unknown procedure kind"):
        procedures.get("teleport")


# --- V1–V13 -----------------------------------------------------------------------

def test_v1_schema_version_and_unknown_fields(payload):
    payload["schema_version"] = "tisl.autocal-graph/v0"
    assert any("schema_version" in item for item in _errors(payload))
    payload["schema_version"] = dag.GRAPH_SCHEMA_VERSION
    payload["surprise"] = 1
    assert any("unknown top-level fields" in item for item in _errors(payload))


def test_v2_node_ids_are_strict_identifiers_and_structural_errors_are_collected(payload):
    payload["nodes"][0]["node_id"] = "detection.freq"
    payload["nodes"][1]["scope"] = "per_ion"
    errors = _errors(payload)
    assert any("must match" in item for item in errors)
    assert any("scope" in item for item in errors)


def test_v3_v4_dependency_resolution_cycles_and_scope_monotonicity(reference_payload):
    payload = copy.deepcopy(reference_payload)
    _node(payload, "detection_freq")["depends_on"] = ["doppler_freq"]
    assert any("cycle detected" in item for item in _errors(payload))
    payload = copy.deepcopy(reference_payload)
    _node(payload, "detection_freq")["depends_on"] = ["qubit_freq"]
    assert any("scope monotonicity" in item for item in _errors(payload))
    payload = copy.deepcopy(reference_payload)
    _node(payload, "detection_freq")["depends_on"] = ["ghost"]
    assert any("unknown dependencies" in item for item in _errors(payload))


def test_v5_producing_nodes_declare_valid_hours(payload):
    del _node(payload, "rabi_pi_time")["valid_hours"]
    assert any("must declare valid_hours" in item for item in _errors(payload))


def test_v6_produces_and_axes_must_be_profile_addresses(payload):
    _node(payload, "rabi_pi_time")["produces"] = ["raman.t_pi_us"]
    _node(payload, "rabi_pi_time")["procedure"]["updates"][0]["target"] = "raman.t_pi_us"
    errors = _errors(payload)
    assert any("is not a scan address" in item for item in errors)
    payload = copy.deepcopy(payload)
    _node(payload, "detection_freq")["procedure"]["run"]["axis"]["address"] = "block:detection.colour"
    assert any("does not resolve" in item for item in _errors(payload))
    payload = copy.deepcopy(payload)
    _node(payload, "detection_freq")["produces"] = ["qubit:{q}.t_pi_us"]
    _node(payload, "detection_freq")["procedure"]["updates"][0]["target"] = "qubit:{q}.t_pi_us"
    assert any("global node cannot carry" in item for item in _errors(payload))


def test_v7_unknown_kind_and_kind_specific_rules(payload):
    _node(payload, "detection_freq")["procedure"]["kind"] = "teleport"
    assert any("unknown procedure kind" in item for item in _errors(payload))
    payload = copy.deepcopy(payload)
    check = _node(payload, "state_prep_check")
    check["procedure"]["run"]["axis"]["explicit_values"] = [1.0, 2.0]
    check["procedure"]["accept_when"] = []
    errors = _errors(payload)
    assert any("exactly one point" in item for item in errors)
    assert any("needs accept_when" in item for item in errors)
    payload = copy.deepcopy(payload)
    derive = _node(payload, "ms_gate_time")
    derive["procedure"]["run"] = {"axis": {"address": "global.xx_gate_us", "start": 0, "stop": 1, "points": 3}}
    derive["procedure"]["updates"][0]["source"] = "global.motional_mode_khz.nope"
    errors = _errors(payload)
    assert any("submits no run" in item for item in errors)
    assert any("produced by an ancestor" in item for item in errors)


def test_v8_produces_and_update_targets_must_match(payload):
    _node(payload, "detection_freq")["procedure"]["updates"][0]["target"] = "block:doppler_cooling.freq_mhz"
    assert any("must be the same set" in item for item in _errors(payload))


def test_v9_strategy_source_and_parameters_are_checked(payload):
    node = _node(payload, "detection_freq")
    node["procedure"]["updates"][0]["strategy"] = "median"
    node["procedure"]["updates"][0]["source"] = "phase_turns"
    errors = _errors(payload)
    assert any("strategy 'median' is not registered" in item for item in errors)
    assert any("source 'phase_turns' is not an output of the analysis" in item for item in errors)
    payload = copy.deepcopy(payload)
    _node(payload, "ms_gate_time")["procedure"]["updates"][0]["parameters"] = {}
    assert any("requires parameters ['numerator']" in item for item in _errors(payload))


def test_v10_predicate_fields_must_be_analysis_outputs(payload):
    _node(payload, "detection_freq")["procedure"]["accept_when"] = [{"field": "phase_turns", "op": ">=", "value": 0}]
    assert any("accept_when field 'phase_turns'" in item for item in _errors(payload))
    payload = copy.deepcopy(payload)
    _node(payload, "ms_parity_verify")["loop"]["exit_when"] = [{"field": "t_pi", "op": ">=", "value": 0}]
    assert any("loop.exit_when field 't_pi'" in item for item in _errors(payload))


def test_v11_control_flow_references_and_bounds(reference_payload):
    payload = copy.deepcopy(reference_payload)
    _node(payload, "ms_parity_verify")["loop"]["back_to"] = "readout_check"
    assert any("must be an ancestor" in item for item in _errors(payload))
    payload = copy.deepcopy(reference_payload)
    _node(payload, "ms_parity_verify")["loop"]["max_iterations"] = 11
    assert any("max_iterations" in item for item in _errors(payload))
    payload = copy.deepcopy(reference_payload)
    _node(payload, "rabi_pi_time")["skip_if"] = {"node": "state_prep_check", "field": "mean_probability", "op": "<", "value": 0.2}
    loaded = dag.parse_graph(payload)
    assert loaded.graph.nodes["rabi_pi_time"].skip_if is not None
    _node(payload, "rabi_pi_time")["skip_if"]["node"] = "ms_gate_time"
    assert any("skip_if.node" in item for item in _errors(payload))
    payload = copy.deepcopy(reference_payload)
    _node(payload, "rabi_pi_time")["skip_if"] = {"node": "detection_freq", "field": "mean_probability", "op": "<", "value": 0.2}
    assert any("skip_if field 'mean_probability'" in item for item in _errors(payload))


def test_v12_run_block_fields_adapter_model_and_truth(payload):
    run = _node(payload, "detection_freq")["procedure"]["run"]
    run["adapter"] = "warp_drive"
    run["experiment_model"] = "no_such_model"
    run["shots"] = 0
    run["axis"]["points"] = 2
    errors = _errors(payload)
    assert any("not a registered adapter" in item for item in errors)
    assert any("not a registered synthetic model" in item for item in errors)
    assert any("shots" in item for item in errors)
    assert any("needs at least 5 points" in item for item in errors)
    payload = copy.deepcopy(payload)
    _node(payload, "rabi_pi_time")["procedure"]["synthetic_truth"] = {"t_pi": 4.0, "colour": 1}
    assert any("synthetic_truth ['colour']" in item for item in _errors(payload))
    payload = copy.deepcopy(payload)
    _node(payload, "ms_parity_verify")["scope"] = "per_qubit"
    _node(payload, "ms_parity_verify")["depends_on"] = ["rabi_pi_time"]
    _node(payload, "ms_parity_verify")["loop"]["back_to"] = "qubit_freq"
    assert any("must be per_pair" in item for item in _errors(payload))


def test_v13_external_directory_cannot_shadow_bundled_and_file_names_must_match(tmp_path, payload):
    (tmp_path / "reference.json").write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(dag.GraphValidationError, match="silent shadowing"):
        dag.available(directory=tmp_path)
    payload["graph_id"] = "lab-a"
    (tmp_path / "reference.json").unlink()
    (tmp_path / "wrong-name.json").write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(dag.GraphValidationError, match="must match the file name"):
        dag.available(directory=tmp_path)
    (tmp_path / "wrong-name.json").rename(tmp_path / "lab-a.json")
    assert set(dag.available(directory=tmp_path)) == {"reference", "lab-a"}
    assert dag.load("lab-a", directory=tmp_path).source.endswith("lab-a.json")
    with pytest.raises(dag.GraphValidationError, match="unknown calibration graph"):
        dag.load("lab-b", directory=tmp_path)
    (tmp_path / "broken.json").write_text("{", encoding="utf-8")
    with pytest.raises(dag.GraphValidationError, match="invalid JSON"):
        dag.available(directory=tmp_path)
    with pytest.raises(dag.GraphValidationError, match="does not exist"):
        dag.available(directory=tmp_path / "missing")


def test_environment_directory_is_honoured(monkeypatch, tmp_path, payload):
    payload["graph_id"] = "lab-env"
    (tmp_path / "lab-env.json").write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv(dag.GRAPH_DIR_ENV, str(tmp_path))
    assert "lab-env" in dag.available()
    monkeypatch.setenv(dag.GRAPH_DIR_ENV, "")
    assert set(dag.available()) == {"reference"}


def test_warnings_do_not_block_loading(payload):
    node = _node(payload, "detection_freq")
    node["valid_hours"] = 200
    manual = {"node_id": "beam_alignment", "scope": "global", "produces": ["block:precooling.amplitude"],
              "depends_on": [], "valid_hours": 24}
    payload["nodes"].append(manual)
    loaded = dag.parse_graph(payload)
    assert any("exceeds one week" in item for item in loaded.warnings)
    assert any("manual node" in item for item in loaded.warnings)


def test_bad_profile_or_defaults_fail_early(payload):
    payload["profile_id"] = "unknown-machine"
    assert any("not an available device profile" in item for item in _errors(payload))
    payload = copy.deepcopy(payload)
    payload["profile_id"] = "raman-reference"
    payload["defaults"] = {"adapter": "warp_drive", "shots": -1, "colour": "blue"}
    errors = _errors(payload)
    assert any("defaults.adapter" in item for item in errors)
    assert any("defaults.shots" in item for item in errors)
    assert any("unknown fields ['colour']" in item for item in errors)
    payload = copy.deepcopy(payload)
    payload["defaults"] = {}
    payload["nodes"] = []
    assert any("non-empty array" in item for item in _errors(payload))
    for bad_defaults in ([], "", 0):
        payload = copy.deepcopy(reference_payload_for(payload))
        payload["defaults"] = bad_defaults
        assert any("defaults must be a JSON object" in item for item in _errors(payload)), bad_defaults
    payload = copy.deepcopy(reference_payload_for(payload))
    payload["defaults"] = {"seed": -3}
    assert any("defaults.seed" in item for item in _errors(payload))
    payload = copy.deepcopy(reference_payload_for(payload))
    payload["_notes"] = "not a list"
    assert any("_notes must be an array" in item for item in _errors(payload))
    payload = copy.deepcopy(reference_payload_for(payload))
    _node(payload, "detection_freq")["procedure"]["run"] = "abc"
    assert any("run must be a JSON object" in item for item in _errors(payload))


def reference_payload_for(_payload):
    return json.loads(files(dag.BUNDLED_PACKAGE).joinpath("reference.json").read_text(encoding="utf-8"))


def test_external_device_profiles_are_accepted(monkeypatch, tmp_path, payload):
    from tisl.compiler import profile_store

    # The on-disk form is the rendered profile JSON (profiles/*.json), not describe().
    rendered = pathlib.Path(__file__).resolve().parents[2] / "profiles" / "raman-reference.json"
    external = json.loads(rendered.read_text(encoding="utf-8"))
    external["device_id"] = "lab-machine"
    (tmp_path / "lab-machine.json").write_text(json.dumps(external), encoding="utf-8")
    monkeypatch.setenv(profile_store.PROFILE_DIR_ENV, str(tmp_path))
    assert "lab-machine" in dag.available_profiles()
    payload["profile_id"] = "lab-machine"
    loaded = dag.parse_graph(payload)
    assert loaded.profile_id == "lab-machine"


def test_procedure_kit_exercises_validate_and_fitter_kit_probes_zero_points():
    from tisl.analysis import fits

    report = conformance.check_procedure_kind("scan_fit")
    assert report["probe_problems"], "a bare scan_fit node must report problems, not pass silently"
    assert "closure_error" not in fits.describe("parity_phase").output_names
    with pytest.raises(ValueError, match="at least 1"):
        fits.get("linear")([], [])


# --- helpers used by the kinds ------------------------------------------------------

def test_resolve_address_rejects_placeholders_that_do_not_belong_to_the_scope():
    assert resolve_address("qubit:{q}.t_pi_us", Scope.PER_QUBIT) == "qubit:0.t_pi_us"
    assert resolve_address("pair:{i}_{j}.x", Scope.PER_PAIR) == "pair:0_1.x"
    assert resolve_address("global.x", Scope.GLOBAL) == "global.x"
    with pytest.raises(CalibrationContractError):
        resolve_address("qubit:{q}.x", Scope.GLOBAL)
    with pytest.raises(CalibrationContractError):
        resolve_address("pair:{i}.x", Scope.PER_QUBIT)
    with pytest.raises(CalibrationContractError):
        resolve_address("qubit:{q}.x", Scope.PER_PAIR)
    context = dag.validation_context("raman-reference")
    assert isinstance(context, ValidationContext)
    assert context.resolve_address("qubit:{q}.t_pi_us", Scope.PER_QUBIT) in context.addresses


def test_strategies_are_pure_and_declare_their_parameters():
    quantities = {"center": 4.0, "r_squared": 0.5}
    make = lambda strategy, **params: UpdateSpec("k", strategy, "center", (0.0, 100.0), 10.0, parameters=params)  # noqa: E731
    assert strategies.apply("direct", quantities, make("direct")) == 4.0
    assert strategies.apply("offset", quantities, make("offset", offset=1.5)) == 5.5
    assert strategies.apply("scaled", quantities, make("scaled", multiplier=2.0, offset=1.0)) == 9.0
    assert strategies.apply("inverse", quantities, make("inverse", numerator=1000.0)) == 250.0
    assert strategies.apply("inverse", {"center": 0.0}, make("inverse", numerator=1.0)) is None
    assert strategies.apply("conditional", quantities, make("conditional", threshold=0.9)) is None
    assert strategies.apply("conditional", {"center": 4.0, "r_squared": 0.95}, make("conditional", threshold=0.9)) == 4.0
    assert strategies.apply("direct", {}, make("direct")) is None
    assert strategies.describe("inverse").required == ("numerator",)
    with pytest.raises(KeyError, match="unknown strategy"):
        strategies.get("median")
    with pytest.raises(ValueError, match="already registered"):
        strategies.register("direct", lambda q, s: None, strategies.StrategyDescriptor())


def test_fitter_descriptor_inference_marks_undeclared_registrations(monkeypatch):
    from tisl.analysis import fits

    monkeypatch.setattr(fits, "_REGISTRY", dict(fits._REGISTRY))
    monkeypatch.setattr(fits, "_INFERRED", {})
    fits.register("constant", lambda xs, ys: {"level": sum(ys) / len(ys)})
    inferred = fits.describe("constant")
    assert inferred.inferred and inferred.output_names == {"level"}
    fits.register("picky", lambda xs, ys: (_ for _ in ()).throw(ValueError("no")))
    assert fits.describe("picky").output_names == frozenset()
    assert {"name": "constant"} .items() <= next(item for item in fits.catalog() if item["name"] == "constant").items()
    with pytest.raises(ValueError, match="already registered"):
        fits.register("constant", lambda xs, ys: {})
    with pytest.raises(ValueError, match="duplicate fitter output"):
        fits.FitterDescriptor(outputs=(fits.FitterOutput("a"), fits.FitterOutput("a")))
    with pytest.raises(ValueError, match="input_kind"):
        fits.FitterDescriptor(outputs=(), input_kind="histogram")


@pytest.mark.parametrize(("node_id", "mutate", "match"), [
    ("ms_gate_time", lambda n: n["procedure"].__setitem__("analysis", "rabi"), "has no analysis"),
    ("ms_gate_time", lambda n: n["procedure"].__setitem__("accept_when", [{"field": "x", "op": ">", "value": 0}]), "remove accept_when"),
    ("ms_gate_time", lambda n: n["procedure"].__setitem__("synthetic_truth", {"t_pi": 1}), "remove synthetic_truth"),
    ("ms_gate_time", lambda n: n.__setitem__("depends_on", []), "must depend on the nodes"),
    ("ms_gate_time", lambda n: n["procedure"].__setitem__("updates", []), "at least one update"),
    ("state_prep_check", lambda n: n.__setitem__("produces", ["block:detection.freq_mhz"]), "must not declare produces"),
    ("state_prep_check", lambda n: n["procedure"].__setitem__(
        "updates", [{"target": "block:detection.freq_mhz", "strategy": "direct", "source": "mean_probability",
                     "bounds": [0, 1], "max_delta": 1}]), "must not declare updates"),
    ("ms_parity_verify", lambda n: n["procedure"].__setitem__(
        "updates", [{"target": "global.xx_gate_us", "strategy": "direct", "source": "amplitude",
                     "bounds": [0, 1], "max_delta": 1}]), "produces and updates together"),
    ("ms_parity_verify", lambda n: (n["procedure"].__setitem__("accept_when", []), n.__delitem__("loop")), "needs accept_when or a loop"),
    ("detection_freq", lambda n: n["procedure"]["run"].__setitem__("seed", "x"), "seed must be a non-negative integer"),
    ("detection_freq", lambda n: n["procedure"]["run"].__setitem__("seed", -1), "seed must be a non-negative integer"),
    ("detection_freq", lambda n: n["procedure"]["run"].__setitem__("qubits", [0]), "run has unknown fields"),
    ("rabi_pi_time", lambda n: (n.__setitem__("produces", ["qubit:0.t_pi_us"]),
                                n["procedure"]["updates"][0].__setitem__("target", "qubit:0.t_pi_us")),
     "must address qubits through a placeholder"),
    ("rabi_pi_time", lambda n: n["procedure"]["run"]["axis"].__setitem__("address", "qubit:1.drive_amplitude"),
     "must address qubits through a placeholder"),
    ("ms_sideband_freq", lambda n: (n.__setitem__("produces", ["qubit:{i}.t_pi_us"]),
                                    n["procedure"]["updates"][0].__setitem__("target", "qubit:{i}.t_pi_us"),
                                    n["procedure"]["updates"][0].__setitem__("source", "center")),
     "only one pair member"),
    ("ms_gate_time", lambda n: n["procedure"]["updates"][0].__setitem__("parameters", {"numerator": 1000.0, "offest": 1.0}),
     "does not declare parameters ['offest']"),
    ("detection_freq", lambda n: n["procedure"]["run"].__setitem__("colour", 1), "run has unknown fields"),
    ("detection_freq", lambda n: n["procedure"]["run"].__delitem__("axis"), "run.axis is required"),
    ("detection_freq", lambda n: n["procedure"]["run"]["axis"].__setitem__("colour", 1), "run.axis has unknown fields"),
    ("detection_freq", lambda n: n["procedure"]["run"]["axis"].__delitem__("address"), "run.axis.address is required"),
    ("detection_freq", lambda n: n["procedure"]["run"]["axis"].__setitem__("start", "a"), "run.axis.start must be"),
    ("detection_freq", lambda n: n["procedure"]["run"]["axis"].__setitem__("points", 0), "positive integer"),
    ("detection_freq", lambda n: n["procedure"]["run"].__delitem__("experiment_model"), "requires run.experiment_model"),
    ("state_prep_check", lambda n: n["procedure"]["run"]["axis"].__setitem__("explicit_values", ["x"]), "non-empty numeric array"),
    ("state_prep_check", lambda n: n["procedure"]["run"]["axis"].__setitem__("points", 3), "must equal len"),
    ("detection_freq", lambda n: n["procedure"]["run"]["axis"].__setitem__("address", "qubit:{q}.t_pi_us"), "cannot carry scope placeholders"),
])
def test_kind_specific_negative_paths(reference_payload, node_id, mutate, match):
    payload = copy.deepcopy(reference_payload)
    mutate(_node(payload, node_id))
    assert any(match in item for item in _errors(payload)), _errors(payload)


def test_v14_a_produced_key_has_exactly_one_owner_per_scope(payload):
    twin = copy.deepcopy(_node(payload, "detection_freq"))
    twin["node_id"] = "detection_freq_again"
    payload["nodes"].append(twin)
    assert any("owned by more than one node" in item for item in _errors(payload))
