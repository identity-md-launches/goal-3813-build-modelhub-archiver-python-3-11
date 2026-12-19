"""Sepolia writes are verified against pinned-ABI receipt events before a row advances.

Every chain effect is a fake: FakeRegistryChain answers reads and returns Receipts
carrying decoded RepoCreated / CommitPushed logs; FakeCliRunner answers the CLI.
"""

from __future__ import annotations

import json
from typing import cast
from unittest.mock import patch

from modelhub_archiver.core.errors import AmbiguousOutcome
from modelhub_archiver.core.model import Row, Stage, Status
from modelhub_archiver.core.ports import CliResult, Receipt, RegistryEvent
from modelhub_archiver.ingest import revision_dir
from modelhub_archiver.modelhub.commands import ZERO_BYTES32
from modelhub_archiver.publish.registry import (
    CREATE, DEFAULT_CREATE_GAS, HEAD, PUSH, VERIFY, RegistryStep,
)
from modelhub_archiver.state import Budget
from modelhub_archiver.testing.fakes import (
    FakeCliRunner, FakeRegistryChain, commit_pushed, registry_receipt, repo_created,
)
from tests.pipeline import support as pipe
from tests.publish.support import (
    CID, COMMIT2, HEAD1, HEAD2, NOW, REGISTRY, REPO_ID, SENDER, SLUG, TX1, TX2, PublishCase,
    create_reply, created, fail, push_reply, pushed,
)

OTHER = "0x" + "99" * 20
TX3 = "0x" + "88" * 32


class Deny:
    """Denied from the given is_denied call on (1-based); never when None."""

    def __init__(self, from_call: int | None = None) -> None:
        self.from_call = from_call
        self.calls = 0

    def is_denied(self, repo: str) -> bool:
        self.calls += 1
        return self.from_call is not None and self.calls >= self.from_call


class VerificationCase(PublishCase):
    def setUp(self) -> None:
        super().setUp()
        self.runner = FakeCliRunner()
        self.chain = FakeRegistryChain()
        self.deny = Deny()

    def step(self, registry: str | None = REGISTRY) -> RegistryStep:
        return RegistryStep(
            self.store, self.ledger, self.runner, self.chain, self.deny,
            rpc_url="http://wallet.example", sender=SENDER, timeout=60, registry=registry,
            sleep=lambda _: None, max_polls=1, require_balance=False,
        )

    def row(self, commit: str = "a" * 40) -> Row:
        return self.row_at(Stage.PINNED, commit, bundle_cid=CID)

    def sends(self, verb: str) -> int:
        return len([c for c in self.runner.calls if argv(c.args)[:2] == tuple(verb.split())])

    def verify_events(self, row: Row) -> list[tuple[str, dict[str, object]]]:
        return [(e.outcome, json.loads(e.detail)) for e in self.store.events(row.repo, row.hf_commit)
                if e.stage == VERIFY]

    def script_create(self, receipt: Receipt, read: str = REPO_ID, exists: bool = False) -> None:
        self.chain.queue("repo_id_of", read, SLUG)
        if read != ZERO_BYTES32:
            self.chain.queue("repo_exists", exists, REPO_ID)
        self.chain.queue("estimate_fee_wei", 1000, DEFAULT_CREATE_GAS)
        self.runner.queue(("repo", "create"), create_reply(TX1))
        self.chain.queue("receipt", receipt, TX1)

    def script_push(self, receipt: Receipt | None, parent: str = ZERO_BYTES32,
                    after: str = HEAD1, tx: str = TX2) -> None:
        self.chain.queue("head_of", parent, REPO_ID)
        self.chain.queue("estimate_fee_wei", 1000, 1_500_000)
        self.runner.queue(("commit", "push"), push_reply(tx))
        self.chain.queue("receipt", receipt, tx)
        self.chain.queue("head_of", after, REPO_ID)

    def script_existing(self) -> None:
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        self.chain.queue("repo_exists", True, REPO_ID)


class CreateAndPushTests(VerificationCase):
    def test_nonzero_repo_id_without_repo_creates_then_pushes_first_revision(self) -> None:
        self.script_create(created(gas=10, price=3))
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        self.script_push(pushed(ZERO_BYTES32, HEAD1, gas=20, price=3))
        out = self.step().run(self.row(), send=True)
        self.assertEqual((out.stage, out.status), (Stage.REGISTERED, Status.ACTIVE))
        self.assertEqual((out.repo_create_tx, out.commit_push_tx, out.gas_wei), (TX1, TX2, 90))
        outcomes = self.verify_events(out)
        self.assertEqual([o for o, _ in outcomes], ["verified", "verified"])
        create, push = outcomes[0][1], outcomes[1][1]
        self.assertEqual((create["repo_id"], create["slug"], create["relation"], create["sender"],
                          create["chain_id"], create["registry"]),
                         (REPO_ID, SLUG, "BASE", SENDER, 11155111, REGISTRY))
        self.assertEqual((push["parent"], push["commit"], push["cid"], push["author"]),
                         (ZERO_BYTES32, HEAD1, CID, SENDER))
        heads = [json.loads(e.detail) for e in self.store.events(out.repo, out.hf_commit)
                 if e.stage == HEAD]
        self.assertEqual(heads[-1]["commit"], HEAD1)
        intent = [json.loads(e.detail) for e in self.store.events(out.repo, out.hf_commit)
                  if e.stage == CREATE and e.kind == "intent"][0]
        self.assertEqual((intent["slug"], intent["relation"], intent["sender"], intent["chain_id"]),
                         (SLUG, "BASE", SENDER, 11155111))

    def test_new_revision_pushes_on_the_head_read_just_before_the_push(self) -> None:
        self.script_existing()
        self.script_push(pushed(HEAD1, HEAD2), parent=HEAD1, after=HEAD2)
        out = self.step().run(self.row(COMMIT2), send=True)
        self.assertEqual(out.stage, Stage.REGISTERED)
        self.assertIsNone(out.repo_create_tx)
        self.assertEqual(self.sends("repo create"), 0)
        self.assertEqual(self.verify_events(out)[0][1]["commit"], HEAD2)

    def test_changed_head_after_a_cli_stale_parent_refusal_is_reread(self) -> None:
        self.script_existing()
        self.chain.queue("head_of", HEAD1, REPO_ID)
        self.chain.queue("estimate_fee_wei", 1000, 1_500_000)
        self.runner.queue(("commit", "push"), fail("stale parent"))
        out = self.step().run(self.row(), send=True)
        self.assertEqual(out.status, Status.FAILED)
        (again,) = self.store.retry("owner/name")
        self.script_existing()
        self.script_push(pushed(HEAD2, TX3), parent=HEAD2, after=TX3)
        done = self.step().run(again, send=True)
        self.assertEqual(done.stage, Stage.REGISTERED)
        pushes = [argv(c.args) for c in self.runner.calls if argv(c.args)[:2] == ("commit", "push")]
        self.assertEqual([p[p.index("--parent-hash") + 1] for p in pushes], [HEAD1, HEAD2])


class EvidenceTests(VerificationCase):
    def assert_blocked_once(self, out: Row, cost: int) -> None:
        self.assertEqual((out.stage, out.status), (Stage.PINNED, Status.BLOCKED))
        self.assertIn("unverified registry write", out.last_error or "")
        self.assertEqual(self.ledger.status(Budget.GAS).spent, cost)
        self.assertEqual(self.ledger.open_reservations(), [])

    def test_wrong_repo_created_fields_block_and_never_push(self) -> None:
        good = repo_created(REGISTRY, REPO_ID, SENDER, SLUG)
        cases: dict[str, Receipt] = {
            "repo id": created(repo_id="0x" + "ab" * 32),
            "owner": replace_event(good, owner=OTHER),
            "base": replace_event(good, baseRepoId="0x" + "01" * 32),
            "relation": replace_event(good, relation=1),
            "slug": created(slug="archive/owner/other"),
            "emitter": with_events(RegistryEvent("RepoCreated", OTHER, dict(good.args))),
            "duplicate": with_events(good, good),
            "missing": with_events(),
            "chain": receipt_with(good, chain_id=1),
            "sender": receipt_with(good, sender=OTHER),
            "to": receipt_with(good, to=OTHER),
            "reader registry": receipt_with(good, registry=OTHER, to=OTHER, event_address=OTHER),
        }
        for name, bad in cases.items():
            with self.subTest(name):
                self.setUp()
                self.script_create(bad)
                out = self.step().run(self.row(), send=True)
                self.assert_blocked_once(out, 700)
                self.assertEqual(self.sends("commit push"), 0)
                self.assertEqual(self.verify_events(out)[-1][0], "unverified")

    def test_wrong_commit_pushed_fields_block(self) -> None:
        cases: dict[str, Receipt] = {
            "repo id": pushed(repo_id="0x" + "ab" * 32),
            "parent (stale)": pushed(parent=HEAD2),
            "author": receipt_with(commit_pushed(REGISTRY, REPO_ID, HEAD1, ZERO_BYTES32, OTHER, CID)),
            "cid": pushed(cid="bafkreiother"),
            "commit": pushed(commit=ZERO_BYTES32),
            "missing": with_events(),
            "create event only": with_events(repo_created(REGISTRY, REPO_ID, SENDER, SLUG)),
        }
        for name, bad in cases.items():
            with self.subTest(name):
                self.setUp()
                self.script_existing()
                self.script_push(bad)
                out = self.step().run(self.row(), send=True)
                self.assert_blocked_once(out, 700)

    def test_missing_proof_stays_blocked_through_retries_and_is_charged_once(self) -> None:
        self.script_existing()
        self.script_push(Receipt(1, 100, 7, NOW))
        out = self.step().run(self.row(), send=True)
        self.assert_blocked_once(out, 700)
        for _ in range(2):
            (again,) = self.store.retry("owner/name")
            self.script_existing()
            self.chain.queue("receipt", Receipt(1, 100, 7, NOW), TX2)
            out = self.step().run(again, send=True)
            self.assert_blocked_once(out, 700)
        self.assertEqual(self.sends("commit push"), 1)
        self.assertEqual(out.gas_wei, 0)

    def test_lost_receipt_of_a_mined_push_is_missing_proof(self) -> None:
        self.script_existing()
        self.script_push(Receipt(1, 100, 7, NOW))
        out = self.step().run(self.row(), send=True)
        (again,) = self.store.retry("owner/name")
        self.script_existing()
        self.chain.queue("receipt", None, TX2)
        out = self.step().run(again, send=True)
        self.assertEqual(out.status, Status.BLOCKED)
        self.assertIn("no longer available", out.last_error or "")
        self.assertEqual(self.sends("commit push"), 1)

    def test_evidence_that_arrives_on_retry_verifies_without_resend_or_recharge(self) -> None:
        self.script_existing()
        self.script_push(Receipt(1, 100, 7, NOW))
        self.step().run(self.row(), send=True)
        (again,) = self.store.retry("owner/name")
        self.script_existing()
        self.chain.queue("receipt", pushed(), TX2)
        self.chain.queue("head_of", HEAD1, REPO_ID)
        done = self.step().run(again, send=True)
        self.assertEqual((done.stage, done.gas_wei), (Stage.REGISTERED, 700))
        self.assertEqual(self.ledger.status(Budget.GAS).spent, 700)
        self.assertEqual(self.sends("commit push"), 1)

    def test_configured_registry_must_match_the_reader(self) -> None:
        self.script_existing()
        self.script_push(pushed())
        out = RegistryStep(
            self.store, self.ledger, self.runner, self.chain, self.deny,
            rpc_url="http://wallet.example", sender=SENDER, timeout=60, registry=OTHER,
            sleep=lambda _: None, max_polls=1, require_balance=False,
        ).run(self.row(), send=True)
        self.assertEqual(out.status, Status.BLOCKED)


class ResumeTests(VerificationCase):
    def test_pending_hash_is_resumable_without_resend(self) -> None:
        self.script_existing()
        self.script_push(None)
        out = self.step().run(self.row(), send=True)
        self.assertEqual((out.stage, out.status), (Stage.PINNED, Status.ACTIVE))
        self.assertEqual(self.ledger.status(Budget.GAS).reserved, 1000)
        self.script_existing()
        self.chain.queue("receipt", pushed(), TX2)
        done = self.step().run(out, send=True)
        self.assertEqual((done.stage, done.commit_push_tx), (Stage.REGISTERED, TX2))
        self.assertEqual(self.sends("commit push"), 1)

    def test_revert_is_charged_once_and_a_retry_sends_a_new_push(self) -> None:
        self.script_existing()
        self.script_push(pushed(status=0, gas=50, price=2))
        out = self.step().run(self.row(), send=True)
        self.assertEqual(out.status, Status.FAILED)
        self.assertEqual(self.ledger.status(Budget.GAS).spent, 100)
        (again,) = self.store.retry("owner/name")
        self.chain = FakeRegistryChain()
        self.script_existing()
        self.script_push(pushed(gas=10, price=1), tx=TX3)
        done = self.step().run(again, send=True)
        self.assertEqual((done.stage, done.commit_push_tx, done.gas_wei),
                         (Stage.REGISTERED, TX3, 110))
        self.assertEqual(self.ledger.status(Budget.GAS).spent, 110)

    def test_restart_between_verified_push_and_stage_advance_never_replays(self) -> None:
        self.script_existing()
        self.script_push(pushed())
        pinned = self.row()
        with patch.object(self.store, "advance", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.step().run(pinned, send=True)
        row = self.store.get("owner/name", "a" * 40)
        assert row is not None
        self.assertEqual(row.stage, Stage.PINNED)
        self.chain = FakeRegistryChain()  # head moved on chain: nothing is read at all
        self.chain.queue("head_of", HEAD2, REPO_ID)
        done = self.step().run(row, send=True)
        self.assertEqual((done.stage, done.commit_push_tx, done.gas_wei),
                         (Stage.REGISTERED, TX2, 700))
        self.assertEqual(self.sends("commit push"), 1)
        self.assertEqual(self.chain.calls, [])

    def test_restart_between_mined_event_and_verification_verifies_once(self) -> None:
        self.script_existing()
        self.script_push(pushed())
        log = self.store.log_event

        def crash(*args: object, **kwargs: object) -> int:
            if args[2] == VERIFY:
                raise RuntimeError("crash")
            return log(*args, **kwargs)  # type: ignore[arg-type]

        with patch.object(self.store, "log_event", side_effect=crash):
            with self.assertRaises(RuntimeError):
                self.step().run(self.row(), send=True)
        row = self.store.get("owner/name", "a" * 40)
        assert row is not None
        self.assertEqual(self.ledger.status(Budget.GAS).spent, 700)
        # Recovery uses the same verification path; the mined gas is not charged again.
        self.chain.queue("receipt", pushed(), TX2)
        recovered, ready = self.step().reconcile(row)
        self.assertTrue(ready)
        self.assertEqual((recovered.stage, recovered.gas_wei), (Stage.REGISTERED, 700))
        self.assertEqual(self.sends("commit push"), 1)

    def test_reconcile_never_sends_and_blocks_on_wrong_evidence(self) -> None:
        self.script_existing()
        self.script_push(None)
        row = self.step().run(self.row(), send=True)
        self.chain.queue("receipt", None, TX2)
        pending, ready = self.step().reconcile(row)
        self.assertFalse(ready)
        self.assertEqual(pending.status, Status.ACTIVE)
        self.chain.queue("receipt", pushed(parent=HEAD2), TX2)
        blocked, ready = self.step().reconcile(pending)
        self.assertFalse(ready)
        self.assertEqual(blocked.status, Status.BLOCKED)
        self.assertEqual(self.sends("commit push"), 1)

    def test_reconcile_raises_on_an_intent_without_hash(self) -> None:
        row = self.row()
        self.store.log_intent(row.repo, row.hf_commit, PUSH, '{"ref": "x"}')
        with self.assertRaises(AmbiguousOutcome):
            self.step().reconcile(row)


class DenialTests(VerificationCase):
    def test_denial_after_create_prevents_push(self) -> None:
        self.deny = Deny(from_call=2)
        self.script_create(created())
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        out = self.step().run(self.row(), send=True)
        self.assertEqual(out.status, Status.DENIED)
        self.assertEqual(out.stage, Stage.PINNED)
        self.assertEqual(self.sends("repo create"), 1)
        self.assertEqual(self.sends("commit push"), 0)
        self.assertEqual(self.ledger.status(Budget.GAS).spent, 700)

    def test_takedown_after_create_prevents_push(self) -> None:
        self.script_create(created())
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        real = self.chain.repo_id_of

        def takedown(slug: str) -> str:
            found = real(slug)
            if sum(1 for c in self.chain.calls if c.method == "repo_id_of") == 2:
                self.store.add_tombstone("owner/name", "takedown")
            return found

        with patch.object(self.chain, "repo_id_of", side_effect=takedown):
            out = self.step().run(self.row(), send=True)
        self.assertEqual(out.status, Status.DENIED)
        self.assertEqual(self.sends("commit push"), 0)


class CleanupTests(pipe.PipelineCase):
    def queue_push(self, receipt: Receipt) -> None:
        self.chain.queue("repo_id_of", pipe.REPO_ID, "archive/" + pipe.REPO)
        self.chain.queue("repo_exists", True, pipe.REPO_ID)
        self.chain.queue("head_of", pipe.HEAD1, pipe.REPO_ID)
        self.chain.queue("head_of", pipe.HEAD2, pipe.REPO_ID)
        self.chain.queue("estimate_fee_wei", 1000)
        self.chain.queue("balance_wei", pipe.WALLET_WEI, pipe.SENDER)
        self.chain.queue("receipt", receipt, pipe.PUSH_TX)
        self.cli.queue(["commit", "push"], CliResult(0, dict(
            sent=True, method="pushCommit", to=pipe.REGISTRY, txHash=pipe.PUSH_TX), ""))

    def good(self) -> Receipt:
        return registry_receipt(1, 20, 3, pipe.NOW, sender=pipe.SENDER, registry=pipe.REGISTRY,
                                events=[commit_pushed(pipe.REGISTRY, pipe.REPO_ID, pipe.HEAD2,
                                                      pipe.HEAD1, pipe.SENDER, pipe.CID)])

    def test_unverified_push_keeps_local_files(self) -> None:
        self.script(registry=False)
        self.queue_push(Receipt(1, 20, 3, pipe.NOW))
        summary = self.engine.run(True, only=pipe.REPO)
        row = self.engine.store.get(pipe.REPO, pipe.A)
        assert row is not None
        self.assertEqual((row.stage, row.status, summary["done"]), (Stage.PINNED, Status.BLOCKED, 0))
        self.assertTrue(revision_dir(self.config.paths.data_dir, row).exists())

    def test_verified_push_is_followed_by_cleanup(self) -> None:
        self.script(registry=False)
        self.queue_push(self.good())
        summary = self.engine.run(True, only=pipe.REPO)
        row = self.engine.store.get(pipe.REPO, pipe.A)
        assert row is not None
        self.assertEqual((row.stage, row.status, summary["done"]), (Stage.REGISTERED, Status.DONE, 1))
        self.assertFalse(revision_dir(self.config.paths.data_dir, row).exists())

    def test_recovered_pending_push_registers_only_with_evidence(self) -> None:
        self.script(registry=False)
        self.chain.queue("repo_id_of", pipe.REPO_ID, "archive/" + pipe.REPO)
        self.chain.queue("repo_exists", True, pipe.REPO_ID)
        self.chain.queue("head_of", pipe.HEAD1, pipe.REPO_ID)
        self.chain.queue("estimate_fee_wei", 1000)
        self.chain.queue("balance_wei", pipe.WALLET_WEI, pipe.SENDER)
        self.chain.queue("receipt", None, pipe.PUSH_TX)
        self.cli.queue(["commit", "push"], CliResult(0, dict(
            sent=True, method="pushCommit", to=pipe.REGISTRY, txHash=pipe.PUSH_TX), ""))
        self.engine.run(True, only=pipe.REPO)
        row = self.engine.store.get(pipe.REPO, pipe.A)
        assert row is not None
        self.assertEqual((row.stage, row.status), (Stage.PINNED, Status.ACTIVE))
        self.reopen()
        self.chain.queue("receipt", Receipt(1, 20, 3, pipe.NOW), pipe.PUSH_TX)
        self.engine.run(True, only=pipe.REPO)
        row = self.engine.store.get(pipe.REPO, pipe.A)
        assert row is not None
        self.assertEqual((row.stage, row.status), (Stage.PINNED, Status.BLOCKED))
        self.assertTrue(revision_dir(self.config.paths.data_dir, row).exists())
        self.engine.store.retry(pipe.REPO)
        self.reopen()
        self.chain.queue("receipt", self.good(), pipe.PUSH_TX)
        summary = self.engine.run(True, only=pipe.REPO)
        row = self.engine.store.get(pipe.REPO, pipe.A)
        assert row is not None
        self.assertEqual((row.stage, row.status, summary["done"]), (Stage.REGISTERED, Status.DONE, 1))
        self.assertFalse(revision_dir(self.config.paths.data_dir, row).exists())
        self.assertEqual(len([c for c in self.cli.calls
                              if argv(c.args)[:2] == ("commit", "push")]), 1)


# -- receipt builders ----------------------------------------------------------------

def argv(args: tuple[object, ...]) -> tuple[str, ...]:
    """The CLI arguments of a FakeCliRunner call."""
    return cast(tuple[str, ...], args[0])


def with_events(*events: RegistryEvent) -> Receipt:
    return registry_receipt(1, 100, 7, NOW, sender=SENDER, registry=REGISTRY, events=events)


def replace_event(event: RegistryEvent, **args: object) -> Receipt:
    return with_events(event._replace(args={**event.args, **args}))


def receipt_with(event: RegistryEvent, *, chain_id: int = 11155111, sender: str = SENDER,
                 to: str | None = None, registry: str = REGISTRY,
                 event_address: str | None = None) -> Receipt:
    if event_address is not None:
        event = event._replace(address=event_address)
    return registry_receipt(1, 100, 7, NOW, sender=sender, registry=registry, events=[event],
                            chain_id=chain_id, to=to)

