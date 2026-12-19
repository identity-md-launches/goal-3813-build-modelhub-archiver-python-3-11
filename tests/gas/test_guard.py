"""The balance-bounded daily gas guard on RegistryStep, with a fake chain and clock."""

from __future__ import annotations

from modelhub_archiver.adapters.registry import RegistryError
from modelhub_archiver.core.errors import BudgetReached
from modelhub_archiver.core.model import Stage, Status
from modelhub_archiver.core.ports import CliResult
from modelhub_archiver.modelhub.commands import ZERO_BYTES32
from modelhub_archiver.publish.registry import CREATE, PUSH
from modelhub_archiver.state import Budget

from .support import (
    CAP, CREATE_TX, FEE, HEAD1, PUSH_TX, PUSH_TX2, REPO, REPO_ID, SLUG, Crash, GasCase,
    create_reply, created, push_reply, pushed,
)

REF0 = f"sepolia:{REPO}@{'a' * 40}:{PUSH}:0"
REF1 = f"sepolia:{REPO}@{'a' * 40}:{PUSH}:1"


class RefusalTests(GasCase):
    def assert_nothing_held_or_sent(self) -> None:
        self.assertEqual(self.reservations(), [])
        self.assertEqual(self.events(PUSH), [])
        self.assertEqual(self.cli.calls, [])
        row = self.row()
        self.assertEqual((row.stage, row.status), (Stage.PINNED, Status.ACTIVE))

    def test_excessive_balance_refused_before_dispatch_then_resumes_at_equality(self) -> None:
        self.existing_repo(balance=CAP + 1)
        with self.assertRaises(BudgetReached) as stop:
            self.step().run(self.row(), send=True)
        self.assertEqual(stop.exception.budget, Budget.GAS.value)
        self.assert_nothing_held_or_sent()
        # The operator drains the wallet to exactly the day's allowance: equality sends.
        self.existing_repo(balance=CAP)
        self.cli.queue(("commit", "push"), push_reply())
        self.chain.queue("receipt", pushed(self.clock.now()), PUSH_TX)
        self.chain.queue("head_of", HEAD1, REPO_ID)
        out = self.step().run(self.row(), send=True)
        self.assertEqual(out.stage, Stage.REGISTERED)
        self.assertEqual(self.reservations(), [(REF0, "settled", CAP, 800)])
        intent = self.detail(self.events(PUSH)[0])
        self.assertEqual((intent["hold"], intent["balance"], intent["pending"], intent["fee"]),
                         (CAP, CAP, 0, FEE))
        self.assertEqual(self.gas(), (800, 0, CAP - 800))
        self.assertEqual(out.gas_wei, 800)

    def test_pending_exposure_is_subtracted_and_equality_is_allowed(self) -> None:
        self.ledger.reserve(Budget.GAS, 2_000, "sepolia:other@b:registry.push:0")
        self.existing_repo(balance=CAP)
        self.cli.queue(("commit", "push"), push_reply())
        self.chain.queue("receipt", None, PUSH_TX)
        out = self.step().run(self.row(), send=True)
        self.assertEqual((out.stage, out.status), (Stage.PINNED, Status.ACTIVE))
        self.assertEqual(self.reservations()[-1], (REF0, "open", CAP - 2_000, None))
        self.assertEqual(self.gas(), (0, CAP, 0))

    def test_zero_capacity_stops(self) -> None:
        for balance, pending in ((0, 0), (3_000, 3_000), (2_000, 3_000)):
            with self.subTest(balance=balance, pending=pending):
                self.setUp()
                if pending:
                    self.ledger.reserve(Budget.GAS, pending, "sepolia:other@b:registry.push:0")
                self.existing_repo(balance=balance)
                with self.assertRaises(BudgetReached):
                    self.step().run(self.row(), send=True)
                self.assertEqual(self.events(PUSH), [])
                self.assertEqual(self.cli.calls, [])
                self.assertEqual(len(self.reservations()), 1 if pending else 0)

    def test_insufficient_capacity_below_the_fee_estimate_stops(self) -> None:
        self.existing_repo(balance=FEE - 1)
        with self.assertRaises(BudgetReached):
            self.step().run(self.row(), send=True)
        self.assert_nothing_held_or_sent()

    def test_zero_cap_refuses_any_balance(self) -> None:
        self.ledger.budgets = self.ledger.budgets.__class__(10**18, 0, 10**12, 10**12)
        self.existing_repo(balance=FEE)
        with self.assertRaises(BudgetReached):
            self.step().run(self.row(), send=True)
        self.assert_nothing_held_or_sent()

    def test_read_failure_holds_nothing_and_stays_resumable(self) -> None:
        self.existing_repo(balance=RegistryError("balance: read timed out"))
        out = self.step().run(self.row(), send=True)
        self.assertEqual((out.stage, out.status), (Stage.PINNED, Status.ACTIVE))
        self.assertIn("chain read failed", out.last_error or "")
        self.assert_nothing_held_or_sent()
        self.existing_repo(balance=5_000)
        self.cli.queue(("commit", "push"), push_reply())
        self.chain.queue("receipt", pushed(self.clock.now()), PUSH_TX)
        self.chain.queue("head_of", HEAD1, REPO_ID)
        out = self.step().run(out, send=True)
        self.assertEqual(out.stage, Stage.REGISTERED)
        self.assertEqual(self.reservations(), [(REF0, "settled", 5_000, 800)])

    def test_fee_estimate_failure_holds_nothing(self) -> None:
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        self.chain.queue("repo_exists", True, REPO_ID)
        self.chain.queue("head_of", ZERO_BYTES32, REPO_ID)
        self.chain.queue("estimate_fee_wei", RegistryError("fee estimate: unavailable"))
        out = self.step().run(self.row(), send=True)
        self.assertEqual(out.status, Status.ACTIVE)
        self.assert_nothing_held_or_sent()


class FeeAndSettlementTests(GasCase):
    def test_changed_fees_settle_actual_cost_and_refuse_an_unaffordable_push(self) -> None:
        self.absent_repo(balance=5_000)
        self.cli.queue(("repo", "create"), create_reply())
        self.chain.queue("receipt", created(self.clock.now(), gas=300, price=9), CREATE_TX)
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        self.chain.queue("head_of", ZERO_BYTES32, REPO_ID)
        # The fee rose: the push estimate now exceeds what the wallet can still pay.
        self.chain.queue("estimate_fee_wei", 3_000)
        self.chain.queue("balance_wei", 5_000 - 2_700)
        with self.assertRaises(BudgetReached):
            self.step().run(self.row(), send=True)
        self.assertEqual(self.gas(), (2_700, 0, CAP - 2_700))
        self.assertEqual(self.outcomes(PUSH), [])
        self.assertEqual(len(self.cli.calls), 1)
        # Fees fall again; the resumed push is held at the remaining wallet balance.
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        self.chain.queue("head_of", ZERO_BYTES32, REPO_ID)
        self.chain.queue("estimate_fee_wei", 1_000)
        self.chain.queue("balance_wei", 2_300)
        self.cli.queue(("commit", "push"), push_reply())
        self.chain.queue("receipt", pushed(self.clock.now(), gas=200, price=11), PUSH_TX)
        self.chain.queue("head_of", HEAD1, REPO_ID)
        out = self.step().run(self.row(), send=True)
        self.assertEqual(out.stage, Stage.REGISTERED)
        self.assertEqual(self.reservations()[-1], (REF0, "settled", 2_300, 2_200))
        self.assertEqual(self.gas(), (4_900, 0, CAP - 4_900))
        self.assertEqual(out.gas_wei, 4_900)
        self.assertEqual([e.outcome for e in self.events(CREATE)], ["intent", "sent", "mined"])

    def test_revert_is_charged_once_and_the_retry_uses_a_new_reservation(self) -> None:
        self.existing_repo(balance=5_000)
        self.cli.queue(("commit", "push"), push_reply())
        self.chain.queue("receipt", pushed(self.clock.now(), status=0), PUSH_TX)
        out = self.step().run(self.row(), send=True)
        self.assertEqual((out.stage, out.status), (Stage.PINNED, Status.FAILED))
        self.assertEqual(self.outcomes(PUSH), ["intent", "sent", "reverted"])
        self.assertEqual(self.reservations(), [(REF0, "settled", 5_000, 800)])
        retried = self.store.retry(REPO)[0]
        self.existing_repo(balance=4_200)
        self.cli.queue(("commit", "push"), push_reply(PUSH_TX2))
        self.chain.queue("receipt", pushed(self.clock.now()), PUSH_TX2)
        self.chain.queue("head_of", HEAD1, REPO_ID)
        out = self.step().run(retried, send=True)
        self.assertEqual(out.stage, Stage.REGISTERED)
        self.assertEqual([r[0] for r in self.reservations()], [REF0, REF1])
        self.assertEqual(self.gas(), (1_600, 0, CAP - 1_600))
        self.assertEqual(out.gas_wei, 1_600)


class DispatchTests(GasCase):
    def test_cli_failure_releases_with_its_event_and_never_reuses_the_id(self) -> None:
        self.existing_repo(balance=5_000)
        self.cli.queue(("commit", "push"), CliResult(2, None, "error: nonce too low"))
        out = self.step().run(self.row(), send=True)
        self.assertEqual(out.status, Status.FAILED)
        self.assertEqual(self.reservations(), [(REF0, "released", 5_000, 0)])
        self.assertEqual(self.outcomes(PUSH), ["intent", "failed"])
        retried = self.store.retry(REPO)[0]
        self.existing_repo(balance=5_000)
        self.cli.queue(("commit", "push"), push_reply())
        self.chain.queue("receipt", pushed(self.clock.now()), PUSH_TX)
        self.chain.queue("head_of", HEAD1, REPO_ID)
        self.assertEqual(self.step().run(retried, send=True).stage, Stage.REGISTERED)
        self.assertEqual(self.reservations()[-1], (REF1, "settled", 5_000, 800))

    def test_a_closed_reservation_id_is_skipped(self) -> None:
        self.ledger.reserve(Budget.GAS, 1, REF0)
        self.ledger.release(REF0)
        self.existing_repo(balance=5_000)
        self.cli.queue(("commit", "push"), push_reply())
        self.chain.queue("receipt", None, PUSH_TX)
        self.step().run(self.row(), send=True)
        self.assertEqual(self.reservations()[-1], (REF1, "open", 5_000, None))

    def test_guard_and_intent_commit_together_or_not_at_all(self) -> None:
        self.existing_repo(balance=5_000)
        real = self.store.log_intent

        def broken(repo: str, hf_commit: str, stage: str, detail: str) -> int:
            raise Crash("stopped before dispatch")

        self.store.log_intent = broken  # type: ignore[method-assign]
        with self.assertRaises(Crash):
            self.step().run(self.row(), send=True)
        self.store.log_intent = real  # type: ignore[method-assign]
        self.assertEqual(self.reservations(), [])
        self.assertEqual(self.cli.calls, [])

    def test_uncertain_send_keeps_its_hold_and_is_never_replayed(self) -> None:
        self.existing_repo(balance=5_000)
        self.cli.queue(("commit", "push"), Crash("killed while the CLI ran"))
        with self.assertRaises(Crash):
            self.step().run(self.row(), send=True)
        self.assertEqual(self.reservations(), [(REF0, "open", 5_000, None)])
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        self.chain.queue("repo_exists", True, REPO_ID)
        out = self.step().run(self.row(), send=True)
        self.assertEqual(out.status, Status.BLOCKED)
        self.assertEqual(len(self.cli.calls), 1)
        self.assertEqual(self.reservations(), [(REF0, "open", 5_000, None)])
        self.assertEqual(self.gas(), (0, 5_000, CAP - 5_000))
