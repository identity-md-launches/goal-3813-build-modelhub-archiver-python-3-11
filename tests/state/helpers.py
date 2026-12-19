"""Shared fakes for the state tests: a settable UTC clock and temporary stores."""

from __future__ import annotations

import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import TestCase

from modelhub_archiver.core.config import Budgets
from modelhub_archiver.state import BudgetLedger, StateStore

START = datetime(2026, 1, 31, 23, 0, tzinfo=UTC)


class SetClock:
    def __init__(self, at: datetime = START) -> None:
        self.at = at

    def now(self) -> datetime:
        return self.at

    def advance(self, **kwargs: float) -> None:
        self.at = self.at + timedelta(**kwargs)


class StoreCase(TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.db = self.dir / "state.sqlite3"
        self.clock = SetClock()
        self.store = self.open()

    def open(self) -> StateStore:
        store = StateStore(self.db, self.clock)
        self.addCleanup(store.close)
        return store

    def reopen(self) -> StateStore:
        """Simulate a crash: drop the connection without any tidy-up, open again."""
        self.store.close()
        self.store = self.open()
        return self.store

    def ledger(self, usdfc: int = 100, gas: int = 1000, nbytes: int = 10_000,
               disk: int = 5000) -> BudgetLedger:
        return BudgetLedger(self.store, Budgets(usdfc, gas, nbytes, disk), self.clock)
