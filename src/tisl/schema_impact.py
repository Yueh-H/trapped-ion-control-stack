"""Fail-closed schema-change impact analysis backed by an explicit registry.

The registry is the source of producer, consumer, and migration inventory.  A
demo or caller may acknowledge the generated impact, but may not replace it
with a hand-written consumer list.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
import re
from typing import Any

from .calibration import dag as _dag
from .calibration.autocal import commit as _autocal_commit
from .calibration.repository import STORE_SCHEMA_ID as _STORE_SCHEMA_ID
from .calibration.repository import SqliteCalibrationRepository as _SqliteCalibrationRepository
from .calibration.store import CalibrationStore as _CalibrationStore
from .contracts import CalibrationEntry as _CalibrationEntry


class SchemaImpactError(ValueError):
    """Base class for schema-impact definition and validation failures."""


class RegistryDefinitionError(SchemaImpactError):
    """The immutable registry contains duplicate or dangling declarations."""


class MissingConsumersError(SchemaImpactError):
    """A change plan did not acknowledge every registry-derived consumer."""


class MissingMigrationError(SchemaImpactError):
    """A required, registered migration is missing from the change plan."""


class VersionBumpRequiredError(SchemaImpactError):
    """A breaking change did not propose a strictly newer schema version."""


@dataclass(frozen=True, slots=True)
class SchemaSpec:
    schema_id: str
    current_version: str

    def __post_init__(self) -> None:
        if not self.schema_id or not self.current_version:
            raise RegistryDefinitionError("schema id and current version must not be empty")


@dataclass(frozen=True, slots=True)
class SchemaProducer:
    producer_id: str
    schema_id: str
    target: Callable[..., Any]

    def __post_init__(self) -> None:
        if not self.producer_id or not self.schema_id:
            raise RegistryDefinitionError("producer id and schema id must not be empty")
        if not callable(self.target):
            raise RegistryDefinitionError(f"producer {self.producer_id!r} target is not callable")


@dataclass(frozen=True, slots=True)
class SchemaConsumer:
    consumer_id: str
    schema_id: str
    target: Callable[..., Any]

    def __post_init__(self) -> None:
        if not self.consumer_id or not self.schema_id:
            raise RegistryDefinitionError("consumer id and schema id must not be empty")
        if not callable(self.target):
            raise RegistryDefinitionError(f"consumer {self.consumer_id!r} target is not callable")


@dataclass(frozen=True, slots=True)
class SchemaMigration:
    """A declarative migration for old mapping-shaped payloads.

    ``added_defaults`` uses paths relative to the schema document.  The generic
    migrator copies its input, inserts only missing fields, and updates the
    version; it never mutates caller-owned old data.
    """

    migration_id: str
    schema_id: str
    from_version: str
    to_version: str
    added_defaults: tuple[tuple[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if not all((self.migration_id, self.schema_id, self.from_version, self.to_version)):
            raise RegistryDefinitionError("migration identifiers and versions must not be empty")
        if self.from_version == self.to_version:
            raise RegistryDefinitionError(
                f"migration {self.migration_id!r} must change the schema version"
            )
        paths = tuple(path for path, _default in self.added_defaults)
        if any(not path or path.startswith(".") or path.endswith(".") for path in paths):
            raise RegistryDefinitionError(
                f"migration {self.migration_id!r} contains an invalid field path"
            )
        if len(set(paths)) != len(paths):
            raise RegistryDefinitionError(
                f"migration {self.migration_id!r} contains duplicate field defaults"
            )

    def apply(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        actual_version = payload.get("schema_version")
        if actual_version != self.from_version:
            raise MissingMigrationError(
                f"migration {self.migration_id!r} expects {self.from_version!r}; "
                f"payload declares {actual_version!r}"
            )
        migrated = deepcopy(dict(payload))
        for path, default in self.added_defaults:
            _insert_default(migrated, path, default, migration_id=self.migration_id)
        migrated["schema_version"] = self.to_version
        return migrated


@dataclass(frozen=True, slots=True)
class SchemaChange:
    schema_id: str
    field_path: str
    description: str
    proposed_version: str
    breaking: bool
    requires_migration: bool

    def __post_init__(self) -> None:
        if not self.schema_id or not self.field_path or not self.description:
            raise SchemaImpactError("schema change id, field path, and description are required")
        if not self.field_path.startswith(f"{self.schema_id}."):
            raise SchemaImpactError(
                f"field path {self.field_path!r} must start with {self.schema_id!r}."
            )
        if not self.proposed_version:
            raise SchemaImpactError("a proposed schema version is required")


@dataclass(frozen=True, slots=True)
class SchemaChangePlan:
    change: SchemaChange
    updated_consumers: tuple[str, ...]
    applied_migrations: tuple[str, ...]

    def __post_init__(self) -> None:
        if len(set(self.updated_consumers)) != len(self.updated_consumers):
            raise SchemaImpactError("updated consumer acknowledgements must be unique")
        if len(set(self.applied_migrations)) != len(self.applied_migrations):
            raise SchemaImpactError("applied migration acknowledgements must be unique")


@dataclass(frozen=True, slots=True)
class SchemaImpactReport:
    schema_id: str
    field_path: str
    description: str
    current_version: str
    proposed_version: str
    producers: tuple[str, ...]
    consumers: tuple[str, ...]
    migrations: tuple[str, ...]
    claim_level: str
    does_not_prove: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_id": self.schema_id,
            "field_path": self.field_path,
            "description": self.description,
            "current_version": self.current_version,
            "proposed_version": self.proposed_version,
            "producers": list(self.producers),
            "consumers": list(self.consumers),
            "migrations": list(self.migrations),
            "claim_level": self.claim_level,
            "does_not_prove": list(self.does_not_prove),
        }


@dataclass(frozen=True, slots=True)
class SchemaImpactRegistry:
    schemas: tuple[SchemaSpec, ...]
    producers: tuple[SchemaProducer, ...]
    consumers: tuple[SchemaConsumer, ...]
    migrations: tuple[SchemaMigration, ...]

    def __post_init__(self) -> None:
        for name in ("schemas", "producers", "consumers", "migrations"):
            if not isinstance(getattr(self, name), tuple):
                raise RegistryDefinitionError(f"registry {name} must be an immutable tuple")
        _require_unique((item.schema_id for item in self.schemas), "schema id")
        _require_unique((item.producer_id for item in self.producers), "producer id")
        _require_unique((item.consumer_id for item in self.consumers), "consumer id")
        _require_unique((item.migration_id for item in self.migrations), "migration id")
        schema_ids = {item.schema_id for item in self.schemas}
        for kind, items in (
            ("producer", self.producers),
            ("consumer", self.consumers),
            ("migration", self.migrations),
        ):
            for item in items:
                if item.schema_id not in schema_ids:
                    raise RegistryDefinitionError(
                        f"{kind} {item!r} references unknown schema {item.schema_id!r}"
                    )
        migration_edges = (
            (item.schema_id, item.from_version, item.to_version)
            for item in self.migrations
        )
        _require_unique(migration_edges, "schema migration edge")

    def impact(self, change: SchemaChange) -> SchemaImpactReport:
        schema = self._schema(change.schema_id)
        if change.breaking and not _is_strict_version_bump(
            schema.current_version, change.proposed_version
        ):
            raise VersionBumpRequiredError(
                f"breaking change {change.field_path!r} must bump schema version "
                f"from {schema.current_version!r}; proposed {change.proposed_version!r}"
            )
        migrations = tuple(sorted(
            item.migration_id
            for item in self.migrations
            if item.schema_id == change.schema_id
            and item.from_version == schema.current_version
            and item.to_version == change.proposed_version
        ))
        if change.requires_migration and not migrations:
            raise MissingMigrationError(
                f"change {change.field_path!r} requires a registered migration from "
                f"{schema.current_version!r} to {change.proposed_version!r}"
            )
        return SchemaImpactReport(
            schema_id=change.schema_id,
            field_path=change.field_path,
            description=change.description,
            current_version=schema.current_version,
            proposed_version=change.proposed_version,
            producers=tuple(sorted(
                item.producer_id for item in self.producers
                if item.schema_id == change.schema_id
            )),
            consumers=tuple(sorted(
                item.consumer_id for item in self.consumers
                if item.schema_id == change.schema_id
            )),
            migrations=migrations,
            claim_level="unit_tested",
            does_not_prove=(
                "that undeclared producers or consumers do not exist outside this registry",
                "backward compatibility beyond the registered migration and tested payloads",
            ),
        )

    def validate(self, plan: SchemaChangePlan) -> SchemaImpactReport:
        report = self.impact(plan.change)
        declared_consumers = set(report.consumers)
        acknowledged_consumers = set(plan.updated_consumers)
        missing_consumers = sorted(declared_consumers - acknowledged_consumers)
        unknown_consumers = sorted(acknowledged_consumers - declared_consumers)
        if missing_consumers or unknown_consumers:
            details = []
            if missing_consumers:
                details.append(f"missing consumers: {missing_consumers}")
            if unknown_consumers:
                details.append(f"unknown consumers: {unknown_consumers}")
            raise MissingConsumersError(
                f"consumer coverage failed for {plan.change.field_path!r}: "
                + "; ".join(details)
            )

        registered_migrations = set(report.migrations)
        applied_migrations = set(plan.applied_migrations)
        missing_migrations = sorted(registered_migrations - applied_migrations)
        unknown_migrations = sorted(applied_migrations - registered_migrations)
        if unknown_migrations or (plan.change.requires_migration and missing_migrations):
            details = []
            if missing_migrations:
                details.append(f"missing migrations: {missing_migrations}")
            if unknown_migrations:
                details.append(f"unregistered migrations: {unknown_migrations}")
            raise MissingMigrationError(
                f"migration coverage failed for {plan.change.field_path!r}: "
                + "; ".join(details)
            )
        return report

    def migrate(self, migration_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        for migration in self.migrations:
            if migration.migration_id == migration_id:
                return migration.apply(payload)
        raise MissingMigrationError(f"unknown migration {migration_id!r}")

    def _schema(self, schema_id: str) -> SchemaSpec:
        for schema in self.schemas:
            if schema.schema_id == schema_id:
                return schema
        raise SchemaImpactError(f"unknown schema {schema_id!r}")


def _insert_default(
    payload: dict[str, Any], path: str, default: Any, *, migration_id: str,
) -> None:
    parts = path.split(".")
    cursor = payload
    for part in parts[:-1]:
        existing = cursor.get(part)
        if existing is None:
            child: dict[str, Any] = {}
            cursor[part] = child
            cursor = child
        elif isinstance(existing, dict):
            cursor = existing
        else:
            raise MissingMigrationError(
                f"migration {migration_id!r} cannot descend through non-object field {part!r}"
            )
    cursor.setdefault(parts[-1], deepcopy(default))


def _require_unique(values, label: str) -> None:
    seen: set[object] = set()
    duplicates: set[object] = set()
    for value in values:
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    if duplicates:
        raise RegistryDefinitionError(f"duplicate {label}: {sorted(duplicates)!r}")


_NAMESPACED_VERSION = re.compile(r"^(?P<prefix>.+)/v(?P<major>\d+)$")
_SEMANTIC_VERSION = re.compile(r"^(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)$")


def _is_strict_version_bump(current: str, proposed: str) -> bool:
    current_namespaced = _NAMESPACED_VERSION.fullmatch(current)
    proposed_namespaced = _NAMESPACED_VERSION.fullmatch(proposed)
    if current_namespaced and proposed_namespaced:
        return (
            current_namespaced.group("prefix") == proposed_namespaced.group("prefix")
            and int(proposed_namespaced.group("major"))
            > int(current_namespaced.group("major"))
        )
    current_semver = _SEMANTIC_VERSION.fullmatch(current)
    proposed_semver = _SEMANTIC_VERSION.fullmatch(proposed)
    if current_semver and proposed_semver:
        current_parts = tuple(int(current_semver.group(name)) for name in ("major", "minor", "patch"))
        proposed_parts = tuple(int(proposed_semver.group(name)) for name in ("major", "minor", "patch"))
        return proposed_parts > current_parts
    return False


CALIBRATION_VALID_UNTIL_CHANGE = SchemaChange(
    schema_id="calibration",
    field_path="calibration.valid_until",
    description="Add an explicit expiry timestamp to every calibration document.",
    proposed_version="tisl.calibration/v2",
    breaking=True,
    requires_migration=True,
)


DEFAULT_SCHEMA_IMPACT_REGISTRY = SchemaImpactRegistry(
    schemas=(
        SchemaSpec("calibration", "tisl.calibration/v1"),
        # Declarative AutoCal surfaces (AUTOCAL_DESIGN §4–§5): the graph document and
        # the SQLite store export are versioned documents with their own producers
        # and consumers, so a field change there is visible to this tool too.
        SchemaSpec("autocal_graph", _dag.GRAPH_SCHEMA_VERSION),
        SchemaSpec("calibration_store", _STORE_SCHEMA_ID),
    ),
    producers=(
        SchemaProducer("calibration.autocal.commit", "calibration", _autocal_commit),
        SchemaProducer("calibration.store.save", "calibration", _CalibrationStore.save),
        SchemaProducer("calibration.repository.export_json", "calibration_store", _SqliteCalibrationRepository.export_json),
        SchemaProducer("calibration.dag.LoadedGraph.to_dict", "autocal_graph", _dag.LoadedGraph.to_dict),
    ),
    consumers=(
        SchemaConsumer("calibration.store.load", "calibration", _CalibrationStore.load),
        SchemaConsumer(
            "calibration.store.propose", "calibration", _CalibrationStore.propose
        ),
        SchemaConsumer(
            "contracts.CalibrationEntry.as_ref", "calibration", _CalibrationEntry.as_ref
        ),
        SchemaConsumer("calibration.dag.parse_graph", "autocal_graph", _dag.parse_graph),
        SchemaConsumer("calibration.repository.import_json", "calibration_store", _SqliteCalibrationRepository.import_json),
    ),
    migrations=(
        SchemaMigration(
            migration_id="calibration.v1_to_v2.add_valid_until",
            schema_id="calibration",
            from_version="tisl.calibration/v1",
            to_version="tisl.calibration/v2",
            added_defaults=(("valid_until", None),),
        ),
    ),
)


__all__ = [
    "CALIBRATION_VALID_UNTIL_CHANGE",
    "DEFAULT_SCHEMA_IMPACT_REGISTRY",
    "MissingConsumersError",
    "MissingMigrationError",
    "RegistryDefinitionError",
    "SchemaChange",
    "SchemaChangePlan",
    "SchemaConsumer",
    "SchemaImpactError",
    "SchemaImpactRegistry",
    "SchemaImpactReport",
    "SchemaMigration",
    "SchemaProducer",
    "SchemaSpec",
    "VersionBumpRequiredError",
]
