"""Receipt settlement: once per mined hash, in the receipt's UTC day, with the
reservation and the outcome event committed together, fresh and in Recovery."""

from __future__ import annotations

from datetime import datetime, timedelta

from modelhub_archiver.core.model import Stage, Status
from modelhub_archiver.pipeline._recovery import Recovery
from modelhub_archiver.publish.registry import PUSH, settle_receipt
from modelhub_archiver.state import Budget
from modelhub_archiver.state.store import EVENT_STAGE

from .support import (
    AFTER_MIDNIGHT, CAP, LATE, PUSH_TX, REPO, REPO_ID, Crash, GasCase, push_reply, pushed,
)

DAY1, DAY2 = "2026-12-19", "2026-12-20"
REF0 = f"sepolia:{REPO}@{'a' * 40}:{PUSH}:0"


class PendingSendCase(GasCase):
    def send_pending(self) -> None:
        self.existing_repo(balance=5_000)
        self.cli.queue(("commit", "push"), push_reply())
        self.chain.queue("receipt", None, PUSH_TX)
        out = self.step().run(self.row(), send=True)
        self.assertEqual((out.stage, out.status), (Stage.PINNED, Status.ACTIVE))
        self.assertEqual(self.reservations(), [(REF0, "open", 5_000, None)])

    def recovery(self) -> Recovery:
        return Recovery(self.store, self.ledger, self.chain, self.step())


class MidnightTests(PendingSendCase):
    def test_pending_at_midnight_counts_in_both_days_and_settles_in_the_receipt_day(self) -> None:
        self.clock.at = LATE
        self.send_pending()
        self.assertEqual(self.gas(), (0, 5_000, CAP - 5_000))
        self.clock.at = AFTER_MIDNIGHT
        self.assertEqual(self.gas(), (0, 5_000, CAP - 5_000))  # the hold still counts
        self.chain.queue("receipt", pushed(AFTER_MIDNIGHT), PUSH_TX)
        row, ready = self.recovery()(self.row())
        self.assertTrue(ready)
        self.assertEqual(row.stage, Stage.REGISTERED)
        self.assertEqual((self.spent_on(DAY1), self.spent_on(DAY2)), (0, 800))
        self.assertEqual(self.gas(), (800, 0, CAP - 800))

    def test_mined_before_midnight_read_after_it_is_charged_to_the_mined_day(self) -> None:
        self.clock.at = LATE
        self.send_pending()
        self.clock.at = AFTER_MIDNIGHT
        self.chain.queue("receipt", pushed(LATE + timedelta(seconds=15)), PUSH_TX)
        self.recovery()(self.row())
        self.assertEqual((self.spent_on(DAY1), self.spent_on(DAY2)), (800, 0))
        self.assertEqual(self.gas(), (0, 0, CAP))

    def test_fresh_send_settles_in_the_receipt_day_too(self) -> None:
        self.clock.at = AFTER_MIDNIGHT
        self.existing_repo(balance=5_000)
        self.cli.queue(("commit", "push"), push_reply())
        self.chain.queue("receipt", pushed(LATE), PUSH_TX)
        self.chain.queue("head_of", "0x" + "22" * 32, REPO_ID)
        self.step().run(self.row(), send=True)
        self.assertEqual((self.spent_on(DAY1), self.spent_on(DAY2)), (800, 0))


class CrashAndDuplicateTests(PendingSendCase):
    def test_crash_between_receipt_and_event_rolls_back_then_recovery_charges_once(self) -> None:
        self.send_pending()
        real = self.store.log_event

        def crash_on_mined(repo: str, hf_commit: str, stage: str, started_at: datetime,
                           ended_at: datetime, outcome: str, detail: str = "",
                           kind: str = EVENT_STAGE) -> int:
            if outcome == "mined":
                raise Crash("interrupted between receipt and event")
            return real(repo, hf_commit, stage, started_at, ended_at, outcome, detail, kind)

        self.store.log_event = crash_on_mined  # type: ignore[method-assign]
        self.chain.queue("receipt", pushed(self.clock.now()), PUSH_TX)
        with self.assertRaises(Crash):
            self.recovery()(self.row())
        self.store.log_event = real  # type: ignore[method-assign]
        self.assertEqual(self.reservations(), [(REF0, "open", 5_000, None)])
        self.assertNotIn("mined", self.outcomes(PUSH))
        self.chain.queue("receipt", pushed(self.clock.now()), PUSH_TX)
        row, ready = self.recovery()(self.row())
        self.assertTrue(ready)
        self.assertEqual(row.stage, Stage.REGISTERED)
        self.assertEqual(self.reservations(), [(REF0, "settled", 5_000, 800)])
        self.assertEqual(self.outcomes(PUSH).count("mined"), 1)
        self.assertEqual(row.gas_wei, 800)

    def test_duplicate_recovery_through_both_paths_charges_once(self) -> None:
        self.send_pending()
        bare = Recovery(self.store, self.ledger, self.chain)
        for _ in range(2):
            self.chain.queue("receipt", pushed(self.clock.now()), PUSH_TX)
            bare(self.row())
        self.assertEqual(len([c for c in self.chain.calls if c.method == "receipt"]), 2)
        self.chain.queue("receipt", pushed(self.clock.now()), PUSH_TX)
        row, ready = self.recovery()(self.row())
        self.assertTrue(ready)
        self.chain.queue("receipt", pushed(self.clock.now()), PUSH_TX)
        settle_receipt(self.store, self.ledger, row, PUSH, PUSH_TX, REF0,
                       pushed(self.clock.now()))
        self.assertEqual(row.stage, Stage.REGISTERED)
        self.assertEqual(self.outcomes(PUSH).count("mined"), 1)
        self.assertEqual(self.reservations(), [(REF0, "settled", 5_000, 800)])
        self.assertEqual(self.gas(), (800, 0, CAP - 800))

    def test_a_mined_hash_without_an_open_hold_is_charged_once_under_its_hash(self) -> None:
        self.send_pending()
        self.ledger.release(REF0)
        for _ in range(2):
            settle_receipt(self.store, self.ledger, self.row(), PUSH, PUSH_TX, REF0,
                           pushed(self.clock.now()))
        self.assertEqual(self.reservations()[-1], (f"sepolia-tx:{PUSH_TX}", "settled", 0, 800))
        self.assertEqual(self.ledger.status(Budget.GAS).spent, 800)


class LedgerTests(GasCase):
    def test_settle_at_and_charge_use_the_given_utc_day(self) -> None:
        self.ledger.reserve(Budget.GAS, 10, "r")
        self.ledger.settle("r", 7, at=LATE)
        self.assertTrue(self.ledger.charge(Budget.GAS, "c", 5, AFTER_MIDNIGHT))
        self.assertFalse(self.ledger.charge(Budget.GAS, "c", 5, AFTER_MIDNIGHT))
        self.assertFalse(self.ledger.charge(Budget.GAS, "r", 5, AFTER_MIDNIGHT))
        self.assertEqual((self.spent_on(DAY1), self.spent_on(DAY2)), (7, 5))
        self.assertEqual(self.ledger.pending(Budget.GAS), 0)
        with self.assertRaises(ValueError):
            self.ledger.charge(Budget.DISK, "d", 1, LATE)
        with self.assertRaises(ValueError):
            self.ledger.charge(Budget.GAS, "n", -1, LATE)
