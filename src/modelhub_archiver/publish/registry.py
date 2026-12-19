"""Step PINNED -> REGISTERED on Sepolia, through the modelhub CLI.

Order of work for one row:

1. Re-check the denylist and takedown tombstones (a hit marks the row DENIED).
2. Read ``repo_id_of(slug)`` and ``repo_exists``; when absent, ``repo create --relation
   BASE --send`` and wait for its receipt.
3. ``commit push`` with the current ``head_of`` as parent and the pinned bundle CID.

Every send first reserves ``estimate_fee_wei(gas_limit)`` in the gas-per-day budget and,
with ``require_balance``, refuses unless the sender's balance covers it and lies within
what is left of that budget. Before sending an intent event is written; the tx hash is
saved as an event right after the CLI returns it, before waiting. A receipt settles the
reservation with gas used x effective gas price, a revert included.

On restart: a saved hash is looked up, never re-sent; an intent with no hash (the send's
outcome is unknown) blocks the row; a head already equal to the head recorded after our
successful push is done without a transaction. Events use stages ``registry.create``,
``registry.push`` and ``registry.head`` with JSON details.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import NamedTuple

from ..core.errors import AmbiguousOutcome, BudgetReached
from ..core.model import Row, Stage, Status
from ..core.ports import CliRunner, Denylist, Receipt, RegistryChain, Step
from ..modelhub.commands import (
    ZERO_BYTES32, CliFailure, RegistryTx, commit_push_send, repo_create_send,
)
from ..state.budgets import Budget, BudgetLedger
from ..state.store import EVENT_INTENT, Event, StateStore

__all__ = [
    "CREATE", "HEAD", "PUSH", "PendingReceipt", "RegistryStep", "Reverted",
    "DEFAULT_CREATE_GAS", "DEFAULT_PUSH_GAS",
]

CREATE = "registry.create"
PUSH = "registry.push"
HEAD = "registry.head"
SENT = "sent"
MINED = "mined"
REVERTED = "reverted"
FAILED = "failed"

#: Gas limits used to estimate fees (the manual run's push used about 1.15M gas).
DEFAULT_CREATE_GAS = 600_000
DEFAULT_PUSH_GAS = 1_500_000


class PendingReceipt(Exception):
    """A sent transaction has no receipt yet; it is looked up on the next run."""


class Reverted(Exception):
    """A transaction was mined with status 0."""


class _Phase(NamedTuple):
    """What the event log says about one send phase."""

    tx: str | None
    ref: str | None
    parent: str | None
    unknown: bool
    mined: bool


class RegistryStep(Step):
    def __init__(
        self,
        store: StateStore,
        ledger: BudgetLedger,
        runner: CliRunner,
        chain: RegistryChain,
        denylist: Denylist,
        *,
        rpc_url: str,
        sender: str,
        timeout: int,
        registry: str | None = None,
        require_balance: bool = False,
        create_gas_limit: int = DEFAULT_CREATE_GAS,
        push_gas_limit: int = DEFAULT_PUSH_GAS,
        sleep: Callable[[float], None] = time.sleep,
        poll_seconds: float = 6.0,
        max_polls: int = 100,
    ) -> None:
        self._store = store
        self._ledger = ledger
        self._runner = runner
        self._chain = chain
        self._denylist = denylist
        self._rpc_url = rpc_url
        self._sender = sender
        self._timeout = timeout
        self._registry = registry
        self._require_balance = require_balance
        self._create_gas = create_gas_limit
        self._push_gas = push_gas_limit
        self._sleep = sleep
        self._poll = poll_seconds
        self._max_polls = max_polls

    @property
    def from_stage(self) -> Stage:
        return Stage.PINNED

    # -- public ---------------------------------------------------------------------

    def run(self, row: Row, send: bool) -> Row:
        if row.stage is not Stage.PINNED or row.status is not Status.ACTIVE:
            return row
        if self._denylist.is_denied(row.repo):
            return self._store.mark_denied(row, "denylisted before registry")
        if self._store.has_tombstone(row.repo):
            return self._store.mark_denied(row, "taken down before registry")
        if row.bundle_cid is None:
            return self._store.set_error(row, "pinned row has no bundle CID")
        if not send:
            return row
        try:
            return self._register(row, row.bundle_cid)
        except PendingReceipt as exc:
            return self._store.set_error(row, str(exc), Status.ACTIVE)
        except AmbiguousOutcome as exc:
            return self._store.mark_blocked(row, f"unknown outcome: {exc}")
        except Reverted as exc:
            return self._store.set_error(row, str(exc))
        except CliFailure as exc:
            return self._store.set_error(row, str(exc))

    # -- flow -----------------------------------------------------------------------

    def _register(self, row: Row, cid: str) -> Row:
        repo_id = self._chain.repo_id_of(row.slug)
        create_tx = self._ensure_repo(row, repo_id)
        if create_tx is not None or repo_id == ZERO_BYTES32:
            repo_id = self._chain.repo_id_of(row.slug)
        push_tx = self._push(row, repo_id, cid)
        return self._store.advance(row, Stage.REGISTERED, {
            "repo_create_tx": create_tx,
            "commit_push_tx": push_tx,
            "gas_wei": row.gas_wei + self._spent(row),
        })

    def _ensure_repo(self, row: Row, repo_id: str) -> str | None:
        phase = self._phase(row, CREATE)
        if phase.unknown:
            raise AmbiguousOutcome("repo create was sent but no tx hash was saved")
        if phase.tx is not None:
            if not phase.mined:
                self._settle(row, CREATE, phase.tx, phase.ref)
            return phase.tx
        if repo_id != ZERO_BYTES32 and self._chain.repo_exists(repo_id):
            return None

        def send() -> RegistryTx:
            return repo_create_send(self._runner, row.slug, rpc_url=self._rpc_url,
                                    sender=self._sender, timeout=self._timeout,
                                    registry=self._registry)
        return self._send(row, CREATE, self._create_gas, None, send)

    def _push(self, row: Row, repo_id: str, cid: str) -> str | None:
        recorded = self._recorded_head(row)
        head = self._chain.head_of(repo_id)
        phase = self._phase(row, PUSH)
        if recorded is not None and head == recorded:
            return phase.tx
        if phase.unknown:
            raise AmbiguousOutcome("commit push was sent but no tx hash was saved")
        if phase.tx is not None and not phase.mined:
            self._settle(row, PUSH, phase.tx, phase.ref)
            self._record_head(row, repo_id, phase.tx)
            return phase.tx
        parent = head

        def send() -> RegistryTx:
            return commit_push_send(self._runner, repo_id, parent, cid,
                                    rpc_url=self._rpc_url, sender=self._sender,
                                    timeout=self._timeout, registry=self._registry)
        tx = self._send(row, PUSH, self._push_gas, parent, send)
        self._record_head(row, repo_id, tx)
        return tx

    # -- sending --------------------------------------------------------------------

    def _send(self, row: Row, stage: str, gas_limit: int, parent: str | None,
              action: Callable[[], RegistryTx]) -> str:
        fee = self._chain.estimate_fee_wei(gas_limit)
        attempt = sum(1 for e in self._events(row) if e.stage == stage
                      and e.kind == EVENT_INTENT)
        ref = f"sepolia:{row.repo}@{row.hf_commit}:{stage}:{attempt}"
        self._ledger.reserve(Budget.GAS, fee, ref)
        if self._require_balance:
            left = self._ledger.status(Budget.GAS).remaining
            balance = self._chain.balance_wei(self._sender)
            if balance < fee or balance > left + fee:
                self._ledger.release(ref)
                raise BudgetReached(Budget.GAS.value)
        self._store.log_intent(row.repo, row.hf_commit, stage,
                               json.dumps({"ref": ref, "parent": parent, "fee": fee}))
        try:
            result = action()
        except CliFailure as exc:  # nothing was sent
            self._ledger.release(ref)
            self._event(row, stage, FAILED, {"ref": ref, "error": str(exc)})
            raise
        if result.tx_hash is None:
            raise AmbiguousOutcome(f"{stage}: the CLI returned no tx hash")
        self._event(row, stage, SENT, {"ref": ref, "tx": result.tx_hash})
        self._settle(row, stage, result.tx_hash, ref)
        return result.tx_hash

    def _settle(self, row: Row, stage: str, tx: str, ref: str | None) -> None:
        receipt = self._await(tx)
        if receipt is None:
            raise PendingReceipt(f"{stage}: no receipt yet for {tx}")
        cost = receipt.gas_used * receipt.effective_gas_price
        if ref is not None:
            held = self._ledger.get(ref)
            if held is not None and held.state == "open":
                self._ledger.settle(ref, cost)
        outcome = MINED if receipt.status == 1 else REVERTED
        self._event(row, stage, outcome, {"ref": ref, "tx": tx, "cost": cost})
        if outcome == REVERTED:
            raise Reverted(f"{stage}: {tx} reverted")

    def _await(self, tx: str) -> Receipt | None:
        for poll in range(self._max_polls):
            receipt = self._chain.receipt(tx)
            if receipt is not None:
                return receipt
            if poll + 1 < self._max_polls:
                self._sleep(self._poll)
        return None

    # -- event log ------------------------------------------------------------------

    def _events(self, row: Row) -> list[Event]:
        return self._store.events(row.repo, row.hf_commit)

    def _event(self, row: Row, stage: str, outcome: str, detail: dict[str, object]) -> None:
        now = self._store.now()
        self._store.log_event(row.repo, row.hf_commit, stage, now, now, outcome,
                              json.dumps(detail))

    def _phase(self, row: Row, stage: str) -> _Phase:
        """State of the latest send attempt for stage; a failed or reverted one is
        finished and a new attempt may start."""
        last: Event | None = None
        intent: Event | None = None
        for event in self._events(row):
            if event.stage != stage:
                continue
            last = event
            if event.kind == EVENT_INTENT:
                intent = event
        if last is None or intent is None or last.outcome in (FAILED, REVERTED):
            return _Phase(None, None, None, False, False)
        info = _detail(intent)
        ref = _opt(info.get("ref"))
        parent = _opt(info.get("parent"))
        if last.kind == EVENT_INTENT:
            return _Phase(None, ref, parent, True, False)
        tx = _opt(_detail(last).get("tx"))
        return _Phase(tx, ref, parent, tx is None, last.outcome == MINED)

    def _record_head(self, row: Row, repo_id: str, tx: str) -> None:
        head = self._chain.head_of(repo_id)
        self._event(row, HEAD, "recorded", {"tx": tx, "head": head})

    def _recorded_head(self, row: Row) -> str | None:
        found: str | None = None
        for event in self._events(row):
            if event.stage == HEAD:
                found = _opt(_detail(event).get("head"))
        return found

    def _spent(self, row: Row) -> int:
        total = 0
        for event in self._events(row):
            if event.stage in (CREATE, PUSH) and event.outcome in (MINED, REVERTED):
                cost = _detail(event).get("cost")
                if isinstance(cost, int):
                    total += cost
        return total


def _detail(event: Event) -> dict[str, object]:
    try:
        data = json.loads(event.detail)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _opt(value: object) -> str | None:
    return value if isinstance(value, str) else None
