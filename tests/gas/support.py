"""Offline harness for the daily ETH gas cap: a real StateStore and BudgetLedger, a
movable UTC clock, and scripted Sepolia reads and modelhub CLI replies.

The sender is a dedicated wallet: only this archiver spends from it, one run at a
time, and nobody tops it up between a balance read and the receipt.
"""

from __future__ import annotations

import json
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from unittest import TestCase

from modelhub_archiver.core.config import Budgets
from modelhub_archiver.core.model import Row, Stage
from modelhub_archiver.core.ports import CliResult, Receipt
from modelhub_archiver.modelhub.commands import ZERO_BYTES32
from modelhub_archiver.publish.registry import (
    DEFAULT_CREATE_GAS, DEFAULT_PUSH_GAS, RegistryStep,
)
from modelhub_archiver.state import Budget, BudgetLedger, Event, StateStore
from modelhub_archiver.testing.fakes import (
    FakeCliRunner, FakeRegistryChain, commit_pushed, registry_receipt, repo_created,
)

DAY1 = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
LATE = datetime(2026, 12, 19, 23, 59, 30, tzinfo=UTC)
AFTER_MIDNIGHT = datetime(2026, 12, 20, 0, 0, 30, tzinfo=UTC)
REPO = "owner/name"
SLUG = "archive/owner/name"
COMMIT = "a" * 40
REPO_ID = "0x" + "11" * 32
HEAD1 = "0x" + "22" * 32
CREATE_TX = "0x" + "44" * 32
PUSH_TX = "0x" + "55" * 32
PUSH_TX2 = "0x" + "56" * 32
REGISTRY = "0x" + "66" * 20
SENDER = "0x" + "77" * 20
CID = "bafkreigascapbundle"
CAP = 10_000
FEE = 1_000


class Clock:
    """A UTC clock moved by the test; never sleeps."""

    def __init__(self, at: datetime = DAY1) -> None:
        self.at = at

    def now(self) -> datetime:
        return self.at


class Crash(BaseException):
    """A process interruption that per-row handling must not swallow."""


class Deny:
    def is_denied(self, repo: str) -> bool:
        return False


def created(at: datetime, gas: int = 300, price: int = 2, status: int = 1) -> Receipt:
    return registry_receipt(status, gas, price, at, sender=SENDER, registry=REGISTRY,
                            events=[repo_created(REGISTRY, REPO_ID, SENDER, SLUG)])


def pushed(at: datetime, gas: int = 400, price: int = 2, status: int = 1,
           parent: str = ZERO_BYTES32) -> Receipt:
    events = [commit_pushed(REGISTRY, REPO_ID, HEAD1, parent, SENDER, CID)] if status else []
    return registry_receipt(status, gas, price, at, sender=SENDER, registry=REGISTRY,
                            events=events)


def push_reply(tx: str = PUSH_TX) -> CliResult:
    return CliResult(0, {"sent": True, "to": REGISTRY, "method": "pushCommit",
                         "txHash": tx}, "")


def create_reply(tx: str = CREATE_TX) -> CliResult:
    return CliResult(0, {"sent": True, "to": REGISTRY, "method": "createRepo",
                         "txHash": tx, "repoId": REPO_ID}, "")


class GasCase(TestCase):
    cap = CAP

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock()
        self.store = StateStore(Path(tmp.name) / "state.sqlite3", self.clock)
        self.addCleanup(self.store.close)
        self.ledger = BudgetLedger(self.store, Budgets(10**18, self.cap, 10**12, 10**12),
                                   self.clock)
        self.chain = FakeRegistryChain()
        self.cli = FakeCliRunner()

    def step(self, max_polls: int = 1) -> RegistryStep:
        """The live configuration: the balance-bounded guard is on by default."""
        return RegistryStep(self.store, self.ledger, self.cli, self.chain, Deny(),
                            rpc_url="http://wallet.invalid", sender=SENDER, timeout=60,
                            registry=REGISTRY, sleep=lambda _: None, max_polls=max_polls)

    def row(self) -> Row:
        found = self.store.get(REPO, COMMIT)
        if found is not None:
            return found
        row = self.store.upsert_discovered(REPO, COMMIT, 10)
        return self.store.advance(row, Stage.PINNED, {"bundle_cid": CID})

    def existing_repo(self, balance: int | Exception, fee: int = FEE) -> None:
        """Reads before one push to an existing repo with no commits yet."""
        self.chain.queue("repo_id_of", REPO_ID, SLUG)
        self.chain.queue("repo_exists", True, REPO_ID)
        self.chain.queue("head_of", ZERO_BYTES32, REPO_ID)
        self.chain.queue("estimate_fee_wei", fee, DEFAULT_PUSH_GAS)
        self.chain.queue("balance_wei", balance, SENDER)

    def absent_repo(self, balance: int, fee: int = FEE) -> None:
        """Reads before a repo create of an absent slug."""
        self.chain.queue("repo_id_of", ZERO_BYTES32, SLUG)
        self.chain.queue("estimate_fee_wei", fee, DEFAULT_CREATE_GAS)
        self.chain.queue("balance_wei", balance, SENDER)

    # -- observations -----------------------------------------------------------------

    def gas(self) -> tuple[int, int, int]:
        """(spent today, reserved, remaining) of the gas budget."""
        status = self.ledger.status(Budget.GAS)
        return status.spent, status.reserved, status.remaining

    def spent_on(self, day: str) -> int:
        rows = self.store.connection.execute(
            "SELECT actual FROM reservations WHERE budget = ? AND state = 'settled'"
            " AND closed_window = ?", (Budget.GAS.value, day)).fetchall()
        return sum(int(r["actual"]) for r in rows)

    def reservations(self) -> list[tuple[str, str, int, int | None]]:
        rows = self.store.connection.execute(
            "SELECT ref, state, amount, actual FROM reservations ORDER BY rowid").fetchall()
        return [(r["ref"], r["state"], int(r["amount"]),
                 None if r["actual"] is None else int(r["actual"])) for r in rows]

    def events(self, stage: str | None = None) -> list[Event]:
        return [e for e in self.store.events(REPO, COMMIT) if stage is None or e.stage == stage]

    def outcomes(self, stage: str) -> list[str]:
        return [e.outcome for e in self.events(stage)]

    def detail(self, event: Event) -> dict[str, object]:
        data = json.loads(event.detail)
        assert isinstance(data, dict)
        return data

    def sends(self) -> list[tuple[str, ...]]:
        found: list[tuple[str, ...]] = []
        for call in self.cli.calls:
            argv = call.args[0]
            assert isinstance(argv, tuple)
            found.append(tuple(str(a) for a in argv[:2]))
        return found
