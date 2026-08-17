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


__all__ = ["FullstackAutomationMixin"]
