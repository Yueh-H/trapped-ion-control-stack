"""Central Parameter Manager presents and edits one API-owned snapshot."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QTreeWidgetItem

from tisl.contracts.parameter_workspace import ParameterWorkspace
from tisl.contracts.workspace_keys import WorkspaceSelection as S, WorkspaceValue as V
from tisl.gui.parameter_manager import ParameterManagerTab


@pytest.fixture(scope="module")
def application():
    return QApplication.instance() or QApplication([])


def _find_leaf(
    tab: ParameterManagerTab, root_key: str, labels: tuple[str, ...],
) -> QTreeWidgetItem:
    matches = tab.values_tree.findItems(root_key, Qt.MatchFlag.MatchExactly, 0)
    assert len(matches) == 1
    item = matches[0]
    for label in labels:
        item = next(
            item.child(index)
            for index in range(item.childCount())
            if item.child(index).text(0) == label
        )
    return item


def test_manager_preserves_unknown_values_while_editing_a_registered_scalar(application):
    tab = ParameterManagerTab()
    tab.set_catalog({
        "profiles": [],
        "scans": [],
        "automation_profiles": [],
        "control_optimizers": [{
            "optimizer_id": "rabi",
            "label": "Rabi",
            "parameters": [{
                "parameter_id": "max_iterations", "kind": "int", "default": 10,
                "minimum": 1, "maximum": 100, "unit": "iterations",
            }],
        }],
        "autocalibration_recipes": [],
    })
    snapshot = ParameterWorkspace(
        revision=4,
        selection={S.CONTROL_OPTIMIZER: "rabi", "future.mode": "keep"},
        values={
            V.OPTIMIZATION_PARAMETERS: {"max_iterations": 10},
            "future.payload": {"nested": 7},
        },
    ).to_dict()
    tab.set_snapshot(snapshot)

    item = _find_leaf(tab, V.OPTIMIZATION_PARAMETERS, ("Max iterations",))
    assert item.text(3) == "iterations"
    item.setText(1, "12")
    draft = tab.draft_document()
    assert draft["values"][V.OPTIMIZATION_PARAMETERS]["max_iterations"] == 12
    assert draft["values"]["future.payload"] == {"nested": 7}
    assert draft["selection"]["future.mode"] == "keep"
    assert tab.save.isEnabled()
    tab.close()


def test_manager_rejects_out_of_bounds_and_unknown_workspace_schema(application):
    tab = ParameterManagerTab()
    tab.set_catalog({
        "profiles": [], "scans": [], "automation_profiles": [],
        "control_optimizers": [{
            "optimizer_id": "rabi", "parameters": [{
                "parameter_id": "max_iterations", "kind": "int", "default": 10,
                "minimum": 1, "maximum": 100,
            }],
        }],
        "autocalibration_recipes": [],
    })
    snapshot = ParameterWorkspace(
        revision=1,
        selection={S.CONTROL_OPTIMIZER: "rabi"},
        values={V.OPTIMIZATION_PARAMETERS: {"max_iterations": 10}},
    ).to_dict()
    tab.set_snapshot(snapshot)
    item = _find_leaf(tab, V.OPTIMIZATION_PARAMETERS, ("Max iterations",))
    item.setText(1, "0")
    assert tab.draft_document()["values"][V.OPTIMIZATION_PARAMETERS]["max_iterations"] == 10
    assert tab.status.text().startswith("Rejected")

    unsupported = {**snapshot, "schema_version": "tisl.parameter-workspace/v2"}
    tab.set_snapshot(unsupported)
    assert tab.snapshot is None
    assert tab.values_tree.topLevelItemCount() == 0
    assert not tab.save.isEnabled()
    assert "Unsupported workspace schema" in tab.status.text()
    tab.close()


def test_conflict_keeps_server_snapshot_and_rejected_draft_distinct(application):
    tab = ParameterManagerTab()
    tab.set_catalog({
        "profiles": [], "scans": [], "automation_profiles": [],
        "control_optimizers": [], "autocalibration_recipes": [],
    })
    active = ParameterWorkspace(
        revision=2,
        values={V.SCAN_SHOTS: 50},
        selection={"future.mode": "server"},
    ).to_dict()
    tab.set_conflict_draft(
        active,
        values={V.SCAN_SHOTS: 999},
        selection={"future.mode": "local"},
    )

    assert tab.snapshot == active
    assert tab.snapshot["values"][V.SCAN_SHOTS] == 50
    assert tab.draft_document()["values"][V.SCAN_SHOTS] == 999
    assert tab.draft_document()["selection"]["future.mode"] == "local"
    assert tab.status.text().startswith("Conflict")
    assert tab.save.isEnabled()
    tab.close()
