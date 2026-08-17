"""Graph topology, scope instantiation and the legacy base-key freshness view."""

import pytest

from tisl.calibration.graph import (
    CalibrationGraph,
    CalibrationGraphError,
    CalibrationState,
    NodeInstance,
)
from tisl.contracts import NodeSpec, Scope


def _node(node_id, *deps, scope=Scope.GLOBAL, produces=(), valid_hours=8.0):
    return NodeSpec(node_id, tuple(deps), valid_hours, scope, tuple(produces))


def _reference_like():
    return CalibrationGraph((
        _node("detection", produces=("block:detection.freq_mhz",)),
        _node("qubit_freq", "detection", scope=Scope.PER_QUBIT, produces=("block:gate_operation.detuning_mhz",)),
        _node("rabi", "qubit_freq", scope=Scope.PER_QUBIT, produces=("qubit:{q}.t_pi_us",)),
        _node("sideband", "rabi", scope=Scope.PER_PAIR, produces=("global.motional_mode_khz",)),
        _node("gate_time", "sideband", scope=Scope.PER_PAIR, produces=("global.xx_gate_us",)),
    ))


def test_topological_order_follows_dependencies_then_declaration_order():
    graph = CalibrationGraph((_node("b", "a"), _node("a"), _node("c", "a")))
    assert graph.topological_order == ("a", "b", "c")
    assert graph.ancestors("c") == ("a",)
    assert graph.closure(("c", "b")) == ("a", "c", "b")


@pytest.mark.parametrize(("nodes", "match"), [
    ((_node("a"), _node("a")), "duplicate node id"),
    ((_node("a", "ghost"),), "unknown dependencies"),
    ((_node("g", "q"), _node("q", scope=Scope.PER_QUBIT)), "scope monotonicity"),
    ((_node("a", "b"), _node("b", "c"), _node("c", "a")), "cycle detected at a: a -> b -> c -> a"),
])
def test_invalid_graphs_are_rejected(nodes, match):
    with pytest.raises(CalibrationGraphError, match=match):
        CalibrationGraph(nodes)


def test_pair_target_expands_per_qubit_dependencies_into_both_members():
    graph = _reference_like()
    inst = graph.instantiate(("gate_time",), pair=(5, 2))
    assert [i.instance_id for i in inst.instances] == [
        "detection", "qubit_freq[q2]", "qubit_freq[q5]", "rabi[q2]", "rabi[q5]",
        "sideband[q2_q5]", "gate_time[q2_q5]",
    ]
    assert inst.dependencies["sideband[q2_q5]"] == ("rabi[q2]", "rabi[q5]")
    assert inst.dependencies["rabi[q2]"] == ("qubit_freq[q2]",)
    assert inst.dependencies["qubit_freq[q2]"] == ("detection",)
    assert inst.by_id("rabi[q5]").scoped_keys() == ("qubit:5.t_pi_us",)
    assert inst.by_id("qubit_freq[q5]").scoped_keys() == ("block:gate_operation.detuning_mhz.q5",)
    assert inst.by_id("gate_time[q2_q5]").scoped_keys() == ("global.xx_gate_us.q2_q5",)


def test_qubit_target_rejects_pair_nodes_and_no_target_uses_base_keys():
    graph = _reference_like()
    with pytest.raises(CalibrationGraphError, match="cannot be instantiated for a single qubit"):
        graph.instantiate(("gate_time",), qubit=1)
    only_single = graph.instantiate(("rabi",), qubit=1)
    assert [i.instance_id for i in only_single.instances] == ["detection", "qubit_freq[q1]", "rabi[q1]"]
    base = graph.instantiate()
    assert [i.instance_id for i in base.instances] == list(graph.topological_order)
    assert base.by_id("gate_time").scoped_keys() == ("global.xx_gate_us",)
    with pytest.raises(CalibrationGraphError, match="not both"):
        graph.instantiate(qubit=0, pair=(0, 1))
    with pytest.raises(CalibrationGraphError, match="must differ"):
        graph.instantiate(pair=(3, 3))
    with pytest.raises(KeyError):
        base.by_id("nope")
    with pytest.raises(CalibrationGraphError, match="not both"):
        NodeInstance(graph.nodes["rabi"], qubit=0, pair=(0, 1))


def test_legacy_base_key_view_keeps_its_shape_and_adds_declarative_fields():
    graph = CalibrationGraph((_node("laser"), _node("rabi", "laser", valid_hours=4)))
    states = {"laser": CalibrationState("h1", 0.0), "rabi": CalibrationState("h2", 0.0, (("laser", "h1"),))}
    payload = graph.to_dict(states, now_h=1.0)
    assert payload["schema_version"] == "tisl.calibration-graph/v1"
    first = payload["nodes"][0]
    assert {"key", "dependencies", "ttl_hours", "stale_reasons", "node_id", "scope", "produces", "title"} <= set(first)
    assert payload["recalibration_plan"] == []
    assert graph.stale_reasons("rabi", states, now_h=5.0) == ("ttl_expired",)
    without_ttl = CalibrationGraph((NodeSpec("free"),))
    assert without_ttl.stale_reasons("free", {"free": CalibrationState("h", 0.0)}, now_h=1e6) == ()
    with pytest.raises(CalibrationGraphError, match="unknown calibration node"):
        graph.stale_reasons("ghost", states, now_h=1.0)
