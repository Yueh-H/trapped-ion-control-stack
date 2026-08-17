"""SQLite calibration repository: the value tier state machine and its guarantees."""

import gc
import json
import sqlite3
import threading
import warnings

import pytest

from tisl.calibration.autocal import TrustedEvidence
from tisl.calibration.repository import (
    STORE_SCHEMA_ID,
    CalibrationStoreError,
    SqliteCalibrationRepository,
    content_hash_of,
)
from tisl.contracts import (
    CalibrationContractError,
    CalibrationRejected,
    DataSource,
    Proposal,
    ProposalGuards,
    Tier,
    View,
)

NOW = 1_800_000_000.0
KEY = "qubit:0.t_pi_us"


def _proposal(value=4.3, *, source=DataSource.SOFTWARE_SIM, run="run-1", r2=0.99, upstream=(), key=KEY):
    return Proposal(key, value, source, 12.0, r_squared=r2, measured_by_run=run,
                    procedure_kind="scan_fit", analysis="rabi", node_id="rabi_pi_time",
                    upstream_hashes=tuple(upstream))


@pytest.fixture
def repo():
    repository = SqliteCalibrationRepository()
    yield repository
    repository.close()


def test_schema_bootstrap_and_verify(repo, tmp_path):
    report = repo.verify()
    assert report["ok"] and report["schema_id"] == STORE_SCHEMA_ID and not report["persistent"]
    on_disk = SqliteCalibrationRepository(tmp_path / "cal.sqlite3")
    on_disk.propose(_proposal(), actor="t", now=NOW)
    assert on_disk.verify()["persistent"]
    reopened = SqliteCalibrationRepository(tmp_path / "cal.sqlite3")
    assert reopened.latest(KEY, view=View.STAGED).value == pytest.approx(4.3)
    raw = sqlite3.connect(tmp_path / "cal.sqlite3")
    raw.execute("PRAGMA user_version = 99")
    raw.close()
    with pytest.raises(CalibrationStoreError, match="schema version 99"):
        SqliteCalibrationRepository(tmp_path / "cal.sqlite3")
    raw = sqlite3.connect(tmp_path / "broken.sqlite3")
    raw.execute("PRAGMA user_version = 1")
    raw.close()
    with pytest.raises(CalibrationStoreError, match="missing tables"):
        SqliteCalibrationRepository(tmp_path / "broken.sqlite3")


def test_propose_stages_supersedes_and_journals(repo):
    first = repo.propose(_proposal(4.3), actor="t", now=NOW)
    assert first.tier is Tier.STAGED and first.unit == "us"
    assert first.content_hash == content_hash_of(
        key=KEY, value=4.3, unit="us", data_source=DataSource.SOFTWARE_SIM,
        measured_by_run="run-1", recorded_at=NOW, r_squared=0.99,
    )
    second = repo.propose(_proposal(4.5, run="run-2"), actor="t", now=NOW + 1)
    assert second.tier is Tier.STAGED
    tiers = [record.tier for record in repo.history(KEY)]
    assert tiers == [Tier.STAGED, Tier.SUPERSEDED]
    assert repo.latest(KEY, view=View.STAGED).value_id == second.value_id
    assert repo.latest(KEY, view=View.BASELINE) is None
    assert repo.snapshot([KEY, "nope"], view=View.STAGED).keys() == {KEY}
    state = repo.states([KEY], view=View.STAGED)[KEY]
    assert state.content_hash == second.content_hash and state.recorded_at_h == pytest.approx((NOW + 1) / 3600)
    exported = repo.export_json()
    events = [row["event"] for row in exported["journal"]]
    assert events == ["staged", "superseded", "staged"]


def test_guards_reject_and_record_instead_of_dropping(repo):
    repo.propose(_proposal(4.3), actor="t", now=NOW)
    guards = ProposalGuards(bounds=(0.5, 50.0), max_delta=2.0, drift_threshold=0.1, min_quality=0.9)
    rejected = repo.propose(_proposal(9.9, run="run-2"), actor="t", now=NOW + 1, guards=guards)
    assert rejected.tier is Tier.REJECTED and "max_delta" in rejected.reason
    out_of_bounds = repo.propose(_proposal(0.1, run="run-3"), actor="t", now=NOW + 2, guards=ProposalGuards(bounds=(0.5, 50.0)))
    assert out_of_bounds.tier is Tier.REJECTED and "outside bounds" in out_of_bounds.reason
    low = repo.propose(_proposal(4.4, run="run-4", r2=0.5), actor="t", now=NOW + 3, guards=guards)
    assert low.tier is Tier.REJECTED and "min_quality" in low.reason
    drifted = repo.propose(_proposal(4.5, run="run-5"), actor="t", now=NOW + 4, guards=guards)
    assert drifted.tier is Tier.STAGED and "drift" in drifted.reason
    assert repo.latest(KEY, view=View.STAGED).value == pytest.approx(4.5)
    assert [r.tier for r in repo.history(KEY)][:4] == [Tier.STAGED, Tier.REJECTED, Tier.REJECTED, Tier.REJECTED]


def test_accept_is_the_only_road_to_baseline_and_goes_through_the_gate(repo):
    with pytest.raises(CalibrationRejected, match="TrustedEvidence"):
        repo.accept(KEY, {"data_source": "real"}, actor="t", now=NOW)  # type: ignore[arg-type]
    with pytest.raises(CalibrationRejected, match="nothing is staged"):
        repo.accept(KEY, TrustedEvidence("run-1", "h"), actor="t", now=NOW)
    sim = repo.propose(_proposal(4.3), actor="t", now=NOW)
    with pytest.raises(CalibrationRejected, match="only real measurements"):
        repo.accept(KEY, TrustedEvidence("run-1", sim.content_hash), actor="t", now=NOW + 1)
    real = repo.propose(_proposal(4.4, source=DataSource.REAL, run="run-2"), actor="t", now=NOW + 2)
    with pytest.raises(CalibrationRejected, match="does not match"):
        repo.accept(KEY, TrustedEvidence("run-2", "not-the-hash"), actor="t", now=NOW + 3)
    poor = repo.propose(_proposal(4.6, source=DataSource.REAL, run="run-3", r2=0.5), actor="t", now=NOW + 4)
    with pytest.raises(CalibrationRejected, match="fit quality"):
        repo.accept(KEY, TrustedEvidence("run-3", poor.content_hash), actor="t", now=NOW + 5)
    good = repo.propose(_proposal(4.5, source=DataSource.REAL, run="run-4"), actor="t", now=NOW + 6)
    accepted = repo.accept(KEY, TrustedEvidence("run-4", good.content_hash), actor="t", now=NOW + 7)
    assert accepted.tier is Tier.BASELINE and accepted.value_id == good.value_id
    assert repo.latest(KEY, view=View.BASELINE).value == pytest.approx(4.5)
    assert repo.latest(KEY, view=View.STAGED).tier is Tier.BASELINE  # staged slot promoted, not duplicated
    newer = repo.propose(_proposal(4.7, source=DataSource.REAL, run="run-5"), actor="t", now=NOW + 8)
    repo.accept(KEY, TrustedEvidence("run-5", newer.content_hash), actor="t", now=NOW + 9)
    assert [r.tier for r in repo.history(KEY) if r.value_id in (good.value_id, newer.value_id)] == [Tier.BASELINE, Tier.SUPERSEDED]
    assert repo.as_of(NOW + 6.5, view=View.BASELINE) == {}
    assert repo.as_of(NOW + 7.5, view=View.BASELINE)[KEY].value == pytest.approx(4.5)
    assert repo.as_of(NOW + 10, view=View.BASELINE)[KEY].value == pytest.approx(4.7)
    assert real.tier is Tier.STAGED  # the earlier record object is a snapshot; the store moved on
    assert repo.verify()["baseline_data_sources"] == ["real"]


def test_seed_is_manual_staged_and_never_baseline(repo):
    seeded = repo.seed("global.xx_gate_us", 200.0, actor="op", now=NOW, valid_hours=8, note="from the notebook")
    assert seeded.tier is Tier.STAGED and seeded.data_source is DataSource.MANUAL and seeded.procedure_kind == "manual"
    assert seeded.unit == "us" and seeded.reason == "from the notebook"
    with pytest.raises(CalibrationRejected, match="only real measurements"):
        repo.accept("global.xx_gate_us", TrustedEvidence("x", seeded.content_hash), actor="op", now=NOW + 1)
    repo.seed("global.xx_gate_us", 210.0, actor="op", now=NOW + 2, valid_hours=8)
    assert [r.tier for r in repo.history("global.xx_gate_us")] == [Tier.STAGED, Tier.SUPERSEDED]


def test_current_value_uniqueness_is_enforced_by_the_database(repo):
    repo.propose(_proposal(4.3), actor="t", now=NOW)
    with repo._connection() as connection:  # noqa: SLF001 - proving the index, not the API
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO parameter_values(key, scope_kind, tier, value, unit, data_source, recorded_at, "
                "valid_hours, content_hash, upstream_hashes) VALUES (?, 'global', 'staged', 1, '', 'manual', 0, 1, 'h', '{}')",
                (KEY,),
            )
    assert repo.verify()["ok"]


def test_concurrent_writers_do_not_corrupt_the_store(tmp_path):
    repository = SqliteCalibrationRepository(tmp_path / "cal.sqlite3")
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            for step in range(5):
                repository.propose(_proposal(1.0 + step, key=f"global.xx_gate_us.q0_q{index + 1}", run=f"r{index}-{step}"),
                                   actor=f"w{index}", now=NOW + step)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    report = repository.verify()
    assert report["ok"] and report["counts"]["parameter_values"] == 30
    for index in range(6):
        assert repository.latest(f"global.xx_gate_us.q0_q{index + 1}", view=View.STAGED).value == pytest.approx(5.0)


def test_backup_export_import_roundtrip(repo, tmp_path):
    repo.propose(_proposal(4.3), actor="t", now=NOW)
    repo.seed("global.xx_gate_us", 200.0, actor="op", now=NOW, valid_hours=8)
    repo.backup(tmp_path / "backup.sqlite3")
    restored = SqliteCalibrationRepository(tmp_path / "backup.sqlite3")
    assert restored.latest(KEY, view=View.STAGED).value == pytest.approx(4.3)
    payload = repo.export_json()
    assert payload["schema_version"] == STORE_SCHEMA_ID and len(payload["values"]) == 2
    fresh = SqliteCalibrationRepository()
    assert fresh.import_json(json.loads(json.dumps(payload)), actor="import") == 2
    assert fresh.latest("global.xx_gate_us", view=View.STAGED).data_source is DataSource.MANUAL
    with pytest.raises(CalibrationStoreError, match="empty"):
        fresh.import_json(payload, actor="import")
    with pytest.raises(CalibrationStoreError, match="import expects"):
        SqliteCalibrationRepository().import_json({"schema_version": "other"}, actor="import")
    fresh.close()
    restored.close()


def test_maintain_journal_round_trip(repo):
    repo.begin_maintain(maintain_id="m1", target="rabi_pi_time", scope_label="q0", view=View.STAGED,
                        graph_sha256="g", started_at=NOW, plan={"planned": ["rabi_pi_time[q0]"]})
    repo.record_node_outcome(maintain_id="m1", instance_id="rabi_pi_time[q0]", node_id="rabi_pi_time",
                             attempt=1, iteration=0, phase="finalized", outcome="succeeded", fault_kind=None,
                             run_ids=("r1",), quantities={"t_pi": 4.4}, verdict={"accepted": True, "reasons": []},
                             started_at=NOW, ended_at=NOW + 1)
    repo.end_maintain(maintain_id="m1", ended_at=NOW + 2, outcome="completed", claim_level="software_simulated",
                      report={"ok": True})
    runs = repo.maintain_runs()
    assert runs[0]["maintain_id"] == "m1" and runs[0]["report"] == {"ok": True} and runs[0]["plan"]["planned"]


def test_proposal_contract_rejects_bad_values():
    with pytest.raises(CalibrationContractError, match="finite"):
        Proposal(KEY, float("nan"), DataSource.REAL, 1.0)
    with pytest.raises(CalibrationContractError, match="valid_hours"):
        Proposal(KEY, 1.0, DataSource.REAL, 0.0)
    with pytest.raises(CalibrationContractError, match="r_squared"):
        Proposal(KEY, 1.0, DataSource.REAL, 1.0, r_squared=1.5)
    with pytest.raises(CalibrationContractError, match="scope_kind"):
        Proposal(KEY, 1.0, DataSource.REAL, 1.0, scope_kind="ion")


def test_memory_store_closes_its_connection_before_garbage_collection():
    gc.collect()  # flush garbage from earlier tests so only this store is under observation
    repository = SqliteCalibrationRepository()
    repository.propose(_proposal(), actor="t", now=NOW)
    repository.close()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        del repository
        gc.collect()
    assert not [w for w in caught if issubclass(w.category, ResourceWarning)]


def test_import_refuses_rows_that_bypass_the_baseline_gate_or_are_tampered(repo):
    repo.propose(_proposal(4.3), actor="t", now=NOW)
    payload = repo.export_json()
    forged = json.loads(json.dumps(payload))
    forged["values"][0]["tier"] = "baseline"  # manual/sim row promoted by hand
    with pytest.raises(CalibrationStoreError, match="claims tier=baseline but fails the gate"):
        SqliteCalibrationRepository().import_json(forged, actor="import")
    edited = json.loads(json.dumps(payload))
    edited["values"][0]["value"] = 99.0  # value edited, hash left as exported
    with pytest.raises(CalibrationStoreError, match="content_hash does not match"):
        SqliteCalibrationRepository().import_json(edited, actor="import")
    junk = json.loads(json.dumps(payload))
    junk["values"][0]["tier"] = "golden"
    with pytest.raises(CalibrationStoreError, match="malformed"):
        SqliteCalibrationRepository().import_json(junk, actor="import")
    with pytest.raises(CalibrationStoreError, match="must be arrays"):
        SqliteCalibrationRepository().import_json({"schema_version": STORE_SCHEMA_ID, "values": "x"}, actor="import")


def test_as_of_reports_the_tier_that_was_active_then(repo):
    good = repo.propose(_proposal(4.5, source=DataSource.REAL, run="run-4"), actor="t", now=NOW)
    repo.accept(KEY, TrustedEvidence("run-4", good.content_hash), actor="t", now=NOW + 1)
    newer = repo.propose(_proposal(4.7, source=DataSource.REAL, run="run-5"), actor="t", now=NOW + 2)
    repo.accept(KEY, TrustedEvidence("run-5", newer.content_hash), actor="t", now=NOW + 3)
    then = repo.as_of(NOW + 1.5, view=View.BASELINE)[KEY]
    assert then.value == pytest.approx(4.5) and then.tier is Tier.BASELINE
    assert repo.latest(KEY, view=View.BASELINE).value == pytest.approx(4.7)
    staged_then = repo.as_of(NOW + 0.5, view=View.STAGED)[KEY]
    assert staged_then.tier is Tier.STAGED and staged_then.value == pytest.approx(4.5)


def test_schema_verification_checks_columns_and_the_partial_unique_index(tmp_path):
    lookalike = tmp_path / "lookalike.sqlite3"
    raw = sqlite3.connect(lookalike)
    raw.executescript(
        """
        CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE parameter_values(key TEXT, tier TEXT);
        CREATE UNIQUE INDEX ux_pv_current ON parameter_values(key, tier);
        CREATE TABLE calibration_journal(x TEXT);
        CREATE TABLE maintain_runs(x TEXT);
        CREATE TABLE maintain_node_outcomes(x TEXT);
        PRAGMA user_version = 1;
        """
    )
    raw.close()
    with pytest.raises(CalibrationStoreError, match="lacks columns"):
        SqliteCalibrationRepository(lookalike)
    good = SqliteCalibrationRepository(tmp_path / "good.sqlite3")
    good.close()
    raw = sqlite3.connect(tmp_path / "good.sqlite3")
    raw.executescript("DROP INDEX ux_pv_current; CREATE INDEX ux_pv_current ON parameter_values(key, tier);")
    raw.close()
    with pytest.raises(CalibrationStoreError, match="partial UNIQUE"):
        SqliteCalibrationRepository(tmp_path / "good.sqlite3")


def test_import_validates_the_journal_it_reconstructs_history_from(repo):
    good = repo.propose(_proposal(4.5, source=DataSource.REAL, run="run-4"), actor="t", now=NOW)
    repo.accept(KEY, TrustedEvidence("run-4", good.content_hash), actor="t", now=NOW + 1)
    payload = repo.export_json()
    assert SqliteCalibrationRepository().import_json(json.loads(json.dumps(payload)), actor="i") == 1
    forged = json.loads(json.dumps(payload))
    forged["values"][0]["tier"] = "superseded"  # the row's tier no longer matches its last journal event
    with pytest.raises(CalibrationStoreError, match="last journal event"):
        SqliteCalibrationRepository().import_json(forged, actor="i")
    dangling = json.loads(json.dumps(payload))
    dangling["journal"].append({"seq": 99, "at": NOW, "event": "accepted", "value_id": 999, "key": KEY,
                               "tier_from": "staged", "tier_to": "baseline", "actor": "x", "detail": "{}"})
    with pytest.raises(CalibrationStoreError, match="not imported"):
        SqliteCalibrationRepository().import_json(dangling, actor="i")
    wrong_event = json.loads(json.dumps(payload))
    wrong_event["journal"][0]["event"] = "teleported"
    with pytest.raises(CalibrationStoreError, match="unknown event"):
        SqliteCalibrationRepository().import_json(wrong_event, actor="i")
    inconsistent = json.loads(json.dumps(payload))
    inconsistent["journal"][0]["tier_to"] = "baseline"  # a 'staged' event cannot land in baseline
    with pytest.raises(CalibrationStoreError, match="cannot lead to tier"):
        SqliteCalibrationRepository().import_json(inconsistent, actor="i")
    orphan = json.loads(json.dumps(payload))
    orphan["journal"] = []
    with pytest.raises(CalibrationStoreError, match="no journal event"):
        SqliteCalibrationRepository().import_json(orphan, actor="i")
