"""Demo 11 — registry-derived schema-change impact and fail-closed rollout."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from tisl.schema_impact import (  # noqa: E402
    CALIBRATION_VALID_UNTIL_CHANGE,
    DEFAULT_SCHEMA_IMPACT_REGISTRY,
    MissingConsumersError,
    SchemaChangePlan,
    VersionBumpRequiredError,
)


def main() -> int:
    registry = DEFAULT_SCHEMA_IMPACT_REGISTRY
    change = CALIBRATION_VALID_UNTIL_CHANGE
    impact = registry.impact(change)

    plan = SchemaChangePlan(
        change=change,
        updated_consumers=impact.consumers,
        applied_migrations=impact.migrations,
    )
    report = registry.validate(plan)
    if not report.producers or not report.consumers or not report.migrations:
        print("registry returned an incomplete impact report", file=sys.stderr)
        return 1

    old_payload = {
        "schema_version": report.current_version,
        "key": "raman.t_pi_us",
        "value": 4.2,
    }
    migrated = registry.migrate(report.migrations[0], old_payload)
    if (
        old_payload.get("schema_version") != report.current_version
        or "valid_until" in old_payload
        or migrated.get("schema_version") != report.proposed_version
        or "valid_until" not in migrated
    ):
        print("registered migration did not preserve old-data compatibility", file=sys.stderr)
        return 1

    forgotten_consumer_blocked = False
    try:
        registry.validate(replace(plan, updated_consumers=report.consumers[:-1]))
    except MissingConsumersError as exc:
        forgotten_consumer_blocked = True
        print(f"FAILURE forgotten_consumer BLOCKED: {exc}")
    if not forgotten_consumer_blocked:
        print("forgotten_consumer was not blocked", file=sys.stderr)
        return 1

    missing_version_bump_blocked = False
    try:
        unversioned = replace(change, proposed_version=report.current_version)
        registry.validate(replace(plan, change=unversioned))
    except VersionBumpRequiredError as exc:
        missing_version_bump_blocked = True
        print(f"FAILURE breaking_change_without_version_bump BLOCKED: {exc}")
    if not missing_version_bump_blocked:
        print("breaking_change_without_version_bump was not blocked", file=sys.stderr)
        return 1

    print("IMPACT_REPORT_JSON=" + json.dumps(report.to_dict(), sort_keys=True))
    print("MIGRATED_OLD_PAYLOAD_JSON=" + json.dumps(migrated, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
