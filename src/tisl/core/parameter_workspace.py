"""Thread-safe active parameter workspace with injected persistence."""

from __future__ import annotations

import threading
from collections.abc import Callable

from ..contracts.parameter_workspace import (
    ParameterWorkspace,
    ParameterWorkspaceUpdate,
)


class ParameterWorkspaceStoreError(RuntimeError):
    """The active workspace cannot be committed safely."""


class ParameterWorkspaceConflict(ParameterWorkspaceStoreError):
    """An optimistic revision or content hash no longer names the active snapshot."""


class ParameterWorkspaceStore:
    """Own one active snapshot; optional I/O is an injected commit callback."""

    def __init__(
        self,
        *,
        initial: ParameterWorkspace | None = None,
        commit: Callable[[ParameterWorkspace], None] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._workspace = initial or ParameterWorkspace()
        self._commit = commit

    def snapshot(self) -> ParameterWorkspace:
        with self._lock:
            return ParameterWorkspace.from_dict(self._workspace.to_dict())

    def apply(self, update: ParameterWorkspaceUpdate) -> ParameterWorkspace:
        with self._lock:
            current = self._workspace
            if (
                update.expected_revision != current.revision
                or update.expected_sha256 != current.sha256()
            ):
                raise ParameterWorkspaceConflict(
                    "parameter workspace changed: "
                    f"expected revision={update.expected_revision}, sha256={update.expected_sha256}; "
                    f"active revision={current.revision}, sha256={current.sha256()}"
                )
            if update.partial:
                values = dict(current.values)
                selection = dict(current.selection)
                if update.values is not None:
                    values.update(update.values)
                if update.selection is not None:
                    selection.update(update.selection)
            else:
                assert update.values is not None and update.selection is not None
                values = dict(update.values)
                selection = dict(update.selection)
            candidate = ParameterWorkspace(
                revision=current.revision + 1,
                values=values,
                selection=selection,
            )
            if self._commit is not None:
                self._commit(candidate)
            self._workspace = candidate
            return ParameterWorkspace.from_dict(candidate.to_dict())


__all__ = [
    "ParameterWorkspaceConflict",
    "ParameterWorkspaceStore",
    "ParameterWorkspaceStoreError",
]
