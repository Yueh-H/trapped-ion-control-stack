"""Automation, compiler, optimization, scan, and calibration HTTP routes."""

from __future__ import annotations

import time
from typing import Any

from ..contracts.automation import AutomationPlan, AutomationProfile
from ..contracts.device import DeviceProfile
from ..contracts.workspace_keys import WorkspaceSelection, WorkspaceValue
from ..optimization import OptimizationPass
from .http_runtime import _ClientError
from .http_workspace_routes import WorkspaceRoutes


class ComputeRoutes(WorkspaceRoutes):
    """Pure-compute and bounded automation route family."""

    devices: Any
    manager: Any

    def _h_automation_blocks(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        from ..automation import block_catalog

        self._json(200, block_catalog(self.devices))

    def _h_automation_profiles(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        from ..automation.profile_store import available

        self._json(200, [
            profile.to_dict() for _, profile in sorted(available().items())
        ])

    def _h_automation_profile(self, params: dict[str, str], _payload: dict[str, Any]) -> None:
        from ..automation.profile_store import ProfileStoreError, load

        try:
            profile = load(params["profile_id"])
        except ProfileStoreError as exc:
            raise _ClientError(str(exc), 404) from exc
        self._json(200, profile.to_dict())

    def _automation_plan(self, payload: dict[str, Any]) -> tuple[AutomationProfile, AutomationPlan]:
        from ..automation import AutomationEngine, AutomationError
        from ..automation.profile_store import ProfileStoreError, load

        if not isinstance(payload, dict):
            raise _ClientError("request body must be a JSON object")
        workspace = self._validate_parameter_workspace_reference(payload)
        self._bind_workspace_selection(
            workspace,
            payload,
            workspace_key=WorkspaceSelection.AUTOMATION_PROFILE,
            payload_field="profile_id",
        )
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.AUTOMATION_PARAMETERS,
            payload_field="parameters",
        )
        profile_id = payload.get("profile_id")
        parameters = payload.get("parameters", {})
        if not isinstance(profile_id, str) or not profile_id:
            raise _ClientError("field 'profile_id' is required")
        if not isinstance(parameters, dict):
            raise _ClientError("field 'parameters' must be a JSON object")
        try:
            profile = load(profile_id)
            return profile, AutomationEngine(self.devices).compile(profile, parameters)
        except ProfileStoreError as exc:
            raise _ClientError(str(exc), 404) from exc
        except AutomationError as exc:
            raise _ClientError(str(exc)) from exc

    def _h_compile_automation_plan(self, _params: dict[str, str], payload: dict[str, Any]) -> None:
        profile, plan = self._automation_plan(payload)
        self._json(200, {
            "profile": profile.to_dict(),
            "plan": plan.to_dict(),
            "executed": False,
        })

    def _h_execute_automation_plan(self, _params: dict[str, str], payload: dict[str, Any]) -> None:
        from ..automation import AutomationEngine, AutomationError

        dry_run = payload.get("dry_run", False)
        if type(dry_run) is not bool:
            raise _ClientError("field 'dry_run' must be bool")
        expected_hash = payload.get("plan_sha256")
        if not isinstance(expected_hash, str) or len(expected_hash) != 64:
            raise _ClientError(
                "field 'plan_sha256' is required; compile the exact profile and parameters first"
            )
        _profile, plan = self._automation_plan(payload)
        if plan.sha256() != expected_hash:
            raise _ClientError(
                "automation plan is stale: the profile or parameters changed after preflight; "
                "compile again before execution",
                409,
            )
        try:
            result = AutomationEngine(self.devices).execute(plan, dry_run=dry_run)
        except AutomationError as exc:
            raise _ClientError(str(exc)) from exc
        self._json(200, result.to_dict())

    def _h_compile_program(self, _params: dict[str, str], payload: dict[str, Any]) -> None:
        from ..compiler import profile_store
        from ..compiler.describe import describe_program

        workspace = self._validate_parameter_workspace_reference(payload)
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.DEVICE_PROFILE,
            payload_field="profile",
        )
        qasm = payload.get("qasm")
        if not isinstance(qasm, str) or not qasm.strip():
            raise _ClientError("field 'qasm' is required")
        spec = payload.get("profile", "magic")
        try:
            profile = (profile_store.load(spec) if isinstance(spec, str)
                       else DeviceProfile.from_dict(spec))
            self._json(200, describe_program(qasm, profile,
                                             overrides=payload.get("overrides") or {}))
        except Exception as exc:  # noqa: BLE001 —— 編譯錯誤是使用者的輸入問題
            raise _ClientError(str(exc)) from exc

    def _h_blocks(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        from ..compiler.blocks import catalog

        self._json(200, catalog())

    def _h_compile_sequence(self, _params: dict[str, str], payload: dict[str, Any]) -> None:
        from ..compiler import profile_store
        from ..compiler.sequence import describe_sequence
        from ..contracts import SequenceConfig

        workspace = self._validate_parameter_workspace_reference(payload)
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.DEVICE_PROFILE,
            payload_field="profile",
        )
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.SEQUENCE_DOCUMENT,
            payload_field="sequence",
            normalize=lambda value: (
                {key: item for key, item in value.items() if key != "qasm"}
                if isinstance(value, dict)
                else value
            ),
        )
        sequence = payload.get("sequence")
        if not isinstance(sequence, dict):
            raise _ClientError("field 'sequence' is required and must be a JSON object")
        spec = payload.get("profile", "magic-reference")
        try:
            profile = (profile_store.load(spec) if isinstance(spec, str)
                       else DeviceProfile.from_dict(spec))
            config = SequenceConfig.from_dict(sequence)
            self._json(200, describe_sequence(
                config, profile, overrides=payload.get("overrides") or {}
            ))
        except Exception as exc:  # noqa: BLE001 - sequence errors are client input
            raise _ClientError(str(exc)) from exc

    def _h_optimize_program(self, _params: dict[str, str], payload: dict[str, Any]) -> None:
        from ..compiler import profile_store
        from ..optimization import (
            DEFAULT_PASSES,
            DEFAULT_SEED,
            OptimizationError,
            compile_optimize_simulate,
        )

        if not isinstance(payload, dict):
            raise _ClientError("request body must be a JSON object")
        workspace = self._validate_parameter_workspace_reference(payload)
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.DEVICE_PROFILE,
            payload_field="profile",
        )
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.PROGRAM_PASSES,
            payload_field="passes",
        )
        qasm = payload.get("qasm")
        if not isinstance(qasm, str) or not qasm.strip():
            raise _ClientError("field 'qasm' is required")
        pass_ids = payload.get("passes")
        if pass_ids is not None and (
            not isinstance(pass_ids, list) or not all(isinstance(item, str) for item in pass_ids)
        ):
            raise _ClientError("field 'passes' must be a JSON array of pass ids")
        available: dict[str, OptimizationPass] = {
            candidate.pass_id: candidate for candidate in DEFAULT_PASSES
        }
        unknown = sorted(set(pass_ids or ()) - set(available))
        if unknown:
            raise _ClientError(
                f"unknown optimization passes {unknown}; available={sorted(available)}"
            )
        selected: tuple[OptimizationPass, ...] | None = (
            None if pass_ids is None else tuple(available[item] for item in pass_ids)
        )
        spec = payload.get("profile", "magic-reference")
        try:
            profile = (profile_store.load(spec) if isinstance(spec, str)
                       else DeviceProfile.from_dict(spec))
            result = compile_optimize_simulate(
                qasm, profile, seed=payload.get("seed", DEFAULT_SEED), passes=selected
            )
        except (OptimizationError, profile_store.ProfileStoreError, ValueError, TypeError) as exc:
            raise _ClientError(str(exc)) from exc
        self._json(200, result.to_dict())

    def _h_control_optimizers(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        from ..optimization import control_optimizer_catalog

        self._json(200, control_optimizer_catalog())

    def _h_optimize_control(self, _params: dict[str, str], payload: dict[str, Any]) -> None:
        from ..compiler import profile_store
        from ..optimization import ControlOptimizationError, optimize_control

        if not isinstance(payload, dict):
            raise _ClientError("request body must be a JSON object")
        workspace = self._validate_parameter_workspace_reference(payload)
        self._bind_workspace_selection(
            workspace,
            payload,
            workspace_key=WorkspaceSelection.CONTROL_OPTIMIZER,
            payload_field="optimizer_id",
        )
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.DEVICE_PROFILE,
            payload_field="profile",
        )
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.OPTIMIZATION_PARAMETERS,
            payload_field="parameters",
        )
        optimizer_id = payload.get("optimizer_id")
        if not isinstance(optimizer_id, str) or not optimizer_id:
            raise _ClientError("field 'optimizer_id' is required")
        parameters = payload.get("parameters", {})
        if not isinstance(parameters, dict):
            raise _ClientError("field 'parameters' must be a JSON object")
        spec = payload.get("profile", "magic-reference")
        try:
            profile = (profile_store.load(spec) if isinstance(spec, str)
                       else DeviceProfile.from_dict(spec))
            result = optimize_control(optimizer_id, profile, parameters)
        except (
            ControlOptimizationError,
            profile_store.ProfileStoreError,
            ValueError,
            TypeError,
        ) as exc:
            raise _ClientError(str(exc)) from exc
        self._json(200, result.to_dict())

    def _h_scans(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        from .. import scan_store

        self._json(200, [scan for _, scan in sorted(scan_store.available().items())])

    def _h_scan(self, params: dict[str, str], _payload: dict[str, Any]) -> None:
        from .. import scan_store

        try:
            self._json(200, scan_store.load(params["scan_id"]))
        except scan_store.ScanStoreError as exc:
            raise _ClientError(str(exc), 404) from exc

    def _h_autocalibration_recipes(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        from ..calibration.autocal import recipe_catalog

        self._json(200, [recipe.to_dict() for recipe in recipe_catalog()])

    def _h_autocalibration_graph(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        from ..calibration.autocal import DEFAULT_GRAPH

        self._json(200, DEFAULT_GRAPH.to_dict({}, now_h=time.monotonic() / 3600.0))

    def _h_preview_autocalibration(self, _params: dict[str, str], payload: dict[str, Any]) -> None:
        from ..calibration.autocal import AutoCalibrationError, preview

        workspace = self._validate_parameter_workspace_reference(payload)
        self._bind_workspace_selection(
            workspace,
            payload,
            workspace_key=WorkspaceSelection.AUTOCAL_RECIPE,
            payload_field="recipe_id",
        )
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.AUTOCAL_RUN_ID,
            payload_field="run_id",
        )
        recipe_id = payload.get("recipe_id")
        run_id = payload.get("run_id")
        if not isinstance(recipe_id, str) or not recipe_id:
            raise _ClientError("field 'recipe_id' is required")
        if not isinstance(run_id, str) or not run_id:
            raise _ClientError("field 'run_id' is required")
        handle = self.manager.get(run_id)
        if handle is None:
            raise _ClientError("unknown run", 404)
        if handle.result is None:
            raise _ClientError("run has not produced a completed result", 409)
        try:
            candidate = preview(
                recipe_id,
                handle.result.fit,
                run_id=run_id,
                content_hash=handle.result.evidence.content_sha256(),
            )
        except AutoCalibrationError as exc:
            raise _ClientError(str(exc)) from exc
        self._json(200, candidate.to_dict())

    def _h_commit_autocalibration(
        self, _params: dict[str, str], _payload: dict[str, Any],
    ) -> None:
        raise _ClientError(
            "calibration writeback is disabled: this service has no trusted-real "
            "measurement provider, and request payloads cannot grant that authority",
            409,
        )



__all__ = ["ComputeRoutes"]
