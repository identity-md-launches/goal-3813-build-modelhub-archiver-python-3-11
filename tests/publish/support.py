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


def receipt(status: int = 1, gas: int = 100, price: int = 7) -> Receipt:
    return Receipt(status, gas, price, NOW)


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
