"""SQLite connections owned by production stores close before garbage collection."""

from __future__ import annotations

import gc
import warnings

from tisl.service.control_store_validation import _required_schema_signature
from tisl.service.persistence import SqliteControlStore


def test_control_store_operations_close_every_owned_connection(tmp_path) -> None:
    # Do not attribute an unrelated object left by an earlier test to this
    # operation-scoped ownership probe.
    gc.collect()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        _required_schema_signature()
        store = SqliteControlStore(
            tmp_path / "control.sqlite3",
            now=lambda: 1_000.0,
        )
        store.append_audit(
            principal="resource-owner",
            action="resource-probe",
            target="control-store",
            payload={"closed_synchronously": True},
        )
        assert store.verify_audit()["valid"] is True
        assert store.inhibit_status() == {"latched": False}
        assert store.recover_incomplete_runs() == []
        del store
        gc.collect()

    resource_warnings = [
        warning
        for warning in caught
        if issubclass(warning.category, ResourceWarning)
    ]
    assert resource_warnings == []
