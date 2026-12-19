import json
from dataclasses import replace
from unittest.mock import patch

from modelhub_archiver.core.errors import ArchiverError, BudgetReached
from modelhub_archiver.core.model import Stage, Status
from modelhub_archiver.state import Budget
from modelhub_archiver.storage import FilecoinStep
from tests.calibration.fakes import FakeCalibration

from .support import DIGEST, StorageCase

TX = "0x" + "a1" * 32
QUOTE = 10**20
PLAN = dict(network="calibration", chainId=314159, copies=2, totalBytes=17,
            shards=[dict(label="main/weights", sizeBytes=17, sha256="c" * 64)])


class FilecoinTests(StorageCase):
    def setUp(self):
        super().setUp()
        self.row = self.store.advance(self.row, Stage.TORRENT, {"info_hash": "b" * 40})
        (self.root / "torrent.json").write_bytes(b"{}")
        self.make_step()

    def make_step(self, cap=QUOTE, reads=None):
        # A dedicated payer: empty Pay account, wallet holding exactly one quote.
        self.reads = reads if reads is not None else FakeCalibration(
            wallet=QUOTE, deposits={TX: QUOTE})
        self.step = FilecoinStep(self.config, self.store, self.cli, self.ledger(usdfc=cap),
                                 lambda row: self.root, self.reads)

    def preview(self, **changes):
        self.queue(dict(PLAN, ok=True, sent=False, **changes))

    def quote(self, amount=QUOTE):
        self.queue(dict(PLAN, ok=False, sent=False,
                        funding=dict(depositUSDFCBaseUnits=str(amount), includesApproval=True)), 1)

    def upload(self, tx=None, *, copies=2, incomplete=False, write=True):
        target = self.step.manifest_of(self.row)
        if write:
            target.write_bytes(b"{}")
        file = dict(label="main/weights", pieceCid="bafkpiece", size="17",
                    complete=not incomplete, requestedCopies=2,
                    copies=[dict(providerId=i, dataSetId=9, pieceId="1", role="primary")
                            for i in range(copies)])
        body = dict(PLAN, ok=not incomplete, sent=True, files=[file], fundingTx=tx,
                    payer=self.config.chains.calibration.sender_address,
                    writtenManifest=str(target), writtenManifestSha256=DIGEST)
        if incomplete:
            body.update(incomplete=["main/weights"], writtenManifest=None)
        self.queue(body, int(incomplete))

    def budget(self):
        return self.step.ledger.status(Budget.USDFC)

    def sends(self):
        return [args for args in self.args() if "--send" in args]

    def test_preview_only(self):
        self.preview()
        self.assertEqual(self.step.run(self.row), self.row)
        self.assertEqual(self.args(), [("filecoin", "upload", str(self.root / "torrent.json"),
                                      str(self.root / "files"), "--network", "calibration", "--dry-run")])
        self.assertEqual(json.loads(self.events()[0].detail),
                         dict(shard_count=1, total_bytes=17, copies=2))

    def test_success_without_funding(self):
        self.preview()
        self.upload()
        row = self.step.run(self.row, True)
        self.assertEqual((row.stage, row.uploaded_bytes, row.piece_cids),
                         (Stage.FILECOIN, 17, ("bafkpiece",)))
        self.assertEqual((row.filecoin_txs, row.usdfc_spent), ((), 0))
        args, = self.sends()
        self.assertEqual(args[4:], (
            "--network", "calibration", "--send", "--parallel", "4", "--https-mirrors",
            "--write-manifest", str(self.root / "filecoin.json"), "--rpc-url",
            "https://wallet.example", "--from", self.config.chains.calibration.sender_address,
        ))
        detail = json.loads(self.events()[-1].detail)
        self.assertEqual(detail["manifest"], str(self.step.manifest_of(row)))
        self.assertEqual(len(detail["files"][0]["copies"]), 2)
        self.assertEqual(self.step.run(self.row, True), row)
        self.assertEqual(len(self.sends()), 1)

    def test_exact_cap_reserved_before_funding_and_settled(self):
        self.preview()
        self.quote()
        self.upload(TX)
        run = self.cli.run

        def inspect(args, timeout):
            if "--send" in args:
                self.assertIsNotNone(self.store.pending_intent(
                    self.row.repo, self.row.hf_commit, Stage.FILECOIN))
                self.assertEqual(self.budget().reserved, QUOTE if "--fund" in args else 0)
                self.assertFalse(self.store.connection.in_transaction)
            return run(args, timeout)

        with patch.object(self.cli, "run", inspect):
            row = self.step.run(self.row, True)
        self.assertEqual((row.filecoin_txs, row.usdfc_spent), ((TX,), QUOTE))
        self.assertEqual((self.budget().reserved, self.budget().spent), (0, QUOTE))
        self.assertTrue(self.budget().reached)
        self.assertEqual([e.outcome for e in self.events()],
                         ["ok", "intent", "funding_needed", "intent", "ok"])
        first, second = self.sends()
        self.assertEqual(second, (*first, "--fund"))
        self.assertNotIn("--fund", first)

    def test_zero_cap_stops_before_any_send(self):
        self.make_step(0)
        self.preview()
        with self.assertRaises(BudgetReached):
            self.step.run(self.row, True)
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.reads.calls, [])
        self.assertFalse(self.step.ledger.open_reservations())
        self.assertEqual(self.store.get(self.row.repo, self.row.hf_commit), self.row)

    def test_one_unit_short_stops_before_fund(self):
        self.make_step(QUOTE - 1)
        self.preview()
        self.quote()
        with self.assertRaises(BudgetReached):
            self.step.run(self.row, True)
        self.assertFalse(self.step.ledger.open_reservations())
        self.assertNotIn("--fund", self.sends()[-1])
        self.assertEqual(self.store.get(self.row.repo, self.row.hf_commit), self.row)
        self.assertEqual(len(self.sends()), 1)

    def test_already_spent_boundary(self):
        ledger = self.step.ledger
        ledger.reserve(Budget.USDFC, QUOTE, "prior")
        ledger.settle("prior", QUOTE)
        self.preview()
        with self.assertRaises(BudgetReached):
            self.step.run(self.row, True)
        self.assertEqual(self.sends(), [])

    def test_disabled_funding(self):
        self.step.config = replace(self.config, filecoin=replace(self.config.filecoin, fund=False))
        self.preview()
        self.quote()
        self.assertEqual(self.step.run(self.row, True).status, Status.FAILED)
        self.assertEqual(len(self.sends()), 1)
        self.assertFalse(self.step.ledger.open_reservations())

    def test_second_quote_does_not_loop(self):
        self.preview()
        self.quote()
        self.quote()
        self.assertEqual(self.step.run(self.row, True).status, Status.FAILED)
        self.assertEqual(len(self.sends()), 2)
        self.assertFalse(self.step.ledger.open_reservations())

    def test_funding_no_longer_needed(self):
        self.preview()
        self.quote()
        self.upload()
        self.assertEqual(self.step.run(self.row, True).usdfc_spent, 0)
        self.assertEqual(self.budget().remaining, QUOTE)

    def test_known_preflight_failure_releases(self):
        self.preview()
        self.quote()
        self.queue(None, 2)
        self.assertEqual(self.step.run(self.row, True).status, Status.FAILED)
        self.assertEqual(self.budget().remaining, QUOTE)

    def test_paid_partial_keeps_tx_and_cost_across_retry(self):
        self.preview()
        self.quote()
        self.upload(TX, copies=1, incomplete=True, write=False)
        row = self.step.run(self.row, True)
        self.assertEqual((row.stage, row.status), (Stage.TORRENT, Status.FAILED))
        self.assertEqual(self.budget().spent, QUOTE)
        self.store.retry(row.repo)
        self.preview()
        with self.assertRaises(BudgetReached):  # the paid partial exhausted the month
            self.step.run(row, True)
        self.make_step(2 * QUOTE)
        self.preview()
        self.upload()
        done = self.step.run(row, True)
        self.assertEqual((done.filecoin_txs, done.usdfc_spent, done.stage),
                         ((TX,), QUOTE, Stage.FILECOIN))

    def test_false_success_with_missing_copy(self):
        self.preview()
        self.upload(copies=1)
        row = self.step.run(self.row, True)
        self.assertEqual((row.stage, row.status), (Stage.TORRENT, Status.FAILED))

    def test_physical_manifest_missing(self):
        self.preview()
        self.upload(write=False)
        row = self.step.run(self.row, True)
        self.assertEqual((row.stage, row.status), (Stage.TORRENT, Status.FAILED))

    def test_unreadable_funded_response_stays_blocked_on_retry(self):
        self.preview()
        self.quote()
        self.queue(None)
        row = self.step.run(self.row, True)
        self.assertEqual(row.status, Status.BLOCKED)
        self.assertEqual(self.budget().reserved, QUOTE)
        self.store.retry(row.repo)
        self.assertEqual(self.step.run(row, True).status, Status.BLOCKED)
        self.assertEqual(len(self.sends()), 2)

    def test_malformed_success_cannot_close_intent(self):
        self.preview()
        self.queue(dict(PLAN, ok=True, sent=True, files=[]))
        self.assertEqual(self.step.run(self.row, True).status, Status.BLOCKED)
        self.assertIsNotNone(self.store.pending_intent(
            self.row.repo, self.row.hf_commit, Stage.FILECOIN))

    def test_preview_timeout_has_no_send_intent(self):
        self.cli.queue([], TimeoutError())
        with self.assertRaises(ArchiverError):
            self.step.run(self.row, True)
        self.assertFalse(self.events())
        self.preview()
        self.upload()
        self.assertEqual(self.step.run(self.row, True).stage, Stage.FILECOIN)

    def test_timeout_without_funding(self):
        self.preview()
        self.cli.queue([], TimeoutError())
        self.assertEqual(self.step.run(self.row, True).status, Status.BLOCKED)
        self.assertEqual(len(self.sends()), 1)

    def test_funded_timeout_keeps_reservation(self):
        self.preview()
        self.quote()
        self.cli.queue([], TimeoutError())
        self.assertEqual(self.step.run(self.row, True).status, Status.BLOCKED)
        self.assertEqual(self.budget().reserved, QUOTE)
        self.assertEqual(len(self.sends()), 2)

    def test_crash_before_save_cannot_replay_funded_send(self):
        self.preview()
        self.quote()
        self.upload(TX)
        with patch.object(self.store, "advance", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.step.run(self.row, True)
        self.reopen()
        self.make_step()
        self.assertEqual(self.step.run(self.row, True).status, Status.BLOCKED)
        self.assertEqual(self.budget().reserved, QUOTE)
        self.assertEqual(len(self.sends()), 2)

    def test_crash_before_settlement_rolls_back_outcome_and_row(self):
        self.preview()
        self.quote()
        self.upload(TX)
        with patch.object(self.step.ledger, "settle", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.step.run(self.row, True)
        self.reopen()
        self.make_step()
        self.assertEqual(self.store.get(self.row.repo, self.row.hf_commit), self.row)
        self.assertEqual(self.step.run(self.row, True).status, Status.BLOCKED)
        self.assertEqual(self.budget().reserved, QUOTE)
        self.assertEqual(len(self.sends()), 2)

    def test_crash_after_first_send_blocks_without_second_send(self):
        self.preview()
        self.upload()
        with patch.object(self.store, "advance", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.step.run(self.row, True)
        self.reopen()
        self.make_step()
        self.assertEqual(self.step.run(self.row, True).status, Status.BLOCKED)
        self.assertEqual(len(self.sends()), 1)

    def test_reject_non_calibration_plan_or_config(self):
        self.preview(chainId=314)
        with self.assertRaises(ArchiverError):
            self.step.run(self.row, True)
        self.step.config = replace(self.config, filecoin=replace(self.config.filecoin, network="mainnet"))
        with self.assertRaises(ArchiverError):
            self.step.run(self.row, True)
        self.assertFalse(self.sends())
