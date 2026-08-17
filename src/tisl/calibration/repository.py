"""Calibration state store: SQLite (stdlib), two tiers, append-only journal.

This is the write source for the value tier state machine (AUTOCAL_DESIGN §3.2)
and the projection source for node freshness (§3.1, derived — never stored).
SQLite gives one transactional serialisation point across threads *and* the
CLI / service / GUI processes that share the file; the same reasoning as
``service/persistence.py``.  A ``:memory:`` path keeps one connection for the
object's lifetime (tests, ephemeral service); a file path opens a short-lived
connection per operation so several processes can share it safely.

Only ``accept()`` can promote a value to ``baseline``, and it does so through
the single :func:`tisl.calibration.store.baseline_gate` — the same rule the
in-memory ``CalibrationStore`` enforces.  Everything else lands in ``staged``.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Protocol

from ..contracts import (
    CalibrationEntry,
    CalibrationRejected,
    DataSource,
    Proposal,
    ProposalGuards,
    Tier,
    ValueRecord,
    View,
    sha256_of,
)
from .autocal import TrustedEvidence
from .graph import CalibrationState
from .store import MIN_FIT_QUALITY, baseline_gate

SCHEMA_VERSION = 1
STORE_SCHEMA_ID = "tisl.calibration-store/v1"
MEMORY_PATH = ":memory:"

_DDL = """
CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS parameter_values (
  value_id        INTEGER PRIMARY KEY,
  key             TEXT NOT NULL,
  scope_kind      TEXT NOT NULL,
  scope_label     TEXT NOT NULL DEFAULT '',
  tier            TEXT NOT NULL,
  value           REAL NOT NULL,
  unit            TEXT NOT NULL,
  data_source     TEXT NOT NULL,
  r_squared       REAL,
  measured_by_run TEXT,
  procedure_kind  TEXT,
  analysis        TEXT,
  node_id         TEXT,
  graph_sha256    TEXT,
  maintain_id     TEXT,
  recorded_at     REAL NOT NULL,
  valid_hours     REAL NOT NULL,
  content_hash    TEXT NOT NULL,
  upstream_hashes TEXT NOT NULL,
  reason          TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_pv_key_tier_time ON parameter_values(key, tier, recorded_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS ux_pv_current ON parameter_values(key, tier)
  WHERE tier IN ('staged', 'baseline');
CREATE TABLE IF NOT EXISTS calibration_journal (
  seq        INTEGER PRIMARY KEY,
  at         REAL NOT NULL,
  event      TEXT NOT NULL,
  value_id   INTEGER NOT NULL REFERENCES parameter_values(value_id),
  key        TEXT NOT NULL,
  tier_from  TEXT,
  tier_to    TEXT,
  actor      TEXT NOT NULL,
  detail     TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS maintain_runs (
  maintain_id  TEXT PRIMARY KEY,
  target       TEXT NOT NULL,
  scope_label  TEXT NOT NULL DEFAULT '',
  view         TEXT NOT NULL,
  graph_sha256 TEXT NOT NULL,
  started_at   REAL NOT NULL,
  ended_at     REAL,
  plan_json    TEXT NOT NULL,
  outcome      TEXT,
  claim_level  TEXT,
  report_json  TEXT
);
CREATE TABLE IF NOT EXISTS maintain_node_outcomes (
  outcome_id   INTEGER PRIMARY KEY,
  maintain_id  TEXT NOT NULL REFERENCES maintain_runs(maintain_id),
  instance_id  TEXT NOT NULL,
  node_id      TEXT NOT NULL,
  attempt      INTEGER NOT NULL,
  iteration    INTEGER NOT NULL,
  phase        TEXT NOT NULL,
  outcome      TEXT NOT NULL,
  fault_kind   TEXT,
  run_ids      TEXT NOT NULL,
  quantities   TEXT NOT NULL,
  verdict      TEXT NOT NULL,
  started_at   REAL NOT NULL,
  ended_at     REAL
);
"""
_TABLES = ("metadata", "parameter_values", "calibration_journal", "maintain_runs", "maintain_node_outcomes")
#: Expected columns per table — verified on open so a file with the right *names*
#: but the wrong shape fails closed instead of raising OperationalError mid-flight.
_EXPECTED_COLUMNS: dict[str, tuple[str, ...]] = {
    "metadata": ("key", "value"),
    "parameter_values": (
        "value_id", "key", "scope_kind", "scope_label", "tier", "value", "unit", "data_source", "r_squared",
        "measured_by_run", "procedure_kind", "analysis", "node_id", "graph_sha256", "maintain_id",
        "recorded_at", "valid_hours", "content_hash", "upstream_hashes", "reason",
    ),
    "calibration_journal": ("seq", "at", "event", "value_id", "key", "tier_from", "tier_to", "actor", "detail"),
    "maintain_runs": (
        "maintain_id", "target", "scope_label", "view", "graph_sha256", "started_at", "ended_at",
        "plan_json", "outcome", "claim_level", "report_json",
    ),
    "maintain_node_outcomes": (
        "outcome_id", "maintain_id", "instance_id", "node_id", "attempt", "iteration", "phase", "outcome",
        "fault_kind", "run_ids", "quantities", "verdict", "started_at", "ended_at",
    ),
}
_COLUMNS = (
    "value_id", "key", "scope_kind", "scope_label", "tier", "value", "unit", "data_source", "r_squared",
    "measured_by_run", "procedure_kind", "analysis", "node_id", "graph_sha256", "maintain_id",
    "recorded_at", "valid_hours", "content_hash", "upstream_hashes", "reason",
)


class CalibrationStoreError(RuntimeError):
    """The store file is unusable (schema mismatch, corruption, wrong version)."""


class CalibrationRepository(Protocol):
    """The port planner / staleness / runner depend on.  SQLite is the only production impl."""

    def latest(self, key: str, *, view: View) -> ValueRecord | None: ...
    def snapshot(self, keys: Iterable[str], *, view: View) -> dict[str, ValueRecord]: ...
    def history(self, key: str, *, limit: int = 100) -> tuple[ValueRecord, ...]: ...
    def propose(
        self, proposal: Proposal, *, actor: str, now: float, guards: ProposalGuards | None = None,
    ) -> ValueRecord: ...
    def propose_all(
        self, proposals: Iterable[tuple[Proposal, ProposalGuards | None]], *, actor: str, now: float,
    ) -> tuple[ValueRecord, ...]: ...
    def accept(self, key: str, evidence: TrustedEvidence, *, actor: str, now: float) -> ValueRecord: ...
    def seed(
        self, key: str, value: float, *, actor: str, now: float, valid_hours: float, note: str = "",
    ) -> ValueRecord: ...
    def as_of(self, at: float, *, view: View) -> dict[str, ValueRecord]: ...
    def states(self, keys: Iterable[str], *, view: View) -> dict[str, CalibrationState]: ...


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def content_hash_of(
    *, key: str, value: float, unit: str, data_source: DataSource, measured_by_run: str | None,
    recorded_at: float, r_squared: float | None,
) -> str:
    """The identity downstream nodes compare against (``upstream_hash_changed``)."""
    return sha256_of({
        "key": key, "value": value, "unit": unit, "data_source": data_source.value,
        "measured_by_run": measured_by_run, "recorded_at": recorded_at, "r_squared": r_squared,
    })


def _row_to_record(row: sqlite3.Row) -> ValueRecord:
    return ValueRecord(
        value_id=int(row["value_id"]),
        key=str(row["key"]),
        tier=Tier(row["tier"]),
        value=float(row["value"]),
        unit=str(row["unit"]),
        data_source=DataSource(row["data_source"]),
        r_squared=None if row["r_squared"] is None else float(row["r_squared"]),
        measured_by_run=row["measured_by_run"],
        procedure_kind=row["procedure_kind"],
        analysis=row["analysis"],
        node_id=row["node_id"],
        graph_sha256=row["graph_sha256"],
        maintain_id=row["maintain_id"],
        recorded_at=float(row["recorded_at"]),
        valid_hours=float(row["valid_hours"]),
        content_hash=str(row["content_hash"]),
        upstream_hashes=tuple(sorted((str(k), str(v)) for k, v in json.loads(row["upstream_hashes"]).items())),
        reason=str(row["reason"]),
        scope_kind=str(row["scope_kind"]),
        scope_label=str(row["scope_label"]),
    )


class SqliteCalibrationRepository:
    """See the module docstring.  Every public method is one transaction."""

    def __init__(self, path: str | Path = MEMORY_PATH, *, min_fit_quality: float = MIN_FIT_QUALITY) -> None:
        self._path = str(path)
        self._lock = threading.RLock()
        self._min_fit_quality = min_fit_quality
        self._memory: sqlite3.Connection | None = None
        if self._path == MEMORY_PATH:
            self._memory = self._open()
        # Schema creation runs outside the BEGIN/COMMIT wrapper: ``executescript``
        # manages its own transaction and would otherwise close ours early.
        with self._lock:
            connection = self._memory if self._memory is not None else self._open()
            try:
                self._ensure_schema(connection)
            finally:
                if self._memory is None:
                    connection.close()

    # --- connection management --------------------------------------------------

    @property
    def path(self) -> str:
        return self._path

    @property
    def persistent(self) -> bool:
        return self._path != MEMORY_PATH

    def _open(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path, isolation_level=None, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        if self.persistent:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        """One serialised transaction: BEGIN IMMEDIATE … COMMIT / ROLLBACK."""
        with self._lock:
            connection = self._memory if self._memory is not None else self._open()
            try:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    yield connection
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
                connection.execute("COMMIT")
            finally:
                if self._memory is None:
                    connection.close()

    def close(self) -> None:
        with self._lock:
            if self._memory is not None:
                self._memory.close()
                self._memory = None

    def _ensure_schema(self, connection: sqlite3.Connection) -> None:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version == 0:
            connection.executescript(_DDL)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            connection.execute(
                "INSERT OR IGNORE INTO metadata(key, value) VALUES ('schema_id', ?)", (STORE_SCHEMA_ID,)
            )
        elif version != SCHEMA_VERSION:
            raise CalibrationStoreError(
                f"calibration store {self._path} has schema version {version}; this build expects {SCHEMA_VERSION}"
            )
        self._verify_schema(connection)

    def _verify_schema(self, connection: sqlite3.Connection) -> None:
        names = {
            row["name"] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        missing = sorted(set(_TABLES) - names)
        if missing:
            raise CalibrationStoreError(f"calibration store {self._path} is missing tables {missing}")
        for table, expected in _EXPECTED_COLUMNS.items():
            actual = tuple(row["name"] for row in connection.execute(f"PRAGMA table_info({table})"))  # noqa: S608
            if set(expected) - set(actual):
                raise CalibrationStoreError(
                    f"calibration store {self._path}: table {table} lacks columns "
                    f"{sorted(set(expected) - set(actual))}"
                )
        index_rows = connection.execute("PRAGMA index_list(parameter_values)").fetchall()
        current = next((row for row in index_rows if row["name"] == "ux_pv_current"), None)
        if current is None or int(current["unique"]) != 1 or int(current["partial"]) != 1:
            raise CalibrationStoreError(
                f"calibration store {self._path} lacks the partial UNIQUE current-value index ux_pv_current"
            )
        indexed = [row["name"] for row in connection.execute("PRAGMA index_info(ux_pv_current)")]
        if indexed != ["key", "tier"]:
            raise CalibrationStoreError(
                f"calibration store {self._path}: ux_pv_current must index (key, tier), found {indexed}"
            )

    # --- reads -------------------------------------------------------------------

    @staticmethod
    def _latest_in(connection: sqlite3.Connection, key: str, view: View) -> ValueRecord | None:
        tiers = ("staged", "baseline") if view is View.STAGED else ("baseline",)
        for tier in tiers:
            row = connection.execute(
                "SELECT * FROM parameter_values WHERE key = ? AND tier = ? ORDER BY recorded_at DESC LIMIT 1",
                (key, tier),
            ).fetchone()
            if row is not None:
                return _row_to_record(row)
        return None

    def latest(self, key: str, *, view: View) -> ValueRecord | None:
        with self._connection() as connection:
            return self._latest_in(connection, key, view)

    def snapshot(self, keys: Iterable[str], *, view: View) -> dict[str, ValueRecord]:
        with self._connection() as connection:
            result: dict[str, ValueRecord] = {}
            for key in keys:
                record = self._latest_in(connection, key, view)
                if record is not None:
                    result[key] = record
            return result

    def history(self, key: str, *, limit: int = 100) -> tuple[ValueRecord, ...]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM parameter_values WHERE key = ? ORDER BY value_id DESC LIMIT ?",
                (key, int(limit)),
            ).fetchall()
            return tuple(_row_to_record(row) for row in rows)

    def as_of(self, at: float, *, view: View) -> dict[str, ValueRecord]:
        """Values that were current at wall-clock ``at`` (reconstructed from the journal)."""
        with self._connection() as connection:
            keys = [row["key"] for row in connection.execute("SELECT DISTINCT key FROM parameter_values")]
            result: dict[str, ValueRecord] = {}
            for key in keys:
                record = self._current_at(connection, key, at, view)
                if record is not None:
                    result[key] = record
            return result

    @staticmethod
    def _current_at(connection: sqlite3.Connection, key: str, at: float, view: View) -> ValueRecord | None:
        wanted = ("staged", "baseline") if view is View.STAGED else ("baseline",)
        for tier in wanted:
            # A row was current in ``tier`` at ``at`` if it entered that tier at or before
            # ``at`` and had not left it (superseded / promoted) by then.  The record is
            # reported with the tier it held *then*, not the row's present tier.
            row = connection.execute(
                """
                SELECT pv.* FROM parameter_values pv
                JOIN calibration_journal enter
                  ON enter.value_id = pv.value_id AND enter.tier_to = ? AND enter.at <= ?
                WHERE pv.key = ?
                  AND NOT EXISTS (
                    SELECT 1 FROM calibration_journal leave
                    WHERE leave.value_id = pv.value_id AND leave.tier_from = ? AND leave.at <= ? AND leave.seq > enter.seq
                  )
                ORDER BY enter.seq DESC LIMIT 1
                """,
                (tier, at, key, tier, at),
            ).fetchone()
            if row is not None:
                return replace(_row_to_record(row), tier=Tier(tier))
        return None

    def states(self, keys: Iterable[str], *, view: View) -> dict[str, CalibrationState]:
        return {
            key: CalibrationState(record.content_hash, record.recorded_at_h, record.upstream_hashes)
            for key, record in self.snapshot(keys, view=view).items()
        }

    # --- writes: the tier state machine ------------------------------------------------

    def _journal(
        self, connection: sqlite3.Connection, *, at: float, event: str, value_id: int, key: str,
        tier_from: Tier | None, tier_to: Tier | None, actor: str, detail: dict[str, Any] | None = None,
    ) -> None:
        connection.execute(
            "INSERT INTO calibration_journal(at, event, value_id, key, tier_from, tier_to, actor, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                at, event, value_id, key,
                None if tier_from is None else tier_from.value,
                None if tier_to is None else tier_to.value,
                actor, _canonical(detail or {}),
            ),
        )

    def _insert(self, connection: sqlite3.Connection, proposal: Proposal, *, tier: Tier, now: float, reason: str) -> int:
        digest = content_hash_of(
            key=proposal.key, value=proposal.value, unit=proposal.unit, data_source=proposal.data_source,
            measured_by_run=proposal.measured_by_run, recorded_at=now, r_squared=proposal.r_squared,
        )
        cursor = connection.execute(
            "INSERT INTO parameter_values(key, scope_kind, scope_label, tier, value, unit, data_source, r_squared, "
            "measured_by_run, procedure_kind, analysis, node_id, graph_sha256, maintain_id, recorded_at, "
            "valid_hours, content_hash, upstream_hashes, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                proposal.key, proposal.scope_kind, proposal.scope_label, tier.value, proposal.value, proposal.unit,
                proposal.data_source.value, proposal.r_squared, proposal.measured_by_run, proposal.procedure_kind,
                proposal.analysis, proposal.node_id, proposal.graph_sha256, proposal.maintain_id, now,
                proposal.valid_hours, digest, _canonical(dict(proposal.upstream_hashes)), reason,
            ),
        )
        return int(cursor.lastrowid or 0)

    def _supersede(self, connection: sqlite3.Connection, key: str, tier: Tier, *, now: float, actor: str) -> None:
        row = connection.execute(
            "SELECT value_id FROM parameter_values WHERE key = ? AND tier = ?", (key, tier.value),
        ).fetchone()
        if row is None:
            return
        connection.execute(
            "UPDATE parameter_values SET tier = ? WHERE value_id = ?", (Tier.SUPERSEDED.value, row["value_id"]),
        )
        self._journal(
            connection, at=now, event="superseded", value_id=int(row["value_id"]), key=key,
            tier_from=tier, tier_to=Tier.SUPERSEDED, actor=actor,
        )

    def _guard_reason(
        self, connection: sqlite3.Connection, proposal: Proposal, guards: ProposalGuards | None,
    ) -> tuple[str | None, tuple[str, ...]]:
        """T2-1 guards.  Returns (rejection reason or None, informational notes)."""
        notes: list[str] = []
        if guards is None:
            return None, ()
        if guards.min_quality is not None and (
            proposal.r_squared is None or proposal.r_squared < guards.min_quality
        ):
            return f"fit quality {proposal.r_squared!r} below the node's min_quality {guards.min_quality:g}", ()
        if guards.bounds is not None:
            low, high = guards.bounds
            if not low <= proposal.value <= high:
                return f"value {proposal.value:g} outside bounds [{low:g}, {high:g}]", ()
        current = self._latest_in(connection, proposal.key, View.STAGED)
        if current is not None:
            delta = abs(proposal.value - current.value)
            if guards.max_delta is not None and delta > guards.max_delta:
                return f"change {delta:g} exceeds max_delta {guards.max_delta:g} (current {current.value:g})", ()
            if guards.drift_threshold is not None and delta > guards.drift_threshold:
                notes.append(f"drift {delta:g} exceeds drift_threshold {guards.drift_threshold:g}")
        return None, tuple(notes)

    def propose(
        self, proposal: Proposal, *, actor: str, now: float, guards: ProposalGuards | None = None,
    ) -> ValueRecord:
        """T2-1 / T2-2: stage the value or record why it was rejected — never silently drop it."""
        with self._connection() as connection:
            reason, notes = self._guard_reason(connection, proposal, guards)
            if reason is not None:
                value_id = self._insert(connection, proposal, tier=Tier.REJECTED, now=now, reason=reason)
                self._journal(
                    connection, at=now, event="rejected", value_id=value_id, key=proposal.key,
                    tier_from=Tier.PROPOSED, tier_to=Tier.REJECTED, actor=actor, detail={"reason": reason},
                )
                return self._record(connection, value_id)
            self._supersede(connection, proposal.key, Tier.STAGED, now=now, actor=actor)
            value_id = self._insert(connection, proposal, tier=Tier.STAGED, now=now, reason="; ".join(notes))
            self._journal(
                connection, at=now, event="staged", value_id=value_id, key=proposal.key,
                tier_from=Tier.PROPOSED, tier_to=Tier.STAGED, actor=actor, detail={"notes": list(notes)},
            )
            return self._record(connection, value_id)

    def propose_all(
        self,
        proposals: Iterable[tuple[Proposal, ProposalGuards | None]],
        *,
        actor: str,
        now: float,
    ) -> tuple[ValueRecord, ...]:
        """Stage a node's proposals as one atomic decision.

        Either every proposal passes its guards and all are staged in one transaction,
        or none is staged: the rejected ones are recorded as ``rejected`` rows (audit)
        and the passing ones are recorded as ``rejected`` too with the reason that a
        sibling failed — a node never leaves half a calibration behind.
        """
        items = list(proposals)
        with self._connection() as connection:
            verdicts = [self._guard_reason(connection, proposal, guards) for proposal, guards in items]
            failed = [reason for reason, _ in verdicts if reason is not None]
            records: list[ValueRecord] = []
            if failed:
                for (proposal, _), (reason, _notes) in zip(items, verdicts, strict=True):
                    why = reason if reason is not None else f"sibling proposal rejected: {failed[0]}"
                    value_id = self._insert(connection, proposal, tier=Tier.REJECTED, now=now, reason=why)
                    self._journal(
                        connection, at=now, event="rejected", value_id=value_id, key=proposal.key,
                        tier_from=Tier.PROPOSED, tier_to=Tier.REJECTED, actor=actor, detail={"reason": why},
                    )
                    records.append(self._record(connection, value_id))
                return tuple(records)
            for (proposal, _), (_reason, notes) in zip(items, verdicts, strict=True):
                self._supersede(connection, proposal.key, Tier.STAGED, now=now, actor=actor)
                value_id = self._insert(connection, proposal, tier=Tier.STAGED, now=now, reason="; ".join(notes))
                self._journal(
                    connection, at=now, event="staged", value_id=value_id, key=proposal.key,
                    tier_from=Tier.PROPOSED, tier_to=Tier.STAGED, actor=actor, detail={"notes": list(notes)},
                )
                records.append(self._record(connection, value_id))
            return tuple(records)

    def seed(
        self, key: str, value: float, *, actor: str, now: float, valid_hours: float, note: str = "",
    ) -> ValueRecord:
        """T2-4: an operator-supplied value.  Staged, ``manual``, never eligible for baseline."""
        proposal = Proposal(
            key=key, value=value, data_source=DataSource.MANUAL, valid_hours=valid_hours,
            procedure_kind="manual",
        )
        with self._connection() as connection:
            self._supersede(connection, key, Tier.STAGED, now=now, actor=actor)
            value_id = self._insert(connection, proposal, tier=Tier.STAGED, now=now, reason=note)
            self._journal(
                connection, at=now, event="seeded", value_id=value_id, key=key,
                tier_from=None, tier_to=Tier.STAGED, actor=actor, detail={"note": note},
            )
            return self._record(connection, value_id)

    def accept(self, key: str, evidence: TrustedEvidence, *, actor: str, now: float) -> ValueRecord:
        """T2-3: promote the staged value to baseline.  Requires server-side ``TrustedEvidence``
        matching the staged provenance and passes the one and only ``baseline_gate``."""
        if not isinstance(evidence, TrustedEvidence):
            raise CalibrationRejected("accept requires server-side TrustedEvidence, not a request dictionary")
        with self._connection() as connection:
            staged = self._latest_in(connection, key, View.STAGED)
            if staged is None or staged.tier is not Tier.STAGED:
                raise CalibrationRejected(f"{key}: nothing is staged, so nothing can be accepted")
            if staged.data_source is not DataSource.REAL:
                raise CalibrationRejected(f"{key}: staged value has data_source={staged.data_source}; only real measurements can be accepted")
            if staged.measured_by_run != evidence.run_id or staged.content_hash != evidence.content_hash:
                raise CalibrationRejected(f"{key}: staged provenance does not match the trusted evidence")
            entry = CalibrationEntry(
                key=key, value=staged.value, data_source=staged.data_source,
                r_squared=staged.r_squared if staged.r_squared is not None else 0.0,
                measured_by_run=staged.measured_by_run or "", valid_hours=staged.valid_hours,
                recorded_at_h=staged.recorded_at_h,
            )
            reason = baseline_gate(entry, min_fit_quality=self._min_fit_quality)
            if reason is not None:
                self._journal(
                    connection, at=now, event="rejected", value_id=staged.value_id, key=key,
                    tier_from=Tier.STAGED, tier_to=Tier.STAGED, actor=actor, detail={"reason": reason},
                )
                raise CalibrationRejected(f"{key}: {reason}")
            self._supersede(connection, key, Tier.BASELINE, now=now, actor=actor)
            connection.execute(
                "UPDATE parameter_values SET tier = ? WHERE value_id = ?", (Tier.BASELINE.value, staged.value_id),
            )
            self._journal(
                connection, at=now, event="accepted", value_id=staged.value_id, key=key,
                tier_from=Tier.STAGED, tier_to=Tier.BASELINE, actor=actor,
                detail={"run_id": evidence.run_id},
            )
            return self._record(connection, staged.value_id)

    @staticmethod
    def _record(connection: sqlite3.Connection, value_id: int) -> ValueRecord:
        row = connection.execute("SELECT * FROM parameter_values WHERE value_id = ?", (value_id,)).fetchone()
        assert row is not None
        return _row_to_record(row)

    # --- maintain execution journal (used by the runner) --------------------------------

    def begin_maintain(
        self, *, maintain_id: str, target: str, scope_label: str, view: View, graph_sha256: str,
        started_at: float, plan: dict[str, Any],
    ) -> None:
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO maintain_runs(maintain_id, target, scope_label, view, graph_sha256, started_at, plan_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (maintain_id, target, scope_label, view.value, graph_sha256, started_at, _canonical(plan)),
            )

    def record_node_outcome(
        self, *, maintain_id: str, instance_id: str, node_id: str, attempt: int, iteration: int,
        phase: str, outcome: str, fault_kind: str | None, run_ids: tuple[str, ...],
        quantities: dict[str, float], verdict: dict[str, Any], started_at: float, ended_at: float | None,
    ) -> None:
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO maintain_node_outcomes(maintain_id, instance_id, node_id, attempt, iteration, phase, "
                "outcome, fault_kind, run_ids, quantities, verdict, started_at, ended_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    maintain_id, instance_id, node_id, attempt, iteration, phase, outcome, fault_kind,
                    _canonical(list(run_ids)), _canonical(quantities), _canonical(verdict), started_at, ended_at,
                ),
            )

    def end_maintain(
        self, *, maintain_id: str, ended_at: float, outcome: str, claim_level: str, report: dict[str, Any],
    ) -> None:
        with self._connection() as connection:
            connection.execute(
                "UPDATE maintain_runs SET ended_at = ?, outcome = ?, claim_level = ?, report_json = ? "
                "WHERE maintain_id = ?",
                (ended_at, outcome, claim_level, _canonical(report), maintain_id),
            )

    def maintain_runs(self, *, limit: int = 20) -> tuple[dict[str, Any], ...]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM maintain_runs ORDER BY started_at DESC LIMIT ?", (int(limit),),
            ).fetchall()
            return tuple(
                {
                    **{name: row[name] for name in row.keys() if not name.endswith("_json")},
                    "plan": json.loads(row["plan_json"]),
                    "report": None if row["report_json"] is None else json.loads(row["report_json"]),
                }
                for row in rows
            )

    # --- operations ---------------------------------------------------------------------

    def verify(self) -> dict[str, Any]:
        """Schema, uniqueness invariant and row counts — for ``tisl autocal store verify``."""
        with self._connection() as connection:
            self._verify_schema(connection)
            duplicates = connection.execute(
                "SELECT key, tier, COUNT(*) AS n FROM parameter_values WHERE tier IN ('staged', 'baseline') "
                "GROUP BY key, tier HAVING n > 1"
            ).fetchall()
            counts = {
                table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])  # noqa: S608 - fixed table names
                for table in _TABLES
            }
            baseline_sources = {
                row["data_source"] for row in connection.execute(
                    "SELECT DISTINCT data_source FROM parameter_values WHERE tier = 'baseline'"
                )
            }
            return {
                "schema_version": SCHEMA_VERSION,
                "schema_id": STORE_SCHEMA_ID,
                "path": self._path,
                "persistent": self.persistent,
                "ok": not duplicates and baseline_sources <= {DataSource.REAL.value},
                "duplicate_current_rows": [dict(row) for row in duplicates],
                "baseline_data_sources": sorted(baseline_sources),
                "counts": counts,
            }

    def backup(self, path: str | Path) -> None:
        # The online-backup API must not run inside our BEGIN IMMEDIATE wrapper: a
        # write transaction on the source makes ``backup_step`` report LOCKED and
        # Python's ``Connection.backup`` would retry forever.  Serialise with the lock
        # only and let the backup API take its own read snapshot.
        with self._lock:
            source = self._memory if self._memory is not None else self._open()
            target = sqlite3.connect(str(path))
            try:
                source.backup(target)
            finally:
                target.close()
                if self._memory is None:
                    source.close()

    def export_json(self) -> dict[str, Any]:
        with self._connection() as connection:
            values = [dict(row) for row in connection.execute("SELECT * FROM parameter_values ORDER BY value_id")]
            journal = [dict(row) for row in connection.execute("SELECT * FROM calibration_journal ORDER BY seq")]
        return {"schema_version": STORE_SCHEMA_ID, "values": values, "journal": journal}

    def import_json(self, payload: dict[str, Any], *, actor: str) -> int:
        """Load an export into an *empty* store.  Merging two stores is a policy decision, not a
        file operation, so a non-empty target is refused."""
        if payload.get("schema_version") != STORE_SCHEMA_ID:
            raise CalibrationStoreError(f"import expects {STORE_SCHEMA_ID!r}, got {payload.get('schema_version')!r}")
        values = payload.get("values") or []
        journal = payload.get("journal") or []
        if not isinstance(values, list) or not isinstance(journal, list):
            raise CalibrationStoreError("import values and journal must be arrays")
        for index, row in enumerate(values):
            self._validate_import_row(index, row)
        self._validate_import_journal(values, journal)
        with self._connection() as connection:
            existing = int(connection.execute("SELECT COUNT(*) FROM parameter_values").fetchone()[0])
            if existing:
                raise CalibrationStoreError("import requires an empty calibration store")
            for row in values:
                connection.execute(
                    f"INSERT INTO parameter_values({', '.join(_COLUMNS)}) VALUES ({', '.join('?' for _ in _COLUMNS)})",
                    tuple(row.get(column) for column in _COLUMNS),
                )
            for row in journal:
                connection.execute(
                    "INSERT INTO calibration_journal(seq, at, event, value_id, key, tier_from, tier_to, actor, detail) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (row.get("seq"), row.get("at"), row.get("event"), row.get("value_id"), row.get("key"),
                     row.get("tier_from"), row.get("tier_to"), row.get("actor") or actor, row.get("detail") or "{}"),
                )
            return len(values)


    #: event → the tier a value must be in right after that event.
    _EVENT_TIER_TO: dict[str, Tier] = {
        "staged": Tier.STAGED, "seeded": Tier.STAGED, "rejected": Tier.REJECTED,
        "accepted": Tier.BASELINE, "superseded": Tier.SUPERSEDED, "rolled_back": Tier.SUPERSEDED,
    }

    def _validate_import_journal(self, values: list[Any], journal: list[Any]) -> None:
        """The journal is what ``as_of`` reconstructs history from, so an import must not be
        able to forge it: every row is typed, references an imported value, carries the tier
        its event implies, and the last event for each value agrees with the value's tier."""
        value_tiers: dict[int, Tier] = {}
        for row in values:
            value_tiers[int(row["value_id"])] = Tier(row["tier"])
        last_event_tier: dict[int, Tier] = {}
        seen_seq: set[int] = set()
        for index, row in enumerate(journal):
            if not isinstance(row, dict):
                raise CalibrationStoreError(f"import journal[{index}] must be an object")
            try:
                seq = int(row["seq"])
                at = float(row["at"])
                event = str(row["event"])
                value_id = int(row["value_id"])
                key = str(row["key"])
                actor = str(row.get("actor") or "")
            except (KeyError, TypeError, ValueError) as exc:
                raise CalibrationStoreError(f"import journal[{index}] is malformed: {exc}") from exc
            if seq in seen_seq or not math.isfinite(at) or not actor:
                raise CalibrationStoreError(f"import journal[{index}] is malformed: seq/at/actor")
            seen_seq.add(seq)
            if event not in self._EVENT_TIER_TO:
                raise CalibrationStoreError(f"import journal[{index}] has unknown event {event!r}")
            if value_id not in value_tiers:
                raise CalibrationStoreError(f"import journal[{index}] references value_id {value_id} that is not imported")
            tier_to = row.get("tier_to")
            if tier_to is not None and Tier(tier_to) is not self._EVENT_TIER_TO[event]:
                raise CalibrationStoreError(f"import journal[{index}] event {event!r} cannot lead to tier {tier_to!r}")
            if tier_to is not None:
                last_event_tier[value_id] = Tier(tier_to)
            row_key = next((str(v.get("key")) for v in values if int(v["value_id"]) == value_id), None)
            if row_key != key:
                raise CalibrationStoreError(f"import journal[{index}] key {key!r} does not match value {value_id}")
        for value_id, tier in value_tiers.items():
            if value_id not in last_event_tier:
                raise CalibrationStoreError(f"import value {value_id} has no journal event explaining its tier")
            if last_event_tier[value_id] is not tier:
                raise CalibrationStoreError(
                    f"import value {value_id} is tier {tier.value!r} but its last journal event says "
                    f"{last_event_tier[value_id].value!r}"
                )

    def _validate_import_row(self, index: int, row: Any) -> None:
        """An export is data from outside the trust boundary: every row must be a value the
        store could have produced itself, and a baseline row must pass the baseline gate."""
        if not isinstance(row, dict):
            raise CalibrationStoreError(f"import values[{index}] must be an object")
        try:
            tier = Tier(row.get("tier"))
            data_source = DataSource(row.get("data_source"))
            value = float(row["value"])
            recorded_at = float(row["recorded_at"])
            valid_hours = float(row["valid_hours"])
            unit = str(row.get("unit", ""))
            r_squared = None if row.get("r_squared") is None else float(row["r_squared"])
            upstream = json.loads(row.get("upstream_hashes") or "{}")
        except (KeyError, TypeError, ValueError) as exc:
            raise CalibrationStoreError(f"import values[{index}] is malformed: {exc}") from exc
        if not isinstance(upstream, dict) or valid_hours <= 0:
            raise CalibrationStoreError(f"import values[{index}] is malformed: upstream_hashes / valid_hours")
        expected = content_hash_of(
            key=str(row.get("key")), value=value, unit=unit, data_source=data_source,
            measured_by_run=row.get("measured_by_run"), recorded_at=recorded_at, r_squared=r_squared,
        )
        if row.get("content_hash") != expected:
            raise CalibrationStoreError(f"import values[{index}] content_hash does not match its fields (tampered or edited)")
        if tier is Tier.BASELINE:
            entry = CalibrationEntry(
                key=str(row.get("key")), value=value, data_source=data_source,
                r_squared=0.0 if r_squared is None else r_squared,
                measured_by_run=str(row.get("measured_by_run") or ""), valid_hours=valid_hours,
                recorded_at_h=recorded_at / 3600.0,
            )
            reason = baseline_gate(entry, min_fit_quality=self._min_fit_quality)
            if reason is not None:
                raise CalibrationStoreError(f"import values[{index}] claims tier=baseline but fails the gate: {reason}")


__all__ = [
    "MEMORY_PATH",
    "SCHEMA_VERSION",
    "STORE_SCHEMA_ID",
    "CalibrationRepository",
    "CalibrationStoreError",
    "SqliteCalibrationRepository",
    "content_hash_of",
]
