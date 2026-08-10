"""Read-only verification and durable online backup for a control store."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .persistence import (
    APPLICATION_ROWS_MALFORMED_ERROR,
    CONTROL_STORE_TABLES,
    GENESIS_SHA256,
    INHIBIT_AUDIT_MISMATCH_ERROR,
    INHIBIT_MALFORMED_ERROR,
    SCHEMA_VERSION,
    SCHEMA_MISMATCH_ERROR,
    ControlStoreError,
    _decode_inhibit_row,
    _verify_audit_and_inhibit,
)
from .control_store_validation import _verify_application_rows, _verify_control_store_schema


BACKUP_FORMAT = "tisl.control-store-backup/v1"
BACKUP_DATABASE = "control.sqlite3"
BACKUP_MANIFEST = "manifest.json"
_BACKUP_ARTIFACTS = frozenset({BACKUP_DATABASE, BACKUP_MANIFEST})
_BACKUP_MANIFEST_FIELDS = frozenset(
    {
        "format",
        "created_at_utc",
        "database_file",
        "database_sha256",
        "database_bytes",
        "control_store_schema_version",
        "audit_head_sha256",
        "software_inhibit_latched",
        "volatile_state_included",
        "backup_is_not_hardware_permission",
    }
)


class ControlStoreOperationsError(RuntimeError):
    """A control-store maintenance operation could not be completed."""


class ControlStoreUnreadable(ControlStoreOperationsError):
    """The requested control-store input cannot be inspected."""


class ControlStoreUsageError(ControlStoreOperationsError):
    """An operation was requested with an unsafe or conflicting target."""


class ControlStoreInvalid(ControlStoreOperationsError):
    """A readable control store failed verification."""

    def __init__(self, report: "ControlStoreVerification") -> None:
        super().__init__("control store failed verification")
        self.report = report


@dataclass(frozen=True, slots=True)
class ControlStoreVerification:
    """Safe, payload-free status returned by read-only verification."""

    valid: bool
    kind: str
    schema_version: int | None
    full: bool
    quick_check: bool
    integrity_check: bool | None
    foreign_keys: bool
    audit_valid: bool
    audit_entries: int | None
    audit_head_sha256: str | None
    manifest_valid: bool | None
    software_inhibit_latched: bool | None
    active_runs: int | None
    row_counts: dict[str, int]
    database_bytes: int
    wal_bytes: int
    shm_bytes: int
    filesystem_free_bytes: int
    errors: tuple[str, ...]

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "verified": True,
            "reachable": True,
            "degraded": not self.valid,
            "kind": self.kind,
            "schema_version": self.schema_version,
            "full": self.full,
            "checks": {
                "quick_check": self.quick_check,
                "integrity_check": self.integrity_check,
                "foreign_keys": self.foreign_keys,
                "audit": self.audit_valid,
                "manifest": self.manifest_valid,
            },
            "audit": {
                "valid": self.audit_valid,
                "entries": self.audit_entries,
                "head_sha256": self.audit_head_sha256,
            },
            "durable_inhibit": {
                "available": self.software_inhibit_latched is not None,
                "latched": self.software_inhibit_latched,
            },
            "runs": {
                "active": self.active_runs,
                "row_counts": dict(self.row_counts),
            },
            "storage": {
                "database_bytes": self.database_bytes,
                "wal_bytes": self.wal_bytes,
                "shm_bytes": self.shm_bytes,
                "total_bytes": self.database_bytes + self.wal_bytes + self.shm_bytes,
                "filesystem_free_bytes": self.filesystem_free_bytes,
            },
            "errors": [_public_error(message) for message in self.errors],
        }


@dataclass(frozen=True, slots=True)
class ControlStoreBackup:
    output_directory: Path
    database_sha256: str
    database_bytes: int
    schema_version: int
    audit_head_sha256: str
    software_inhibit_latched: bool

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "valid": True,
            "verified": True,
            "kind": "backup",
            "output_directory": str(self.output_directory),
            "database_sha256": self.database_sha256,
            "database_bytes": self.database_bytes,
            "schema_version": self.schema_version,
            "audit_head_sha256": self.audit_head_sha256,
            "software_inhibit_latched": self.software_inhibit_latched,
            "volatile_state_included": False,
            "backup_is_not_hardware_permission": True,
        }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise ControlStoreUnreadable("cannot read control-store database") from exc
    return digest.hexdigest()


def _public_error(message: str) -> dict[str, str]:
    codes = {
        "SQLite quick_check failed": "sqlite_quick_check_failed",
        "SQLite integrity_check failed": "sqlite_integrity_check_failed",
        "foreign-key check failed": "foreign_key_check_failed",
        "required control-store tables are missing": "required_tables_missing",
        SCHEMA_MISMATCH_ERROR: "schema_definition_mismatch",
        "schema_version metadata is missing": "schema_version_missing",
        "schema_version metadata is malformed": "schema_version_malformed",
        "unsupported control-store schema version": "unsupported_schema_version",
        INHIBIT_MALFORMED_ERROR: "durable_inhibit_malformed",
        INHIBIT_AUDIT_MISMATCH_ERROR: "durable_inhibit_audit_mismatch",
        APPLICATION_ROWS_MALFORMED_ERROR: "application_row_integrity_failed",
        "audit hash chain failed": "audit_hash_chain_failed",
        "backup manifest is missing or malformed": "backup_manifest_malformed",
        "backup manifest is not a JSON object": "backup_manifest_malformed",
    }
    if message.startswith("backup manifest field "):
        return {"code": "backup_manifest_mismatch", "message": message}
    if message in codes:
        return {"code": codes[message], "message": message}
    return {
        "code": "control_store_invalid",
        "message": "control store verification failed",
    }


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size if path.exists() else 0
    except OSError as exc:
        raise ControlStoreUnreadable("cannot inspect control-store storage") from exc


def _resolve_verification_target(path: str | Path) -> tuple[Path, Path | None, str]:
    target = Path(path).expanduser().resolve()
    if not target.exists():
        raise ControlStoreUnreadable("control-store path does not exist")
    if target.is_dir():
        return target / BACKUP_DATABASE, target / BACKUP_MANIFEST, "backup"
    if target.name == BACKUP_MANIFEST:
        return target.parent / BACKUP_DATABASE, target, "backup"
    return target, None, "database"


@contextmanager
def _inspection_database(
    database_path: Path,
    *,
    wal_bytes: int,
) -> Iterator[tuple[Path, bool]]:
    """Yield a no-source-write inspection target and whether it is immutable.

    SQLite may create or update WAL shared-memory sidecars even for ``mode=ro``
    connections.  A database without a non-empty WAL can be inspected with
    ``immutable=1``.  A live WAL must not be ignored, so it is copied beside a
    private snapshot where SQLite may rebuild transient shared-memory state.
    """

    if wal_bytes == 0:
        yield database_path, True
        return
    source_wal = Path(f"{database_path}-wal")
    try:
        with tempfile.TemporaryDirectory(prefix="tisl-control-store-verify-") as name:
            snapshot = Path(name) / database_path.name
            shutil.copyfile(database_path, snapshot)
            shutil.copyfile(source_wal, Path(f"{snapshot}-wal"))
            if _file_size(Path(f"{snapshot}-wal")) == 0:
                raise ControlStoreUnreadable("live control-store WAL changed during inspection")
            yield snapshot, False
    except OSError as exc:
        raise ControlStoreUnreadable("cannot snapshot live control-store WAL") from exc


def _read_manifest(path: Path) -> tuple[dict[str, Any] | None, list[str]]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, ["backup manifest is missing or malformed"]
    if not isinstance(value, dict):
        return None, ["backup manifest is not a JSON object"]
    return value, []


def _backup_artifact_errors(directory: Path) -> list[str]:
    """Return a safe error when a backup is incomplete or has sidecars."""

    try:
        artifacts = {entry.name for entry in directory.iterdir()}
    except OSError:
        return ["backup artifacts are unreadable or incomplete"]
    if artifacts != _BACKUP_ARTIFACTS:
        return ["backup artifacts are unreadable or incomplete"]
    return []


def _manifest_created_at_utc(value: Any) -> bool:
    if type(value) is not str:
        return False
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return False
    return timestamp.tzinfo is not None and timestamp.utcoffset() == UTC.utcoffset(timestamp)


def _validate_backup_manifest(
    manifest: dict[str, Any],
    *,
    schema_version: int | None,
    database_bytes: int,
    database_sha256: str,
    audit_head_sha256: str | None,
    inhibit_latched: bool | None,
) -> list[str]:
    if set(manifest) != _BACKUP_MANIFEST_FIELDS:
        return ["backup manifest fields are missing or unexpected"]
    if not _manifest_created_at_utc(manifest["created_at_utc"]):
        return ["backup manifest field 'created_at_utc' is malformed"]

    expected = {
        "format": BACKUP_FORMAT,
        "database_file": BACKUP_DATABASE,
        "control_store_schema_version": schema_version,
        "database_bytes": database_bytes,
        "database_sha256": database_sha256,
        "audit_head_sha256": audit_head_sha256,
        "software_inhibit_latched": inhibit_latched,
        "volatile_state_included": False,
        "backup_is_not_hardware_permission": True,
    }
    for key, expected_value in expected.items():
        if type(manifest[key]) is not type(expected_value) or manifest[key] != expected_value:
            return [f"backup manifest field {key!r} does not match"]
    if not isinstance(manifest["database_sha256"], str) or len(manifest["database_sha256"]) != 64:
        return ["backup manifest field 'database_sha256' is malformed"]
    if not isinstance(manifest["audit_head_sha256"], str) or len(manifest["audit_head_sha256"]) != 64:
        return ["backup manifest field 'audit_head_sha256' is malformed"]
    return []


def verify_control_store(path: str | Path, *, full: bool = False) -> ControlStoreVerification:
    """Inspect a database or backup without creating or changing it."""

    database_path, manifest_path, kind = _resolve_verification_target(path)
    if kind == "backup":
        artifact_errors = _backup_artifact_errors(database_path.parent)
        if artifact_errors:
            raise ControlStoreUnreadable(artifact_errors[0])
    if not database_path.exists() or not database_path.is_file():
        raise ControlStoreUnreadable("control-store database does not exist")

    database_bytes = _file_size(database_path)
    wal_bytes = _file_size(Path(f"{database_path}-wal"))
    shm_bytes = _file_size(Path(f"{database_path}-shm"))
    try:
        free_bytes = shutil.disk_usage(database_path.parent).free
    except OSError as exc:
        raise ControlStoreUnreadable("cannot inspect control-store capacity") from exc

    errors: list[str] = []
    schema_version: int | None = None
    quick_check = False
    integrity_check: bool | None = None
    foreign_keys = False
    audit_valid = False
    audit_entries: int | None = None
    audit_head_sha256: str | None = None
    inhibit_latched: bool | None = None
    active_runs: int | None = None
    row_counts: dict[str, int] = {}
    schema_valid = False

    try:
        with _inspection_database(database_path, wal_bytes=wal_bytes) as (
            inspection_path,
            immutable,
        ):
            query = "mode=ro&immutable=1" if immutable else "mode=ro"
            uri = f"{inspection_path.as_uri()}?{query}"
            with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only = ON")
                quick_rows = connection.execute("PRAGMA quick_check").fetchall()
                quick_check = bool(quick_rows) and all(row[0] == "ok" for row in quick_rows)
                if not quick_check:
                    errors.append("SQLite quick_check failed")
                if full:
                    integrity_rows = connection.execute("PRAGMA integrity_check").fetchall()
                    integrity_check = bool(integrity_rows) and all(
                        row[0] == "ok" for row in integrity_rows
                    )
                    if not integrity_check:
                        errors.append("SQLite integrity_check failed")
                try:
                    _verify_control_store_schema(connection)
                except ControlStoreError:
                    errors.append(SCHEMA_MISMATCH_ERROR)
                else:
                    schema_valid = True

                if schema_valid:
                    foreign_keys = not connection.execute(
                        "PRAGMA foreign_key_check"
                    ).fetchone()
                    if not foreign_keys:
                        errors.append("foreign-key check failed")
                    row = connection.execute(
                        "SELECT value FROM metadata WHERE key = 'schema_version'"
                    ).fetchone()
                    if row is None:
                        errors.append("schema_version metadata is missing")
                    else:
                        try:
                            if type(row[0]) is not str:
                                raise ValueError("schema version is not TEXT")
                            schema_version = int(row[0])
                        except (TypeError, ValueError):
                            errors.append("schema_version metadata is malformed")
                        else:
                            if row[0] != str(SCHEMA_VERSION):
                                errors.append("unsupported control-store schema version")

                if schema_valid:
                    for table in CONTROL_STORE_TABLES:
                        row_counts[table] = int(
                            connection.execute(
                                f'SELECT COUNT(*) FROM "{table}"'
                            ).fetchone()[0]
                        )
                    active_runs = int(
                        connection.execute(
                            "SELECT COUNT(*) FROM runs WHERE status = 'active'"
                        ).fetchone()[0]
                    )

                    if schema_version == SCHEMA_VERSION:
                        try:
                            _verify_application_rows(connection)
                        except ControlStoreError as exc:
                            application_error = str(exc)
                            if application_error not in {
                                INHIBIT_MALFORMED_ERROR,
                                INHIBIT_AUDIT_MISMATCH_ERROR,
                            }:
                                application_error = APPLICATION_ROWS_MALFORMED_ERROR
                            if application_error not in errors:
                                errors.append(application_error)

                    inhibit_row = connection.execute(
                        "SELECT value_json, updated_at_s FROM control_state "
                        "WHERE key = 'software_inhibit'"
                    ).fetchone()
                    if inhibit_row is None:
                        inhibit_latched = False
                    else:
                        try:
                            _decode_inhibit_row(inhibit_row)
                        except ControlStoreError as exc:
                            if str(exc) == INHIBIT_AUDIT_MISMATCH_ERROR:
                                inhibit_latched = True
                            else:
                                errors.append(INHIBIT_MALFORMED_ERROR)
                        else:
                            inhibit_latched = True

                    try:
                        audit, _inhibit = _verify_audit_and_inhibit(connection)
                    except ControlStoreError as exc:
                        if str(exc) == INHIBIT_MALFORMED_ERROR:
                            if INHIBIT_MALFORMED_ERROR not in errors:
                                errors.append(INHIBIT_MALFORMED_ERROR)
                        elif str(exc) == INHIBIT_AUDIT_MISMATCH_ERROR:
                            if INHIBIT_AUDIT_MISMATCH_ERROR not in errors:
                                errors.append(INHIBIT_AUDIT_MISMATCH_ERROR)
                        else:
                            errors.append("audit hash chain failed")
                    else:
                        audit_valid = True
                        audit_entries = int(audit["entries"])
                        audit_head_sha256 = str(audit["head_sha256"])
    except sqlite3.Error as exc:
        raise ControlStoreUnreadable("cannot read control-store database") from exc

    manifest_valid: bool | None = None
    if manifest_path is not None:
        manifest, manifest_errors = _read_manifest(manifest_path)
        errors.extend(manifest_errors)
        if manifest is not None:
            manifest_errors = _validate_backup_manifest(
                manifest,
                schema_version=schema_version,
                database_bytes=database_bytes,
                database_sha256=_sha256_file(database_path),
                audit_head_sha256=audit_head_sha256,
                inhibit_latched=inhibit_latched,
            )
            errors.extend(manifest_errors)
            manifest_valid = not manifest_errors
        else:
            manifest_valid = False

    valid = (
        not errors
        and schema_valid
        and schema_version == SCHEMA_VERSION
        and quick_check
        and (integrity_check is not False)
        and foreign_keys
        and audit_valid
        and inhibit_latched is not None
        and (manifest_valid is not False)
    )
    return ControlStoreVerification(
        valid=valid,
        kind=kind,
        schema_version=schema_version,
        full=bool(full),
        quick_check=quick_check,
        integrity_check=integrity_check,
        foreign_keys=foreign_keys,
        audit_valid=audit_valid,
        audit_entries=audit_entries,
        audit_head_sha256=audit_head_sha256,
        manifest_valid=manifest_valid,
        software_inhibit_latched=inhibit_latched,
        active_runs=active_runs,
        row_counts=row_counts,
        database_bytes=database_bytes,
        wal_bytes=wal_bytes,
        shm_bytes=shm_bytes,
        filesystem_free_bytes=free_bytes,
        errors=tuple(errors),
    )


def _fsync_path(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _publish_file_exclusive(source: Path, destination: Path) -> None:
    """Copy a durable artifact without ever replacing a competing file."""

    descriptor = os.open(
        destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
    )
    # Give fdopen ownership before opening the source: a source-open failure
    # must still close the exclusively-created destination descriptor.
    with os.fdopen(descriptor, "wb") as output_stream:
        with source.open("rb") as input_stream:
            shutil.copyfileobj(input_stream, output_stream)
        output_stream.flush()
        os.fsync(output_stream.fileno())


def backup_control_store(
    store_path: str | Path,
    output_directory: str | Path,
) -> ControlStoreBackup:
    """Create a verified SQLite online backup in a brand-new directory."""

    source = Path(store_path).expanduser().resolve()
    output = Path(output_directory).expanduser().resolve()
    if source.is_dir():
        raise ControlStoreUsageError("backup source must be a control-store database file")
    if output == source or output.exists():
        raise ControlStoreUsageError("backup output must be a new directory")
    if not output.parent.exists() or not output.parent.is_dir():
        raise ControlStoreUsageError("backup output parent directory does not exist")

    source_report = verify_control_store(source)
    if not source_report.valid:
        raise ControlStoreInvalid(source_report)

    temporary = Path(tempfile.mkdtemp(prefix=f".{output.name}.tmp-", dir=output.parent))
    os.chmod(temporary, 0o700)
    database = temporary / BACKUP_DATABASE
    manifest_path = temporary / BACKUP_MANIFEST
    try:
        source_wal_bytes = _file_size(Path(f"{source}-wal"))
        source_shm_bytes = _file_size(Path(f"{source}-shm"))
        if source_wal_bytes > 0 and source_shm_bytes == 0:
            raise ControlStoreUnreadable(
                "live control-store WAL has no shared-memory state for online backup"
            )
        source_query = (
            "mode=ro" if source_wal_bytes > 0 else "mode=ro&immutable=1"
        )
        source_uri = f"{source.as_uri()}?{source_query}"
        with closing(
            sqlite3.connect(source_uri, uri=True, timeout=5.0)
        ) as source_connection:
            with closing(sqlite3.connect(database)) as backup_connection:
                source_connection.backup(backup_connection)
                backup_connection.commit()
        os.chmod(database, 0o600)

        copied = verify_control_store(database, full=True)
        if not copied.valid:
            raise ControlStoreInvalid(copied)
        _fsync_path(database)
        database_sha256 = _sha256_file(database)
        manifest = {
            "format": BACKUP_FORMAT,
            "created_at_utc": datetime.now(UTC).isoformat(),
            "database_file": BACKUP_DATABASE,
            "database_sha256": database_sha256,
            "database_bytes": copied.database_bytes,
            "control_store_schema_version": copied.schema_version,
            "audit_head_sha256": copied.audit_head_sha256 or GENESIS_SHA256,
            "software_inhibit_latched": copied.software_inhibit_latched,
            "volatile_state_included": False,
            "backup_is_not_hardware_permission": True,
        }
        descriptor = os.open(manifest_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(
                manifest,
                stream,
                ensure_ascii=False,
                allow_nan=False,
                indent=2,
                sort_keys=True,
            )
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(manifest_path, 0o600)

        verified = verify_control_store(temporary, full=True)
        if not verified.valid:
            raise ControlStoreInvalid(verified)
        _fsync_path(temporary)

        # mkdir is the portable no-replace publication barrier.  Do not use
        # rename: POSIX rename may replace an empty destination directory.
        try:
            os.mkdir(output, 0o700)
        except FileExistsError as exc:
            raise ControlStoreUsageError("backup output must be a new directory") from exc
        os.chmod(output, 0o700)

        # The manifest is written last: an interrupted publish is detectable
        # as invalid rather than looking like a completed backup.
        _publish_file_exclusive(database, output / BACKUP_DATABASE)
        _publish_file_exclusive(manifest_path, output / BACKUP_MANIFEST)
        _fsync_path(output)
        _fsync_path(output.parent)
        published = verify_control_store(output, full=True)
        if (
            not published.valid
            or _sha256_file(output / BACKUP_DATABASE) != database_sha256
            or published.database_bytes != copied.database_bytes
            or published.schema_version != copied.schema_version
            or published.audit_head_sha256 != copied.audit_head_sha256
            or published.software_inhibit_latched != copied.software_inhibit_latched
        ):
            raise ControlStoreInvalid(published)
    except (OSError, sqlite3.Error) as exc:
        raise ControlStoreOperationsError("cannot create control-store backup") from exc
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)

    return ControlStoreBackup(
        output_directory=output,
        database_sha256=database_sha256,
        database_bytes=copied.database_bytes,
        schema_version=SCHEMA_VERSION,
        audit_head_sha256=copied.audit_head_sha256 or GENESIS_SHA256,
        software_inhibit_latched=bool(copied.software_inhibit_latched),
    )
