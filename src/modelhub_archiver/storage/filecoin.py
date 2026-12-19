"""Calibration uploads with a durable intent per send and atomic USDFC accounting."""

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from ..core.config import Config
from ..core.errors import AmbiguousOutcome, ArchiverError
from ..core.model import Row, Stage, Status
from ..core.ports import CliRunner
from ..modelhub.commands import (
    CliFailure, FilecoinPlan, FilecoinUpload, FundingNeeded, IncompleteUpload,
    filecoin_upload_preview, filecoin_upload_send,
)
from ..state import EVENT_INTENT, Budget, BudgetLedger, StateStore
from .torrent import _verified

_OUTCOME = "filecoin_upload"


def _complete(plan: FilecoinPlan, upload: FilecoinUpload) -> bool:
    if upload.incomplete or len(upload.files) != len(plan.shards):
        return False
    for shard, file in zip(plan.shards, upload.files, strict=True):
        if (file.label != shard.label or not file.complete
                or file.requested_copies != plan.copies
                or len({copy.provider_id for copy in file.copies}) < plan.copies):
            return False
    return True


@dataclass
class FilecoinStep:
    """Run under the pipeline run lock, outside any enclosing SQLite transaction.

    Known failures return FAILED. AmbiguousOutcome becomes BLOCKED with the
    intent still open, so even a generic retry cannot silently replay it.
    """

    config: Config
    store: StateStore
    cli: CliRunner
    ledger: BudgetLedger
    root_of: Callable[[Row], Path]

    from_stage = Stage.TORRENT

    def manifest_of(self, row: Row) -> Path:
        return self.root_of(row) / "filecoin.json"

    def _pending(self, row: Row) -> bool:
        # Ignore generic pipeline events, including errors logged after a crash.
        for event in reversed(self.store.events(row.repo, row.hf_commit)):
            if event.stage == Stage.FILECOIN and event.kind in (EVENT_INTENT, _OUTCOME):
                return event.kind == EVENT_INTENT
        return False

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
        if (plan.network != "calibration" or plan.chain_id != 314159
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
            result = self._attempt(row, plan)
            if isinstance(result, FundingNeeded):
                if not self.config.filecoin.fund:
                    return self.store.set_error(row, f"{result}; funding disabled")
                result = self._attempt(row, plan, result.deposit_base_units)
                if isinstance(result, FundingNeeded):
                    return self.store.set_error(row, "funding still required after --fund")
            return result
        except AmbiguousOutcome as exc:
            return self.store.mark_blocked(row, f"Filecoin outcome unknown: {exc}")

    def _event(self, row: Row, start: datetime, outcome: str, detail: dict[str, object]) -> None:
        self.store.log_event(row.repo, row.hf_commit, Stage.FILECOIN, start, self.store.now(),
                             outcome, json.dumps(detail), kind=_OUTCOME)

    def _attempt(
        self, row: Row, plan: FilecoinPlan, deposit: int | None = None,
    ) -> Row | FundingNeeded:
        root = self.root_of(row)
        target = self.manifest_of(row)
        chain = self.config.chains.calibration
        ref = f"filecoin:{uuid4().hex}" if deposit is not None else None
        start = self.store.now()
        with self.store.transaction():
            if self.store.get(row.repo, row.hf_commit) != row or self._pending(row):
                raise ArchiverError("Filecoin state changed before send")
            if ref is not None and deposit is not None:
                self.ledger.reserve(Budget.USDFC, deposit, ref)
            self.store.log_intent(row.repo, row.hf_commit, Stage.FILECOIN, json.dumps({
                "fund": ref is not None, "reservation": ref, "deposit": deposit,
            }))

        try:
            upload = filecoin_upload_send(
                self.cli, root / "torrent.json", root / "files", write_manifest=target,
                rpc_url=chain.wallet_rpc_url, sender=chain.sender_address,
                timeout=self.config.cli.timeout_seconds, fund=ref is not None,
                parallel=4, https_mirrors=True,
            )
        except IncompleteUpload as partial:
            upload = partial.result
        except (FundingNeeded, CliFailure) as exc:
            # The adapter identified a definite pre-upload stop.
            with self.store.transaction():
                if ref is not None:
                    self.ledger.release(ref)
                if isinstance(exc, FundingNeeded):
                    self._event(row, start, "funding_needed", {"deposit": exc.deposit_base_units})
                    return exc
                self._event(row, start, "failed", {"error": str(exc)})
                return self.store.set_error(row, str(exc))

        if (upload.network != plan.network or upload.chain_id != plan.chain_id
                or upload.shards != plan.shards or upload.total_bytes != plan.total_bytes
                or upload.copies != plan.copies or (upload.funding_tx and ref is None)):
            raise AmbiguousOutcome("upload does not match the authorized plan")
        error = None
        if not _complete(plan, upload):
            error = "Filecoin upload has incomplete copies"
        elif not _verified(target, upload.written_manifest, upload.written_manifest_sha256):
            error = "Filecoin manifest missing or invalid"

        # The CLI reports a tx hash but no final amount. If the account no
        # longer needed funding, the funded invocation can succeed without a tx.
        cost = deposit if deposit is not None and upload.funding_tx else 0
        txs = row.filecoin_txs + ((upload.funding_tx,) if upload.funding_tx else ())
        spent = row.usdfc_spent + cost
        with self.store.transaction() as conn:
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
                "manifest": None if error else str(target), "error": error,
                "files": [asdict(file) for file in upload.files],
                "funding_tx": upload.funding_tx, "cost": cost, "reservation": ref,
            })
            if ref is not None:
                self.ledger.settle(ref, cost)
            return updated
