"""CLI behavior with a temporary state store and fake pipeline boundary."""

from __future__ import annotations

import contextlib
import io
import json
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from modelhub_archiver.app import main
from modelhub_archiver.core.config import load_config
from modelhub_archiver.core.model import Row, Status
from modelhub_archiver.state import BudgetLedger, LockHeld, StateStore

CONFIG = Path(__file__).resolve().parents[2] / "config" / "archiver.example.toml"
COMMIT = "a" * 40


class FakeDenylist:
    def __init__(self) -> None:
        self.denied: set[str] = set()

    def is_denied(self, repo: str) -> bool:
        return repo.lower() in self.denied


class FixedClock:
    def now(self) -> datetime:
        return datetime(2026, 12, 19, 12, tzinfo=UTC)


class FakeEngine:
    def __init__(self, root: Path) -> None:
        self.clock = FixedClock()
        self.config = load_config(CONFIG)
        self.store = StateStore(root / "state.db", self.clock)
        from modelhub_archiver.core.config import Budgets

        self.ledger = BudgetLedger(self.store, Budgets(1000, 2000, 3000, 4000), self.clock)  # type: ignore[arg-type]
        self.denylist = FakeDenylist()
        self.summary: dict[str, object] = {
            "planned": 1, "advanced": 0, "done": 0, "skipped": 0,
            "refused": 0, "blocked": 0, "stopped_by": None, "rows": [],
        }
        self.run_args: tuple[bool, int | None, object] | None = None
        self.locked = False
        self.closed = False

    def close(self) -> None:
        # Keep the fake store inspectable across separate CLI invocations.
        self.closed = True

    def run(self, send: bool = False, limit: int | None = None, only: object = None) -> dict[str, object]:
        self.run_args = (send, limit, only)
        if self.locked:
            raise LockHeld("held")
        return self.summary


class AppTests(TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.engine = FakeEngine(self.root)
        self.engines = [self.engine]

    def tearDown(self) -> None:
        self.engine.store.close()

    def factory(self, _config: object) -> FakeEngine:
        return self.engine

    def invoke(self, *args: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(("--config", str(CONFIG), *args), self.factory)  # type: ignore[arg-type]
        return code, stdout.getvalue(), stderr.getvalue()

    def add_row(self, *, status: Status = Status.ACTIVE) -> Row:
        row = self.engine.store.upsert_discovered("owner/model", COMMIT, 17)
        if status == Status.FAILED:
            row = self.engine.store.set_error(row, "bad https://private.example/token")
        elif status == Status.BLOCKED:
            row = self.engine.store.mark_blocked(row, "waiting")
        elif status == Status.DONE:
            row = self.engine.store.mark_done(row)
        return row

    def test_usage_and_config_errors_return_two(self) -> None:
        output, error = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            code = main([], self.factory)  # type: ignore[arg-type]
        self.assertEqual(code, 2)
        self.assertIn("usage:", error.getvalue())
        self.assertEqual(self.invoke("not-a-command")[0], 2)
        self.assertEqual(self.invoke("status", "unexpected")[0], 2)
        self.assertEqual(self.invoke("retry", "not-a-repo")[0], 2)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(("--config", str(self.root / "missing"), "status"), self.factory), 2)  # type: ignore[arg-type]

    def test_run_defaults_to_dry_run_and_forwards_selection(self) -> None:
        code, output, _ = self.invoke("run", "--limit", "2", "--only", "owner/model", "owner/other")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["planned"], 1)
        self.assertEqual(self.engine.run_args, (False, 2, ["owner/model", "owner/other"]))
        self.assertTrue(self.engine.closed)

    def test_run_budget_exit_and_lock_exit(self) -> None:
        self.engine.summary["stopped_by"] = "bytes_per_day"
        self.assertEqual(self.invoke("run")[0], 3)
        self.engine.summary["stopped_by"] = None
        self.engine.locked = True
        code, _, _ = self.invoke("run", "--send")
        self.assertEqual(code, 4)
        self.assertEqual(self.engine.run_args, (True, None, None))

    def test_status_one_line_per_row_and_redacts_url(self) -> None:
        self.add_row(status=Status.FAILED)
        code, output, _ = self.invoke("status")
        self.assertEqual(code, 0)
        self.assertEqual(len(output.splitlines()), 1)
        self.assertIn("owner/model\t" + COMMIT + "\tdiscovered\tfailed", output)
        self.assertNotIn("private.example", output)
        self.assertIn("<url>", output)

    def test_retry_rearms_failures_and_refuses_denied_or_tombstoned(self) -> None:
        self.add_row(status=Status.FAILED)
        code, output, _ = self.invoke("retry", "owner/model")
        self.assertEqual(code, 0)
        self.assertIn("re-armed 1", output)
        self.assertEqual(self.engine.store.get("owner/model", COMMIT).status, Status.ACTIVE)  # type: ignore[union-attr]

        self.engine.denylist.denied.add("owner/model")
        code, _, error = self.invoke("retry", "owner/model")
        self.assertEqual(code, 2)
        self.assertIn("denied", error)
        self.engine.denylist.denied.clear()
        self.engine.store.add_tombstone("owner/model", "operator takedown")
        code, _, error = self.invoke("retry", "owner/model")
        self.assertEqual(code, 2)
        self.assertIn("tombstoned", error)

    def test_takedown_adds_tombstone(self) -> None:
        code, output, _ = self.invoke("takedown", "Owner/Model")
        self.assertEqual(code, 0)
        self.assertIn("takedown recorded", output)
        self.assertTrue(self.engine.store.has_tombstone("owner/model"))

    def test_report_json_shape_contains_all_row_fields_budgets_and_totals(self) -> None:
        self.add_row(status=Status.DONE)
        code, output, _ = self.invoke("report")
        self.assertEqual(code, 0)
        report = json.loads(output)
        self.assertEqual(set(report), {"generated_at", "rows", "budgets", "totals", "progress"})
        self.assertTrue(report["generated_at"].endswith("+00:00"))
        row = report["rows"][0]
        self.assertEqual(row["repo"], "owner/model")
        self.assertEqual(row["size_bytes"], 17)
        self.assertTrue({"discovered_at", "updated_at", "seq", "piece_cids", "gas_wei"} <= set(row))
        self.assertEqual(set(report["budgets"]), {"usdfc_per_month", "eth_gas_per_day", "bytes_per_day", "disk_high_water_bytes"})
        self.assertEqual(report["totals"]["revisions"], 1)
        self.assertEqual(report["totals"]["size_bytes"], 17)
