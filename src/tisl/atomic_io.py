"""Crash-safe POSIX helpers for replacing small text and JSON documents.

The replacement file is created in the destination directory, flushed to disk,
and atomically swapped into place.  The containing directory is then synced so
the rename itself is durable across a host crash.

This module deliberately targets the project's supported POSIX runtimes
(macOS and Linux).  It requires directory file descriptors, ``fsync``,
``fchmod``, and same-filesystem ``os.replace`` semantics; it has no Windows
fallback.

An exception before :func:`os.replace` leaves an existing destination unchanged.
An exception while syncing the directory happens after the atomic commit point:
the destination is already a complete old-or-new file, but callers still receive
the error because durability of the new directory entry was not confirmed.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any


def _fsync_file(descriptor: int) -> None:
    os.fsync(descriptor)


def _replace(source: Path, destination: Path) -> None:
    os.replace(source, destination)


def _set_permissions(descriptor: int, mode: int) -> None:
    os.fchmod(descriptor, mode)


def _fsync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _ensure_directory_exists(directory: Path) -> Path:
    """Create missing directory levels and return the canonical directory path.

    Levels are created from the first missing ancestor down to ``directory``.
    Durability is handled separately by :func:`_fsync_ancestor_chain` so a retry
    never skips a level merely because a previous failed attempt created it.
    """

    missing: list[Path] = []
    cursor = directory
    while True:
        try:
            metadata = cursor.stat()
        except FileNotFoundError:
            missing.append(cursor)
            parent = cursor.parent
            if parent == cursor:
                raise
            cursor = parent
            continue
        if not stat.S_ISDIR(metadata.st_mode):
            raise NotADirectoryError(f"atomic-write parent is not a directory: {cursor}")
        break

    for level in reversed(missing):
        try:
            level.mkdir()
        except FileExistsError:
            if not level.is_dir():
                raise
    return directory.resolve(strict=True)


def _fsync_ancestor_chain(directory: Path) -> None:
    """Sync ``directory`` and every ancestor through the filesystem root."""

    cursor = directory
    while True:
        _fsync_directory(cursor)
        parent = cursor.parent
        if parent == cursor:
            return
        cursor = parent


def _existing_permission_mode(destination: Path) -> int | None:
    try:
        return stat.S_IMODE(destination.stat().st_mode)
    except FileNotFoundError:
        return None


def atomic_write_text(
    path: str | Path,
    text: str,
    *,
    encoding: str = "utf-8",
) -> Path:
    """Atomically replace ``path`` with ``text`` and confirm disk durability.

    A new file has mode ``0o600``.  Replacing an existing file preserves its
    sampled permission bits; ownership, ACLs, flags, and extended attributes are
    outside this small-document contract.  ``path`` must be trusted local state,
    and callers must serialize concurrent writers plus rename/chmod/symlink
    mutation: the mode stat and final replace are intentionally not a filesystem
    transaction.  Temporary files are removed on every pre-commit failure path.
    The function propagates I/O errors so a caller cannot mistake an unconfirmed
    write for a durable commit.
    """

    destination = Path(path)
    parent = destination.parent
    temporary: Path | None = None
    descriptor: int | None = None
    try:
        existing_mode = _existing_permission_mode(destination)
        durable_parent = _ensure_directory_exists(parent)
        _fsync_ancestor_chain(durable_parent)
        descriptor, name = tempfile.mkstemp(
            dir=durable_parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            text=True,
        )
        temporary = Path(name)
        desired_mode = existing_mode if existing_mode is not None else 0o600

        handle = os.fdopen(descriptor, "w", encoding=encoding)
        descriptor = None
        with handle:
            handle.write(text)
            handle.flush()
            _set_permissions(handle.fileno(), desired_mode)
            _fsync_file(handle.fileno())

        _replace(temporary, destination)
        temporary = None
        _fsync_directory(durable_parent)
        return destination
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def atomic_write_json(
    path: str | Path,
    payload: Any,
    *,
    encoding: str = "utf-8",
    **dumps_options: Any,
) -> Path:
    """Serialize ``payload`` with ``json.dumps`` and atomically replace ``path``."""

    encoded = json.dumps(payload, **dumps_options)
    return atomic_write_text(path, encoded, encoding=encoding)


__all__ = ["atomic_write_json", "atomic_write_text"]
