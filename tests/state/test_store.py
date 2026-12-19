import sqlite3
from dataclasses import replace

from modelhub_archiver.core.model import Row, Stage, Status
from modelhub_archiver.state import (
    SCHEMA_VERSION, STAGE_ORDER, LockHeld, StaleRow, StateError, StateStore,
)

from .helpers import StoreCase

OUTPUTS: dict[Stage, dict[str, object]] = {
    Stage.PREVIEWED: {"size_bytes": 270_000_000},
    Stage.DOWNLOADED: {"downloaded_bytes": 269_060_552},
    Stage.TORRENT: {"info_hash": "ab" * 20},
    Stage.FILECOIN: {"piece_cids": ("bafkzcibpiece1", "bafkzcibpiece2"),
                     "filecoin_txs": ("0x" + "11" * 32,), "uploaded_bytes": 269_060_552,
                     "usdfc_spent": 12_345_678_901_234_567_890_123},
    Stage.PINNED: {"bundle_cid": "bafybeibundle"},
    Stage.REGISTERED: {"repo_create_tx": "0x" + "22" * 32, "commit_push_tx": "0x" + "33" * 32,
                       "gas_wei": 2**70},
}


class SchemaTests(StoreCase):
    def test_wal_and_version(self) -> None:
        self.assertEqual(self.store.journal_mode, "wal")
        self.assertEqual(self.store.schema_version, SCHEMA_VERSION)
        self.reopen()
        self.assertEqual(self.store.schema_version, SCHEMA_VERSION)

    def test_newer_schema_refused(self) -> None:
        self.store.connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        self.store.close()
        with self.assertRaises(StateError):
            StateStore(self.db, self.clock)


class RowTests(StoreCase):
    def test_upsert_is_idempotent_and_fills_size(self) -> None:
        row = self.store.upsert_discovered("HuggingFaceTB/SmolLM2-135M", "c1")
        self.assertEqual(row, Row("HuggingFaceTB/SmolLM2-135M", "c1"))
        self.assertEqual(row.slug, "archive/HuggingFaceTB/SmolLM2-135M")
        moved = self.store.advance(row, Stage.PREVIEWED)
        again = self.store.upsert_discovered("HuggingFaceTB/SmolLM2-135M", "c1", 10)
        self.assertEqual(again.stage, Stage.PREVIEWED)
        self.assertEqual(again.size_bytes, 10)
        self.assertEqual(self.store.upsert_discovered("HuggingFaceTB/SmolLM2-135M", "c1", 99),
                         replace(moved, size_bytes=10))
        self.assertIsNone(self.store.get("x/y", "c1"))

    def test_resume_after_each_stage(self) -> None:
        row = self.store.upsert_discovered("o/m", "c1")
        expected = row
        for stage in STAGE_ORDER[1:]:
            row = self.store.advance(row, stage, OUTPUTS[stage])
            expected = replace(expected, stage=stage, **OUTPUTS[stage])  # type: ignore[arg-type]
            self.assertEqual(row, expected)
            # crash right after the stage's transaction: the row resumes from it
            store = self.reopen()
            resumed = store.get("o/m", "c1")
            self.assertEqual(resumed, expected)
            assert resumed is not None
            row = resumed
        self.assertEqual(row.gas_wei, 2**70)
        self.assertEqual(row.piece_cids, ("bafkzcibpiece1", "bafkzcibpiece2"))

    def test_advance_is_atomic(self) -> None:
        row = self.store.upsert_discovered("o/m", "c1")
        with self.assertRaises(StateError):
            self.store.advance(row, Stage.PREVIEWED, {"size_bytes": 1, "slug": "nope"})
        with self.assertRaises(StateError):
            self.store.advance(row, Stage.PREVIEWED, {"size_bytes": -1})
        with self.assertRaises(StateError):
            self.store.advance(row, Stage.DISCOVERED)
        self.assertEqual(self.store.get("o/m", "c1"), row)

    def test_stale_row_refused(self) -> None:
        row = self.store.upsert_discovered("o/m", "c1")
        self.store.advance(row, Stage.PREVIEWED)
        with self.assertRaises(StaleRow):
            self.store.advance(row, Stage.DOWNLOADED)

    def test_set_error_and_marks(self) -> None:
        a = self.store.upsert_discovered("o/a", "c")
        b = self.store.upsert_discovered("o/b", "c")
        c = self.store.upsert_discovered("o/c", "c")
        d = self.store.upsert_discovered("o/d", "c")
        e = self.store.upsert_discovered("o/e", "c")
        failed = self.store.set_error(a, "timeout")
        self.assertEqual((failed.status, failed.last_error), (Status.FAILED, "timeout"))
        self.assertEqual(self.store.mark_refused(b, "licence").status, Status.REFUSED)
        self.assertEqual(self.store.mark_denied(c, "denylist").status, Status.DENIED)
        self.assertEqual(self.store.mark_blocked(d, "budget").status, Status.BLOCKED)
        self.assertEqual(self.store.mark_done(e).status, Status.DONE)
        self.assertEqual([r.repo for r in self.store.list_by_status(Status.FAILED,
                                                                    Status.BLOCKED)],
                         ["o/a", "o/d"])
        self.assertEqual(len(self.store.list_by_status()), 5)

    def test_retry_rearms_and_keeps_history(self) -> None:
        row = self.store.upsert_discovered("o/m", "c1")
        row = self.store.advance(row, Stage.PREVIEWED, {"size_bytes": 5})
        row = self.store.set_error(row, "download: hash mismatch? no, network reset")
        other = self.store.upsert_discovered("o/m", "c2")
        self.store.mark_blocked(other, "usdfc_per_month")
        done = self.store.mark_done(self.store.upsert_discovered("o/m", "c0"))
        self.store.mark_refused(self.store.upsert_discovered("o/m", "c3"), "licence")
        armed = self.reopen().retry("o/m")
        self.assertEqual({(r.hf_commit, r.status, r.stage) for r in armed},
                         {("c1", Status.ACTIVE, Stage.PREVIEWED),
                          ("c2", Status.ACTIVE, Stage.DISCOVERED)})
        stored = self.store.get("o/m", "c1")
        assert stored is not None
        self.assertEqual((stored.size_bytes, stored.last_error), (5, None))
        self.assertEqual(self.store.get("o/m", "c0"), done)
        actions = [(h.action, h.status) for h in self.store.history("o/m", "c1")]
        self.assertEqual(actions, [("discovered", Status.ACTIVE), ("advance", Status.ACTIVE),
                                   ("error", Status.FAILED), ("retry", Status.ACTIVE)])
        self.assertEqual(self.store.history("o/m", "c1")[-1].detail,
                         "download: hash mismatch? no, network reset")
        self.assertEqual(self.store.retry("o/m"), [])
        with self.assertRaises(sqlite3.DatabaseError):
            self.store.connection.execute("DELETE FROM history")

    def test_latest_done_and_new_revision(self) -> None:
        self.assertIsNone(self.store.latest_done("o/m"))
        old = self.store.mark_done(self.store.upsert_discovered("o/m", "c1"))
        self.clock.advance(hours=1)
        new = self.store.upsert_discovered("o/m", "c2")
        self.assertEqual(self.store.latest_done("o/m"), old)
        self.clock.advance(hours=1)
        new = self.store.mark_done(new)
        self.assertEqual(self.store.latest_done("o/m"), new)
        self.assertEqual([r.hf_commit for r in self.store.list_repo("o/m")], ["c1", "c2"])


class TombstoneTests(StoreCase):
    def test_tombstones_persist_and_block_retry(self) -> None:
        row = self.store.set_error(self.store.upsert_discovered("o/m", "c1"), "x")
        self.assertFalse(self.store.has_tombstone("o/m"))
        self.store.add_tombstone("o/m", "DMCA 1")
        self.store.add_tombstone("o/m", "DMCA 2")
        store = self.reopen()
        self.assertTrue(store.has_tombstone("o/m"))
        self.assertFalse(store.has_tombstone("o/other"))
        self.assertEqual([(t.repo, t.reason) for t in store.tombstones()], [("o/m", "DMCA 1")])
        self.assertEqual(store.retry("o/m"), [])
        self.assertEqual(store.get("o/m", "c1"), row)


class EventTests(StoreCase):
    def test_events_and_timings(self) -> None:
        start = self.clock.now()
        self.clock.advance(seconds=42)
        eid = self.store.log_event("o/m", "c1", Stage.DOWNLOADED, start, self.clock.now(), "ok")
        events = self.reopen().events("o/m")
        self.assertEqual([(e.id, e.stage, e.outcome, e.seconds) for e in events],
                         [(eid, "downloaded", "ok", 42.0)])
        for statement in ("UPDATE events SET outcome = 'x'", "DELETE FROM events"):
            with self.assertRaises(sqlite3.DatabaseError):
                self.store.connection.execute(statement)

    def test_pending_intent(self) -> None:
        self.assertIsNone(self.store.pending_intent("o/m", "c1", "filecoin"))
        self.store.log_intent("o/m", "c1", "filecoin", "upload --send")
        self.store.log_intent("o/m", "c1", "registry", "commit push")
        store = self.reopen()
        pending = store.pending_intent("o/m", "c1", "filecoin")
        assert pending is not None
        self.assertEqual((pending.kind, pending.detail), ("intent", "upload --send"))
        now = self.clock.now()
        store.log_event("o/m", "c1", "filecoin", now, now, "ok")
        self.assertIsNone(store.pending_intent("o/m", "c1", "filecoin"))
        self.assertIsNotNone(store.pending_intent("o/m", "c1", "registry"))
        self.assertIsNone(store.pending_intent("o/m", "c2", "registry"))


class LockTests(StoreCase):
    def test_second_holder_refused(self) -> None:
        first = self.store.run_lock()
        first.acquire()
        other = self.open()
        with self.assertRaises(LockHeld):
            other.run_lock().acquire()
        with self.assertRaises(LockHeld):
            with other.run_lock():
                pass
        first.release()
        with other.run_lock() as lock:
            self.assertTrue(lock.held)
            with self.assertRaises(LockHeld):
                self.store.run_lock().acquire()
        self.assertFalse(lock.held)
        with self.store.run_lock():
            pass
