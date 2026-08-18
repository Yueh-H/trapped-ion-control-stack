"""Automation, compiler, optimization, scan, and calibration HTTP routes."""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import parse_qs, urlparse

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
        from ..calibration.autocal import REFERENCE_GRAPH

        # Legacy dependency-preview shape (nodes[].key / dependencies / ttl_hours /
        # stale_reasons, recalibration_plan) served from the bundled declarative graph;
        # per-value freshness lives on GET /autocalibration/status.  Wall clock (D10).
        payload = REFERENCE_GRAPH.graph.to_dict({}, now_h=time.time() / 3600.0)
        payload["graph_id"] = REFERENCE_GRAPH.graph_id
        payload["graph_sha256"] = REFERENCE_GRAPH.sha256
        payload["profile_id"] = REFERENCE_GRAPH.profile_id
        self._json(200, payload)

    # --- declarative graph status / values (P2) --------------------------------------

    def _autocal_query(self) -> dict[str, str]:
        raw = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        return {key: values[-1] for key, values in raw.items()}

    def _autocal_scope(self, query: dict[str, str]) -> tuple[int | None, tuple[int, int] | None]:
        qubit_raw, pair_raw = query.get("qubit"), query.get("pair")
        if qubit_raw is not None and pair_raw is not None:
            raise _ClientError("pass qubit or pair, not both")
        try:
            qubit = None if qubit_raw is None else int(qubit_raw)
            pair = None
            if pair_raw is not None:
                first, second = pair_raw.split(",")
                pair = (int(first), int(second))
        except ValueError as exc:
            raise _ClientError("qubit must be an integer and pair must be 'i,j'") from exc
        if qubit is not None and qubit < 0:
            raise _ClientError("qubit must be non-negative")
        if pair is not None and (pair[0] < 0 or pair[1] < 0 or pair[0] == pair[1]):
            raise _ClientError("pair members must be distinct non-negative integers")
        return qubit, pair

    def _h_autocalibration_status(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        from ..calibration import dag, staleness
        from ..calibration.graph import CalibrationGraphError
        from ..contracts import View

        query = self._autocal_query()
        unknown = sorted(set(query) - {"view", "qubit", "pair", "target", "graph"})
        if unknown:
            raise _ClientError(f"unknown query parameters {unknown}")
        try:
            view = View(query.get("view", View.STAGED.value))
        except ValueError as exc:
            raise _ClientError("view must be 'staged' or 'baseline'") from exc
        qubit, pair = self._autocal_scope(query)
        try:
            loaded = dag.load(query.get("graph", dag.DEFAULT_GRAPH_ID))
        except dag.GraphValidationError as exc:
            raise _ClientError(str(exc), 404) from exc
        target = query.get("target")
        skipped_pair_nodes: list[str] = []
        try:
            if target is not None:
                node_ids: tuple[str, ...] | None = (target,)
            elif qubit is not None:
                # A single-qubit view of the whole graph: pair nodes cannot be
                # instantiated for one qubit, so they are reported as skipped.
                skipped_pair_nodes = [
                    node_id for node_id in loaded.graph.topological_order
                    if loaded.graph.nodes[node_id].scope.value == "per_pair"
                ]
                node_ids = tuple(
                    node_id for node_id in loaded.graph.topological_order
                    if node_id not in skipped_pair_nodes
                )
            else:
                node_ids = None
            instantiated = loaded.graph.instantiate(node_ids, qubit=qubit, pair=pair)
        except CalibrationGraphError as exc:
            raise _ClientError(str(exc), 404 if target and target not in loaded.graph.nodes else 400) from exc
        repository = self.calibration_repository
        now = time.time()
        statuses = staleness.evaluate(instantiated, repository, view=view, now=now)
        self._json(200, {
            "schema_version": "tisl.autocal-status/v1",
            "graph_id": loaded.graph_id,
            "graph_sha256": loaded.sha256,
            "view": view.value,
            "now": now,
            "store": {"persistent": bool(getattr(repository, "persistent", False))},
            "scope": {"qubit": qubit, "pair": None if pair is None else list(pair), "target": target},
            "skipped_pair_nodes": skipped_pair_nodes,
            "summary": staleness.summarize(statuses),
            "instances": [statuses[i.instance_id].to_dict() for i in instantiated.instances],
            "does_not_prove": [
                "the true value of any physical calibration parameter",
                "that a staged value is safe to promote to the calibration baseline",
            ],
        })

    def _h_plan_autocalibration(self, _params: dict[str, str], payload: dict[str, Any]) -> None:
        """Derive a maintain plan (no side effects: nothing is submitted or staged)."""
        from ..calibration import dag, planner
        from ..contracts import MaintainBudget, View

        unknown = sorted(set(payload) - {"target", "qubit", "pair", "view", "graph", "force", "budget_runs"})
        if unknown:
            raise _ClientError(f"unknown fields {unknown}")
        target = payload.get("target")
        if not isinstance(target, str) or not target:
            raise _ClientError("field 'target' is required")
        qubit = payload.get("qubit")
        pair = payload.get("pair")
        if qubit is not None and (isinstance(qubit, bool) or not isinstance(qubit, int) or qubit < 0):
            raise _ClientError("qubit must be a non-negative integer")
        if pair is not None:
            if (not isinstance(pair, list) or len(pair) != 2
                    or any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in pair) or pair[0] == pair[1]):
                raise _ClientError("pair must be [i, j] with distinct non-negative integers")
            pair = (int(pair[0]), int(pair[1]))
        if qubit is not None and pair is not None:
            raise _ClientError("pass qubit or pair, not both")
        try:
            view = View(payload.get("view", View.STAGED.value))
        except ValueError as exc:
            raise _ClientError("view must be 'staged' or 'baseline'") from exc
        force = payload.get("force", False)
        if not isinstance(force, bool):
            raise _ClientError("force must be a boolean")
        budget = None
        budget_runs = payload.get("budget_runs")
        if budget_runs is not None:
            if isinstance(budget_runs, bool) or not isinstance(budget_runs, int) or budget_runs < 1:
                raise _ClientError("budget_runs must be a positive integer")
            budget = MaintainBudget(max_runs=budget_runs)
        try:
            loaded = dag.load(str(payload.get("graph", dag.DEFAULT_GRAPH_ID)))
        except dag.GraphValidationError as exc:
            raise _ClientError(str(exc), 404) from exc
        try:
            plan = planner.plan_maintain(
                loaded, target, self.calibration_repository, view=view, now=time.time(),
                qubit=qubit, pair=pair, force=force, budget=budget,
            )
        except planner.PlanError as exc:
            status = 404 if "unknown calibration node" in str(exc) else 409 if "over the budget" in str(exc) else 400
            raise _ClientError(str(exc), status) from exc
        self._json(200, {
            **plan.to_dict(),
            "summary_lines": planner.summarize(plan),
            "does_not_prove": [
                "that executing this plan will converge on any physical apparatus",
                "the true value of any physical calibration parameter",
            ],
        })

    def _h_autocalibration_values(self, _params: dict[str, str], _payload: dict[str, Any]) -> None:
        from ..contracts import AUTOCAL_VALUES_LIMIT_DEFAULT, AUTOCAL_VALUES_LIMIT_MAX, View

        query = self._autocal_query()
        unknown = sorted(set(query) - {"key", "view", "history", "limit"})
        if unknown:
            raise _ClientError(f"unknown query parameters {unknown}")
        key = query.get("key")
        if not key:
            raise _ClientError("query parameter 'key' is required")
        try:
            view = View(query.get("view", View.STAGED.value))
            limit = int(query.get("limit", str(AUTOCAL_VALUES_LIMIT_DEFAULT)))
        except ValueError as exc:
            raise _ClientError("view must be 'staged' or 'baseline' and limit must be an integer") from exc
        if not 1 <= limit <= AUTOCAL_VALUES_LIMIT_MAX:
            raise _ClientError(f"limit must be between 1 and {AUTOCAL_VALUES_LIMIT_MAX}")
        history_flag = query.get("history", "0")
        if history_flag not in {"0", "1", "true", "false"}:
            raise _ClientError("history must be one of 0, 1, true, false")
        repository = self.calibration_repository
        history = history_flag in {"1", "true"}
        if history:
            records = repository.history(key, limit=limit)
        else:
            latest = repository.latest(key, view=view)
            records = () if latest is None else (latest,)
        self._json(200, {
            "schema_version": "tisl.autocal-values/v1",
            "key": key,
            "view": view.value,
            "history": history,
            # Newest first; a history page of exactly ``limit`` rows may have older rows
            # beyond it (there is no cursor), so clients can tell truncation from "all".
            "limit": limit,
            "store": {"persistent": bool(getattr(repository, "persistent", False))},
            "records": [record.to_dict() for record in records],
        })

    def _h_preview_autocalibration(self, _params: dict[str, str], payload: dict[str, Any]) -> None:
        from ..calibration.autocal import RECIPES, AutoCalibrationError, preview

        workspace = self._validate_parameter_workspace_reference(payload)
        stored = workspace.selection.get(WorkspaceSelection.AUTOCAL_RECIPE)
        if stored is not None and stored not in RECIPES:
            # A persisted workspace may still name a recipe that the catalog no longer
            # has (the catalog is projected from the bundled graph).  Say so explicitly
            # instead of letting the request/UI drift apart silently.
            raise _ClientError(
                f"the active Parameter Workspace selects recipe {stored!r}, which is no longer in the "
                f"catalog {sorted(RECIPES)}; select a current recipe and save the workspace selection",
                409,
            )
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
        qubit = payload.get("qubit")
        pair = payload.get("pair")
        if qubit is not None and (isinstance(qubit, bool) or not isinstance(qubit, int) or qubit < 0):
            raise _ClientError("qubit must be a non-negative integer")
        if pair is not None:
            if (not isinstance(pair, list) or len(pair) != 2
                    or any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in pair) or pair[0] == pair[1]):
                raise _ClientError("pair must be [i, j] with distinct non-negative integers")
            pair = (int(pair[0]), int(pair[1]))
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
                qubit=qubit,
                pair=pair,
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
