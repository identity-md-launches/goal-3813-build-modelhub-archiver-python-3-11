"""Offline fixtures: a real SQLite StateStore, a fake clock and fake ports."""

from __future__ import annotations

import contextlib
import io
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase

from modelhub_archiver.app import main
from modelhub_archiver.core.config import Calibration, Config, Sepolia, load_config
from modelhub_archiver.core.model import Row, Stage
from modelhub_archiver.core.ports import Receipt
from modelhub_archiver.state import BudgetLedger, StateStore

CONFIG = Path(__file__).resolve().parents[2] / "config" / "archiver.example.toml"
SENDER = "0x" + "11" * 20
REGISTRY = "0x" + "22" * 20
SECRET_URL = "https://wallet.example/secret-key-abc"
CREATE = "registry.create"
PUSH = "registry.push"


def tx(n: int) -> str:
    return "0x" + f"{n:064x}"


class FakeClock:
    """Advances only when told to."""

    def __init__(self) -> None:
        self.at = datetime(2026, 12, 19, 12, tzinfo=UTC)

    def now(self) -> datetime:
        return self.at

    def tick(self, seconds: float) -> None:
        self.at += timedelta(seconds=seconds)


class FakeChain:
    """Only ``receipt`` is used by Recovery; counts look-ups per hash."""

    def __init__(self) -> None:
        self.receipts: dict[str, Receipt] = {}
        self.lookups: list[str] = []

    def receipt(self, tx_hash: str) -> Receipt | None:
        self.lookups.append(tx_hash)
        return self.receipts.get(tx_hash)

    def mine(self, tx_hash: str, status: int, gas_used: int, price: int, at: datetime) -> None:
        self.receipts[tx_hash] = Receipt(status, gas_used, price, at)


class FakeDenylist:
    def is_denied(self, repo: str) -> bool:
        return False


class FakeEngine:
    """What ``app.main`` needs for ``report``: config, store, ledger, close."""

    def __init__(self, root: Path, clock: FakeClock) -> None:
        base = load_config(CONFIG)
        self.config: Config = replace(base, paths=replace(
            base.paths, data_dir=root / "data", database=root / "state.sqlite3",
            denylist=root / "denylist", watch_dir=root / "watch"))
        self.store = StateStore(root / "state.sqlite3", clock)
        self.ledger = BudgetLedger(self.store, self.config.budgets, clock)
        self.denylist = FakeDenylist()

    def close(self) -> None:
        """Kept open so one store serves several CLI invocations."""


class ProgressCase(TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.clock = FakeClock()
        self.engine = FakeEngine(self.root, self.clock)
        self.addCleanup(self.engine.store.close)
        self.store = self.engine.store
        self.chain = FakeChain()

    # -- rows and events, written as RegistryStep and Engine write them ---------------

    def pinned(self, repo: str, commit: str, n: int = 1) -> Row:
        row = self.store.upsert_discovered(repo, commit, 100 * n)
        return self.store.advance(row, Stage.PINNED, {
            "info_hash": f"{n:040x}", "piece_cids": [f"bafkpiece{n}"],
            "bundle_cid": f"bafybundle{n}", "filecoin_txs": [tx(900 + n)],
        })

    def event(self, row: Row, stage: str, outcome: str, detail: dict[str, object]) -> None:
        now = self.store.now()
        self.store.log_event(row.repo, row.hf_commit, stage, now, now, outcome, json.dumps(detail))

    def intent(self, row: Row, stage: str, attempt: int = 0) -> str:
        ref = f"sepolia:{row.repo}@{row.hf_commit}:{stage}:{attempt}"
        self.store.log_intent(row.repo, row.hf_commit, stage,
                              json.dumps({"ref": ref, "parent": None, "fee": 10,
                                          "rpc": SECRET_URL}))
        return ref

    def sent(self, row: Row, stage: str, tx_hash: str, attempt: int = 0) -> None:
        ref = self.intent(row, stage, attempt)
        self.event(row, stage, "sent", {"ref": ref, "tx": tx_hash, "note": SECRET_URL})

    def timing(self, row: Row, stage: str, seconds: float, outcome: str = "active") -> None:
        start = self.store.now()
        self.clock.tick(seconds)
        self.store.log_event(row.repo, row.hf_commit, f"pipeline.{stage}", start,
                             self.store.now(), outcome, f"detail {SECRET_URL}", kind="pipeline")

    # -- the operator CLI --------------------------------------------------------------

    def report(self) -> tuple[dict[str, Any], str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--config", str(CONFIG), "report"], factory=lambda _: self.engine)  # type: ignore[arg-type, return-value]
        self.assertEqual(0, code)
        text = out.getvalue()
        decoded = json.loads(text)
        self.assertIsInstance(decoded, dict)
        return decoded, text

    def row_report(self, report: dict[str, Any], repo: str) -> dict[str, Any]:
        """The plain report row merged with its additive ``progress`` entry."""
        rows = [row for row in report["rows"] if row["repo"] == repo]
        extra = [row for row in report["progress"]["rows"] if row["repo"] == repo]
        self.assertEqual(1, len(rows))
        self.assertEqual(1, len(extra))
        self.assertTrue(set(rows[0]).isdisjoint(set(extra[0]) - {"repo", "hf_commit", "stage", "status"}))
        return {**rows[0], **extra[0]}


def e2e_config(root: Path) -> Config:
    base = load_config(CONFIG)
    return replace(
        base,
        paths=replace(base.paths, data_dir=root / "data", database=root / "state.sqlite3",
                      denylist=root / "denylist", watch_dir=root / "watch"),
        chains=replace(
            base.chains,
            calibration=Calibration("https://cal.example", "https://cal-read.example", SENDER),
            sepolia=Sepolia("https://sep.example", "https://sep-read.example", SENDER, REGISTRY, "BASE"),
        ),
    )
