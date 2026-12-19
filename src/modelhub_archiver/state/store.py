"""SQLite state: one row per (repo, HF commit), history, events, tombstones, run lock.

The database runs in WAL mode with ``PRAGMA user_version`` as its schema version.
Integers that may exceed 64 bits (USDFC and wei amounts) are stored as decimal
text. Times are UTC ISO-8601 strings taken from the injected Clock.

Every write runs in one ``BEGIN IMMEDIATE`` transaction, so a crash leaves either
the old or the new state of a row and never half of it.
"""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import IO, NamedTuple

from ..core.diagnostics import sanitize, sanitize_detail
from ..core.errors import ArchiverError
from ..core.model import Row, Stage, Status
from ..core.ports import Clock

SCHEMA_VERSION: int = 1

STAGE_ORDER: tuple[Stage, ...] = tuple(Stage)

_SCHEMA: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS revisions (
        repo TEXT NOT NULL,
        hf_commit TEXT NOT NULL,
        stage TEXT NOT NULL,
        status TEXT NOT NULL,
        size_bytes INTEGER NOT NULL DEFAULT 0,
        downloaded_bytes INTEGER NOT NULL DEFAULT 0,
        uploaded_bytes INTEGER NOT NULL DEFAULT 0,
        info_hash TEXT,
        piece_cids TEXT NOT NULL DEFAULT '[]',
        bundle_cid TEXT,
        filecoin_txs TEXT NOT NULL DEFAULT '[]',
        repo_create_tx TEXT,
        commit_push_tx TEXT,
        usdfc_spent TEXT NOT NULL DEFAULT '0',
        gas_wei TEXT NOT NULL DEFAULT '0',
        last_error TEXT,
        discovered_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        seq INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (repo, hf_commit)
    )""",
    "CREATE INDEX IF NOT EXISTS revisions_status ON revisions(status)",
    """CREATE TABLE IF NOT EXISTS history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        repo TEXT NOT NULL,
        hf_commit TEXT NOT NULL,
        at TEXT NOT NULL,
        action TEXT NOT NULL,
        stage TEXT NOT NULL,
        status TEXT NOT NULL,
        detail TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS history_repo ON history(repo, hf_commit)",
    """CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        repo TEXT NOT NULL,
        hf_commit TEXT NOT NULL,
        stage TEXT NOT NULL,
        kind TEXT NOT NULL,
        started_at TEXT NOT NULL,
        ended_at TEXT NOT NULL,
        outcome TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS events_repo ON events(repo, hf_commit, stage)",
    """CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
        BEGIN SELECT RAISE(ABORT, 'events are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
        BEGIN SELECT RAISE(ABORT, 'events are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS history_no_update BEFORE UPDATE ON history
        BEGIN SELECT RAISE(ABORT, 'history is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS history_no_delete BEFORE DELETE ON history
        BEGIN SELECT RAISE(ABORT, 'history is append-only'); END""",
    """CREATE TABLE IF NOT EXISTS tombstones (
        repo TEXT PRIMARY KEY,
        reason TEXT NOT NULL,
        at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS reservations (
        ref TEXT PRIMARY KEY,
        budget TEXT NOT NULL,
        amount TEXT NOT NULL,
        actual TEXT,
        state TEXT NOT NULL,
        reserved_at TEXT NOT NULL,
        closed_at TEXT,
        closed_window TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS reservations_budget ON reservations(budget, state)",
)

_INT_FIELDS: frozenset[str] = frozenset({"size_bytes", "downloaded_bytes", "uploaded_bytes"})
_BIG_FIELDS: frozenset[str] = frozenset({"usdfc_spent", "gas_wei"})
_TUPLE_FIELDS: frozenset[str] = frozenset({"piece_cids", "filecoin_txs"})
_OPT_STR_FIELDS: frozenset[str] = frozenset(
    {"info_hash", "bundle_cid", "repo_create_tx", "commit_push_tx", "last_error"}
)
#: Row fields that ``advance`` accepts as outputs.
OUTPUT_FIELDS: frozenset[str] = _INT_FIELDS | _BIG_FIELDS | _TUPLE_FIELDS | _OPT_STR_FIELDS

#: Statuses that ``retry`` re-arms.
RETRYABLE: frozenset[Status] = frozenset({Status.FAILED, Status.BLOCKED})


class StateError(ArchiverError):
    """The state database refused an operation."""


class StaleRow(StateError):
    """The row given is not the row stored: another writer moved it first."""


class LockHeld(StateError):
    """Another process holds the run lock."""


class HistoryEntry(NamedTuple):
    id: int
    repo: str
    hf_commit: str
    at: datetime
    action: str
    stage: Stage
    status: Status
    detail: str | None


class Event(NamedTuple):
    id: int
    repo: str
    hf_commit: str
    stage: str
    kind: str
    started_at: datetime
    ended_at: datetime
    outcome: str
    detail: str

    @property
    def seconds(self) -> float:
        return (self.ended_at - self.started_at).total_seconds()


class Tombstone(NamedTuple):
    repo: str
    reason: str
    at: datetime


#: Event kinds.
EVENT_STAGE: str = "stage"
EVENT_INTENT: str = "intent"


def utc(moment: datetime) -> datetime:
    """Return moment in UTC; a naive datetime is taken to be UTC already."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _iso(moment: datetime) -> str:
    return utc(moment).isoformat()


def _parse(text: str) -> datetime:
    return utc(datetime.fromisoformat(text))


def _stage_index(stage: Stage) -> int:
    return STAGE_ORDER.index(stage)


class RunLock:
    """An exclusive, non-blocking flock on a file beside the database.

    The kernel releases it when the holder exits or crashes, so a stale lock never
    outlives its process. A second holder, in this process or another, gets LockHeld.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._file: IO[str] | None = None

    @property
    def held(self) -> bool:
        return self._file is not None

    def acquire(self) -> None:
        if self._file is not None:
            raise LockHeld(f"run lock {self.path} is already held by this object")
        handle = open(self.path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise LockHeld(f"another process holds the run lock {self.path}") from exc
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        self._file = handle

    def release(self) -> None:
        handle, self._file = self._file, None
        if handle is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()

    def __enter__(self) -> RunLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


class StateStore:
    """Durable pipeline state over one SQLite file."""

    def __init__(self, path: str | Path, clock: Clock) -> None:
        self.path = Path(path)
        self.clock = clock
        self._conn = sqlite3.connect(str(self.path), isolation_level=None, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._migrate()

    # -- lifecycle -------------------------------------------------------------

    def _migrate(self) -> None:
        version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        if version > SCHEMA_VERSION:
            raise StateError(
                f"{self.path}: schema version {version} is newer than {SCHEMA_VERSION}"
            )
        if version == SCHEMA_VERSION:
            return
        with self.transaction() as conn:
            for statement in _SCHEMA:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @property
    def schema_version(self) -> int:
        return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    @property
    def journal_mode(self) -> str:
        return str(self._conn.execute("PRAGMA journal_mode").fetchone()[0])

    @property
    def connection(self) -> sqlite3.Connection:
        """The shared connection, for the BudgetLedger in the same database."""
        return self._conn

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> StateStore:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """One write transaction; commits on success, rolls back on any exception."""
        if self._conn.in_transaction:
            yield self._conn
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def run_lock(self) -> RunLock:
        """A lock for one run at a time; use as ``with store.run_lock(): ...``."""
        return RunLock(self.path.with_name(self.path.name + ".lock"))

    def now(self) -> datetime:
        return utc(self.clock.now())

    # -- rows ----------------------------------------------------------------------

    @staticmethod
    def _to_row(record: sqlite3.Row) -> Row:
        return Row(
            repo=record["repo"],
            hf_commit=record["hf_commit"],
            stage=Stage(record["stage"]),
            status=Status(record["status"]),
            size_bytes=int(record["size_bytes"]),
            downloaded_bytes=int(record["downloaded_bytes"]),
            uploaded_bytes=int(record["uploaded_bytes"]),
            info_hash=record["info_hash"],
            piece_cids=tuple(str(v) for v in json.loads(record["piece_cids"])),
            bundle_cid=record["bundle_cid"],
            filecoin_txs=tuple(str(v) for v in json.loads(record["filecoin_txs"])),
            repo_create_tx=record["repo_create_tx"],
            commit_push_tx=record["commit_push_tx"],
            usdfc_spent=int(record["usdfc_spent"]),
            gas_wei=int(record["gas_wei"]),
            last_error=record["last_error"],
        )

    @staticmethod
    def _columns(row: Row) -> dict[str, object]:
        return {
            "repo": row.repo,
            "hf_commit": row.hf_commit,
            "stage": row.stage.value,
            "status": row.status.value,
            "size_bytes": row.size_bytes,
            "downloaded_bytes": row.downloaded_bytes,
            "uploaded_bytes": row.uploaded_bytes,
            "info_hash": row.info_hash,
            "piece_cids": json.dumps(list(row.piece_cids)),
            "bundle_cid": row.bundle_cid,
            "filecoin_txs": json.dumps(list(row.filecoin_txs)),
            "repo_create_tx": row.repo_create_tx,
            "commit_push_tx": row.commit_push_tx,
            "usdfc_spent": str(row.usdfc_spent),
            "gas_wei": str(row.gas_wei),
            "last_error": row.last_error,
        }

    def _select(self, conn: sqlite3.Connection, repo: str, hf_commit: str) -> Row | None:
        record = conn.execute(
            "SELECT * FROM revisions WHERE repo = ? AND hf_commit = ?", (repo, hf_commit)
        ).fetchone()
        return None if record is None else self._to_row(record)

    def _history(
        self, conn: sqlite3.Connection, row: Row, action: str, detail: str | None
    ) -> None:
        conn.execute(
            "INSERT INTO history (repo, hf_commit, at, action, stage, status, detail)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (row.repo, row.hf_commit, _iso(self.now()), action,
             row.stage.value, row.status.value,
             None if detail is None else sanitize_detail(detail)),
        )

    def _write(
        self, conn: sqlite3.Connection, expected: Row, new: Row, action: str,
        detail: str | None,
    ) -> Row:
        """Replace expected with new, refusing if the stored row is not expected."""
        stored = self._select(conn, expected.repo, expected.hf_commit)
        if stored is None:
            raise StateError(f"no row for {expected.repo}@{expected.hf_commit}")
        if stored != expected:
            raise StaleRow(
                f"{expected.repo}@{expected.hf_commit}: stored row differs from the one given"
            )
        if new.last_error is not None:
            # Untrusted diagnostic text is masked before it becomes durable; the
            # returned row is the stored one, so the next write is not stale.
            new = replace(new, last_error=sanitize(new.last_error))
        columns = self._columns(new)
        assignments = ", ".join(f"{name} = :{name}" for name in columns)
        conn.execute(
            f"UPDATE revisions SET {assignments}, updated_at = :updated_at, seq = seq + 1"
            " WHERE repo = :repo AND hf_commit = :hf_commit",
            {**columns, "updated_at": _iso(self.now())},
        )
        self._history(conn, new, action, detail)
        return new

    def upsert_discovered(self, repo: str, hf_commit: str, size_bytes: int = 0) -> Row:
        """Insert a newly discovered revision, or return the stored one.

        An existing row keeps its stage and status; only a size it lacked is filled in.
        """
        if size_bytes < 0:
            raise ValueError("size_bytes must not be negative")
        with self.transaction() as conn:
            stored = self._select(conn, repo, hf_commit)
            if stored is not None:
                if stored.size_bytes == 0 and size_bytes > 0:
                    return self._write(conn, stored, replace(stored, size_bytes=size_bytes),
                                       "size", None)
                return stored
            row = Row(repo=repo, hf_commit=hf_commit, size_bytes=size_bytes)
            now = _iso(self.now())
            columns = self._columns(row)
            names = ", ".join(columns)
            values = ", ".join(f":{name}" for name in columns)
            conn.execute(
                f"INSERT INTO revisions ({names}, discovered_at, updated_at)"
                f" VALUES ({values}, :now, :now)",
                {**columns, "now": now},
            )
            self._history(conn, row, "discovered", None)
            return row

    def get(self, repo: str, hf_commit: str) -> Row | None:
        return self._select(self._conn, repo, hf_commit)

    def list_by_status(self, *statuses: Status) -> list[Row]:
        """Rows whose status is one of statuses (every row when none is given),
        oldest discovery first."""
        if statuses:
            marks = ", ".join("?" for _ in statuses)
            records = self._conn.execute(
                f"SELECT * FROM revisions WHERE status IN ({marks})"
                " ORDER BY discovered_at, rowid",
                tuple(s.value for s in statuses),
            ).fetchall()
        else:
            records = self._conn.execute(
                "SELECT * FROM revisions ORDER BY discovered_at, rowid"
            ).fetchall()
        return [self._to_row(r) for r in records]

    def list_repo(self, repo: str) -> list[Row]:
        """Every revision of repo, oldest discovery first."""
        records = self._conn.execute(
            "SELECT * FROM revisions WHERE repo = ? ORDER BY discovered_at, rowid", (repo,)
        ).fetchall()
        return [self._to_row(r) for r in records]

    def advance(
        self, row: Row, stage: Stage, outputs: Mapping[str, object] | None = None
    ) -> Row:
        """Record that stage completed with outputs, in one transaction.

        stage must come after the row's stage. outputs maps Row field names
        (see OUTPUT_FIELDS) to their new values. The row becomes ACTIVE and its
        last_error is cleared unless outputs sets one. Raises StaleRow when the
        stored row is not row.
        """
        if _stage_index(stage) <= _stage_index(row.stage):
            raise StateError(f"cannot advance {row.repo} from {row.stage} to {stage}")
        changes: dict[str, object] = {"last_error": None}
        for name, value in (outputs or {}).items():
            changes[name] = _check_output(name, value)
        new = replace(row, stage=stage, status=Status.ACTIVE, **changes)  # type: ignore[arg-type]
        with self.transaction() as conn:
            return self._write(conn, row, new, "advance", None)

    def set_error(self, row: Row, error: str, status: Status = Status.FAILED) -> Row:
        """Record error as last_error and set status (FAILED by default)."""
        with self.transaction() as conn:
            return self._write(conn, row, replace(row, status=status, last_error=error),
                               "error", error)

    def _mark(self, row: Row, status: Status, reason: str | None) -> Row:
        new = replace(row, status=status, last_error=reason)
        with self.transaction() as conn:
            return self._write(conn, row, new, status.value, reason)

    def mark_refused(self, row: Row, reason: str) -> Row:
        """The CLI refused (licence, hash): logged and skipped, never overridden."""
        return self._mark(row, Status.REFUSED, reason)

    def mark_denied(self, row: Row, reason: str) -> Row:
        """The repo is on the denylist."""
        return self._mark(row, Status.DENIED, reason)

    def mark_blocked(self, row: Row, reason: str) -> Row:
        """Waiting on something outside the run (a budget, disk, an ambiguous send)."""
        return self._mark(row, Status.BLOCKED, reason)

    def mark_skipped(self, row: Row, reason: str) -> Row:
        return self._mark(row, Status.SKIPPED, reason)

    def mark_done(self, row: Row) -> Row:
        return self._mark(row, Status.DONE, None)

    def retry(self, repo: str) -> list[Row]:
        """Re-arm the FAILED and BLOCKED rows of repo as ACTIVE at their stage.

        Their error moves into history; outputs and history are kept. A repo with a
        takedown tombstone is never re-armed and returns an empty list.
        """
        with self.transaction() as conn:
            if self._has_tombstone(conn, repo):
                return []
            marks = ", ".join("?" for _ in RETRYABLE)
            records = conn.execute(
                f"SELECT * FROM revisions WHERE repo = ? AND status IN ({marks})"
                " ORDER BY discovered_at, rowid",
                (repo, *sorted(s.value for s in RETRYABLE)),
            ).fetchall()
            armed: list[Row] = []
            for record in records:
                row = self._to_row(record)
                new = replace(row, status=Status.ACTIVE, last_error=None)
                armed.append(self._write(conn, row, new, "retry", row.last_error))
            return armed

    def latest_done(self, repo: str) -> Row | None:
        """The most recently completed revision of repo, or None."""
        record = self._conn.execute(
            "SELECT * FROM revisions WHERE repo = ? AND status = ?"
            " ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (repo, Status.DONE.value),
        ).fetchone()
        return None if record is None else self._to_row(record)

    def history(self, repo: str, hf_commit: str | None = None) -> list[HistoryEntry]:
        if hf_commit is None:
            records = self._conn.execute(
                "SELECT * FROM history WHERE repo = ? ORDER BY id", (repo,)
            ).fetchall()
        else:
            records = self._conn.execute(
                "SELECT * FROM history WHERE repo = ? AND hf_commit = ? ORDER BY id",
                (repo, hf_commit),
            ).fetchall()
        return [
            HistoryEntry(int(r["id"]), r["repo"], r["hf_commit"], _parse(r["at"]),
                         r["action"], Stage(r["stage"]), Status(r["status"]), r["detail"])
            for r in records
        ]

    # -- tombstones ------------------------------------------------------------------

    @staticmethod
    def _has_tombstone(conn: sqlite3.Connection, repo: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM tombstones WHERE repo = ?", (repo,)
        ).fetchone() is not None

    def add_tombstone(self, repo: str, reason: str) -> None:
        """Record a takedown; the first reason is kept."""
        with self.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO tombstones (repo, reason, at) VALUES (?, ?, ?)",
                (repo, sanitize(reason), _iso(self.now())),
            )

    def has_tombstone(self, repo: str) -> bool:
        return self._has_tombstone(self._conn, repo)

    def tombstones(self) -> list[Tombstone]:
        records = self._conn.execute("SELECT * FROM tombstones ORDER BY repo").fetchall()
        return [Tombstone(r["repo"], r["reason"], _parse(r["at"])) for r in records]

    # -- events ------------------------------------------------------------------------

    def log_event(
        self, repo: str, hf_commit: str, stage: str, started_at: datetime,
        ended_at: datetime, outcome: str, detail: str = "", kind: str = EVENT_STAGE,
    ) -> int:
        """Append one event; returns its id. Events are never changed or deleted."""
        with self.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO events (repo, hf_commit, stage, kind, started_at, ended_at,"
                " outcome, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (repo, hf_commit, str(stage), kind, _iso(started_at), _iso(ended_at),
                 outcome, sanitize_detail(detail)),
            )
            return int(cursor.lastrowid or 0)

    def log_intent(self, repo: str, hf_commit: str, stage: str, detail: str) -> int:
        """Append an intent before a send; an outcome event for the stage closes it."""
        now = self.now()
        return self.log_event(repo, hf_commit, stage, now, now, "intent", detail,
                              kind=EVENT_INTENT)

    def events(self, repo: str | None = None, hf_commit: str | None = None) -> list[Event]:
        query = "SELECT * FROM events"
        clauses: list[str] = []
        params: list[str] = []
        if repo is not None:
            clauses.append("repo = ?")
            params.append(repo)
        if hf_commit is not None:
            clauses.append("hf_commit = ?")
            params.append(hf_commit)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        records = self._conn.execute(query + " ORDER BY id", params).fetchall()
        return [
            Event(int(r["id"]), r["repo"], r["hf_commit"], r["stage"], r["kind"],
                  _parse(r["started_at"]), _parse(r["ended_at"]), r["outcome"], r["detail"])
            for r in records
        ]

    def pending_intent(self, repo: str, hf_commit: str, stage: str) -> Event | None:
        """The latest intent for stage with no stage event after it, or None.

        A pending intent after a crash means the send may have happened: reconcile
        before sending again.
        """
        for event in reversed(self.events(repo, hf_commit)):
            if event.stage != str(stage):
                continue
            return event if event.kind == EVENT_INTENT else None
        return None


def _check_output(name: str, value: object) -> object:
    if name not in OUTPUT_FIELDS:
        raise StateError(f"{name!r} is not an output field of Row")
    if name in _INT_FIELDS or name in _BIG_FIELDS:
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise StateError(f"{name} must be a non-negative int")
        return value
    if name in _TUPLE_FIELDS:
        if isinstance(value, str) or not isinstance(value, (tuple, list)):
            raise StateError(f"{name} must be a tuple of str")
        items = tuple(value)
        if not all(isinstance(v, str) for v in items):
            raise StateError(f"{name} must be a tuple of str")
        return items
    if value is not None and not isinstance(value, str):
        raise StateError(f"{name} must be a str or None")
    return value


__all__ = [
    "EVENT_INTENT", "EVENT_STAGE", "OUTPUT_FIELDS", "RETRYABLE", "SCHEMA_VERSION",
    "STAGE_ORDER", "Event", "HistoryEntry", "LockHeld", "RunLock", "StaleRow",
    "StateError", "StateStore", "Tombstone", "utc",
]
