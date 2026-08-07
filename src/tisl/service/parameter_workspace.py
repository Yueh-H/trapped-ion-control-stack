"""Filesystem adapter for the core Parameter Workspace state machine."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from ..contracts import ParameterWorkspace, ParameterWorkspaceContractError
from ..core import ParameterWorkspaceStore, ParameterWorkspaceStoreError


PARAMETER_WORKSPACE_PATH_ENV = "TISL_PARAMETER_WORKSPACE_PATH"
DEFAULT_PARAMETER_WORKSPACE_PATH = Path("~/.tisl/parameter-workspace.json")


def default_parameter_workspace_path() -> Path:
    configured = os.environ.get(PARAMETER_WORKSPACE_PATH_ENV)
    if configured is not None and not configured.strip():
        raise ValueError(f"{PARAMETER_WORKSPACE_PATH_ENV} must not be empty")
    return (
        Path(configured).expanduser()
        if configured is not None
        else DEFAULT_PARAMETER_WORKSPACE_PATH.expanduser()
    )


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON constant {value}")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON field {key!r}")
        result[key] = value
    return result


class AtomicParameterWorkspaceFile:
    """Load and atomically replace one canonical workspace JSON document."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> ParameterWorkspace:
        if not self.path.exists():
            return ParameterWorkspace()
        try:
            payload = json.loads(
                self.path.read_text(encoding="utf-8"),
                parse_constant=_reject_constant,
                object_pairs_hook=_unique_object,
            )
            return ParameterWorkspace.from_dict(payload)
        except (OSError, UnicodeError, ValueError, ParameterWorkspaceContractError) as exc:
            raise ParameterWorkspaceStoreError(
                f"cannot load parameter workspace {self.path}: {exc}"
            ) from exc

    def commit(self, workspace: ParameterWorkspace) -> None:
        parent = self.path.parent
        temporary: Path | None = None
        try:
            parent.mkdir(parents=True, exist_ok=True)
            descriptor, name = tempfile.mkstemp(
                dir=parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                text=True,
            )
            temporary = Path(name)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(
                    workspace.to_dict(), handle,
                    ensure_ascii=False, allow_nan=False, sort_keys=True,
                    separators=(",", ":"),
                )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            temporary = None
            directory_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError as exc:
            raise ParameterWorkspaceStoreError(
                f"cannot persist parameter workspace {self.path}: {exc}"
            ) from exc
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass


def persistent_parameter_workspace_store(path: str | Path) -> ParameterWorkspaceStore:
    persistence = AtomicParameterWorkspaceFile(path)
    return ParameterWorkspaceStore(initial=persistence.load(), commit=persistence.commit)


__all__ = [
    "AtomicParameterWorkspaceFile",
    "DEFAULT_PARAMETER_WORKSPACE_PATH",
    "PARAMETER_WORKSPACE_PATH_ENV",
    "default_parameter_workspace_path",
    "persistent_parameter_workspace_store",
]
