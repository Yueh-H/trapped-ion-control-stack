"""Automation planning and AutoCal preview state for Fullstack."""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

from PyQt6.QtWidgets import QMessageBox

from ..contracts.workspace_keys import WorkspaceSelection, WorkspaceValue


class FullstackAutomationMixin:
    """Own automation request identity, plan freshness, and preview projection."""
    def _selected_optimizer(self) -> dict[str, Any] | None:
        return next((item for item in self.optimizers if item["optimizer_id"] == self.optimizer.currentData()), None)

    def _clear_parameter_form(self) -> None:
        while self.parameters_layout.rowCount():
            self.parameters_layout.removeRow(0)
        self.parameter_widgets = {}
        self.unsupported_parameters = []

    def _clear_automation_form(self) -> None:
        self.automation_parameter_form.clear()
        self.automation_parameter_widgets = {}

    def _selected_automation_profile(self) -> dict[str, Any] | None:
        return next(
            (
                item for item in self.automation_profiles
                if item["profile_id"] == self.automation_profile.currentData()
            ),
            None,
        )

    def _automation_nested_schema(
        self, profile: dict[str, Any], parameter_id: str,
    ) -> dict[str, Any] | None:
        """Resolve a JSON parameter schema through its registered block binding."""

        schemas: list[dict[str, Any]] = []
        blocks = {
            str(block.get("block_id")): block
            for block in self.automation_blocks
            if isinstance(block, dict)
        }
        for step in profile.get("steps", []):
            if not isinstance(step, dict):
                continue
            block = blocks.get(str(step.get("block_id")))
            if not isinstance(block, dict):
                continue
            arguments = step.get("arguments", {})
            if not isinstance(arguments, dict):
                continue
            for argument_name, binding in arguments.items():
                if binding != {"$parameter": parameter_id}:
                    continue
                declared = next(
                    (
                        item for item in block.get("parameters", [])
                        if isinstance(item, dict) and item.get("name") == argument_name
                    ),
                    None,
                )
                if isinstance(declared, dict) and isinstance(declared.get("schema"), dict):
                    schemas.append(copy.deepcopy(declared["schema"]))
        if not schemas:
            return None
        canonical = {
            json.dumps(schema, sort_keys=True, separators=(",", ":")) for schema in schemas
        }
        return schemas[0] if len(canonical) == 1 else None

    def _automation_profile_changed(self) -> None:
        profile = self._selected_automation_profile()
        self._invalidate_automation_plan()
        self._clear_automation_form()
        if profile is None:
            self.automation_state.setText("No profile")
            self.execute_automation.setEnabled(False)
            return
        self.automation_description.setText(profile["description"])
        parameters = copy.deepcopy(list(profile.get("parameters", [])))
        for parameter in parameters:
            if parameter.get("kind") == "json" and not isinstance(parameter.get("schema"), dict):
                parameter["schema"] = self._automation_nested_schema(
                    profile, str(parameter.get("parameter_id", ""))
                )
        self.automation_parameter_form.set_parameters(parameters)
        self.automation_parameter_widgets = dict(self.automation_parameter_form.editors)
        unsupported = self.automation_parameter_form.unsupported
        self.automation_state.setText(
            f"{len(profile.get('steps', []))} blocks · {len(profile.get('parameters', []))} parameters"
            if not unsupported else f"Unsupported: {', '.join(unsupported)}"
        )
        self.execute_automation.setEnabled(False)
        self.automation_result.set_profile({
            "profile_id": profile["profile_id"],
            "profile_sha256": profile["sha256"],
            "parameters": profile.get("parameters", []),
            "steps": profile.get("steps", []),
            "notes": profile.get("notes", []),
        })
        self._publish_active_parameters()

    def _automation_body(self) -> dict[str, Any] | None:
        profile = self._selected_automation_profile()
        if profile is None:
            return None
        try:
            values = self._workspace_value(
                WorkspaceValue.AUTOMATION_PARAMETERS,
                self.automation_parameter_form.values(),
            )
        except (TypeError, ValueError) as exc:
            QMessageBox.warning(self, "Invalid automation parameter", str(exc))
            return None
        profile_id = self._workspace_selection(
            WorkspaceSelection.AUTOMATION_PROFILE, profile["profile_id"]
        )
        return self._attach_workspace_identity({
            "profile_id": profile_id,
            "parameters": values,
        })

    def _automation_fingerprint(self, body: dict[str, Any]) -> str:
        raw = json.dumps(
            body, ensure_ascii=False, allow_nan=False,
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _invalidate_automation_plan(self, *_args: object) -> None:
        self._automation_plan_sha256 = None
        self._pending_automation_fingerprint = None
        self._pending_automation_request_id = None
        self._automation_autostart = False
        if hasattr(self, "execute_automation"):
            self.execute_automation.setEnabled(False)
            self.execute_automation.setText("Execute simulated plan · preflight required")

    def _compile_automation(self) -> None:
        if self._parameter_workspace_saving:
            return
        body = self._automation_body()
        if body is not None:
            self._automation_plan_sha256 = None
            fingerprint = self._automation_fingerprint(body)
            self._automation_request_generation += 1
            request_id = self._automation_request_generation
            self._pending_automation_fingerprint = fingerprint
            self._pending_automation_request_id = request_id
            self.execute_automation.setEnabled(False)
            self.automation_state.setText("Preflighting")
            self.compile_automation_requested.emit(body, fingerprint, request_id)

    def _set_automation_executing(self, executing: bool) -> None:
        """Latch the automation action while one execute request is outstanding."""
        self._automation_execute_in_flight = executing
        self.execute_automation.setEnabled(
            not executing and self._automation_plan_sha256 is not None
        )
        self.automation_busy_changed.emit(executing)

    def _execute_automation(self) -> None:
        if self._parameter_workspace_saving or self._automation_execute_in_flight:
            return
        body = self._automation_body()
        if body is not None and self._automation_plan_sha256 is not None:
            body["plan_sha256"] = self._automation_plan_sha256
            self.automation_state.setText("Executing")
            self._set_automation_executing(True)
            self.execute_automation_requested.emit(body)

    def start_automation(self) -> tuple[bool, str]:
        """Run the header START action for Automation: preflight if needed, then execute."""
        if self._parameter_workspace_saving:
            return False, "the parameter workspace is still saving"
        if self._automation_execute_in_flight:
            return False, "an automation plan is already executing"
        if self._selected_automation_profile() is None:
            return False, "select an Automation profile first"
        if self._automation_body() is None:
            return False, "the Automation parameters are incomplete or invalid"
        if self._automation_plan_sha256 is not None:
            self._execute_automation()
            return True, "executing the preflighted plan"
        self._automation_autostart = True
        self._compile_automation()
        return True, "preflighting the plan; execution follows automatically"

    def show_automation_result(
        self,
        result: dict[str, Any],
        *,
        request_fingerprint: str | None = None,
        request_id: int | None = None,
        request_workspace: dict[str, Any] | None = None,
    ) -> None:
        # An execute response settles the in-flight latch even when a later workspace
        # or draft change makes the payload itself unusable.
        if result.get("executed") is not False:
            self._set_automation_executing(False)
        if (
            request_workspace is not None
            and request_workspace != self._workspace_identity()
        ):
            return
        chain_start = False
        if result.get("executed") is False:
            if (
                request_id != self._pending_automation_request_id
                or request_fingerprint != self._pending_automation_fingerprint
            ):
                return
            current = self._automation_body()
            current_fingerprint = (
                None if current is None else self._automation_fingerprint(current)
            )
            if (
                self._pending_automation_fingerprint is None
                or current_fingerprint != request_fingerprint
            ):
                self._invalidate_automation_plan()
                self.automation_state.setText("Stale compile discarded")
                return
            self._automation_plan_sha256 = str(result["plan"]["plan_sha256"])
            self._pending_automation_fingerprint = None
            self._pending_automation_request_id = None
            self.execute_automation.setEnabled(True)
            self.execute_automation.setText("Execute simulated plan")
            chain_start = self._automation_autostart
            self._automation_autostart = False
        self.automation_state.setText(
            "Compiled" if result.get("executed") is False else str(result.get("status", "Complete")).title()
        )
        self.automation_result.set_result(result)
        if chain_start:
            self._execute_automation()

    def show_automation_error(
        self,
        message: str,
        *,
        request_fingerprint: str | None = None,
        request_id: int | None = None,
        request_workspace: dict[str, Any] | None = None,
    ) -> None:
        # Compile errors carry a fingerprint; execute errors do not, and they settle
        # the in-flight latch regardless of which response is still relevant.
        if request_fingerprint is None:
            self._set_automation_executing(False)
        if (
            request_workspace is not None
            and request_workspace != self._workspace_identity()
        ):
            return
        if (
            request_fingerprint is not None
            and (
                request_id != self._pending_automation_request_id
                or request_fingerprint != self._pending_automation_fingerprint
            )
        ):
            return
        self._invalidate_automation_plan()
        self.automation_state.setText("Rejected")
        self.automation_result.setPlainText(f"Automation rejected: {message}")

    def _catalog_recipe_selection(self) -> Any:
        """The workspace-stored recipe when it still exists in the catalog, else the combo's."""
        stored = self._workspace_selection(WorkspaceSelection.AUTOCAL_RECIPE, None)
        if isinstance(stored, str) and self.autocal_recipe.findData(stored) >= 0:
            return stored
        return self.autocal_recipe.currentData()

    def _preview_autocalibration(self) -> None:
        if self._parameter_workspace_saving:
            return
        run_id = str(
            self._workspace_value(
                WorkspaceValue.AUTOCAL_RUN_ID, self.autocal_run_id.text().strip()
            )
        ).strip()
        if not run_id:
            QMessageBox.warning(self, "Run ID required", "Choose a completed server-side run.")
            return
        body = {
            "recipe_id": self._catalog_recipe_selection(),
            "run_id": run_id,
        }
        self.preview_autocalibration_requested.emit(self._attach_workspace_identity(body))

    def start_autocalibration(self) -> tuple[bool, str]:
        """Run the header START action for AutoCal; commit stays server-side fail-closed."""
        if self._parameter_workspace_saving:
            return False, "the parameter workspace is still saving"
        if self.autocal_recipe.currentData() is None:
            return False, "select an AutoCal recipe first"
        stored = self._workspace_selection(WorkspaceSelection.AUTOCAL_RECIPE, None)
        if isinstance(stored, str) and self.autocal_recipe.findData(stored) < 0:
            return False, (
                f"the saved Parameter Workspace selects recipe {stored!r}, which is no longer in the "
                "catalog; pick a current recipe and save the workspace selection"
            )
        run_id = str(
            self._workspace_value(
                WorkspaceValue.AUTOCAL_RUN_ID, self.autocal_run_id.text().strip()
            )
        ).strip()
        if not run_id:
            return False, "enter the id of a completed run"
        self._preview_autocalibration()
        return (
            True,
            "previewing the AutoCal candidate; committing calibration stays disabled",
        )

    def show_autocalibration_result(
        self,
        result: dict[str, Any],
        *,
        request_workspace: dict[str, Any] | None = None,
    ) -> None:
        if (
            request_workspace is not None
            and request_workspace != self._workspace_identity()
        ):
            return
        self.autocal_result.set_candidate(result)

    def show_autocalibration_error(
        self,
        message: str,
        *,
        request_workspace: dict[str, Any] | None = None,
    ) -> None:
        if (
            request_workspace is not None
            and request_workspace != self._workspace_identity()
        ):
            return
        self.autocal_result.setPlainText(f"AutoCalibration rejected: {message}")

    # ------------------------------------------ graph status / maintain plan / values
    #
    # These three surfaces are read-only queries against the declarative graph and the
    # calibration store.  Each kind keeps a monotonic request id so a late response
    # for an older view/scope cannot replace the newer one.

    def _init_autocal_read_state(self) -> None:
        self._autocal_request_ids: dict[str, int] = {"status": 0, "plan": 0, "values": 0}
        # The payload each in-flight read was built from; a response is applied only when
        # the selectors still build the same payload (see _autocal_read_is_current).
        self._autocal_requests: dict[str, dict[str, Any] | None] = {}
        self._autocal_status_focus = True

    def _autocal_scope_kind_changed(self) -> None:
        kind = self.autocal_scope_kind.currentData()
        self.autocal_qubit.setEnabled(kind == "qubit")
        self.autocal_pair_first.setEnabled(kind == "pair")
        self.autocal_pair_second.setEnabled(kind == "pair")

    def _autocal_scope_arguments(self) -> dict[str, Any]:
        kind = self.autocal_scope_kind.currentData()
        if kind == "qubit":
            return {"qubit": int(self.autocal_qubit.value())}
        if kind == "pair":
            return {
                "pair": [
                    int(self.autocal_pair_first.value()),
                    int(self.autocal_pair_second.value()),
                ],
            }
        return {}

    def _next_autocal_request(self, kind: str, payload: dict[str, Any] | None) -> int:
        self._autocal_request_ids[kind] += 1
        self._autocal_requests[kind] = payload
        return self._autocal_request_ids[kind]

    def _autocal_response_is_current(self, kind: str, request_id: int) -> bool:
        return request_id == self._autocal_request_ids[kind]


    def set_autocalibration_targets(self, nodes: list[dict[str, Any]]) -> None:
        """Offer every graph node as a status/plan target; keep the current pick if it survives."""

        current = self.autocal_target.currentData()
        self.autocal_target.blockSignals(True)
        self.autocal_target.clear()
        self.autocal_target.addItem("Whole graph (status only)", None)
        for node in nodes:
            if not isinstance(node, dict) or not isinstance(node.get("node_id"), str):
                continue
            node_id = str(node["node_id"])
            scope = node.get("scope")
            label = f"{node_id} · {scope}" if isinstance(scope, str) else node_id
            self.autocal_target.addItem(label, node_id)
        index = self.autocal_target.findData(current) if isinstance(current, str) else 0
        self.autocal_target.setCurrentIndex(max(index, 0))
        self.autocal_target.blockSignals(False)

    def _autocal_status_query(self) -> dict[str, Any]:
        query: dict[str, Any] = {
            "view": str(self.autocal_view.currentData()),
            **self._autocal_scope_arguments(),
        }
        target = self.autocal_target.currentData()
        if isinstance(target, str):
            query["target"] = target
        return query

    def _autocal_plan_body(self) -> dict[str, Any] | None:
        target = self.autocal_target.currentData()
        if not isinstance(target, str):
            return None
        return {
            "target": target,
            "view": str(self.autocal_view.currentData()),
            "force": bool(self.autocal_force.isChecked()),
            **self._autocal_scope_arguments(),
        }

    def _autocal_values_query(self) -> dict[str, Any] | None:
        key = self.autocal_value_key.currentText().strip()
        if not key:
            return None
        return {
            "key": key,
            "view": str(self.autocal_view.currentData()),
            "history": bool(self.autocal_value_history.isChecked()),
            "limit": int(self.autocal_value_limit.value()),
        }

    def _request_autocalibration_status(self, *, focus: bool = True) -> None:
        query = self._autocal_status_query()
        request_id = self._next_autocal_request("status", query)
        # Only the newest request's response is applied, so this flag belongs to it.
        self._autocal_status_focus = focus
        self.autocal_status_summary.setText("Evaluating status…")
        self.autocalibration_read_requested.emit("status", query, request_id)

    def _derive_autocalibration_plan(self) -> None:
        body = self._autocal_plan_body()
        if body is None:
            # A local rejection also supersedes any plan still in flight, so an older
            # response cannot replace this message with a plan for a different target.
            self._next_autocal_request("plan", None)
            self.autocal_result.plan.setPlainText(
                "Choose a target node to derive a maintain plan; the whole-graph "
                "selection only reports status."
            )
            self.autocal_result.tabs.setCurrentWidget(self.autocal_result.plan)
            return
        request_id = self._next_autocal_request("plan", body)
        self.autocalibration_read_requested.emit("plan", body, request_id)

    def _load_autocalibration_values(self) -> None:
        query = self._autocal_values_query()
        if query is None:
            self._next_autocal_request("values", None)  # supersede any in-flight values read
            self.autocal_result.values.setPlainText(
                "Enter a scoped calibration key (refresh status to list the graph's keys)."
            )
            self.autocal_result.tabs.setCurrentWidget(self.autocal_result.values)
            return
        request_id = self._next_autocal_request("values", query)
        self.autocalibration_read_requested.emit("values", query, request_id)

    @staticmethod
    def _autocal_values_note(payload: dict[str, Any]) -> str:
        """Say how many records came back and whether the page limit may hide older ones."""

        records = payload.get("records")
        count = len(records) if isinstance(records, list) else 0
        limit = payload.get("limit")
        if not payload.get("history"):
            return f"{count} current record(s)"
        text = f"{count} history record(s), newest first"
        if isinstance(limit, int) and count >= limit:
            text += f" · limit {limit} reached: older records may exist; raise the limit to see them"
        return text

    @staticmethod
    def _autocal_status_summary_text(payload: dict[str, Any]) -> str:
        counts = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
        parts = [f"{payload.get('view', '?')} view"]
        graph_id, sha = payload.get("graph_id"), payload.get("graph_sha256")
        if isinstance(graph_id, str) and isinstance(sha, str):
            parts.append(f"graph {graph_id}@{sha[:12]}")
        scope = payload.get("scope") if isinstance(payload.get("scope"), dict) else {}
        if scope.get("qubit") is not None:
            parts.append(f"qubit {scope['qubit']}")
        elif isinstance(scope.get("pair"), list):
            parts.append("pair " + ",".join(str(item) for item in scope["pair"]))
        else:
            parts.append("whole graph")
        if isinstance(scope.get("target"), str):
            parts.append(f"target {scope['target']}")
        for state in ("fresh", "stale", "unverified", "check_only"):
            parts.append(f"{state.replace('_', '-')} {counts.get(state, 0)}")
        skipped = payload.get("skipped_pair_nodes")
        if isinstance(skipped, list) and skipped:
            parts.append(f"{len(skipped)} pair node(s) skipped")
        store = payload.get("store") if isinstance(payload.get("store"), dict) else {}
        parts.append(
            "persistent store" if store.get("persistent") else "in-memory store (not persistent)"
        )
        return " · ".join(parts)

    def _refresh_autocal_value_keys(self, payload: dict[str, Any]) -> None:
        keys: list[str] = []
        for instance in payload.get("instances", []):
            if not isinstance(instance, dict):
                continue
            for key in instance.get("keys", []):
                if isinstance(key, str) and key not in keys:
                    keys.append(key)
        current = self.autocal_value_key.currentText()
        self.autocal_value_key.blockSignals(True)
        self.autocal_value_key.clear()
        self.autocal_value_key.addItems(keys)
        self.autocal_value_key.setCurrentText(current if current else (keys[0] if keys else ""))
        self.autocal_value_key.blockSignals(False)

    STATUS_SELECTORS_CHANGED = (
        "Selectors changed while status was being evaluated; refresh status."
    )
    PLAN_SELECTORS_CHANGED = (
        "Selectors changed while the maintain plan was being derived; derive it again."
    )
    VALUES_SELECTORS_CHANGED = (
        "Inputs changed while values were loading; load them again."
    )

    def _autocal_status_selectors_changed(self) -> None:
        """Invalidate a displayed status as soon as its query selectors diverge."""

        requested = self._autocal_requests.get("status")
        if requested is None or requested == self._autocal_status_query():
            return

        self.autocal_status_summary.setText(self.STATUS_SELECTORS_CHANGED)
        self.autocal_result.status.setPlainText(self.STATUS_SELECTORS_CHANGED)

        # Status responses populate this combo with scoped keys.  Do not leave those
        # derived choices under a different scope/target.  Preserve only genuinely
        # free-typed text, which was never part of the server-projected key list.
        current = self.autocal_value_key.currentText()
        projected = {
            self.autocal_value_key.itemText(index)
            for index in range(self.autocal_value_key.count())
        }
        typed = current if current and current not in projected else ""
        self.autocal_value_key.blockSignals(True)
        self.autocal_value_key.clear()
        self.autocal_value_key.setCurrentText(typed)
        self.autocal_value_key.blockSignals(False)

    # Each response is applied only when it is the newest read of its kind *and* the
    # selectors still build the payload it was requested with: a newer request supersedes
    # by id, an edited selector supersedes by payload (editing it back re-validates), and
    # a superseded-by-payload response leaves a hint instead of data under wrong inputs.

    def _autocal_status_settled(self, request_id: int) -> bool:

        if not self._autocal_response_is_current("status", request_id):
            return False
        if self._autocal_requests.get("status") != self._autocal_status_query():
            self.autocal_status_summary.setText(self.STATUS_SELECTORS_CHANGED)
            return False
        return True

    def show_autocalibration_status(
        self, payload: dict[str, Any], *, request_id: int,
    ) -> None:
        if not self._autocal_status_settled(request_id):
            return
        self.autocal_result.set_status(payload, focus=self._autocal_status_focus)
        self.autocal_status_summary.setText(self._autocal_status_summary_text(payload))
        self._refresh_autocal_value_keys(payload)

    def show_autocalibration_status_error(
        self, message: str, *, request_id: int,
    ) -> None:
        if not self._autocal_status_settled(request_id):
            return
        self.autocal_status_summary.setText(f"Status unavailable: {message}")
        self.autocal_result.status.setPlainText(f"Status rejected: {message}")
        if self._autocal_status_focus:  # the best-effort catalog read never steals focus
            self.autocal_result.tabs.setCurrentWidget(self.autocal_result.status)

    def _autocal_plan_settled(self, request_id: int) -> bool:
        if not self._autocal_response_is_current("plan", request_id):
            return False
        if self._autocal_requests.get("plan") != self._autocal_plan_body():
            self.autocal_result.plan.setPlainText(self.PLAN_SELECTORS_CHANGED)
            return False
        return True

    def show_autocalibration_plan(
        self, payload: dict[str, Any], *, request_id: int,
    ) -> None:
        if not self._autocal_plan_settled(request_id):
            return
        self.autocal_result.set_plan(payload)

    def show_autocalibration_plan_error(
        self, message: str, *, request_id: int,
    ) -> None:
        if not self._autocal_plan_settled(request_id):
            return
        self.autocal_result.plan.setPlainText(f"Maintain plan rejected: {message}")
        self.autocal_result.tabs.setCurrentWidget(self.autocal_result.plan)

    def _autocal_values_settled(self, request_id: int) -> bool:
        if not self._autocal_response_is_current("values", request_id):
            return False
        if self._autocal_requests.get("values") != self._autocal_values_query():
            self.autocal_values_note.setText("")
            self.autocal_result.values.setPlainText(self.VALUES_SELECTORS_CHANGED)
            return False
        return True

    def show_autocalibration_values(
        self, payload: dict[str, Any], *, request_id: int,
    ) -> None:
        if not self._autocal_values_settled(request_id):
            return
        self.autocal_result.set_values(payload)
        self.autocal_values_note.setText(self._autocal_values_note(payload))

    def show_autocalibration_values_error(
        self, message: str, *, request_id: int,
    ) -> None:
        if not self._autocal_values_settled(request_id):
            return
        self.autocal_values_note.setText("")
        self.autocal_result.values.setPlainText(f"Value query rejected: {message}")
        self.autocal_result.tabs.setCurrentWidget(self.autocal_result.values)


__all__ = ["FullstackAutomationMixin"]
