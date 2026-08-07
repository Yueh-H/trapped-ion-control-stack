from dataclasses import FrozenInstanceError, replace

import pytest

from tisl.schema_impact import (
    CALIBRATION_VALID_UNTIL_CHANGE,
    DEFAULT_SCHEMA_IMPACT_REGISTRY,
    MissingConsumersError,
    MissingMigrationError,
    SchemaChangePlan,
    VersionBumpRequiredError,
)


def _complete_plan():
    registry = DEFAULT_SCHEMA_IMPACT_REGISTRY
    impact = registry.impact(CALIBRATION_VALID_UNTIL_CHANGE)
    return SchemaChangePlan(
        change=CALIBRATION_VALID_UNTIL_CHANGE,
        updated_consumers=impact.consumers,
        applied_migrations=impact.migrations,
    )


def test_registry_generates_complete_impact_and_migrates_old_payload() -> None:
    registry = DEFAULT_SCHEMA_IMPACT_REGISTRY
    report = registry.validate(_complete_plan())

    assert report.field_path == "calibration.valid_until"
    assert report.producers == (
        "calibration.autocal.commit",
        "calibration.store.save",
    )
    assert report.consumers == (
        "calibration.store.load",
        "calibration.store.propose",
        "contracts.CalibrationEntry.as_ref",
    )
    assert report.migrations == ("calibration.v1_to_v2.add_valid_until",)
    assert report.claim_level == "unit_tested"
    assert report.does_not_prove
    assert all(callable(item.target) for item in registry.producers)
    assert all(callable(item.target) for item in registry.consumers)

    old_payload = {
        "schema_version": report.current_version,
        "key": "raman.t_pi_us",
        "value": 4.2,
    }
    migrated = registry.migrate(report.migrations[0], old_payload)
    assert old_payload == {
        "schema_version": "tisl.calibration/v1",
        "key": "raman.t_pi_us",
        "value": 4.2,
    }
    assert migrated == {
        "schema_version": "tisl.calibration/v2",
        "key": "raman.t_pi_us",
        "valid_until": None,
        "value": 4.2,
    }
    with pytest.raises(FrozenInstanceError):
        registry.schemas = ()  # type: ignore[misc]


def test_missing_consumer_is_named_and_rejected() -> None:
    registry = DEFAULT_SCHEMA_IMPACT_REGISTRY
    plan = _complete_plan()
    missing = plan.updated_consumers[-1]
    with pytest.raises(MissingConsumersError, match=missing):
        registry.validate(replace(plan, updated_consumers=plan.updated_consumers[:-1]))


def test_missing_migration_is_named_and_rejected() -> None:
    registry = DEFAULT_SCHEMA_IMPACT_REGISTRY
    plan = _complete_plan()
    with pytest.raises(MissingMigrationError, match=plan.applied_migrations[0]):
        registry.validate(replace(plan, applied_migrations=()))


def test_breaking_change_without_version_bump_is_rejected() -> None:
    registry = DEFAULT_SCHEMA_IMPACT_REGISTRY
    plan = _complete_plan()
    unversioned = replace(
        CALIBRATION_VALID_UNTIL_CHANGE,
        proposed_version="tisl.calibration/v1",
    )
    with pytest.raises(VersionBumpRequiredError, match="must bump schema version"):
        registry.validate(replace(plan, change=unversioned))
