from __future__ import annotations

from modelhub_archiver.core.errors import BudgetReached
from modelhub_archiver.core.model import Row, Stage, Status
from modelhub_archiver.modelhub.commands import ZERO_BYTES32
from modelhub_archiver.publish import RegistryStep
from modelhub_archiver.publish.registry import CREATE, PUSH
from modelhub_archiver.state import Budget
from modelhub_archiver.testing.fakes import FakeCliRunner, FakeRegistryChain

from .support import (
    CID, COMMIT2, HEAD1, HEAD2, REPO_ID, SENDER, TX1, TX2, PublishCase, create_reply,
    created, fail, push_reply, pushed,
)

SLUG = "archive/owner/name"


class Deny:
    def __init__(self, denied: bool = False) -> None:
        self.denied = denied

    def is_denied(self, repo: str) -> bool:
        return self.denied


class RegistryTests(PublishCase):
    def setUp(self) -> None:
        super().setUp()
        self.runner = FakeCliRunner()
        self.chain = FakeRegistryChain()
        self.deny = Deny()
        self.sleeps: list[float] = []

    def step(self, require_balance: bool = False, max_polls: int = 3) -> RegistryStep:
        return RegistryStep(
            self.store, self.ledger, self.runner, self.chain, self.deny,
            rpc_url="http://wallet.example", sender=SENDER, timeout=60,
            require_balance=require_balance, sleep=self.sleeps.append, max_polls=max_polls,
        )

    def row(self, commit: str = "a" * 40) -> Row:
        return self.row_at(Stage.PINNED, commit, bundle_cid=CID)

    def push_args(self) -> tuple[object, ...]:
        for call in self.runner.calls:
            args = call.args[0]
            assert isinstance(args, tuple)
            if args[:2] == ("commit", "push"):
                return args
        raise AssertionError("no push")

    def script_existing_repo(self, head: str = HEAD1, after: str = HEAD2) -> None:
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        self.chain.queue("repo_exists", True, REPO_ID)
        self.chain.queue("head_of", head, REPO_ID)
        self.chain.queue("head_of", after, REPO_ID)
        self.chain.queue("estimate_fee_wei", 1000)

    # -- happy paths ---------------------------------------------------------------

    def test_absent_repo_created_then_pushed_on_zero_parent(self) -> None:
        self.chain.queue("repo_id_of", ZERO_BYTES32, SLUG)
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        self.chain.queue("head_of", ZERO_BYTES32, REPO_ID)
        self.chain.queue("head_of", HEAD1, REPO_ID)
        self.chain.queue("estimate_fee_wei", 1000)
        self.chain.queue("estimate_fee_wei", 1000)
        self.runner.queue(("repo", "create"), create_reply())
        self.runner.queue(("commit", "push"), push_reply())
        self.chain.queue("receipt", None, TX1)
        self.chain.queue("receipt", created(gas=10, price=3), TX1)
        self.chain.queue("receipt", pushed(ZERO_BYTES32, HEAD1, gas=20, price=3), TX2)
        out = self.step().run(self.row(), send=True)
        self.assertEqual((out.stage, out.status), (Stage.REGISTERED, Status.ACTIVE))
        self.assertEqual((out.repo_create_tx, out.commit_push_tx, out.gas_wei),
                         (TX1, TX2, 90))
        args = self.push_args()
        self.assertEqual(args[args.index("--parent-hash") + 1], ZERO_BYTES32)
        self.assertEqual(args[args.index("--manifest-cid") + 1], CID)
        self.assertEqual(self.sleeps, [6.0])
        self.assertEqual(self.ledger.status(Budget.GAS).spent, 90)
        create = self.runner.calls[0].args[0]
        assert isinstance(create, tuple)
        self.assertEqual(create[create.index("--relation") + 1], "BASE")

    def test_new_revision_uses_previous_head_as_parent(self) -> None:
        self.script_existing_repo(HEAD1, HEAD2)
        self.runner.queue(("commit", "push"), push_reply())
        self.chain.queue("receipt", pushed(HEAD1, HEAD2), TX2)
        out = self.step().run(self.row(COMMIT2), send=True)
        self.assertEqual(out.stage, Stage.REGISTERED)
        self.assertIsNone(out.repo_create_tx)
        args = self.push_args()
        self.assertEqual(args[args.index("--parent-hash") + 1], HEAD1)
        self.assertFalse(any(c.args[0][:2] == ("repo", "create")  # type: ignore[index]
                             for c in self.runner.calls))

    # -- guards --------------------------------------------------------------------

    def test_denylist_and_tombstone(self) -> None:
        self.deny.denied = True
        self.assertEqual(self.step().run(self.row(), send=True).status, Status.DENIED)
        self.deny.denied = False
        self.store.add_tombstone("owner/name", "takedown")
        out = self.step().run(self.row(COMMIT2), send=True)
        self.assertEqual(out.status, Status.DENIED)
        self.assertEqual(self.chain.calls, [])

    def test_dry_run_and_wrong_stage(self) -> None:
        row = self.row()
        self.assertEqual(self.step().run(row, send=False), row)
        other = self.row_at(Stage.FILECOIN, COMMIT2)
        self.assertEqual(self.step().run(other, send=True), other)
        self.assertEqual(self.runner.calls, [])

    def test_budget_reached_stops(self) -> None:
        self.script_existing_repo()
        self.chain.queue("estimate_fee_wei", 10**19)
        self.chain.queue("estimate_fee_wei", 10**19)
        self.chain = FakeRegistryChain()
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        self.chain.queue("repo_exists", True, REPO_ID)
        self.chain.queue("head_of", HEAD1, REPO_ID)
        self.chain.queue("estimate_fee_wei", 10**19)
        with self.assertRaises(BudgetReached):
            self.step().run(self.row(), send=True)
        self.assertEqual(self.runner.calls, [])

    def test_balance_outside_budget_refused_and_released(self) -> None:
        self.script_existing_repo()
        self.chain.queue("balance_wei", 10**19, SENDER)
        with self.assertRaises(BudgetReached):
            self.step(require_balance=True).run(self.row(), send=True)
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.ledger.open_reservations(), [])

    def test_balance_within_budget_sends(self) -> None:
        self.script_existing_repo()
        self.chain.queue("balance_wei", 10**17, SENDER)
        self.runner.queue(("commit", "push"), push_reply())
        self.chain.queue("receipt", pushed(HEAD1, HEAD2), TX2)
        out = self.step(require_balance=True).run(self.row(), send=True)
        self.assertEqual(out.stage, Stage.REGISTERED)

    # -- failures and resume --------------------------------------------------------

    def test_revert_settles_and_fails_then_retry_resends(self) -> None:
        self.script_existing_repo()
        self.runner.queue(("commit", "push"), push_reply())
        self.chain.queue("receipt", pushed(HEAD1, HEAD2, status=0, gas=50, price=2), TX2)
        out = self.step().run(self.row(), send=True)
        self.assertEqual((out.stage, out.status), (Stage.PINNED, Status.FAILED))
        self.assertEqual(self.ledger.status(Budget.GAS).spent, 100)
        (again,) = self.store.retry("owner/name")
        self.chain = FakeRegistryChain()  # drop the unread post-push head of run one
        self.script_existing_repo()
        self.runner.queue(("commit", "push"), push_reply(TX1))
        self.chain.queue("receipt", pushed(HEAD1, HEAD2, gas=10, price=1), TX1)
        done = self.step().run(again, send=True)
        self.assertEqual((done.stage, done.commit_push_tx, done.gas_wei),
                         (Stage.REGISTERED, TX1, 110))

    def test_cli_failure_releases_reservation(self) -> None:
        self.script_existing_repo()
        self.runner.queue(("commit", "push"), fail("stale parent"))
        out = self.step().run(self.row(), send=True)
        self.assertEqual(out.status, Status.FAILED)
        self.assertEqual(self.ledger.open_reservations(), [])

    def test_ambiguous_send_blocks_and_never_resends(self) -> None:
        self.script_existing_repo()
        self.runner.queue(("commit", "push"), TimeoutError())
        out = self.step().run(self.row(), send=True)
        self.assertEqual(out.status, Status.BLOCKED)
        (again,) = self.store.retry("owner/name")
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        self.chain.queue("repo_exists", True, REPO_ID)
        self.chain.queue("head_of", HEAD1, REPO_ID)
        out = self.step().run(again, send=True)
        self.assertEqual(out.status, Status.BLOCKED)
        self.assertEqual(sum(1 for c in self.runner.calls), 1)

    def test_pending_receipt_looked_up_at_restart(self) -> None:
        self.script_existing_repo()
        self.runner.queue(("commit", "push"), push_reply())
        self.chain.queue("receipt", None, TX2)
        self.chain.queue("receipt", None, TX2)
        out = self.step(max_polls=2).run(self.row(), send=True)
        self.assertEqual((out.stage, out.status), (Stage.PINNED, Status.ACTIVE))
        self.assertIn(TX2, out.last_error or "")
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        self.chain.queue("repo_exists", True, REPO_ID)
        self.chain.queue("head_of", HEAD1, REPO_ID)
        self.chain.queue("head_of", HEAD2, REPO_ID)
        self.chain.queue("receipt", pushed(HEAD1, HEAD2, gas=5, price=2), TX2)
        done = self.step().run(out, send=True)
        self.assertEqual((done.stage, done.commit_push_tx, done.gas_wei),
                         (Stage.REGISTERED, TX2, 10))
        self.assertEqual(len(self.runner.calls), 1)

    def test_pending_create_resumes_without_resend(self) -> None:
        self.chain.queue("repo_id_of", ZERO_BYTES32, SLUG)
        self.chain.queue("estimate_fee_wei", 1000)
        self.runner.queue(("repo", "create"), create_reply())
        self.chain.queue("receipt", None, TX1)
        out = self.step(max_polls=1).run(self.row(), send=True)
        self.assertEqual(out.status, Status.ACTIVE)
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        self.chain.queue("estimate_fee_wei", 1000)
        self.chain.queue("receipt", created(), TX1)
        self.chain.queue("head_of", ZERO_BYTES32, REPO_ID)
        self.chain.queue("head_of", HEAD1, REPO_ID)
        self.runner.queue(("commit", "push"), push_reply())
        self.chain.queue("receipt", pushed(ZERO_BYTES32, HEAD1), TX2)
        done = self.step().run(out, send=True)
        self.assertEqual((done.stage, done.repo_create_tx), (Stage.REGISTERED, TX1))
        self.assertEqual(len([c for c in self.runner.calls
                              if c.args[0][:2] == ("repo", "create")]), 1)  # type: ignore[index]

    def test_head_already_expected_is_done_without_tx(self) -> None:
        row = self.row()
        now = self.store.now()
        self.store.log_intent(row.repo, row.hf_commit, PUSH, '{"ref": null}')
        self.store.log_event(row.repo, row.hf_commit, PUSH, now, now, "mined",
                             '{"tx": "%s", "cost": 4}' % TX2)
        self.store.log_event(row.repo, row.hf_commit, "registry.verify", now, now, "verified",
                             '{"phase": "%s", "tx": "%s", "commit": "%s"}' % (PUSH, TX2, HEAD2))
        done = self.step().run(row, send=True)
        self.assertEqual((done.stage, done.commit_push_tx, done.gas_wei),
                         (Stage.REGISTERED, TX2, 4))
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.chain.calls, [])

    def test_intent_without_hash_blocks_create(self) -> None:
        row = self.row()
        self.store.log_intent(row.repo, row.hf_commit, CREATE, "{}")
        self.chain.queue("repo_id_of", ZERO_BYTES32, SLUG)
        self.assertEqual(self.step().run(row, send=True).status, Status.BLOCKED)
        self.assertEqual(self.runner.calls, [])

    def test_missing_bundle_cid_fails(self) -> None:
        row = self.row_at(Stage.PINNED)
        self.assertEqual(self.step().run(row, send=True).status, Status.FAILED)

    def test_from_stage(self) -> None:
        self.assertEqual(self.step().from_stage, Stage.PINNED)
