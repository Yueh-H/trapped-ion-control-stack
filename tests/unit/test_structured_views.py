"""Structured UI projections keep API payloads intact without raw JSON surfaces."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtWidgets import QApplication, QPlainTextEdit

from tisl.gui.structured_views import (
    AutoCalibrationContractView,
    AutomationContractView,
    EventTimelineView,
    JsonArrayTableEditor,
    SchemaParameterForm,
    StructuredContractView,
)


@pytest.fixture(scope="module")
def application():
    return QApplication.instance() or QApplication([])


def _segments_schema() -> dict:
    return {
        "type": "array",
        "min_items": 1,
        "max_items": 2,
        "sum_field": "duration_us",
        "sum_maximum": 10.0,
        "items": {
            "type": "object",
            "required": ["duration_us", "amplitude"],
            "properties": {
                "duration_us": {"type": "number", "exclusive_minimum": 0.0},
                "amplitude": {"type": "number", "minimum": -1.0, "maximum": 1.0},
            },
        },
    }


def test_contract_view_uses_sections_and_retains_the_source_payload(application):
    payload = {
        "profile_id": "segmented-awg-reference",
        "steps": [{"instance_id": "arm", "arguments": {}}],
        "notes": ["simulated only"],
    }
    view = StructuredContractView()
    view.set_payload(payload)

    assert view.payload == payload
    assert view.section_names == ("Summary", "Steps", "Notes")
    assert "profile_id: segmented-awg-reference" in view.toPlainText()
    assert view.findChildren(QPlainTextEdit) == []


def test_automation_and_autocal_keep_related_snapshots_side_by_side(application):
    automation = AutomationContractView()
    automation.set_profile({"profile_id": "p", "steps": [{"instance_id": "arm"}]})
    automation.set_result({"executed": False, "plan": {"plan_sha256": "abc"}})
    automation.set_result({"executed": True, "status": "complete", "trace": [{"status": "ok"}]})

    assert "profile_id: p" in automation.profile.toPlainText()
    assert "plan.plan_sha256: abc" in automation.plan.toPlainText()
    assert "trace[0].status: ok" in automation.execution.toPlainText()

    autocal = AutoCalibrationContractView("No candidate")
    autocal.set_graph({"nodes": [{"key": "raman.t_pi_us", "stale_reasons": ["missing"]}]})
    autocal.set_candidate({"candidate": {"key": "raman.t_pi_us", "value": 4.2}})
    assert "nodes[0].key: raman.t_pi_us" in autocal.graph.toPlainText()
    assert "candidate.value: 4.2" in autocal.candidate.toPlainText()


def test_nested_json_parameter_is_a_validated_table_not_a_text_editor(application):
    form = SchemaParameterForm()
    form.set_parameters([{
        "name": "segments",
        "kind": "json",
        "required": True,
        "schema": _segments_schema(),
        "default": [{"duration_us": 5.0, "amplitude": 0.25}],
    }])

    editor = form.editors["segments"]
    assert isinstance(editor, JsonArrayTableEditor)
    assert form.values() == {"segments": [{"duration_us": 5.0, "amplitude": 0.25}]}
    assert form.findChildren(QPlainTextEdit) == []

    editor.table.item(0, 1).setText("2")
    with pytest.raises(ValueError, match="must be ≤ 1.0"):
        form.values()


def test_event_timeline_is_structured_but_keeps_a_canonical_export(application):
    timeline = EventTimelineView("No events")
    timeline.append_event("point", {"index": 1, "x": 2.0, "y": 0.75, "shots": 200})

    assert timeline.table.rowCount() == 1
    assert timeline.table.item(0, 1).text() == "point"
    assert timeline.toPlainText().startswith("point: {")
    assert timeline.findChildren(QPlainTextEdit) == []
