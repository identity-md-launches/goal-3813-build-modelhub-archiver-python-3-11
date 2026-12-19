"""USDFC monthly budget at the Calibration upload boundary, with lazy fake reads."""

import json
from dataclasses import replace

from modelhub_archiver.adapters.calibration import PayAccount, ReadFailed
from modelhub_archiver.core.errors import BudgetReached
from modelhub_archiver.core.model import Stage, Status
from modelhub_archiver.state import Budget
from modelhub_archiver.storage import FilecoinStep
from modelhub_archiver.storage.filecoin import EVENT_BOUND, EVENT_EVIDENCE, account_cost
from tests.storage.support import DIGEST, StorageCase

from .fakes import FakeCalibration

TX = "0x" + "c3" * 32
QUOTE = 10**18
CAP = 10 * QUOTE
PLAN = dict(network="calibration", chainId=314159, copies=2, totalBytes=17,
            shards=[dict(label="main/weights", sizeBytes=17, sha256="c" * 64)])


class BoundaryCase(StorageCase):
    def setUp(self) -> None:
        super().setUp()
        self.row = self.store.advance(self.row, Stage.TORRENT, {"info_hash": "b" * 40})
        (self.root / "torrent.json").write_bytes(b"{}")
        self.payer = self.config.chains.calibration.sender_address
        self.make_step()

    def make_step(self, cap: int = CAP, reads: FakeCalibration | None = None,
                  fund: bool = True) -> None:
        self.reads = reads if reads is not None else FakeCalibration(
            wallet=QUOTE, deposits={TX: QUOTE})
        config = replace(self.config, filecoin=replace(self.config.filecoin, fund=fund))
        self.step = FilecoinStep(config, self.store, self.cli, self.ledger(usdfc=cap),
                                 lambda row: self.root, self.reads)

    def preview(self) -> None:
        self.queue(dict(PLAN, ok=True, sent=False))

    def quote(self, amount: int = QUOTE) -> None:
        self.queue(dict(PLAN, ok=False, sent=False, funding=dict(
            depositUSDFCBaseUnits=str(amount), includesApproval=True)), 1)

    def upload(self, tx: str | None = None, *, copies: int = 2, incomplete: bool = False,
               payer: str | None = None, digest: str = DIGEST) -> None:
        target = self.step.manifest_of(self.row)
        if not incomplete:
            target.write_bytes(b"{}")
        file = dict(label="main/weights", pieceCid="bafkpiece", size="17",
                    complete=not incomplete, requestedCopies=2,
                    copies=[dict(providerId=i, dataSetId=9, pieceId="1", role="primary")
                            for i in range(copies)])
        body = dict(PLAN, ok=not incomplete, sent=True, files=[file], fundingTx=tx,
                    payer=payer or self.payer, writtenManifest=str(target),
                    writtenManifestSha256=digest)
        if incomplete:
            body.update(incomplete=["main/weights"], writtenManifest=None)
        self.queue(body, int(incomplete))

    def sends(self) -> list[tuple[str, ...]]:
        return [tuple(a) for a in self.args() if "--send" in a]

    def budget(self):  # type: ignore[no-untyped-def]
        return self.step.ledger.status(Budget.USDFC)

    def outcome(self) -> dict[str, object]:
        detail = [e for e in self.events() if e.kind == "filecoin_upload"][-1].detail
        return dict(json.loads(detail))

    def current(self):  # type: ignore[no-untyped-def]
        return self.store.get(self.row.repo, self.row.hf_commit)


class SufficientBudget(BoundaryCase):
    def test_funded_upload_settles_verified_deposit_not_quote(self) -> None:
        self.preview()
        self.quote()
        self.upload(TX)
        row = self.step.run(self.row, True)
        self.assertEqual((row.stage, row.status, row.usdfc_spent, row.filecoin_txs),
                         (Stage.FILECOIN, Status.ACTIVE, QUOTE, (TX,)))
        self.assertEqual((self.budget().spent, self.budget().reserved), (QUOTE, 0))
        detail = self.outcome()
        self.assertEqual((detail["deposit"], detail["quote"], detail["approval"]),
                         (str(QUOTE), str(QUOTE), True))
        self.assertEqual(detail["manifest_sha256"], DIGEST)
        self.assertEqual(detail["payer"], self.payer)
        self.assertIn(("deposit_transfers", TX, self.payer), self.reads.calls)
        first, second = self.sends()
        self.assertEqual(second, (*first, "--fund"))

    def test_dry_run_reads_nothing(self) -> None:
        self.preview()
        self.assertEqual(self.step.run(self.row), self.row)
        self.assertEqual(self.reads.calls, [])

    def test_prepaid_usage_is_bounded_reserved_and_counted(self) -> None:
        reads = FakeCalibration(accounts=[PayAccount(5 * QUOTE, QUOTE, 0, 0),
                                          PayAccount(5 * QUOTE, 3 * QUOTE, 7, 0)])
        self.make_step(reads=reads)
        self.preview()
        self.upload()
        seen: list[int] = []
        run = self.cli.run

        def inspect(args, timeout):  # type: ignore[no-untyped-def]
            if "--send" in args:
                seen.append(self.budget().reserved)
            return run(args, timeout)

        self.cli.run = inspect  # type: ignore[method-assign]
        row = self.step.run(self.row, True)
        self.assertEqual(seen, [4 * QUOTE])  # all free prepaid funds were at risk
        self.assertEqual(row.usdfc_spent, 2 * QUOTE)  # what the new rails locked
        detail = self.outcome()
        self.assertEqual((detail["deposit"], detail["prepaid_usage"], detail["recurring_rate_delta"]),
                         ("0", str(2 * QUOTE), "7"))
        self.assertEqual(self.budget().spent, 2 * QUOTE)

    def test_prepaid_funds_beyond_budget_stop_before_send(self) -> None:
        self.make_step(cap=QUOTE, reads=FakeCalibration(accounts=[PayAccount(3 * QUOTE, 0, 0, 0)]))
        self.preview()
        with self.assertRaises(BudgetReached):
            self.step.run(self.row, True)
        self.assertEqual(self.sends(), [])
        self.assertEqual([e.kind for e in self.events()][-1], EVENT_BOUND)
        self.assertFalse(self.step.ledger.open_reservations())

    def test_unused_deposit_becomes_credit_not_counted_twice(self) -> None:
        # Deposit 1 quote, only half locked; the next upload uses the other half.
        reads = FakeCalibration(wallet=QUOTE, deposits={TX: QUOTE}, accounts=[
            PayAccount(0, 0, 0, 0), PayAccount(0, 0, 0, 0), PayAccount(QUOTE, QUOTE // 2, 0, 0),
        ])  # quote attempt, funded attempt, after the send
        self.make_step(reads=reads)
        self.preview()
        self.quote()
        self.upload(TX)
        row = self.step.run(self.row, True)
        self.assertEqual(row.usdfc_spent, QUOTE)
        self.assertEqual(self.step.credit(), QUOTE // 2)
        evidence = account_cost(PayAccount(QUOTE, QUOTE // 2, 0, 0), PayAccount(QUOTE, QUOTE, 0, 0),
                                0, QUOTE // 2)
        self.assertEqual((evidence.cost, evidence.credit_after), (0, 0))

    def test_exact_cap_is_allowed(self) -> None:
        self.make_step(cap=QUOTE)
        self.preview()
        self.quote()
        self.upload(TX)
        self.assertEqual(self.step.run(self.row, True).stage, Stage.FILECOIN)
        self.assertTrue(self.budget().reached)


class ExhaustedBudget(BoundaryCase):
    def test_zero_cap_never_sends_or_reads(self) -> None:
        self.make_step(cap=0)
        self.preview()
        with self.assertRaises(BudgetReached):
            self.step.run(self.row, True)
        self.assertEqual((self.sends(), self.reads.calls), ([], []))

    def test_spent_month_never_sends(self) -> None:
        self.step.ledger.reserve(Budget.USDFC, CAP, "earlier")
        self.step.ledger.settle("earlier", CAP)
        self.preview()
        with self.assertRaises(BudgetReached):
            self.step.run(self.row, True)
        self.assertEqual(self.sends(), [])

    def test_quote_over_remaining_never_funds(self) -> None:
        self.make_step(cap=QUOTE - 1)
        self.preview()
        self.quote()
        with self.assertRaises(BudgetReached):
            self.step.run(self.row, True)
        self.assertEqual(len(self.sends()), 1)
        self.assertNotIn("--fund", self.sends()[0])

    def test_wallet_larger_than_remaining_is_refused_for_fund(self) -> None:
        self.make_step(cap=2 * QUOTE, reads=FakeCalibration(wallet=5 * QUOTE, deposits={TX: QUOTE}))
        self.preview()
        self.quote()
        with self.assertRaises(BudgetReached):
            self.step.run(self.row, True)
        self.assertEqual(len(self.sends()), 1)
        self.assertFalse(self.step.ledger.open_reservations())

    def test_funding_disabled_never_funds_or_reads_wallet(self) -> None:
        self.make_step(fund=False)
        self.preview()
        self.quote()
        self.assertEqual(self.step.run(self.row, True).status, Status.FAILED)
        self.assertNotIn("usdfc_balance", [c[0] for c in self.reads.calls])
        self.assertEqual(len(self.sends()), 1)

    def test_wallet_below_quote_stops_cleanly(self) -> None:
        self.make_step(reads=FakeCalibration(wallet=QUOTE - 1))
        self.preview()
        self.quote()
        row = self.step.run(self.row, True)
        self.assertEqual(row.status, Status.FAILED)
        self.assertEqual(len(self.sends()), 1)


class Repriced(BoundaryCase):
    def test_reprice_within_wallet_bound_counts_actual_deposit(self) -> None:
        reads = FakeCalibration(wallet=2 * QUOTE, deposits={TX: 2 * QUOTE})
        self.make_step(reads=reads)
        self.preview()
        self.quote()
        self.upload(TX)
        row = self.step.run(self.row, True)
        self.assertEqual(row.usdfc_spent, 2 * QUOTE)
        detail = self.outcome()
        self.assertTrue(detail["repriced"])
        self.assertEqual((detail["quote"], detail["deposit"], detail["exposure"]),
                         (str(QUOTE), str(2 * QUOTE), str(2 * QUOTE)))
        self.assertEqual(self.budget().spent, 2 * QUOTE)

    def test_second_quote_is_not_followed(self) -> None:
        self.preview()
        self.quote()
        self.quote(2 * QUOTE)
        self.assertEqual(self.step.run(self.row, True).status, Status.FAILED)
        self.assertEqual(len(self.sends()), 2)
        self.assertFalse(self.step.ledger.open_reservations())


class WrongChain(BoundaryCase):
    def test_read_rpc_on_other_chain_stops_before_send(self) -> None:
        self.make_step(reads=FakeCalibration(chain=314))
        self.preview()
        row = self.step.run(self.row, True)
        self.assertEqual(row.status, Status.FAILED)
        self.assertIn("314", str(row.last_error))
        self.assertEqual(self.sends(), [])

    def test_upload_by_other_payer_blocks_with_exposure_open(self) -> None:
        self.preview()
        self.upload(payer="0x" + "12" * 20)
        self.assertEqual(self.step.run(self.row, True).status, Status.BLOCKED)
        self.assertEqual(len(self.step.ledger.open_reservations()), 1)


class MissingEvidence(BoundaryCase):
    def test_receipt_missing_blocks_keeps_tx_and_reservation(self) -> None:
        self.make_step(reads=FakeCalibration(wallet=QUOTE, deposits={TX: None}))
        self.preview()
        self.quote()
        self.upload(TX)
        row = self.step.run(self.row, True)
        self.assertEqual((row.status, row.stage, row.usdfc_spent, row.filecoin_txs),
                         (Status.BLOCKED, Stage.TORRENT, 0, (TX,)))
        self.assertEqual((self.budget().reserved, self.budget().spent), (QUOTE, 0))
        self.assertEqual(self.events()[-1].kind, EVENT_EVIDENCE)
        self.store.retry(row.repo)
        self.assertEqual(self.step.run(row, True).status, Status.BLOCKED)
        self.assertEqual(len(self.sends()), 2)

    def test_unresolved_exposure_survives_restart_and_month_rollover(self) -> None:
        self.make_step(reads=FakeCalibration(wallet=QUOTE, deposits={TX: ReadFailed("timeout")}))
        self.preview()
        self.quote()
        self.upload(TX)
        self.assertEqual(self.step.run(self.row, True).status, Status.BLOCKED)
        self.reopen()
        self.clock.advance(hours=2)  # 2026-01-31T23:00 -> February
        self.make_step()
        status = self.budget()
        self.assertEqual((status.window, status.reserved, status.remaining), ("2026-02", QUOTE, CAP - QUOTE))
        self.assertEqual(self.step.run(self.row, True).status, Status.BLOCKED)
        self.assertEqual(len(self.sends()), 2)


class Partial(BoundaryCase):
    def test_paid_partial_counts_verified_deposit_and_fails(self) -> None:
        self.preview()
        self.quote()
        self.upload(TX, copies=1, incomplete=True)
        row = self.step.run(self.row, True)
        self.assertEqual((row.stage, row.status, row.usdfc_spent), (Stage.TORRENT, Status.FAILED, QUOTE))
        self.assertEqual((self.budget().spent, self.budget().reserved), (QUOTE, 0))
        self.assertIsNone(self.outcome()["manifest_sha256"])

    def test_manifest_digest_mismatch_does_not_advance(self) -> None:
        self.preview()
        self.upload(digest="0" * 64)
        row = self.step.run(self.row, True)
        self.assertEqual((row.stage, row.status), (Stage.TORRENT, Status.FAILED))


class Timeouts(BoundaryCase):
    def test_bound_read_timeout_stops_before_send(self) -> None:
        reads = FakeCalibration(accounts=[ReadFailed("eth_call: TimeoutError")])  # type: ignore[list-item]
        self.make_step(reads=reads)
        self.preview()
        row = self.step.run(self.row, True)
        self.assertEqual(row.status, Status.FAILED)
        self.assertIn("cannot bound", str(row.last_error))
        self.assertEqual(self.sends(), [])
        self.assertFalse(self.step.ledger.open_reservations())

    def test_wallet_read_timeout_stops_before_fund(self) -> None:
        self.make_step(reads=FakeCalibration(wallet=ReadFailed("timeout")))  # type: ignore[arg-type]
        self.preview()
        self.quote()
        self.assertEqual(self.step.run(self.row, True).status, Status.FAILED)
        self.assertEqual(len(self.sends()), 1)

    def test_cli_timeout_after_fund_keeps_full_exposure(self) -> None:
        self.preview()
        self.quote()
        self.cli.queue([], TimeoutError())
        self.assertEqual(self.step.run(self.row, True).status, Status.BLOCKED)
        self.assertEqual(self.budget().reserved, QUOTE)

    def test_after_send_read_timeout_blocks(self) -> None:
        reads = FakeCalibration(accounts=[PayAccount(0, 0, 0, 0), ReadFailed("timeout")])  # type: ignore[list-item]
        self.make_step(reads=reads)
        self.preview()
        self.upload()
        self.assertEqual(self.step.run(self.row, True).status, Status.BLOCKED)
        self.assertEqual(len(self.step.ledger.open_reservations()), 1)

    def test_no_reader_stops_before_send(self) -> None:
        self.step.reads = None
        self.preview()
        self.assertEqual(self.step.run(self.row, True).status, Status.FAILED)
        self.assertEqual(self.sends(), [])
