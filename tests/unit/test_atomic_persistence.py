from __future__ import annotations

import json
import stat
from types import SimpleNamespace

import pytest

from tisl import atomic_io, records
from tisl.calibration import CalibrationStore
from tisl.contracts import CalibrationEntry, DataSource, LivePoint, RunId, sha256_of


def _temporary_files(path) -> list:
    return list(path.parent.glob(f".{path.name}.*.tmp"))


def _ancestor_chain(directory) -> list:
    chain = []
    cursor = directory.resolve(strict=True)
    while True:
        chain.append(cursor)
        parent = cursor.parent
        if parent == cursor:
            return chain
        cursor = parent


def _fail(message: str):
    def raise_error(*_args, **_kwargs) -> None:
        raise OSError(message)

    return raise_error


def _calibration_store(value: float) -> CalibrationStore:
    store = CalibrationStore()
    store.propose(
        CalibrationEntry(
            key="raman.t_pi_us",
            value=value,
            data_source=DataSource.REAL,
            r_squared=0.99,
            measured_by_run="run-1",
            valid_hours=8.0,
        )
    )
    return store


def test_atomic_text_write_flushes_file_and_directory(tmp_path, monkeypatch) -> None:
    path = tmp_path / "state.json"
    path.write_text("old", encoding="utf-8")
    directory_syncs = []
    real_directory_sync = atomic_io._fsync_directory

    def observe_directory_sync(directory) -> None:
        directory_syncs.append(directory)
        real_directory_sync(directory)

    monkeypatch.setattr(atomic_io, "_fsync_directory", observe_directory_sync)

    returned = atomic_io.atomic_write_text(path, "new")

    assert returned == path
    assert path.read_text(encoding="utf-8") == "new"
    expected = _ancestor_chain(tmp_path)
    assert directory_syncs == [*expected, expected[0]]
    assert _temporary_files(path) == []


def test_new_parent_is_synced_leaf_to_filesystem_root_in_order(tmp_path, monkeypatch) -> None:
    first = tmp_path / "first"
    second = first / "second"
    path = second / "state.json"
    directory_syncs = []
    real_directory_sync = atomic_io._fsync_directory

    def observe_directory_sync(directory) -> None:
        directory_syncs.append(directory)
        real_directory_sync(directory)

    monkeypatch.setattr(atomic_io, "_fsync_directory", observe_directory_sync)

    atomic_io.atomic_write_text(path, "new")

    expected = _ancestor_chain(second)
    assert directory_syncs == [*expected, expected[0]]
    assert path.read_text(encoding="utf-8") == "new"
    assert _temporary_files(path) == []


def test_retry_after_partial_ancestor_failure_restarts_chain_and_reaches_root(
    tmp_path, monkeypatch
) -> None:
    first = tmp_path / "first"
    second = first / "second"
    path = second / "state.json"
    attempts = [[], []]
    attempt = 0
    real_directory_sync = atomic_io._fsync_directory
    failure_at = tmp_path.resolve(strict=True)

    def fail_once(directory) -> None:
        attempts[attempt].append(directory)
        if attempt == 0 and directory == failure_at:
            raise OSError("injected new-parent fsync failure")
        real_directory_sync(directory)

    monkeypatch.setattr(atomic_io, "_fsync_directory", fail_once)

    with pytest.raises(OSError, match="injected new-parent fsync failure"):
        atomic_io.atomic_write_text(path, "new")

    expected = _ancestor_chain(second)
    failure_index = expected.index(failure_at)
    assert attempts[0] == expected[: failure_index + 1]
    assert first.is_dir()
    assert second.is_dir()
    assert not path.exists()
    assert list(tmp_path.rglob(".*.tmp")) == []

    attempt = 1
    atomic_io.atomic_write_text(path, "new")

    assert attempts[1] == [*expected, expected[0]]
    assert attempts[1][-2] == expected[-1]
    assert path.read_text(encoding="utf-8") == "new"


@pytest.mark.parametrize("fault_point", ["_set_permissions", "_fsync_file", "_replace"])
def test_precommit_failure_preserves_old_file_and_cleans_temp(
    tmp_path, monkeypatch, fault_point
) -> None:
    path = tmp_path / "state.json"
    path.write_text("old", encoding="utf-8")
    monkeypatch.setattr(atomic_io, fault_point, _fail(f"injected {fault_point}"))

    with pytest.raises(OSError, match=f"injected {fault_point}"):
        atomic_io.atomic_write_text(path, "new")

    assert path.read_text(encoding="utf-8") == "old"
    assert _temporary_files(path) == []


def test_replace_preserves_existing_permission_bits(tmp_path) -> None:
    path = tmp_path / "state.json"
    path.write_text("old", encoding="utf-8")
    path.chmod(0o640)

    atomic_io.atomic_write_text(path, "new")

    assert path.read_text(encoding="utf-8") == "new"
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_new_destination_uses_private_permissions(tmp_path) -> None:
    path = tmp_path / "state.json"

    atomic_io.atomic_write_text(path, "new")

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_directory_sync_failure_reports_unconfirmed_complete_commit(tmp_path, monkeypatch) -> None:
    path = tmp_path / "state.json"
    path.write_text("old", encoding="utf-8")
    monkeypatch.setattr(atomic_io, "_fsync_ancestor_chain", lambda _directory: None)
    monkeypatch.setattr(
        atomic_io,
        "_fsync_directory",
        _fail("injected directory fsync failure"),
    )

    with pytest.raises(OSError, match="injected directory fsync failure"):
        atomic_io.atomic_write_text(path, "new")

    assert path.read_text(encoding="utf-8") == "new"
    assert _temporary_files(path) == []


def test_json_serialization_failure_does_not_touch_destination(tmp_path) -> None:
    path = tmp_path / "state.json"
    path.write_text("old", encoding="utf-8")

    with pytest.raises(TypeError):
        atomic_io.atomic_write_json(path, {"not_json": object()})

    assert path.read_text(encoding="utf-8") == "old"
    assert _temporary_files(path) == []


def test_record_save_keeps_format_and_old_file_on_replace_failure(tmp_path, monkeypatch) -> None:
    path = tmp_path / "run-1.json"
    old = '{"complete":"old"}'
    path.write_text(old, encoding="utf-8")
    payload = {"message": "離子", "nested": {"z": 1, "a": 2}}
    monkeypatch.setattr(records, "record_dict", lambda *_args: payload)
    monkeypatch.setattr(atomic_io, "_replace", _fail("injected record replace failure"))

    with pytest.raises(OSError, match="injected record replace failure"):
        records.save(object(), SimpleNamespace(run_id="run-1"), tmp_path)

    assert path.read_text(encoding="utf-8") == old
    assert _temporary_files(path) == []

    monkeypatch.undo()
    monkeypatch.setattr(records, "record_dict", lambda *_args: payload)
    records.save(object(), SimpleNamespace(run_id="run-1"), tmp_path)
    assert path.read_text(encoding="utf-8") == json.dumps(
        payload, indent=2, sort_keys=True, ensure_ascii=False
    )


def test_raw_artifact_keeps_hash_and_old_file_on_replace_failure(tmp_path, monkeypatch) -> None:
    path = tmp_path / "run-2.points.json"
    old = "[]"
    path.write_text(old, encoding="utf-8")
    point = SimpleNamespace(index=0, x=1.0, y=0.25, shots=4, counts=(3, 1))
    monkeypatch.setattr(atomic_io, "_replace", _fail("injected raw replace failure"))

    with pytest.raises(OSError, match="injected raw replace failure"):
        records.raw_writer(tmp_path)("run-2", [point])

    assert path.read_text(encoding="utf-8") == old
    assert _temporary_files(path) == []

    monkeypatch.undo()
    artifact = records.raw_writer(tmp_path)("run-2", [point])
    expected = {
        "schema": records.RAW_POINTS_SCHEMA,
        "run_id": "run-2",
        "points": [
            {
                "index": 0,
                "x": 1.0,
                "y": 0.25,
                "coordinates": {},
                "acquired_at_s": None,
                "backend_sequence": None,
                "shots": 4,
                "counts": [3, 1],
            }
        ],
    }
    assert path.read_text(encoding="utf-8") == json.dumps(expected, indent=2, sort_keys=True)
    assert artifact.sha256 == sha256_of(expected)
    assert artifact.path == path.name


def test_raw_writer_v2_round_trips_full_live_point_telemetry(tmp_path) -> None:
    run_id = RunId("20260810-000000-raw-000000000000000000000001")
    point = LivePoint(
        run_id=run_id,
        index=0,
        x=1.25,
        y=0.5,
        shots=4,
        counts=(0, 1, 2, 1),
        readout_qubits=(3, 7),
        per_qubit_counts=((2, 2), (1, 3)),
        per_qubit_photon_histograms=((1, 1, 2), (0, 1, 2, 1)),
        photon_count_threshold=2,
        coordinates=(1.25, 0.75),
        axis_addresses=("raman.time", "raman.amplitude"),
        acquired_at_s=123.5,
        backend_sequence=9,
    )

    artifact = records.raw_writer(tmp_path)(run_id, [point])
    payload = json.loads((tmp_path / artifact.path).read_text(encoding="utf-8"))

    assert payload == {
        "schema": records.RAW_POINTS_SCHEMA,
        "run_id": str(run_id),
        "points": [point.to_event()],
    }
    assert records.raw_point_rows(payload) == [point.to_event()]
    assert artifact.sha256 == sha256_of(payload)


def test_raw_point_rows_reads_v2_envelope_and_legacy_list() -> None:
    row = {"index": 0, "x": 1.0, "y": 0.25, "shots": 4, "counts": [3, 1]}
    envelope = {
        "schema": records.RAW_POINTS_SCHEMA,
        "run_id": "20260810-000000-run-000000000000000000000000",
        "points": [row],
    }

    assert records.raw_point_rows(envelope) == [row]
    assert records.raw_point_rows([row]) == [row]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"schema": "tisl.raw-points/v1", "points": []},
        {"schema": records.RAW_POINTS_SCHEMA, "points": {}},
        {"schema": records.RAW_POINTS_SCHEMA, "points": [1]},
    ],
)
def test_raw_point_rows_rejects_malformed_artifacts(payload) -> None:
    with pytest.raises(ValueError, match="raw point"):
        records.raw_point_rows(payload)


def test_calibration_replace_failure_preserves_old_baseline_and_cleans_temp(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "calibration.json"
    _calibration_store(1.0).save(path)
    old = path.read_bytes()
    monkeypatch.setattr(
        atomic_io,
        "_replace",
        _fail("injected calibration replace failure"),
    )

    with pytest.raises(OSError, match="injected calibration replace failure"):
        _calibration_store(2.0).save(path)

    assert path.read_bytes() == old
    assert CalibrationStore.load(path).values["raman.t_pi_us"].value == 1.0
    assert _temporary_files(path) == []
