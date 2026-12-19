"""Settle saved registry receipts before discovery, without issuing any sends.

Filecoin does not expose a receipt/reconciliation port. Its unmatched intents stay
blocked with reservations held. Downloads and torrent/pin writes are safely
repeatable by their existing Steps at the last durable stage.
"""

import json
from dataclasses import dataclass

from ..core.errors import AmbiguousOutcome, ArchiverError
from ..core.model import Row, Stage
from ..core.ports import RegistryChain
from ..publish.registry import CREATE, PUSH, RegistryStep, settle_receipt
from ..state import EVENT_INTENT, BudgetLedger, Event, StateStore


def _tx(event: Event) -> str | None:
    try:
        value: object = json.loads(event.detail)
    except ValueError:
        raise ArchiverError("invalid saved send detail") from None
    if not isinstance(value, dict):
        raise ArchiverError("invalid saved send detail")
    tx = value.get("tx")
    return tx if isinstance(tx, str) and tx else None


def _ref(event: Event) -> str | None:
    try:
        value: object = json.loads(event.detail)
    except ValueError:
        return None
    ref = value.get("ref") if isinstance(value, dict) else None
    return ref if isinstance(ref, str) else None


@dataclass
class Recovery:
    """Settles saved registry hashes before discovery.

    With ``registry`` (the engine's RegistryStep) every saved hash goes through
    RegistryStep.reconcile: the same receipt-event verification as a fresh send, so
    a mined push registers only with verified RepoCreated/CommitPushed evidence.
    Without it, receipts are only charged (once, in the receipt block's UTC day,
    together with the reservation and the mined/reverted event) and logged; nothing
    advances, and the RegistryStep verifies them on its next run. Nothing here sends.
    """

    store: StateStore
    ledger: BudgetLedger
    chain: RegistryChain
    registry: RegistryStep | None = None

    def __call__(self, row: Row) -> tuple[Row, bool]:
        """Return (current row, ready to drive). Never download, publish or send."""
        events = self.store.events(row.repo, row.hf_commit)
        if row.stage == Stage.TORRENT:
            relevant = [e for e in events if e.stage == Stage.FILECOIN
                        and e.kind in (EVENT_INTENT, "filecoin_upload")]
            if relevant and relevant[-1].kind == EVENT_INTENT:
                raise AmbiguousOutcome("Filecoin intent has no outcome; reconcile before retry")
        if row.stage != Stage.PINNED:
            return row, True
        if not row.bundle_cid:
            raise ArchiverError("pinned row has no verified bundle CID")
        if self.registry is not None:
            return self.registry.reconcile(row)
        for stage in (CREATE, PUSH):
            phase = [e for e in events if e.stage == stage]
            if not phase:
                continue
            last = phase[-1]
            if last.kind == EVENT_INTENT:
                raise AmbiguousOutcome(f"{stage}: intent has no saved transaction hash")
            if last.outcome != "sent":
                continue
            tx = _tx(last)
            if tx is None:
                raise AmbiguousOutcome(f"{stage}: saved transaction hash is missing")
            receipt = self.chain.receipt(tx)
            if receipt is None:
                return self.store.set_error(
                    row, f"{stage}: no receipt yet for {tx}", row.status), False
            settle_receipt(self.store, self.ledger, row, stage, tx, _ref(last), receipt)
            if receipt.status == 0:
                return self.store.set_error(row, f"{stage}: {tx} reverted"), False
        return row, True
