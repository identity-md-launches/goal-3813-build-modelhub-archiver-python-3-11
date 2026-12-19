"""``report`` exposes allowlisted transaction progress from durable SQLite events."""

from __future__ import annotations

import json

from modelhub_archiver.core.model import Row, Stage, Status
from modelhub_archiver.modelhub.commands import ZERO_BYTES32
from modelhub_archiver.pipeline._recovery import Recovery
from modelhub_archiver.publish.registry import RegistryStep
from modelhub_archiver.testing.fakes import commit_pushed, registry_receipt, repo_created

from tests.progress.support import (
    CREATE, PUSH, REGISTRY, SECRET_URL, SENDER, ProgressCase, tx,
)

REPO = "timm/resnet18.a1_in1k"
COMMIT = "4" * 40
OTHER = "owner/other"
OTHER_COMMIT = "5" * 40
REPO_ID = "0x" + "ab" * 32
COMMIT_HASH = "0x" + "cd" * 32


class ReportProgressTest(ProgressCase):
    def recovery(self) -> Recovery:
        return Recovery(self.store, self.engine.ledger, self.chain)  # type: ignore[arg-type]

    def verifying_recovery(self) -> Recovery:
        """Recovery as production builds it: with the RegistryStep, so a mined push
        registers only with verified RepoCreated/CommitPushed receipt evidence."""
        step = RegistryStep(self.store, self.engine.ledger, None, self.chain,  # type: ignore[arg-type]
                            self.engine.denylist, rpc_url=SECRET_URL, sender=SENDER,
                            timeout=60, registry=REGISTRY, max_polls=1)
        return Recovery(self.store, self.engine.ledger, self.chain, step)  # type: ignore[arg-type]

    def sent_with(self, row: Row, stage: str, tx_hash: str, context: dict[str, object]) -> None:
        """A registry intent carrying RegistryStep's context, then its sent event."""
        ref = f"sepolia:{row.repo}@{row.hf_commit}:{stage}:0"
        self.store.log_intent(row.repo, row.hf_commit, stage, json.dumps(
            {"ref": ref, "fee": 10, "rpc": SECRET_URL, **context}))
        self.event(row, stage, "sent", {"ref": ref, "tx": tx_hash, "note": SECRET_URL})

    def test_pending_create_then_push_across_restarts(self) -> None:
        row = self.pinned(REPO, COMMIT)
        slug = row.slug
        self.sent_with(row, CREATE, tx(1), {"parent": None, "repo_id": REPO_ID,
                                            "slug": slug, "relation": "BASE"})
        report, _ = self.report()
        line = self.row_report(report, REPO)
        self.assertEqual([{"stage": CREATE, "tx": tx(1), "status": "pending", "gas_paid_wei": None}],
                         line["transactions"])
        self.assertEqual(0, line["observed_gas_wei"])
        self.assertEqual("pinned", line["stage"])
        self.assertEqual("active", line["status"])
        totals = report["progress"]["totals"]
        assert isinstance(totals, dict)
        self.assertEqual({"mined": 0, "pending": 1, "reverted": 0}, totals["transactions"])

        # Restart one: the create receipt is still missing; checked once, nothing sent.
        current, ready = self.verifying_recovery()(row)
        self.assertFalse(ready)
        self.assertEqual([tx(1)], self.chain.lookups)
        self.assertEqual(Status.ACTIVE, current.status)
        report, _ = self.report()
        pending = self.row_report(report, REPO)["transactions"]
        assert isinstance(pending, list)
        self.assertEqual("pending", pending[0]["status"])

        # Restart two: the create is mined and verified; the push is then sent and left pending.
        self.chain.receipts[tx(1)] = registry_receipt(
            1, 500, 7, self.clock.now(), sender=SENDER, registry=REGISTRY,
            events=[repo_created(REGISTRY, REPO_ID, SENDER, slug)])
        current, ready = self.verifying_recovery()(current)
        self.assertTrue(ready)
        self.assertEqual(Stage.PINNED, current.stage)
        self.sent_with(current, PUSH, tx(2), {"parent": ZERO_BYTES32, "repo_id": REPO_ID,
                                              "cid": current.bundle_cid})
        report, _ = self.report()
        line = self.row_report(report, REPO)
        self.assertEqual([("registry.create", "mined", 3500), ("registry.push", "pending", None)],
                         [(t["stage"], t["status"], t["gas_paid_wei"]) for t in line["transactions"]])
        self.assertEqual(3500, line["observed_gas_wei"])

        # Restart three: the push is mined with verified evidence; the row registers
        # with consistent gas.
        assert current.bundle_cid is not None
        self.chain.receipts[tx(2)] = registry_receipt(
            1, 1000, 9, self.clock.now(), sender=SENDER, registry=REGISTRY,
            events=[commit_pushed(REGISTRY, REPO_ID, COMMIT_HASH, ZERO_BYTES32, SENDER,
                                  current.bundle_cid)])
        current, ready = self.verifying_recovery()(current)
        self.assertTrue(ready)
        self.assertEqual(Stage.REGISTERED, current.stage)
        report, _ = self.report()
        line = self.row_report(report, REPO)
        self.assertEqual(tx(1), line["repo_create_tx"])
        self.assertEqual(tx(2), line["commit_push_tx"])
        self.assertEqual(12_500, line["observed_gas_wei"])
        self.assertEqual(line["gas_wei"], line["observed_gas_wei"])
        self.assertEqual(report["totals"]["gas_wei"], report["progress"]["totals"]["observed_gas_wei"])
        totals = report["progress"]["totals"]
        self.assertEqual({"mined": 2, "pending": 0, "reverted": 0}, totals["transactions"])
        self.assertEqual([], line["unresolved_intents"])

    def test_plain_recovery_settles_gas_but_never_registers_unverified(self) -> None:
        """Without the RegistryStep, mined receipts are charged but the row stays PINNED."""
        row = self.pinned(REPO, COMMIT)
        self.sent(row, CREATE, tx(1))
        self.chain.mine(tx(1), 1, 500, 7, self.clock.now())
        current, ready = self.recovery()(row)
        self.assertTrue(ready)
        self.sent(current, PUSH, tx(2))
        self.chain.mine(tx(2), 1, 1000, 9, self.clock.now())
        current, ready = self.recovery()(current)
        self.assertTrue(ready)
        self.assertEqual(Stage.PINNED, current.stage)
        report, _ = self.report()
        line = self.row_report(report, REPO)
        self.assertEqual(12_500, line["observed_gas_wei"])
        self.assertIsNone(line["commit_push_tx"])

    def test_revert_reports_paid_gas_on_an_unfinished_row(self) -> None:
        row = self.pinned(REPO, COMMIT)
        self.sent(row, CREATE, tx(3))
        self.chain.mine(tx(3), 0, 400, 5, self.clock.now())
        current, ready = self.recovery()(row)
        self.assertFalse(ready)
        self.assertEqual(Status.FAILED, current.status)
        report, _ = self.report()
        line = self.row_report(report, REPO)
        self.assertEqual([{"stage": CREATE, "tx": tx(3), "status": "reverted", "gas_paid_wei": 2000}],
                         line["transactions"])
        self.assertEqual(2000, line["observed_gas_wei"])
        totals = report["progress"]["totals"]
        assert isinstance(totals, dict)
        self.assertEqual({"mined": 0, "pending": 0, "reverted": 1}, totals["transactions"])
        self.assertEqual(2000, totals["observed_gas_wei"])

    def test_repeated_report_is_stable_and_deduplicated_by_tx(self) -> None:
        row = self.pinned(REPO, COMMIT)
        self.sent(row, CREATE, tx(4))
        self.event(row, CREATE, "sent", {"tx": tx(4)})          # duplicate record
        self.event(row, CREATE, "mined", {"tx": tx(4), "cost": 77})
        self.event(row, CREATE, "sent", {"tx": tx(4).upper().replace("0X", "0x")})  # late, same tx
        first, first_text = self.report()
        second, second_text = self.report()
        self.assertEqual(first_text, second_text)
        line = self.row_report(first, REPO)
        self.assertEqual([{"stage": CREATE, "tx": tx(4), "status": "mined", "gas_paid_wei": 77}],
                         line["transactions"])
        totals = second["progress"]["totals"]
        assert isinstance(totals, dict)
        self.assertEqual(77, totals["observed_gas_wei"])

    def test_unrelated_rows_stay_separate_and_details_never_leak(self) -> None:
        row = self.pinned(REPO, COMMIT, 1)
        other = self.pinned(OTHER, OTHER_COMMIT, 2)
        self.sent(row, CREATE, tx(5))
        self.sent(other, CREATE, tx(6))
        self.event(other, CREATE, "mined", {"tx": tx(6), "cost": 11, "extra": SECRET_URL})
        self.event(other, PUSH, "sent", {"tx": "not-a-hash"})
        self.event(other, "registry.head", "recorded", {"tx": tx(7), "head": "0x" + "ab" * 32})
        self.event(other, "filecoin", "sent", {"tx": tx(8)})
        report, text = self.report()
        self.assertNotIn(SECRET_URL, text)
        self.assertNotIn("secret-key", text)
        mine = self.row_report(report, REPO)["transactions"]
        theirs = self.row_report(report, OTHER)["transactions"]
        self.assertEqual([tx(5)], [t["tx"] for t in mine])
        self.assertEqual([tx(6)], [t["tx"] for t in theirs])
        totals = report["progress"]["totals"]
        assert isinstance(totals, dict)
        self.assertEqual({"mined": 1, "pending": 1, "reverted": 0}, totals["transactions"])
        self.assertEqual(11, totals["observed_gas_wei"])
        for line in report["rows"]:
            self.assertFalse({"transactions", "stage_timings", "observed_gas_wei"} & set(line))
            self.assertTrue({"repo", "hf_commit", "stage", "status", "info_hash", "piece_cids",
                             "bundle_cid", "filecoin_txs", "gas_wei", "seq"} <= set(line))

    def test_unresolved_intent_and_persisted_stage_timings(self) -> None:
        row = self.pinned(REPO, COMMIT)
        self.timing(row, "downloaded", 2.5)
        self.timing(row, "pinned", 1.25)
        self.store.log_event(row.repo, row.hf_commit, "pipeline.Bad Name!", self.clock.now(),
                             self.clock.now(), "active", "", kind="pipeline")
        self.intent(row, PUSH)
        report, text = self.report()
        line = self.row_report(report, REPO)
        self.assertEqual(["registry.push"], line["unresolved_intents"])
        self.assertEqual([], line["transactions"])
        timings = line["stage_timings"]
        assert isinstance(timings, list)
        self.assertEqual([("downloaded", 2.5), ("pinned", 1.25)],
                         [(t["stage"], t["seconds"]) for t in timings])
        self.assertTrue(all(t["outcome"] == "active" for t in timings))
        self.assertNotIn("detail", text)
