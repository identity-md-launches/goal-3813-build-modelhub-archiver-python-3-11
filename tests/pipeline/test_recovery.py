"""Interrupted side effects are reconciled without issuing the same send twice."""

import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from modelhub_archiver.core.model import Row, Stage, Status
from modelhub_archiver.core.ports import CliResult, Receipt
from modelhub_archiver.publish.registry import CREATE, PUSH
from modelhub_archiver.state import Budget
from modelhub_archiver.testing.fakes import (
    FakeClock, commit_pushed, registry_receipt, repo_created,
)

from .support import (
    A, B, CID, CREATE_TX, HEAD1, HEAD2, NOW, PUSH_TX, REGISTRY, REPO, REPO_ID, SENDER,
    PipelineCase,
)


def pushed(status: int = 1, gas: int = 25, price: int = 4, parent: str = HEAD1) -> Receipt:
    """A push receipt with the CommitPushed evidence the intent below expects."""
    return registry_receipt(status, gas, price, NOW, sender=SENDER, registry=REGISTRY,
                            events=[commit_pushed(REGISTRY, REPO_ID, HEAD2, parent, SENDER, CID)])


def created(gas: int = 10, price: int = 3) -> Receipt:
    return registry_receipt(1, gas, price, NOW, sender=SENDER, registry=REGISTRY,
                            events=[repo_created(REGISTRY, REPO_ID, SENDER, "archive/" + REPO)])
from .test_engine import Crash


class RecoveryTests(PipelineCase):
    def row(self, stage: Stage = Stage.PINNED, commit: str = A) -> Row:
        return self.engine.store.advance(self.engine.store.upsert_discovered(REPO, commit, 17),
                                         stage, {"bundle_cid": CID})

    def intent(self, row: Row, stage: str = PUSH, ref: str = "pending", tx: str | None = PUSH_TX) -> None:
        self.engine.ledger.reserve(Budget.GAS, 1000, ref)
        self.engine.store.log_intent(row.repo, row.hf_commit, stage,
                                     json.dumps({"ref": ref, "parent": HEAD1 if stage == PUSH else None,
                                                 "fee": 1000, "repo_id": REPO_ID}))
        if tx is not None:
            self.engine.store.log_event(row.repo, row.hf_commit, stage, NOW, NOW, "sent",
                                         json.dumps({"ref": ref, "tx": tx}))

    def test_receipt_is_settled_before_discovery_without_a_send(self) -> None:
        row = self.row()
        self.intent(row)
        self.chain.queue("receipt", pushed(), PUSH_TX)
        self.hub.queue("models", [])
        list_models = self.hub.models

        def listing(limit: int):  # type: ignore[no-untyped-def]
            self.assertEqual(self.engine.ledger.status(Budget.GAS).spent, 100)
            self.assertEqual(self.engine.store.get(REPO, A).stage, Stage.REGISTERED)  # type: ignore[union-attr]
            return list_models(limit)

        with patch.object(self.hub, "models", side_effect=listing):
            summary = self.engine.run(True)
        self.assertEqual((summary["done"], summary["advanced"]), (1, 1))
        self.assertEqual(self.cli.calls, [])
        self.assertEqual(self.engine.store.get(REPO, A).commit_push_tx, PUSH_TX)  # type: ignore[union-attr]
        self.assertEqual(self.engine.ledger.open_reservations(), [])

    def test_pending_receipt_is_checked_once_and_kept_active(self) -> None:
        row = self.row()
        self.intent(row)
        self.chain.queue("receipt", None, PUSH_TX)
        summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(len(self.chain.calls), 1)
        self.assertEqual(self.engine.store.get(REPO, A).status, Status.ACTIVE)  # type: ignore[union-attr]
        self.assertEqual(self.engine.ledger.status(Budget.GAS).reserved, 1000)
        self.assertEqual(self.cli.calls, [])
        self.reopen()
        self.chain.queue("receipt", pushed(gas=10, price=2), PUSH_TX)
        self.assertEqual(self.engine.run(True, only=REPO)["done"], 1)
        self.assertEqual(self.cli.calls, [])

    def test_mined_push_before_head_record_is_not_sent_again(self) -> None:
        row = self.row()
        self.intent(row)
        self.engine.ledger.settle("pending", 100)
        self.engine.store.log_event(REPO, A, PUSH, NOW, NOW, "mined",
                                     json.dumps({"ref": "pending", "tx": PUSH_TX, "cost": 100}))
        self.engine.store.log_event(REPO, A, "registry.verify", NOW, NOW, "verified", json.dumps(
            {"phase": PUSH, "tx": PUSH_TX, "repo_id": REPO_ID, "commit": HEAD2}))
        self.reopen()
        summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(self.engine.store.get(REPO, A).gas_wei, 100)  # type: ignore[union-attr]
        self.assertEqual(self.cli.calls, [])
        self.assertEqual(self.chain.calls, [])

    def test_mined_but_unverified_push_is_verified_once_without_recharge(self) -> None:
        row = self.row()
        self.intent(row)
        self.engine.ledger.settle("pending", 100)
        self.engine.store.log_event(REPO, A, PUSH, NOW, NOW, "mined",
                                     json.dumps({"ref": "pending", "tx": PUSH_TX, "cost": 100}))
        self.reopen()
        self.chain.queue("receipt", pushed(), PUSH_TX)
        summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(self.engine.store.get(REPO, A).gas_wei, 100)  # type: ignore[union-attr]
        self.assertEqual(self.engine.ledger.status(Budget.GAS).spent, 100)
        self.assertEqual(self.cli.calls, [])

    def test_recovered_push_without_evidence_stays_blocked(self) -> None:
        self.intent(self.row())
        self.chain.queue("receipt", Receipt(1, 25, 4, NOW), PUSH_TX)
        self.assertEqual(self.engine.run(True, only=REPO)["blocked"], 1)
        found = self.engine.store.get(REPO, A)
        assert found is not None
        self.assertEqual((found.stage, found.status), (Stage.PINNED, Status.BLOCKED))
        self.assertEqual(self.engine.ledger.status(Budget.GAS).spent, 100)
        self.engine.store.retry(REPO)
        self.chain.queue("receipt", Receipt(1, 25, 4, NOW), PUSH_TX)
        self.assertEqual(self.engine.run(True, only=REPO)["blocked"], 1)
        self.assertEqual(self.engine.ledger.status(Budget.GAS).spent, 100)
        self.assertEqual(self.cli.calls, [])

    def test_crash_in_receipt_settlement_rolls_back_both_cost_and_event(self) -> None:
        row = self.row()
        self.intent(row)
        self.chain.queue("receipt", pushed(gas=10, price=3), PUSH_TX)
        log = self.engine.store.log_event

        def crash(*args: object, **kwargs: object) -> int:
            if args[2] == PUSH and args[5] == "mined":
                raise Crash()
            return log(*args, **kwargs)  # type: ignore[arg-type]

        with patch.object(self.engine.store, "log_event", side_effect=crash):
            with self.assertRaises(Crash):
                self.engine.run(True, only=REPO)
        self.assertEqual(self.engine.ledger.status(Budget.GAS).reserved, 1000)
        self.assertEqual(self.engine.ledger.status(Budget.GAS).spent, 0)
        self.reopen()
        self.chain.queue("receipt", pushed(gas=10, price=3), PUSH_TX)
        self.assertEqual(self.engine.run(True, only=REPO)["done"], 1)
        self.assertEqual(self.engine.ledger.status(Budget.GAS).spent, 30)
        self.assertEqual(self.cli.calls, [])

    def test_reverted_receipt_spend_is_counted_and_row_fails(self) -> None:
        self.intent(self.row())
        self.chain.queue("receipt", pushed(status=0, gas=10, price=7), PUSH_TX)
        summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(self.engine.store.get(REPO, A).status, Status.FAILED)  # type: ignore[union-attr]
        self.assertEqual(self.engine.ledger.status(Budget.GAS).spent, 70)
        self.assertEqual(self.cli.calls, [])

    def test_unknown_registry_intents_remain_blocked_even_after_retry(self) -> None:
        for stage, commit in ((CREATE, A), (PUSH, B)):
            with self.subTest(stage=stage):
                self.intent(self.row(commit=commit), stage=stage, ref=stage, tx=None)
                summary = self.engine.run(True, only=f"{REPO}@{commit}")
                self.assertEqual(summary["blocked"], 1)
                self.assertEqual(self.engine.store.get(REPO, commit).status, Status.BLOCKED)  # type: ignore[union-attr]
                self.engine.store.retry(REPO)
                summary = self.engine.run(True, only=f"{REPO}@{commit}")
                self.assertEqual(summary["blocked"], 1)
        self.assertEqual(self.cli.calls, [])
        self.assertEqual(self.chain.calls, [])

    def test_unknown_filecoin_send_keeps_funding_reserved(self) -> None:
        row = self.row(Stage.TORRENT)
        self.engine.ledger.reserve(Budget.USDFC, 500, "fund")
        self.engine.store.log_intent(REPO, A, Stage.FILECOIN,
                                     '{"fund":true,"reservation":"fund","deposit":500}')
        summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(self.engine.store.get(REPO, A).status, Status.BLOCKED)  # type: ignore[union-attr]
        self.assertEqual(self.engine.ledger.status(Budget.USDFC).reserved, 500)
        self.engine.store.retry(row.repo)
        self.assertEqual(self.engine.run(True, limit=0)["blocked"], 1)
        self.assertEqual(self.cli.calls, [])

    def test_saved_repo_create_is_settled_then_only_commit_is_sent(self) -> None:
        self.intent(self.row(), stage=CREATE, tx=CREATE_TX)
        self.chain.queue("receipt", created(), CREATE_TX)
        self.chain.queue("repo_id_of", REPO_ID)
        self.chain.queue("repo_id_of", REPO_ID)
        self.chain.queue("head_of", HEAD1)
        self.chain.queue("head_of", "0x" + "99" * 32)
        self.chain.queue("estimate_fee_wei", 1000)
        self.chain.queue("balance_wei", 10**6, SENDER)
        self.chain.queue("receipt", pushed(gas=20, price=3), PUSH_TX)
        self.cli.queue(["commit", "push"], CliResult(0, dict(
            sent=True, to=REGISTRY, method="pushCommit", txHash=PUSH_TX), ""))
        summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["done"], 1)
        self.assertEqual([a[:2] for a in self.args()], [("commit", "push")])
        self.assertEqual(self.engine.store.get(REPO, A).gas_wei, 90)  # type: ignore[union-attr]

    def test_plan_never_looks_up_pending_receipts(self) -> None:
        self.intent(self.row())
        summary = self.engine.run(only=REPO)
        self.assertEqual(summary["planned"], 1)
        self.assertEqual(self.chain.calls, [])
        self.assertEqual(self.engine.ledger.status(Budget.GAS).reserved, 1000)

    def test_receipt_cost_uses_mining_day_after_later_restart(self) -> None:
        self.intent(self.row())
        clock = FakeClock()
        for _ in range(100):
            clock.queue("now", NOW + timedelta(days=1))
        self.ports = replace(self.ports, clock=clock)
        self.reopen()
        self.chain.queue("receipt", pushed(), PUSH_TX)
        summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["done"], 1)
        reservation = self.engine.ledger.get("pending")
        assert reservation is not None
        self.assertEqual(reservation.closed_window, NOW.strftime("%Y-%m-%d"))
        self.assertEqual(reservation.actual, 100)
        self.assertEqual(self.engine.ledger.status(Budget.GAS).spent, 0)
