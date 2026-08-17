"""Declarative calibration contracts: scope naming, predicates, node specs."""

import math

import pytest

from tisl.contracts import (
    CalibrationContractError,
    LoopSpec,
    NodeSpec,
    Predicate,
    ProcedureSpec,
    Scope,
    SkipIf,
    UpdateSpec,
    predicates_from,
    scoped_key,
)


def test_scope_rank_orders_global_below_qubit_below_pair():
    assert Scope.GLOBAL.rank < Scope.PER_QUBIT.rank < Scope.PER_PAIR.rank
    assert str(Scope.PER_PAIR) == "per_pair"


@pytest.mark.parametrize(("template", "kwargs", "expected"), [
    ("global.xx_gate_us", {}, "global.xx_gate_us"),
    ("block:gate_operation.detuning_mhz", {"qubit": 3}, "block:gate_operation.detuning_mhz.q3"),
    ("qubit:{q}.t_pi_us", {"qubit": 3}, "qubit:3.t_pi_us"),
    ("global.xx_gate_us", {"pair": (5, 2)}, "global.xx_gate_us.q2_q5"),
    ("pair:{i}_{j}.phase", {"pair": (5, 2)}, "pair:2_5.phase"),
])
def test_scoped_key_is_the_single_naming_rule(template, kwargs, expected):
    assert scoped_key(template, **kwargs) == expected


@pytest.mark.parametrize(("template", "kwargs", "match"), [
    ("qubit:0.t_pi_us", {"qubit": 3}, "already names one concrete qubit"),
    ("qubit:0.t_pi_us", {"pair": (0, 1)}, "already names one concrete qubit"),
    ("qubit:{i}.t_pi_us", {"pair": (0, 1)}, "only one pair member"),
    ("qubit:{q}.t_pi_us", {}, "no scope"),
    ("qubit:{q}.t_pi_us", {"pair": (0, 1)}, "qubit placeholder"),
    ("pair:{i}_{j}.x", {"qubit": 0}, "pair placeholder"),
    ("k", {"qubit": 0, "pair": (0, 1)}, "not both"),
    ("k", {"pair": (2, 2)}, "must differ"),
    ("k", {"qubit": -1}, "non-negative"),
    ("", {}, "non-empty"),
])
def test_scoped_key_rejects_inconsistent_scopes(template, kwargs, match):
    with pytest.raises(CalibrationContractError, match=match):
        scoped_key(template, **kwargs)


def test_predicate_evaluates_fail_closed():
    predicate = Predicate.from_dict({"field": "r_squared", "op": ">=", "value": 0.9})
    assert predicate.evaluate({"r_squared": 0.95})
    assert not predicate.evaluate({"r_squared": 0.5})
    assert not predicate.evaluate({})
    assert not predicate.evaluate({"r_squared": math.nan})
    assert predicate.to_dict() == {"field": "r_squared", "op": ">=", "value": 0.9}
    with pytest.raises(CalibrationContractError, match="op"):
        Predicate("x", "~", 1.0)
    with pytest.raises(CalibrationContractError, match="finite"):
        Predicate("x", ">", math.inf)
    with pytest.raises(CalibrationContractError, match="unknown fields"):
        Predicate.from_dict({"field": "x", "op": ">", "value": 1, "extra": 2})
    assert predicates_from(None, "x") == ()
    assert len(predicates_from([{"field": "a", "op": ">", "value": 1}, {"field": "b", "op": "<", "value": 2}], "x")) == 2
    with pytest.raises(CalibrationContractError, match="predicate object"):
        predicates_from("nope", "x")


def test_update_spec_requires_bounds_and_positive_deltas():
    spec = UpdateSpec.from_dict({
        "target": "k", "strategy": "inverse", "source": "center",
        "bounds": [1, 10], "max_delta": 2, "parameters": {"numerator": 1000},
    })
    assert spec.bounds == (1.0, 10.0) and spec.parameters == {"numerator": 1000.0}
    assert spec.to_dict()["parameters"] == {"numerator": 1000.0}
    for payload, match in [
        ({"target": "k", "strategy": "s", "source": "c", "bounds": [10, 1], "max_delta": 1}, "low must be"),
        ({"target": "k", "strategy": "s", "source": "c", "bounds": [1, 2], "max_delta": 0}, "positive"),
        ({"target": "k", "strategy": "s", "source": "c", "bounds": [1, 2], "max_delta": 1, "drift_threshold": -1}, "drift"),
        ({"target": "k", "strategy": "s", "source": "c", "bounds": [1, 2], "max_delta": 1, "parameters": {"a": "x"}}, "numeric"),
        ({"target": "k", "strategy": "s", "source": "c", "bounds": [1, 2], "max_delta": 1, "nope": 1}, "unknown fields"),
        ({"target": "", "strategy": "s", "source": "c", "bounds": [1, 2], "max_delta": 1}, "non-empty"),
    ]:
        with pytest.raises(CalibrationContractError, match=match):
            UpdateSpec.from_dict(payload)


def test_procedure_spec_bounds_retry_and_rejects_duplicate_targets():
    spec = ProcedureSpec.from_dict({
        "kind": "scan_fit", "analysis": "rabi", "retry": {"max_attempts": 3},
        "updates": [{"target": "a", "strategy": "direct", "source": "t_pi", "bounds": [0, 1], "max_delta": 1}],
        "accept_when": {"field": "r_squared", "op": ">=", "value": 0.9},
        "synthetic_truth": {"t_pi": 4.2},
    })
    assert spec.max_attempts == 3 and len(spec.accept_when) == 1
    assert spec.to_dict()["retry"] == {"max_attempts": 3}
    with pytest.raises(CalibrationContractError, match="max_attempts"):
        ProcedureSpec("scan_fit", max_attempts=0)
    with pytest.raises(CalibrationContractError, match="identifier"):
        ProcedureSpec("Scan-Fit")
    update = UpdateSpec("a", "direct", "x", (0.0, 1.0), 1.0)
    with pytest.raises(CalibrationContractError, match="duplicate update targets"):
        ProcedureSpec("scan_fit", updates=(update, update))
    with pytest.raises(CalibrationContractError, match="unknown fields"):
        ProcedureSpec.from_dict({"kind": "scan_fit", "bogus": 1})
    with pytest.raises(CalibrationContractError, match="retry"):
        ProcedureSpec.from_dict({"kind": "scan_fit", "retry": {"delay_s": 1}})
    for payload, match in [
        ({"kind": "scan_fit", "run": "abc"}, "run must be a JSON object"),
        ({"kind": "scan_fit", "synthetic_truth": [1]}, "synthetic_truth must be a JSON object"),
        ({"kind": "scan_fit", "updates": "abc"}, "updates must be an array"),
        ({"kind": "scan_fit", "retry": "abc"}, "retry must be an object"),
    ]:
        with pytest.raises(CalibrationContractError, match=match):
            ProcedureSpec.from_dict(payload)
    with pytest.raises(CalibrationContractError, match="parameters must be a JSON object"):
        UpdateSpec.from_dict({"target": "k", "strategy": "s", "source": "c", "bounds": [1, 2],
                              "max_delta": 1, "parameters": "abc"})


def test_skip_if_and_loop_specs():
    skip = SkipIf.from_dict({"node": "state_prep_check", "field": "mean_probability", "op": "<", "value": 0.2})
    assert skip.to_dict()["node"] == "state_prep_check"
    loop = LoopSpec.from_dict({"back_to": "ms_detuning", "max_iterations": 3,
                               "exit_when": {"field": "amplitude", "op": ">=", "value": 0.85}})
    assert loop.exit_when[0].field == "amplitude"
    with pytest.raises(CalibrationContractError, match="exit_when"):
        LoopSpec("ms_detuning", ())
    with pytest.raises(CalibrationContractError, match="max_iterations"):
        LoopSpec.from_dict({"back_to": "a", "exit_when": {"field": "x", "op": ">", "value": 0}, "max_iterations": 99})
    with pytest.raises(CalibrationContractError, match="identifier"):
        SkipIf("Bad Node", Predicate("x", ">", 0))


def test_node_spec_structure_and_legacy_produced_keys():
    from tisl.calibration.graph import CalibrationNode

    legacy = CalibrationNode("raman.t_pi_us", valid_hours=8)
    assert legacy.produced_keys == ("raman.t_pi_us",) and not legacy.is_check_only
    check_only = NodeSpec("state_prep_check", procedure=ProcedureSpec("check"))
    assert check_only.produces == () and check_only.produced_keys == () and check_only.is_check_only
    node = NodeSpec.from_dict({
        "node_id": "rabi_pi_time", "scope": "per_qubit", "produces": ["qubit:{q}.t_pi_us"],
        "depends_on": ["qubit_freq"], "valid_hours": 12,
        "procedure": {"kind": "scan_fit", "analysis": "rabi"},
        "evidence": {"qubit_freq": "note"},
    })
    assert node.scope is Scope.PER_QUBIT and not node.is_check_only
    assert NodeSpec.from_dict(node.to_dict()) == node
    for payload, match in [
        ({"node_id": "Bad"}, "identifier"),
        ({"node_id": "a", "depends_on": ["a"]}, "depend on itself"),
        ({"node_id": "a", "produces": ["k", "k"]}, "duplicate"),
        ({"node_id": "a", "valid_hours": 0}, "positive"),
        ({"node_id": "a", "scope": "per_ion"}, "scope"),
        ({"node_id": "a", "evidence": {"x": 1}}, "evidence"),
        ({"node_id": "a", "evidence": "abc"}, "evidence must be a JSON object"),
        ({"node_id": "a", "depends_on": "abc"}, "depends_on must be an array of strings"),
        ({"node_id": "a", "produces": [1]}, "produces must be an array of strings"),
        ({"node_id": "a", "unknown": 1}, "unknown fields"),
    ]:
        with pytest.raises(CalibrationContractError, match=match):
            NodeSpec.from_dict(payload)
