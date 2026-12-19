"""Calibration uploads bounded by the monthly USDFC budget at the send boundary.

Every ``filecoin upload --send`` is preceded by a read-only bound of what it could
take from the payer (the configured ``sender_address``, best a dedicated payer):

* without ``--fund``: the Filecoin Pay account's free funds (``funds - lockupCurrent``)
  not already counted as spend (the payer's *credit*, see below);
* with ``--fund``: that plus the payer's whole USDFC wallet balance, because the
  funded run prepares again and may reprice the deposit; only the wallet can pay it.

That bound is reserved against ``usdfc_per_month`` in the same transaction as the
durable intent; if it does not fit, or cannot be read, nothing is sent. A zero or
exhausted budget stops before any send. ``--fund`` is used only when funding is
enabled and a definite ``sent=false`` quote fits the remaining budget.

Proven cost replaces the reservation. It is derived from evidence, never from a quote:
the deposit is the USDFC ``Transfer(payer -> Filecoin Pay)`` in the funding tx's
receipt, and prepaid usage is the drop in free Pay funds across the send. Counted
spend is ``deposit + max(0, usage - credit - deposit)``; deposits not yet used become
credit so later usage is not counted twice. Approvals cost no USDFC and are recorded
as a flag. Recurring rail charges (``lockupRate`` per epoch) continue after upload
while the account has funds; only the rate change is recorded, not a monthly charge.

If evidence is missing (receipt unavailable, read timeout) the row is BLOCKED and the
intent and reservation stay open, so the exposure keeps counting through restarts
and in every later month until reconciled.
"""

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4

from ..adapters.calibration import CALIBRATION_CHAIN_ID, CalibrationReads, PayAccount, ReadFailed
from ..core.config import Config
from ..core.errors import AmbiguousOutcome, ArchiverError, BudgetReached
from ..core.model import Row, Stage, Status
from ..core.ports import CliRunner
from ..modelhub.commands import (
    CliFailure, FilecoinPlan, FilecoinUpload, FundingNeeded, IncompleteUpload,
    filecoin_upload_preview, filecoin_upload_send,
)
from ..state import EVENT_INTENT, Budget, BudgetLedger, StateStore
from .torrent import _verified

_OUTCOME = "filecoin_upload"
EVENT_BOUND = "filecoin_bound"
EVENT_EVIDENCE = "filecoin_evidence"
_CREDIT_TABLE = (
    "CREATE TABLE IF NOT EXISTS filecoin_credit ("
    " payer TEXT PRIMARY KEY, amount TEXT NOT NULL)"
)


def _complete(plan: FilecoinPlan, upload: FilecoinUpload) -> bool:
    if upload.incomplete or len(upload.files) != len(plan.shards):
        return False
    for shard, file in zip(plan.shards, upload.files, strict=True):
        if (file.label != shard.label or not file.complete
                or file.requested_copies != plan.copies
                or len({copy.provider_id for copy in file.copies}) < plan.copies):
            return False
    return True


class Snapshot(NamedTuple):
    """Payer state read before a send; wallet is read only for a funded send."""

    account: PayAccount
    wallet: int


class Evidence(NamedTuple):
    deposit: int
    usage: int
    credit_before: int
    credit_after: int
    cost: int
    rate_delta: int


def account_cost(before: PayAccount, after: PayAccount, deposit: int,
                 credit: int) -> Evidence:
    """Counted spend from verified deposit and Pay account reads (no double counting)."""
    usage = max(0, before.available + deposit - after.available)
    cost = deposit + max(0, usage - credit - deposit)
    return Evidence(deposit, usage, credit, max(0, credit + deposit - usage), cost,
                    after.lockup_rate - before.lockup_rate)


class _Unproven(Exception):
    pass


@dataclass
class FilecoinStep:
    """Run under the pipeline run lock, outside any enclosing SQLite transaction.

    Known failures return FAILED. AmbiguousOutcome or missing cost evidence becomes
    BLOCKED with the intent and reservation still open, so even a generic retry cannot
    silently replay it. ``reads`` is consulted only with ``send``; without it a send
    stops cleanly because no bound can be established.
    """

    config: Config
    store: StateStore
    cli: CliRunner
    ledger: BudgetLedger
    root_of: Callable[[Row], Path]
    reads: CalibrationReads | None = None

    from_stage = Stage.TORRENT

    def manifest_of(self, row: Row) -> Path:
        return self.root_of(row) / "filecoin.json"

    def manifest_digest_of(self, row: Row) -> str | None:
        """The sha256 of the Filecoin manifest recorded by the latest successful
        upload of row (from the durable event log), or None when none was recorded."""
        for event in reversed(self.store.events(row.repo, row.hf_commit)):
            if event.stage != Stage.FILECOIN or event.kind != _OUTCOME:
                continue
            if event.outcome != "ok":
                return None
            try:
                detail: object = json.loads(event.detail)
            except ValueError:
                return None
            digest = detail.get("manifest_sha256") if isinstance(detail, dict) else None
            return digest if isinstance(digest, str) and digest else None
        return None

    @property
    def payer(self) -> str:
        return self.config.chains.calibration.sender_address

    def _pending(self, row: Row) -> bool:
        # Ignore generic pipeline events, including errors logged after a crash.
        for event in reversed(self.store.events(row.repo, row.hf_commit)):
            if event.stage == Stage.FILECOIN and event.kind in (EVENT_INTENT, _OUTCOME):
                return event.kind == EVENT_INTENT
        return False

    def credit(self) -> int:
        """USDFC deposited and counted as spend but not yet used by the payer's uploads."""
        conn = self.store.connection
        conn.execute(_CREDIT_TABLE)
        found = conn.execute("SELECT amount FROM filecoin_credit WHERE payer = ?",
                             (self.payer.lower(),)).fetchone()
        return 0 if found is None else int(found["amount"])

    def run(self, row: Row, send: bool = False) -> Row:
        if self.ledger.store is not self.store or self.store.connection.in_transaction:
            raise ValueError("Filecoin needs a shared store and independently durable intents")
        current = self.store.get(row.repo, row.hf_commit)
        if current is None:
            raise ArchiverError("Filecoin requires a stored torrent")
        if current.stage != self.from_stage or current.status != Status.ACTIVE:
            return current
        row = current
        if self._pending(row):
            return self.store.mark_blocked(row, "Filecoin intent has no outcome; reconcile before retry")
        if self.config.filecoin.network != "calibration":
            raise ArchiverError("only Filecoin Calibration is supported")
        root = self.root_of(row)
        if self.manifest_of(row).is_symlink() or (root / "torrent.json").is_symlink():
            raise ArchiverError("unsafe Filecoin manifest path")
        start = self.store.now()
        plan = filecoin_upload_preview(
            self.cli, root / "torrent.json", root / "files", timeout=self.config.cli.timeout_seconds,
        )
        if (plan.network != "calibration" or plan.chain_id != CALIBRATION_CHAIN_ID
                or not plan.shards or plan.copies < 1
                or sum(s.size_bytes for s in plan.shards) != plan.total_bytes):
            raise ArchiverError("invalid Calibration upload plan")
        self.store.log_event(
            row.repo, row.hf_commit, "filecoin.preview", start, self.store.now(), "ok",
            json.dumps({"shard_count": len(plan.shards), "total_bytes": plan.total_bytes,
                        "copies": plan.copies}),
        )
        if not send:
            return row
        try:
            outcome = self._bounded(row, plan, None)
            if isinstance(outcome, FundingNeeded):
                if not self.config.filecoin.fund:
                    return self.store.set_error(row, f"{outcome}; funding disabled")
                outcome = self._bounded(row, plan, outcome)
                if isinstance(outcome, FundingNeeded):
                    return self.store.set_error(row, "funding still required after --fund")
            return outcome
        except AmbiguousOutcome as exc:
            return self.store.mark_blocked(row, f"Filecoin outcome unknown: {exc}")

    def _stop(self, row: Row, reason: str, detail: dict[str, object]) -> None:
        now = self.store.now()
        self.store.log_event(row.repo, row.hf_commit, Stage.FILECOIN, now, now, "stopped",
                             json.dumps({"reason": reason, **detail}), kind=EVENT_BOUND)

    def _bounded(
        self, row: Row, plan: FilecoinPlan, quote: FundingNeeded | None,
    ) -> Row | FundingNeeded:
        """Bound exposure, then send; stop cleanly before any send when it cannot fit."""
        remaining = self.ledger.status(Budget.USDFC).remaining
        if remaining == 0:
            self._stop(row, "USDFC budget exhausted", {"remaining": "0"})
            raise BudgetReached(Budget.USDFC.value)
        if quote is not None and quote.deposit_base_units > remaining:
            self._stop(row, "quote exceeds remaining USDFC budget",
                       {"quote": str(quote.deposit_base_units), "remaining": str(remaining)})
            raise BudgetReached(Budget.USDFC.value)
        if self.reads is None:
            return self.store.set_error(row, "cannot bound Calibration USDFC exposure: no read RPC")
        try:
            chain = self.reads.chain_id()
            if chain != CALIBRATION_CHAIN_ID:
                return self.store.set_error(
                    row, f"read RPC is chain {chain}, not Calibration ({CALIBRATION_CHAIN_ID})")
            account = self.reads.pay_account(self.payer)
            wallet = self.reads.usdfc_balance(self.payer) if quote is not None else 0
        except ReadFailed as exc:
            return self.store.set_error(row, f"cannot bound Calibration USDFC exposure: {exc}")
        if quote is not None and wallet < quote.deposit_base_units:
            return self.store.set_error(row, "payer USDFC balance is below the quoted deposit")
        exposure = wallet + max(0, account.available - self.credit())
        if exposure > remaining:
            self._stop(row, "payer exposure exceeds remaining USDFC budget; use a dedicated payer",
                       {"exposure": str(exposure), "remaining": str(remaining)})
            raise BudgetReached(Budget.USDFC.value)
        return self._attempt(row, plan, Snapshot(account, wallet), exposure, quote)

    def _event(self, row: Row, start: datetime, outcome: str, detail: dict[str, object]) -> None:
        self.store.log_event(row.repo, row.hf_commit, Stage.FILECOIN, start, self.store.now(),
                             outcome, json.dumps(detail), kind=_OUTCOME)

    def _evidence(self, upload: FilecoinUpload, before: Snapshot) -> Evidence:
        assert self.reads is not None
        deposit = 0
        if upload.funding_tx:
            found = self.reads.deposit_transfers(upload.funding_tx, self.payer)
            if found is None:
                raise _Unproven("funding receipt not available")
            deposit = found
        after = self.reads.pay_account(self.payer)
        return account_cost(before.account, after, deposit, self.credit())

    def _attempt(
        self, row: Row, plan: FilecoinPlan, before: Snapshot, exposure: int,
        quote: FundingNeeded | None,
    ) -> Row | FundingNeeded:
        root = self.root_of(row)
        target = self.manifest_of(row)
        chain = self.config.chains.calibration
        fund = quote is not None
        ref = f"filecoin:{uuid4().hex}"
        start = self.store.now()
        with self.store.transaction():
            if self.store.get(row.repo, row.hf_commit) != row or self._pending(row):
                raise ArchiverError("Filecoin state changed before send")
            self.ledger.reserve(Budget.USDFC, exposure, ref)
            self.store.log_intent(row.repo, row.hf_commit, Stage.FILECOIN, json.dumps({
                "fund": fund, "reservation": ref, "exposure": str(exposure),
                "quote": None if quote is None else str(quote.deposit_base_units),
                "payer": self.payer, "pay_account": [str(v) for v in before.account],
                "wallet": str(before.wallet),
            }))

        try:
            upload = filecoin_upload_send(
                self.cli, root / "torrent.json", root / "files", write_manifest=target,
                rpc_url=chain.wallet_rpc_url, sender=chain.sender_address,
                timeout=self.config.cli.timeout_seconds, fund=fund,
                parallel=4, https_mirrors=True,
            )
        except IncompleteUpload as partial:
            upload = partial.result
        except (FundingNeeded, CliFailure) as exc:
            # The adapter identified a definite pre-upload stop.
            with self.store.transaction():
                self.ledger.release(ref)
                if isinstance(exc, FundingNeeded):
                    self._event(row, start, "funding_needed", {
                        "quote": str(exc.deposit_base_units),
                        "includes_approval": exc.includes_approval})
                    return exc
                self._event(row, start, "failed", {"error": str(exc)})
                return self.store.set_error(row, str(exc))

        if (upload.network != plan.network or upload.chain_id != plan.chain_id
                or upload.shards != plan.shards or upload.total_bytes != plan.total_bytes
                or upload.copies != plan.copies or (upload.funding_tx and not fund)):
            raise AmbiguousOutcome("upload does not match the authorized plan")
        if upload.payer is None or upload.payer.lower() != self.payer.lower():
            raise AmbiguousOutcome("upload payer is not the configured payer")
        txs = row.filecoin_txs + ((upload.funding_tx,) if upload.funding_tx else ())
        try:
            proof = self._evidence(upload, before)
        except (ReadFailed, _Unproven) as exc:
            # Paid or not, the cost is unproven: keep intent and reservation open.
            with self.store.transaction() as conn:
                now = self.store.now()
                self.store.log_event(row.repo, row.hf_commit, Stage.FILECOIN, start, now,
                                     "unproven", json.dumps({
                                         "error": str(exc), "funding_tx": upload.funding_tx,
                                         "piece_cids": list(upload.piece_cids),
                                         "reservation": ref}), kind=EVENT_EVIDENCE)
                blocked = self.store.mark_blocked(row, f"Filecoin cost evidence missing: {exc}")
                conn.execute("UPDATE revisions SET filecoin_txs=? WHERE repo=? AND hf_commit=?",
                             (json.dumps(txs), row.repo, row.hf_commit))
            updated = self.store.get(row.repo, row.hf_commit)
            return updated if updated is not None else blocked

        error = None
        digest = upload.written_manifest_sha256
        if not _complete(plan, upload):
            error = "Filecoin upload has incomplete copies"
        elif not _verified(target, upload.written_manifest, digest):
            error = "Filecoin manifest missing or invalid"
        repriced = quote is not None and proof.deposit > quote.deposit_base_units
        spent = row.usdfc_spent + proof.cost
        with self.store.transaction() as conn:
            conn.execute(_CREDIT_TABLE)
            conn.execute(
                "INSERT INTO filecoin_credit (payer, amount) VALUES (?, ?)"
                " ON CONFLICT(payer) DO UPDATE SET amount = excluded.amount",
                (self.payer.lower(), str(proof.credit_after)),
            )
            if error:
                # advance() cannot record a paid partial result at the same stage.
                # Keep the cost and tx through retry, with copies in the event.
                self.store.set_error(row, error)
                conn.execute(
                    "UPDATE revisions SET filecoin_txs=?, usdfc_spent=?, piece_cids=? "
                    "WHERE repo=? AND hf_commit=?",
                    (json.dumps(txs), str(spent), json.dumps(upload.piece_cids),
                     row.repo, row.hf_commit),
                )
                updated = self.store.get(row.repo, row.hf_commit)
                assert updated is not None
            else:
                updated = self.store.advance(row, Stage.FILECOIN, {
                    "uploaded_bytes": upload.total_bytes, "piece_cids": upload.piece_cids,
                    "filecoin_txs": txs, "usdfc_spent": spent,
                })
            self._event(row, start, "failed" if error else "ok", {
                "manifest": None if error else str(target),
                "manifest_sha256": None if error else digest, "error": error,
                "payer": upload.payer, "copies": plan.copies,
                "files": [asdict(file) for file in upload.files],
                "funding_tx": upload.funding_tx, "reservation": ref,
                "exposure": str(exposure),
                "quote": None if quote is None else str(quote.deposit_base_units),
                "approval": bool(quote is not None and quote.includes_approval),
                "deposit": str(proof.deposit), "prepaid_usage": str(proof.usage),
                "credit_before": str(proof.credit_before),
                "credit_after": str(proof.credit_after),
                "recurring_rate_delta": str(proof.rate_delta),
                "cost": proof.cost, "repriced": repriced,
            })
            self.ledger.settle(ref, proof.cost)
            return updated


__all__ = ["EVENT_BOUND", "EVENT_EVIDENCE", "Evidence", "FilecoinStep", "Snapshot", "account_cost"]
