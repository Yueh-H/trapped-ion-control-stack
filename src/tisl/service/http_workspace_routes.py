"""Parameter-workspace routes and shared request-binding rules."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from ..contracts import PARAMETER_WORKSPACE_REFERENCE_FIELD, ParameterWorkspace
from ..core import ParameterWorkspaceStore
from ..contracts.workspace_keys import WorkspaceSelection, WorkspaceValue
from .http_runtime import _ClientError


class WorkspaceRoutes:
    """Workspace behavior mixed into the concrete HTTP transport."""

    parameter_workspace: ParameterWorkspaceStore

    def _json(
        self,
        code: int,
        payload: Any,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        raise NotImplementedError

    def _h_parameter_workspace(
        self, _params: dict[str, str], _payload: dict[str, Any],
    ) -> None:
        self._json(200, self.parameter_workspace.snapshot().to_dict())

    def _validate_parameter_workspace_reference(
        self, payload: dict[str, Any],
    ) -> ParameterWorkspace:
        """Require and resolve the one active snapshot once it contains managed inputs."""

        reference = payload.get(PARAMETER_WORKSPACE_REFERENCE_FIELD)
        active_workspace = self.parameter_workspace.snapshot()
        if reference is None:
            if active_workspace.values or active_workspace.selection:
                raise _ClientError(
                    "parameter workspace reference is required: reload the active "
                    "revision before submitting managed inputs",
                    409,
                )
            return active_workspace
        if not isinstance(reference, dict):
            raise _ClientError(
                f"field {PARAMETER_WORKSPACE_REFERENCE_FIELD!r} must be an object"
            )
        active = active_workspace.reference()
        if reference != active:
            raise _ClientError(
                "parameter workspace is stale: reload the active revision before submitting; "
                f"active revision={active['revision']}, sha256={active['sha256']}",
                409,
            )
        return active_workspace

    @staticmethod
    def _same_json(left: Any, right: Any) -> bool:
        return json.dumps(
            left, ensure_ascii=False, allow_nan=False,
            sort_keys=True, separators=(",", ":"),
        ) == json.dumps(
            right, ensure_ascii=False, allow_nan=False,
            sort_keys=True, separators=(",", ":"),
        )

    @staticmethod
    def _identity(value: Any) -> Any:
        return value

    @staticmethod
    def _bind_workspace_value(
        workspace: ParameterWorkspace,
        payload: dict[str, Any],
        *,
        workspace_key: str,
        payload_field: str,
        normalize: Callable[[Any], Any] = _identity,
    ) -> None:
        if workspace_key not in workspace.values:
            return
        actual = normalize(payload.get(payload_field))
        expected = normalize(workspace.values[workspace_key])
        if (
            payload_field not in payload
            or not WorkspaceRoutes._same_json(actual, expected)
        ):
            raise _ClientError(
                f"field {payload_field!r} does not match active Parameter Workspace "
                f"value {workspace_key!r}",
                409,
            )

    @staticmethod
    def _bind_workspace_selection(
        workspace: ParameterWorkspace,
        payload: dict[str, Any],
        *,
        workspace_key: str,
        payload_field: str,
    ) -> None:
        if workspace_key not in workspace.selection:
            return
        if (
            payload_field not in payload
            or not WorkspaceRoutes._same_json(
                payload.get(payload_field), workspace.selection[workspace_key]
            )
        ):
            raise _ClientError(
                f"field {payload_field!r} does not match active Parameter Workspace "
                f"selection {workspace_key!r}",
                409,
            )

    @staticmethod
    def _bind_workspace_run_extras(
        workspace: ParameterWorkspace, payload: dict[str, Any],
    ) -> None:
        extras = payload.get("extras")
        if not isinstance(extras, dict):
            extras = {}
        expected = workspace.values.get(WorkspaceValue.EXPERIMENT_EXTRAS)
        if isinstance(expected, dict) and any(
            key not in extras or not WorkspaceRoutes._same_json(extras[key], value)
            for key, value in expected.items()
        ):
            raise _ClientError(
                "field 'extras' does not contain the active Parameter Workspace "
                f"value {WorkspaceValue.EXPERIMENT_EXTRAS!r}",
                409,
            )
        readout = workspace.values.get(WorkspaceValue.SCAN_READOUT_SOURCE)
        if (
            WorkspaceValue.SCAN_READOUT_SOURCE in workspace.values
            and (
                "readout_source" not in extras
                or not WorkspaceRoutes._same_json(extras["readout_source"], readout)
            )
        ):
            raise _ClientError(
                "field 'extras.readout_source' does not match active Parameter Workspace "
                f"value {WorkspaceValue.SCAN_READOUT_SOURCE!r}",
                409,
            )
        # Program capability is declared by the request document, not encoded in
        # an adapter's spelling.  This keeps external physical QASM plugins from
        # having to put the word ``program`` in their stable backend id.
        if type(extras.get("qasm")) is not str:
            return

        def sequence_without_qasm(value: Any) -> Any:
            if not isinstance(value, dict):
                return value
            return {key: item for key, item in value.items() if key != "qasm"}

        for workspace_key, extra_field, normalize in (
            (WorkspaceValue.DEVICE_PROFILE, "profile", WorkspaceRoutes._identity),
            (WorkspaceValue.SEQUENCE_DOCUMENT, "sequence", sequence_without_qasm),
        ):
            if workspace_key not in workspace.values:
                continue
            if (
                extra_field not in extras
                or not WorkspaceRoutes._same_json(
                    normalize(extras[extra_field]),
                    normalize(workspace.values[workspace_key]),
                )
            ):
                raise _ClientError(
                    f"field 'extras.{extra_field}' does not match active Parameter "
                    f"Workspace value {workspace_key!r}",
                    409,
                )

    def _bind_run_workspace(self, payload: dict[str, Any]) -> None:
        """Bind both synthetic and physical preparation to the same active inputs."""

        workspace = self._validate_parameter_workspace_reference(payload)
        extras = payload.get("extras")
        circuit_one_shot = (
            payload.get("axes") == []
            and payload.get("analysis") == "snapshot"
            and isinstance(extras, dict)
            and type(extras.get("qasm")) is str
        )
        for workspace_key, payload_field in (
            (WorkspaceValue.SCAN_ADAPTER, "adapter"),
            (WorkspaceValue.SCAN_ANALYSIS, "analysis"),
            (WorkspaceValue.SCAN_SEED, "seed"),
            (WorkspaceValue.SCAN_AXES, "axes"),
            (WorkspaceValue.SCAN_QUBITS, "qubits"),
        ):
            self._bind_workspace_value(
                workspace,
                payload,
                workspace_key=workspace_key,
                payload_field=payload_field,
            )
        # Circuit one-shots have their own operator-facing shot budget.  Older
        # workspaces without the additive key remain compatible by retaining the
        # historical Scan binding until the Circuit editor is saved once.
        shots_key = (
            WorkspaceValue.CIRCUIT_SHOTS
            if circuit_one_shot and WorkspaceValue.CIRCUIT_SHOTS in workspace.values
            else WorkspaceValue.SCAN_SHOTS
        )
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=shots_key,
            payload_field="shots",
        )
        self._bind_workspace_selection(
            workspace,
            payload,
            workspace_key=WorkspaceSelection.EXPERIMENT_PROFILE,
            payload_field="profile_id",
        )
        self._bind_workspace_run_extras(workspace, payload)

    def _update_parameter_workspace(self, payload: dict[str, Any], *, partial: bool) -> None:
        from ..contracts import ParameterWorkspaceContractError, ParameterWorkspaceUpdate
        from ..core import ParameterWorkspaceConflict

        try:
            update = ParameterWorkspaceUpdate.from_dict(payload, partial=partial)
            workspace = self.parameter_workspace.apply(update)
        except ParameterWorkspaceContractError as exc:
            raise _ClientError(str(exc)) from exc
        except ParameterWorkspaceConflict as exc:
            raise _ClientError(str(exc), 409) from exc
        self._json(200, workspace.to_dict())

    def _h_replace_parameter_workspace(
        self, _params: dict[str, str], payload: dict[str, Any],
    ) -> None:
        self._update_parameter_workspace(payload, partial=False)

    def _h_patch_parameter_workspace(
        self, _params: dict[str, str], payload: dict[str, Any],
    ) -> None:
        self._update_parameter_workspace(payload, partial=True)



__all__ = ["WorkspaceRoutes"]
