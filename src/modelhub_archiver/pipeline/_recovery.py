"""Settle saved registry receipts before discovery, without issuing any sends.

Filecoin does not expose a receipt/reconciliation port. Its unmatched intents stay
blocked with reservations held. Downloads and torrent/pin writes are safely
repeatable by their existing Steps at the last durable stage.
"""

import json
from dataclasses import dataclass
from datetime import datetime

from ..core.errors import AmbiguousOutcome, ArchiverError
from ..core.model import Row, Stage
from ..core.ports import RegistryChain
from ..publish.registry import CREATE, PUSH
from ..state import EVENT_INTENT, BudgetLedger, Event, StateStore


def _detail(event: Event) -> dict[str, object]:
    value: object = json.loads(event.detail)
    if not isinstance(value, dict):
        raise ArchiverError("invalid saved send detail")
    return {str(k): v for k, v in value.items()}


@dataclass(frozen=True)
class _ReceiptClock:
    at: datetime

    def now(self) -> datetime:
        return self.at


@dataclass
class Recovery:
    store: StateStore
    ledger: BudgetLedger
    chain: RegistryChain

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
        for stage in (CREATE, PUSH):
            phase = [e for e in events if e.stage == stage]
            if not phase:
                continue
            last = phase[-1]
            if last.kind == EVENT_INTENT:
                raise AmbiguousOutcome(f"{stage}: intent has no saved transaction hash")
            if last.outcome not in ("sent", "mined"):
                continue
            data = _detail(last)
            tx = data.get("tx")
            if not isinstance(tx, str) or not tx:
                raise AmbiguousOutcome(f"{stage}: saved transaction hash is missing")
            if last.outcome == "sent":
                receipt = self.chain.receipt(tx)
                if receipt is None:
                    return self.store.set_error(
                        row, f"{stage}: no receipt yet for {tx}", row.status,
                    ), False
                ref = data.get("ref")
                cost = receipt.gas_used * receipt.effective_gas_price
                if receipt.status not in (0, 1) or cost < 0:
                    raise ArchiverError("invalid saved transaction receipt")
                with self.store.transaction():
                    if isinstance(ref, str):
                        held = self.ledger.get(ref)
                        if held is not None and held.state == "open":
                            # A restart may occur days after mining. Debit the
                            # receipt's UTC day, keeping the process clock intact.
                            BudgetLedger(self.store, self.ledger.budgets,
                                         _ReceiptClock(receipt.block_time)).settle(ref, cost)
                    now = self.store.now()
                    self.store.log_event(
                        row.repo, row.hf_commit, stage, now, now,
                        "mined" if receipt.status == 1 else "reverted",
                        json.dumps({"ref": ref, "tx": tx, "cost": cost}),
                    )
                if receipt.status == 0:
                    return self.store.set_error(row, f"{stage}: {tx} reverted"), False
            if stage == PUSH:
                # A confirmed push is complete even if the head has since moved.
                # In particular, a crash between mined and registry.head must not
                # make RegistryStep push the same revision a second time.
                all_events = self.store.events(row.repo, row.hf_commit)
                create_tx: str | None = None
                costs: dict[str, int] = {}
                for event in all_events:
                    if event.stage not in (CREATE, PUSH) or event.outcome not in ("mined", "reverted"):
                        continue
                    detail = _detail(event)
                    saved_tx, spent = detail.get("tx"), detail.get("cost")
                    if not isinstance(saved_tx, str) or type(spent) is not int or spent < 0:
                        raise ArchiverError("invalid saved transaction cost")
                    costs[saved_tx] = spent
                    if event.stage == CREATE and event.outcome == "mined":
                        create_tx = saved_tx
                return self.store.advance(row, Stage.REGISTERED, {
                    "repo_create_tx": create_tx, "commit_push_tx": tx,
                    "gas_wei": row.gas_wei + sum(costs.values()),
                }), True
        return row, True
