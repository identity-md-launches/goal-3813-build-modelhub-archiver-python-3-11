"""Shared fixtures for the publish tests: a temporary store, ledger and CLI replies."""

from __future__ import annotations

import tempfile
from datetime import UTC, datetime
from pathlib import Path
from unittest import TestCase

from modelhub_archiver.core.config import Budgets
from modelhub_archiver.core.model import Row, Stage
from modelhub_archiver.core.ports import CliResult, Receipt
from modelhub_archiver.state import BudgetLedger, StateStore
from modelhub_archiver.testing.fakes import commit_pushed, registry_receipt, repo_created

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
COMMIT = "a" * 40
COMMIT2 = "b" * 40
REPO_ID = "0x" + "11" * 32
HEAD1 = "0x" + "22" * 32
HEAD2 = "0x" + "33" * 32
TX1 = "0x" + "44" * 32
TX2 = "0x" + "55" * 32
REGISTRY = "0x" + "66" * 20
SENDER = "0x" + "77" * 20
CID = "bafkreiexamplecid"


class FixedClock:
    def now(self) -> datetime:
        return NOW


def ok(payload: object) -> CliResult:
    return CliResult(0, payload, "")


def fail(message: str, code: int = 2) -> CliResult:
    return CliResult(code, None, f"error: {message}")


ZERO = "0x" + "00" * 32
SLUG = "archive/owner/name"


def receipt(status: int = 1, gas: int = 100, price: int = 7) -> Receipt:
    """A mined receipt without any registry evidence."""
    return Receipt(status, gas, price, NOW)


def created(status: int = 1, gas: int = 100, price: int = 7, *, slug: str = SLUG,
            repo_id: str = REPO_ID) -> Receipt:
    """A createRepo receipt with its RepoCreated event."""
    return registry_receipt(status, gas, price, NOW, sender=SENDER, registry=REGISTRY,
                            events=[repo_created(REGISTRY, repo_id, SENDER, slug)])


def pushed(parent: str = ZERO, commit: str = HEAD1, status: int = 1, gas: int = 100,
           price: int = 7, *, cid: str = CID, repo_id: str = REPO_ID) -> Receipt:
    """A pushCommit receipt with its CommitPushed event."""
    return registry_receipt(status, gas, price, NOW, sender=SENDER, registry=REGISTRY,
                            events=[commit_pushed(REGISTRY, repo_id, commit, parent, SENDER, cid)])


def create_reply(tx: str = TX1) -> CliResult:
    return ok({"sent": True, "to": REGISTRY, "method": "createRepo", "txHash": tx,
               "repoId": REPO_ID})


def push_reply(tx: str = TX2) -> CliResult:
    return ok({"sent": True, "to": REGISTRY, "method": "pushCommit", "txHash": tx})


class PublishCase(TestCase):
    gas_cap = 10**18

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.store = StateStore(self.dir / "state.sqlite3", FixedClock())
        self.addCleanup(self.store.close)
        self.ledger = BudgetLedger(self.store, Budgets(10**18, self.gas_cap, 10**12, 10**12))

    def row_at(self, stage: Stage, commit: str = COMMIT, **outputs: object) -> Row:
        row = self.store.upsert_discovered("owner/name", commit, 10)
        return self.store.advance(row, stage, outputs)
