"""Step PINNED -> REGISTERED on Sepolia, through the modelhub CLI.

Order of work for one row:

1. Re-check the denylist and takedown tombstones (a hit marks the row DENIED).
2. Read ``repo_id_of(slug)`` and ``repo_exists``; when absent, ``repo create --relation
   BASE --send``, wait for its receipt and verify it.
3. Re-check the denylist and tombstones after a create (a hit stops before the push).
4. Re-read ``head_of`` as the parent and ``commit push`` the pinned bundle CID, then
   wait for its receipt and verify it.

Daily ETH gas cap (``eth_gas_per_day``). The CLI hands fees to the wallet behind
``--rpc-url``, so a fee estimate cannot cap what a write may cost. With
``require_balance`` (the default, and what the production build uses) each write is
bounded by the dedicated sender's balance instead:

* read ``estimate_fee_wei(gas_limit)`` and ``balance_wei(sender)`` first; a failed
  read reserves nothing and leaves the row ACTIVE for the next run;
* capacity = balance - pending, where pending is every open gas reservation (sent
  writes whose cost is not settled yet). No write can spend more than the balance,
  so pending + capacity covers everything the wallet can still spend;
* stop with BudgetReached before anything is written or dispatched when capacity is
  zero or less, below the fee estimate (insufficient), or above what is left of the
  day's allowance (excessive: the wallet could outspend the cap);
* otherwise reserve the whole capacity and write the intent event in one database
  transaction, then dispatch the CLI. A CLI failure (nothing sent) releases the hold
  together with a ``failed`` event; an uncertain send keeps it and is never replayed.

This holds only while the sender wallet is used by this archiver alone, one run at a
time, and is not topped up between the balance read and the receipt. Reservation
ids carry an attempt number and are never reused once closed.

A receipt settles once per mined hash, a revert included: gas used x effective gas
price, in the receipt block's UTC day, together with the reservation and the
``mined``/``reverted`` event in one transaction (fresh sends and Recovery alike). A
mined hash whose hold is no longer open is charged under ``sepolia-tx:<hash>``.

Verification (one path for fresh sends, pending hashes and recovery): a mined receipt
counts only when it was served by Sepolia, signed by the configured sender, sent to the
registry the reader is bound to (and to the configured one, when set), and carries
exactly one event of that registry decoded with the CLI's pinned ModelRegistry ABI:

* ``RepoCreated``: repoId (= repoIdOf(slug)), owner = sender, baseRepoId = 0, relation
  BASE, slug = ``archive/<owner>/<name>``;
* ``CommitPushed``: repoId, parentHash = the parent saved in the intent, author = sender,
  manifestCID = the row's verified bundle CID; its commitHash is stored.

The result is a ``registry.verify`` event (``verified`` with the evidence, or
``unverified`` with the reason). Missing or mismatched evidence blocks the row; a retry
looks the same receipt up again and never re-sends. A verified push is final: it is
never replayed, even after the head moved. Events use stages ``registry.create``,
``registry.push`` (outcomes sent/mined/reverted/failed with ref, tx and cost),
``registry.verify`` and ``registry.head`` with JSON details.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple, NoReturn

from ..core.errors import AmbiguousOutcome, ArchiverError, BudgetReached
from ..core.model import Row, Stage, Status
from ..core.ports import CliRunner, Denylist, Receipt, RegistryChain, Step
from ..modelhub.commands import (
    ZERO_BYTES32, CliFailure, RegistryTx, commit_push_send, repo_create_send,
)
from ..state.budgets import OPEN, Budget, BudgetLedger
from ..state.store import EVENT_INTENT, Event, StateStore

__all__ = [
    "CREATE", "HEAD", "PUSH", "VERIFY", "PendingReceipt", "RegistryStep", "Reverted",
    "Unverified", "DEFAULT_CREATE_GAS", "MANUAL_CREATE_GAS_USED", "DEFAULT_PUSH_GAS", "SEPOLIA_CHAIN_ID",
    "settle_receipt",
]

CREATE = "registry.create"
PUSH = "registry.push"
HEAD = "registry.head"
VERIFY = "registry.verify"
SENT = "sent"
MINED = "mined"
REVERTED = "reverted"
FAILED = "failed"
VERIFIED = "verified"
UNVERIFIED = "unverified"

SEPOLIA_CHAIN_ID = 11155111
#: ``RELATIONS.index("BASE")`` in modelhub_cli.registry.
BASE_RELATION = 0
_EVENT_OF = {CREATE: "RepoCreated", PUSH: "CommitPushed"}
_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
_BYTES32 = re.compile(r"0x[0-9a-f]{64}")

#: Gas limits used to estimate fees. The manual run's create used 829471 gas and its
#: push about 1.15M; both limits leave headroom above those.
MANUAL_CREATE_GAS_USED = 829_471
DEFAULT_CREATE_GAS = 1_250_000
DEFAULT_PUSH_GAS = 1_500_000


class PendingReceipt(Exception):
    """A sent transaction has no receipt yet; it is looked up on the next run."""


class Reverted(Exception):
    """A transaction was mined with status 0."""


class Unverified(Exception):
    """A mined registry write lacks the expected receipt evidence, or contradicts it.
    The row stays blocked for reconciliation; nothing is re-sent."""


class _ReadFailed(Exception):
    """A chain read needed before a send failed; nothing was reserved or sent."""


class _Denied(Exception):
    """The repo was denylisted or taken down between two registry writes."""


class _Phase(NamedTuple):
    """What the event log says about the latest send attempt of one phase."""

    tx: str | None
    ref: str | None
    parent: str | None
    unknown: bool
    mined: bool
    context: dict[str, object]


_NO_PHASE = _Phase(None, None, None, False, False, {})


def settle_receipt(store: StateStore, ledger: BudgetLedger, row: Row, stage: str,
                   tx: str, ref: str | None, receipt: Receipt) -> None:
    """Charge a mined receipt's gas once (a revert included) and log mined/reverted.

    The open reservation, if any, is settled in the receipt's UTC day; without an
    open one the cost is charged under ``sepolia-tx:<hash>`` in that day. Ledger and
    event are written in one transaction. A tx already settled is left alone.
    """
    cost = receipt.gas_used * receipt.effective_gas_price
    if receipt.status not in (0, 1) or cost < 0:
        raise ArchiverError("invalid transaction receipt")
    with store.transaction():
        if _settled(store.events(row.repo, row.hf_commit), stage, tx) is not None:
            return
        held = ledger.get(ref) if ref is not None else None
        if ref is not None and held is not None and held.state == OPEN:
            ledger.settle(ref, cost, at=receipt.block_time)
        else:
            ledger.charge(Budget.GAS, f"sepolia-tx:{tx}", cost, receipt.block_time)
        now = store.now()
        store.log_event(row.repo, row.hf_commit, stage, now, now,
                        MINED if receipt.status == 1 else REVERTED,
                        json.dumps({"ref": ref, "tx": tx, "cost": cost}))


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
        require_balance: bool = True,
        create_gas_limit: int = DEFAULT_CREATE_GAS,
        push_gas_limit: int = DEFAULT_PUSH_GAS,
        sleep: Callable[[float], None] = time.sleep,
        poll_seconds: float = 6.0,
        max_polls: int = 100,
        chain_id: int = SEPOLIA_CHAIN_ID,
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
        self._chain_id = chain_id

    @property
    def from_stage(self) -> Stage:
        return Stage.PINNED

    # -- public ---------------------------------------------------------------------

    def run(self, row: Row, send: bool) -> Row:
        if row.stage is not Stage.PINNED or row.status is not Status.ACTIVE:
            return row
        reason = self._denial(row)
        if reason is not None:
            return self._store.mark_denied(row, f"{reason} before registry")
        if row.bundle_cid is None:
            return self._store.set_error(row, "pinned row has no bundle CID")
        if not send:
            return row
        return self._guarded(row, lambda: self._register(row, row.bundle_cid or ""))[0]

    def reconcile(self, row: Row) -> tuple[Row, bool]:
        """Settle and verify saved registry hashes without sending anything.

        Used by recovery before a run: one receipt look-up per saved hash, through the
        same verification as a fresh send. Returns (row, ready to drive). A verified
        push registers the row; pending, reverted and unverified writes are not ready.
        """
        if row.stage is not Stage.PINNED:
            return row, True
        if not row.bundle_cid:
            raise ArchiverError("pinned row has no verified bundle CID")
        cid = row.bundle_cid

        def work() -> Row:
            pushed = self._evidence(row, PUSH)
            if pushed is None:
                create = self._phase(row, CREATE)
                if create.unknown:
                    raise AmbiguousOutcome(f"{CREATE}: intent has no saved transaction hash")
                if create.tx is not None and self._evidence(row, CREATE) is None:
                    self._confirm(row, CREATE, create, self._create_expect(row, create, None),
                                  polls=1)
                push = self._phase(row, PUSH)
                if push.unknown:
                    raise AmbiguousOutcome(f"{PUSH}: intent has no saved transaction hash")
                if push.tx is None:
                    return row
                repo_id = self._push_repo(row, push, None)
                pushed = self._confirm(row, PUSH, push, (repo_id, push.parent, cid), polls=1)
                self._record_head(row, pushed, read_head=False)
            return self._finish(row)

        current, ok = self._guarded(row, work, raise_ambiguous=True)
        return current, ok and current.status is Status.ACTIVE

    # -- flow -----------------------------------------------------------------------

    def _guarded(self, row: Row, work: Callable[[], Row],
                 raise_ambiguous: bool = False) -> tuple[Row, bool]:
        try:
            return work(), True
        except (PendingReceipt, _ReadFailed) as exc:
            return self._store.set_error(row, str(exc), Status.ACTIVE), False
        except AmbiguousOutcome as exc:
            if raise_ambiguous:
                raise
            return self._store.mark_blocked(row, f"unknown outcome: {exc}"), False
        except Unverified as exc:
            return self._store.mark_blocked(row, f"unverified registry write: {exc}"), False
        except _Denied as exc:
            return self._store.mark_denied(row, str(exc)), False
        except Reverted as exc:
            return self._store.set_error(row, str(exc)), False
        except CliFailure as exc:
            return self._store.set_error(row, str(exc)), False

    def _register(self, row: Row, cid: str) -> Row:
        if self._evidence(row, PUSH) is not None:
            # A verified push is final, wherever the head is now: never replay it.
            return self._finish(row)
        repo_id = self._chain.repo_id_of(row.slug)
        create_tx, created = self._ensure_repo(row, repo_id)
        if create_tx is not None or repo_id == ZERO_BYTES32:
            current = self._chain.repo_id_of(row.slug)
            if created is not None and current not in (created, ZERO_BYTES32):
                raise Unverified(f"repoIdOf({row.slug}) is not the RepoCreated repoId")
            repo_id = created or current
            if repo_id == ZERO_BYTES32:
                raise Unverified(f"no repo id for {row.slug} after create")
        if create_tx is not None:
            reason = self._denial(row)
            if reason is not None:
                raise _Denied(f"{reason} after repo create; push not sent")
        pushed = self._push(row, repo_id, cid)
        self._record_head(row, pushed)
        return self._finish(row)

    def _ensure_repo(self, row: Row, repo_id: str) -> tuple[str | None, str | None]:
        """(create tx, verified repo id) when we created the repo, else (None, None)."""
        done = self._evidence(row, CREATE)
        if done is not None:
            return _opt(done.get("tx")), _opt(done.get("repo_id"))
        phase = self._phase(row, CREATE)
        if phase.unknown:
            raise AmbiguousOutcome("repo create was sent but no tx hash was saved")
        if phase.tx is None:
            if repo_id != ZERO_BYTES32 and self._chain.repo_exists(repo_id):
                return None, None

            def send() -> RegistryTx:
                return repo_create_send(self._runner, row.slug, rpc_url=self._rpc_url,
                                        sender=self._sender, timeout=self._timeout,
                                        registry=self._registry)
            self._send(row, CREATE, self._create_gas, {
                "parent": None, "repo_id": None if repo_id == ZERO_BYTES32 else repo_id,
                "slug": row.slug, "relation": "BASE"}, send)
            phase = self._phase(row, CREATE)
        evidence = self._confirm(row, CREATE, phase,
                                 self._create_expect(row, phase, repo_id), self._max_polls)
        return _opt(evidence.get("tx")), _opt(evidence.get("repo_id"))

    def _push(self, row: Row, repo_id: str, cid: str) -> dict[str, object]:
        phase = self._phase(row, PUSH)
        if phase.unknown:
            raise AmbiguousOutcome("commit push was sent but no tx hash was saved")
        if phase.tx is None:
            parent = self._chain.head_of(repo_id)   # re-read before each new push

            def send() -> RegistryTx:
                return commit_push_send(self._runner, repo_id, parent, cid,
                                        rpc_url=self._rpc_url, sender=self._sender,
                                        timeout=self._timeout, registry=self._registry)
            self._send(row, PUSH, self._push_gas,
                       {"parent": parent, "repo_id": repo_id, "cid": cid}, send)
            phase = self._phase(row, PUSH)
        expected = self._push_repo(row, phase, repo_id)
        return self._confirm(row, PUSH, phase, (expected, phase.parent, cid), self._max_polls)

    def _finish(self, row: Row) -> Row:
        pushed = self._evidence(row, PUSH)
        if pushed is None:  # pragma: no cover - callers verify first
            raise Unverified("no verified commit push")
        created = self._evidence(row, CREATE)
        return self._store.advance(row, Stage.REGISTERED, {
            "repo_create_tx": None if created is None else _opt(created.get("tx")),
            "commit_push_tx": _opt(pushed.get("tx")),
            "gas_wei": row.gas_wei + self._spent(row),
        })

    def _denial(self, row: Row) -> str | None:
        if self._denylist.is_denied(row.repo):
            return "denylisted"
        if self._store.has_tombstone(row.repo):
            return "taken down"
        return None

    # -- expectations ---------------------------------------------------------------

    def _create_expect(self, row: Row, phase: _Phase, read: str | None) -> tuple[str, ...]:
        """Every non-zero repo id the create must match: repoIdOf, intent and CLI."""
        ids = {v for v in (read, _opt(phase.context.get("repo_id")),
                           _opt(phase.context.get("cli_repo_id")))
               if v is not None and v != ZERO_BYTES32}
        if not ids:
            current = self._chain.repo_id_of(row.slug)
            if current != ZERO_BYTES32:
                ids.add(current)
        return tuple(sorted(i.lower() for i in ids))

    def _push_repo(self, row: Row, phase: _Phase, read: str | None) -> str | None:
        saved = _opt(phase.context.get("repo_id"))
        if saved is not None:
            return saved if read is None or read == saved else None
        if read is not None:
            return read
        created = self._evidence(row, CREATE)
        if created is not None:
            return _opt(created.get("repo_id"))
        current = self._chain.repo_id_of(row.slug)
        return None if current == ZERO_BYTES32 else current

    # -- sending --------------------------------------------------------------------

    def _send(self, row: Row, stage: str, gas_limit: int, context: dict[str, object],
              action: Callable[[], RegistryTx]) -> str:
        try:
            fee = self._chain.estimate_fee_wei(gas_limit)
            balance = self._chain.balance_wei(self._sender) if self._require_balance else 0
        except (ArchiverError, OSError) as exc:
            raise _ReadFailed(f"{stage}: chain read failed before send: "
                              f"{type(exc).__name__}: {exc}") from exc
        if not _amount(fee) or not _amount(balance):
            raise _ReadFailed(f"{stage}: chain read returned an invalid amount")
        ref = self._new_ref(row, stage)
        with self._store.transaction():
            # Guard, reservation and intent commit together or not at all.
            pending = self._ledger.pending(Budget.GAS)
            if self._require_balance:
                hold = balance - pending
                left = self._ledger.status(Budget.GAS).remaining
                if hold <= 0 or hold < fee or hold > left:
                    raise BudgetReached(Budget.GAS.value)
            else:
                hold = fee
            self._ledger.reserve(Budget.GAS, hold, ref)
            intent: dict[str, object] = {"ref": ref, "parent": None, "fee": fee,
                                         "gas_limit": gas_limit, "hold": hold}
            if self._require_balance:
                intent.update({"balance": balance, "pending": pending})
            intent.update(context)
            intent.update({"chain_id": self._chain_id, "sender": self._sender.lower(),
                           "registry": None if self._registry is None
                           else self._registry.lower()})
            self._store.log_intent(row.repo, row.hf_commit, stage, json.dumps(intent))
        try:
            result = action()
        except CliFailure as exc:  # nothing was sent
            with self._store.transaction():
                self._ledger.release(ref)
                self._event(row, stage, FAILED, {"ref": ref, "error": str(exc)})
            raise
        if result.tx_hash is None:
            raise AmbiguousOutcome(f"{stage}: the CLI returned no tx hash")
        sent: dict[str, object] = {"ref": ref, "tx": result.tx_hash}
        if result.repo_id is not None:
            sent["repo_id"] = result.repo_id.lower()
        self._event(row, stage, SENT, sent)
        return result.tx_hash

    def _new_ref(self, row: Row, stage: str) -> str:
        """A reservation id never used before: one attempt number per intent, skipped
        forward past any id the ledger already holds."""
        attempt = sum(1 for e in self._events(row) if e.stage == stage
                      and e.kind == EVENT_INTENT)
        while True:
            ref = f"sepolia:{row.repo}@{row.hf_commit}:{stage}:{attempt}"
            if self._ledger.get(ref) is None:
                return ref
            attempt += 1

    def _confirm(self, row: Row, stage: str, phase: _Phase,
                 expect: tuple[str, ...] | tuple[str | None, str | None, str],
                 polls: int) -> dict[str, object]:
        """The one verification path: look the receipt up, charge it once, verify it
        against the pinned-ABI events and record the outcome."""
        tx = phase.tx
        if tx is None:  # pragma: no cover - callers pass a saved hash
            raise AmbiguousOutcome(f"{stage}: no saved transaction hash")
        done = self._evidence(row, stage)
        if done is not None and done.get("tx") == tx:
            return done
        receipt = self._await(tx, polls)
        if receipt is None:
            if _settled(self._events(row), stage, tx) is not None:
                self._unverified(row, stage, tx, "the mined receipt is no longer available")
            raise PendingReceipt(f"{stage}: no receipt yet for {tx}")
        settle_receipt(self._store, self._ledger, row, stage, tx, phase.ref, receipt)
        if receipt.status != 1:
            raise Reverted(f"{stage}: {tx} reverted")
        evidence = self._verify(row, stage, tx, receipt, expect)
        self._event(row, VERIFY, VERIFIED, evidence)
        return evidence

    def _unverified(self, row: Row, stage: str, tx: str, reason: str) -> NoReturn:
        self._event(row, VERIFY, UNVERIFIED, {"phase": stage, "tx": tx, "reason": reason})
        raise Unverified(f"{stage} {tx}: {reason}")

    def _verify(self, row: Row, stage: str, tx: str, receipt: Receipt,
                expect: tuple[str, ...] | tuple[str | None, str | None, str]
                ) -> dict[str, object]:
        def fail(reason: str) -> NoReturn:
            self._unverified(row, stage, tx, reason)

        sender = self._sender.lower()
        registry = (receipt.registry or "").lower()
        if receipt.chain_id != self._chain_id:
            fail(f"receipt is not from chain {self._chain_id}")
        if (receipt.sender or "").lower() != sender:
            fail("transaction was not signed by the configured sender")
        if not _ADDRESS.fullmatch(registry):
            fail("the reader is not bound to a registry address")
        if (self._registry is not None and _ADDRESS.fullmatch(self._registry)
                and self._registry.lower() != registry):
            fail("the reader's registry is not the configured registry")
        if (receipt.to or "").lower() != registry:
            fail("transaction was not sent to the registry")
        name = _EVENT_OF[stage]
        found = [e for e in receipt.events
                 if e.name == name and e.address.lower() == registry]
        if len(found) != 1:
            fail(f"expected one {name} event of the registry, found {len(found)}")
        args = found[0].args
        evidence: dict[str, object] = {
            "phase": stage, "tx": tx, "chain_id": receipt.chain_id, "sender": sender,
            "registry": registry, "block": receipt.block_number,
        }
        repo_id = _hex(args.get("repoId"))
        if stage == CREATE:
            if repo_id is None or repo_id == ZERO_BYTES32 or not expect \
                    or any(repo_id != e for e in expect if e is not None):
                fail("RepoCreated repoId is not repoIdOf(slug)")
            if _addr(args.get("owner")) != sender:
                fail("RepoCreated owner is not the sender")
            if _hex(args.get("baseRepoId")) != ZERO_BYTES32:
                fail("RepoCreated baseRepoId is not zero")
            relation = args.get("relation")
            if type(relation) is not int or relation != BASE_RELATION:
                fail("RepoCreated relation is not BASE")
            if args.get("slug") != row.slug:
                fail("RepoCreated slug differs")
            evidence.update({"repo_id": repo_id, "slug": row.slug, "relation": "BASE",
                             "owner": sender})
            return evidence
        expected_repo, parent, cid = expect[0], expect[1], expect[2]
        if expected_repo is None or repo_id != expected_repo.lower():
            fail("CommitPushed repoId differs from the pushed repo")
        if parent is None or _hex(args.get("parentHash")) != parent.lower():
            fail("CommitPushed parentHash is not the parent read before the push")
        if _addr(args.get("author")) != sender:
            fail("CommitPushed author is not the sender")
        if args.get("manifestCID") != cid:
            fail("CommitPushed manifestCID is not the verified bundle CID")
        commit = _hex(args.get("commitHash"))
        if commit is None or commit == ZERO_BYTES32:
            fail("CommitPushed commitHash is missing")
        evidence.update({"repo_id": repo_id, "parent": parent.lower() if parent else None,
                         "author": sender, "cid": cid, "commit": commit})
        return evidence

    def _await(self, tx: str, polls: int) -> Receipt | None:
        for poll in range(max(polls, 1)):
            receipt = self._chain.receipt(tx)
            if receipt is not None:
                return receipt
            if poll + 1 < polls:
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
        tx: str | None = None
        context: dict[str, object] = {}
        for event in self._events(row):
            if event.stage != stage:
                continue
            last = event
            if event.kind == EVENT_INTENT:
                intent, tx, context = event, None, dict(_detail(event))
            elif tx is None:
                tx = _opt(_detail(event).get("tx"))
                cli_repo = _detail(event).get("repo_id")
                if isinstance(cli_repo, str):
                    context["cli_repo_id"] = cli_repo
        if last is None or intent is None or last.outcome in (FAILED, REVERTED):
            return _NO_PHASE
        if last.kind == EVENT_INTENT:
            return _Phase(None, _opt(context.get("ref")), _opt(context.get("parent")),
                          True, False, context)
        tx = tx or _opt(_detail(last).get("tx"))
        return _Phase(tx, _opt(context.get("ref")), _opt(context.get("parent")),
                      tx is None, last.outcome == MINED, context)

    def _evidence(self, row: Row, stage: str) -> dict[str, object] | None:
        """The verified evidence of the latest attempt of stage, if it was verified."""
        phase = self._phase(row, stage)
        if phase.tx is None:
            return None
        found: dict[str, object] | None = None
        for event in self._events(row):
            if event.stage != VERIFY:
                continue
            data = _detail(event)
            if data.get("phase") == stage and data.get("tx") == phase.tx:
                found = data if event.outcome == VERIFIED else None
        return found

    def _record_head(self, row: Row, pushed: dict[str, object], read_head: bool = True) -> None:
        """Store the pushed commit hash; the head read is informational only."""
        commit, tx = pushed.get("commit"), pushed.get("tx")
        for event in self._events(row):
            if event.stage == HEAD and _detail(event).get("tx") == tx:
                return
        repo_id = _opt(pushed.get("repo_id"))
        head = self._chain.head_of(repo_id) if read_head and repo_id is not None else None
        self._event(row, HEAD, "recorded", {"tx": tx, "head": commit, "commit": commit,
                                            "chain_head": head})

    def _spent(self, row: Row) -> int:
        """Mined and reverted gas of every registry tx of the row, once per tx."""
        costs: dict[str, int] = {}
        for event in self._events(row):
            if event.stage in (CREATE, PUSH) and event.outcome in (MINED, REVERTED):
                data = _detail(event)
                cost, tx = data.get("cost"), data.get("tx")
                if type(cost) is int and cost >= 0:
                    costs.setdefault(tx if isinstance(tx, str) else f"#{len(costs)}", cost)
        return sum(costs.values())


def _settled(events: list[Event], stage: str, tx: str) -> str | None:
    for event in events:
        if (event.stage == stage and event.outcome in (MINED, REVERTED)
                and _detail(event).get("tx") == tx):
            return event.outcome
    return None


def _amount(value: object) -> bool:
    return type(value) is int and value >= 0


def _detail(event: Event) -> dict[str, object]:
    try:
        data = json.loads(event.detail)
    except ValueError:
        return {}
    return {str(k): v for k, v in data.items()} if isinstance(data, dict) else {}


def _opt(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _hex(value: object) -> str | None:
    if isinstance(value, (bytes, bytearray)) and len(value) == 32:
        return "0x" + bytes(value).hex()
    if isinstance(value, str) and _BYTES32.fullmatch(value.lower()):
        return value.lower()
    return None


def _addr(value: object) -> str | None:
    return value.lower() if isinstance(value, str) and _ADDRESS.fullmatch(value) else None
