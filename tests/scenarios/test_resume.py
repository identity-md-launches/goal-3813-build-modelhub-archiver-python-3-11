"""Durable checkpoints survive an app restart without replaying completed work."""

from modelhub_archiver.core.model import Stage
from modelhub_archiver.core.ports import Receipt
from modelhub_archiver.state import Budget

from .support import (
    A, CID, CREATE_COST, CREATE_TX, INFO, PIECE, PUSH_COST, PUSH_TX, REPO, SIZE,
    Crash, ScenarioCase,
)


class ResumeAfterCrashScenarios(ScenarioCase):
    def resume_after(self, stage: Stage) -> None:
        self.script()
        self.crash_at = stage
        with self.assertRaises(Crash):
            self.run_send()
        checkpoint = self.row()
        self.assertEqual((checkpoint["stage"], checkpoint["status"]), (stage.value, "active"))
        completed_calls = list(self.args())
        # A fresh app/engine connection, no rediscovery needed to find this row.
        self.assert_done(self.invoke("run", "--send", "--limit", "0"))
        row = self.row()
        self.assertEqual((row["stage"], row["status"]), ("registered", "done"))
        self.assertEqual(row["size_bytes"], SIZE)
        self.assertEqual(row["downloaded_bytes"], SIZE)
        self.assertEqual(row["uploaded_bytes"], SIZE)
        self.assertEqual(row["info_hash"], INFO)
        self.assertEqual(row["piece_cids"], [PIECE])
        self.assertEqual(row["bundle_cid"], CID)
        self.assertEqual(row["repo_create_tx"], CREATE_TX)
        self.assertEqual(row["commit_push_tx"], PUSH_TX)
        self.assertEqual(row["gas_wei"], CREATE_COST + PUSH_COST)
        self.assertEqual(self.budget(Budget.BYTES)["spent"], str(SIZE))
        self.assertEqual(self.budget(Budget.GAS)["spent"], str(CREATE_COST + PUSH_COST))
        self.assertEqual(self.budget(Budget.GAS)["reserved"], "0")
        # Exactly one of each command, including both Filecoin and pin phases.
        self.assertEqual(len(self.args()), 9)
        self.assertEqual(len(set(self.args())), 9)
        for args in completed_calls:
            self.assertEqual(self.args().count(args), 1)
        self.assertGreater(self.engines_built, 1)

    def test_resume_after_discovery_and_preview_checkpoint(self) -> None:
        self.resume_after(Stage.PREVIEWED)

    def test_resume_after_verified_hf_download_checkpoint(self) -> None:
        self.resume_after(Stage.DOWNLOADED)

    def test_resume_after_torrent_checkpoint(self) -> None:
        self.resume_after(Stage.TORRENT)

    def test_resume_after_filecoin_checkpoint(self) -> None:
        self.resume_after(Stage.FILECOIN)

    def test_resume_after_verified_pin_checkpoint(self) -> None:
        self.resume_after(Stage.PINNED)

    def test_resume_after_registry_checkpoint_before_cleanup(self) -> None:
        self.resume_after(Stage.REGISTERED)

    def test_pending_push_receipt_is_reconciled_without_another_send(self) -> None:
        self.script(registry=False)
        self.queue_registry(pending=True)
        first = self.run_send()
        self.assertEqual(first.code, 0)
        self.assertEqual(first.json()["blocked"], 1)
        self.assertEqual(self.row()["stage"], "pinned")
        self.assertEqual(self.row()["status"], "active")
        self.assertEqual(self.budget(Budget.GAS)["reserved"], str(PUSH_COST))
        self.chain.queue("receipt", Receipt(1, 20, 3, self.clock.instant), PUSH_TX)
        before = list(self.args())
        self.assert_done(self.invoke("run", "--send", "--limit", "0"))
        self.assertEqual(self.args(), before)
        self.assertEqual(self.row()["commit_push_tx"], PUSH_TX)
        self.assertEqual(self.budget(Budget.GAS)["reserved"], "0")
        receipts = [call.args for call in self.chain.calls if call.method == "receipt"]
        self.assertEqual(receipts.count((PUSH_TX,)), 2)

    def test_interruption_after_push_hash_before_receipt_does_not_resend(self) -> None:
        self.script(registry=False)
        # The CLI returns its tx; the first receipt read interrupts the process.
        self.chain.queue("receipt", Crash("receipt interruption"), PUSH_TX)
        self.queue_registry(pending=True)
        with self.assertRaises(Crash):
            self.run_send()
        self.assertEqual(self.row()["status"], "active")
        self.assertTrue(any(event.outcome == "sent" and PUSH_TX in event.detail for event in self.events()))
        before = list(self.args())
        # One pending read, then a confirmed receipt on a later invocation.
        self.assertEqual(self.invoke("run", "--send", "--limit", "0").json()["blocked"], 1)
        self.chain.queue("receipt", Receipt(1, 20, 3, self.clock.instant), PUSH_TX)
        self.assert_done(self.invoke("run", "--send", "--limit", "0"))
        self.assertEqual(self.args(), before)
        self.assertEqual(self.row(REPO, A)["gas_wei"], CREATE_COST + PUSH_COST)
