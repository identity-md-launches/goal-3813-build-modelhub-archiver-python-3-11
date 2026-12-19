"""Exercise the complete pipeline through fake external ports, with real SQLite."""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from modelhub_archiver.core.config import ConfigError, load_config
from modelhub_archiver.core.errors import AmbiguousOutcome, BudgetReached, CidMismatch, CliRefusal
from modelhub_archiver.core.model import Row, Stage, Status
from modelhub_archiver.core.ports import CliResult, Model, Revision
from modelhub_archiver.ingest import revision_dir
from modelhub_archiver.pipeline import Engine, build_engine
from modelhub_archiver.state import Budget, LockHeld
from modelhub_archiver.testing.fakes import FakeStep

from .support import (
    A, B, CID, CREATE_TX, HEAD1, HEAD2, INFO, NEXT_TX, PIECE, PUSH_TX, REPO,
    PipelineCase, preview,
)


class Crash(BaseException):
    """Simulate process loss; ordinary per-row error handling must not catch it."""


class EngineTests(PipelineCase):
    def test_one_model_end_to_end_and_json_summary(self) -> None:
        self.script()
        summary = self.engine.run(True, only=REPO)
        self.assertEqual({k: summary[k] for k in ("done", "advanced", "planned", "blocked")},
                         dict(done=1, advanced=1, planned=0, blocked=0))
        self.assertIsNone(summary["stopped_by"])
        self.assertEqual(json.loads(json.dumps(summary)), summary)
        row = self.engine.store.get(REPO, A)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual((row.stage, row.status), (Stage.REGISTERED, Status.DONE))
        self.assertEqual((row.downloaded_bytes, row.uploaded_bytes), (17, 17))
        self.assertEqual((row.info_hash, row.piece_cids, row.bundle_cid), (INFO, (PIECE,), CID))
        self.assertEqual((row.repo_create_tx, row.commit_push_tx, row.gas_wei), (CREATE_TX, PUSH_TX, 90))
        self.assertFalse(revision_dir(self.config.paths.data_dir, row).exists())
        self.assertFalse(self.config.paths.watch_dir.exists())
        self.assertEqual(self.engine.ledger.open_reservations(), [])
        self.assertEqual(self.engine.ledger.status(Budget.BYTES).spent, 17)
        self.assertEqual(self.engine.ledger.status(Budget.GAS).spent, 90)
        timings = summary["rows"][0]["timings"]
        self.assertEqual([t["stage"] for t in timings],
                         [s.value for s in Stage if s != Stage.DISCOVERED] + ["cleanup"])
        self.assertTrue(all(t["seconds"] >= 0 and t["started_at"].endswith("+00:00") for t in timings))
        sends = [a for a in self.args() if "--send" in a]
        self.assertEqual([a[:2] for a in sends], [("filecoin", "upload"),
                         ("pin", str(self.config.paths.data_dir / REPO / A / "filecoin.json")),
                         ("repo", "create"), ("commit", "push")])
        filecoin = sends[0]
        self.assertEqual(filecoin[filecoin.index("--parallel") + 1], "4")
        self.assertIn("--https-mirrors", filecoin)

    def test_crash_after_every_completed_stage_resumes_without_replay(self) -> None:
        for stage in tuple(Stage)[1:]:
            with self.subTest(stage=stage):
                repo = f"owner/{stage.value}"
                self.script(repo)
                log = self.engine.store.log_event

                def crash(*args: object, **kwargs: object) -> int:
                    result = log(*args, **kwargs)  # type: ignore[arg-type]
                    if args[2] == f"pipeline.{stage.value}":
                        raise Crash()
                    return result

                start = len(self.cli.calls)
                with patch.object(self.engine.store, "log_event", side_effect=crash):
                    with self.assertRaises(Crash):
                        self.engine.run(True, only=repo)
                self.assertEqual(self.engine.store.get(repo, A).stage, stage)  # type: ignore[union-attr]
                self.reopen()
                summary = self.engine.run(True, only=repo)
                self.assertEqual(summary["done"], 1, summary)
                args = self.args()[start:]
                self.assertEqual(len(args), 9, args)
                self.assertEqual(sum(a[:2] == ("hf", "import") for a in args), 2)
                self.assertEqual(sum(a[:2] == ("torrent", "create") for a in args), 1)
                self.assertEqual(sum(a[:2] == ("commit", "push") for a in args), 1)

    def test_discovered_row_gets_its_pinned_preview_without_listing(self) -> None:
        self.engine.store.upsert_discovered(REPO, A)
        self.cli.queue(["hf", "import", f"{REPO}@{A}"], CliResult(0, preview(), ""))
        summary = self.engine.run(limit=0)
        self.assertEqual(summary["planned"], 1)
        self.assertEqual(self.engine.store.get(REPO, A).stage, Stage.PREVIEWED)  # type: ignore[union-attr]
        self.assertEqual(self.hub.calls, [])

    def test_default_plan_uses_only_discovery_and_preview(self) -> None:
        self.hub.queue("models", [Model(REPO, 100000)])
        self.queue_preview()
        summary = self.engine.run()
        self.assertEqual((summary["planned"], summary["advanced"], summary["done"]), (1, 0, 0))
        self.assertEqual(self.args(), [("hf", "import", REPO)])
        self.assertEqual(self.chain.calls, [])
        self.assertEqual(self.disk.calls, [])
        self.assertEqual(self.publisher.calls, [])
        self.assertFalse(self.config.paths.data_dir.exists())
        self.assertEqual(self.engine.ledger.open_reservations(), [])

    def test_plan_does_not_settle_or_clean_up_active_registered_row(self) -> None:
        row = self.engine.store.advance(self.engine.store.upsert_discovered(REPO, A),
                                        Stage.REGISTERED, {"bundle_cid": CID})
        root = revision_dir(self.config.paths.data_dir, row)
        root.mkdir(parents=True)
        (root / "weights").write_bytes(b"keep")
        with patch.object(self.engine, "_settle", side_effect=AssertionError("must not settle")):
            summary = self.engine.run(only=REPO)
        self.assertEqual(summary["planned"], 1)
        self.assertEqual(self.engine.store.get(REPO, A), row)
        self.assertTrue((root / "weights").exists())
        self.assertEqual(self.cli.calls, [])

    def test_real_builder_is_lazy_and_default_config_can_plan(self) -> None:
        original = load_config(Path(__file__).resolve().parents[2] / "config/archiver.example.toml")
        config = replace(original, paths=replace(self.config.paths, database=self.base / "lazy.db"))
        with patch("modelhub_archiver.pipeline.build.Web3RegistryChain", side_effect=AssertionError("chain")):
            with build_engine(config) as engine:
                self.assertEqual(engine.run(only=[])["rows"], [])
                with self.assertRaises(ConfigError):
                    engine.run(True, only=[])

    def test_seeding_retains_revision_and_installs_torrent(self) -> None:
        self.config = replace(self.config, seeding=replace(self.config.seeding, enabled=True))
        self.reopen()
        self.script()
        summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["done"], 1)
        row = self.engine.store.get(REPO, A)
        assert row is not None
        root = revision_dir(self.config.paths.data_dir, row)
        self.assertTrue((root / "files" / "weights.safetensors").exists())
        self.assertTrue(list(root.glob("*.bundle.json")))
        self.assertEqual((self.config.paths.watch_dir / f"{INFO}.torrent").read_bytes(), b"torrent bytes")

    def test_cleanup_is_revision_scoped_and_retryable(self) -> None:
        sibling = revision_dir(self.config.paths.data_dir, Row(REPO, B))
        sibling.mkdir(parents=True)
        (sibling / "keep").write_text("other revision")
        self.script()
        with patch("modelhub_archiver.pipeline.engine.shutil.rmtree", side_effect=OSError("busy")):
            summary = self.engine.run(True, only=REPO)
        row = self.engine.store.get(REPO, A)
        assert row is not None
        self.assertEqual((row.stage, row.status, summary["blocked"]), (Stage.REGISTERED, Status.FAILED, 1))
        count = len(self.cli.calls)
        self.engine.store.retry(REPO)
        summary = self.engine.run(True, limit=0)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(len(self.cli.calls), count)
        self.assertTrue((sibling / "keep").is_file())

    def test_byte_budget_stops_cleanly_and_next_run_resumes(self) -> None:
        self.config = replace(self.config, budgets=replace(self.config.budgets, bytes_per_day=16))
        self.reopen()
        self.script()
        self.queue_preview("other/model")
        summary = self.engine.run(True, only=[REPO, "other/model"])
        self.assertEqual(summary["stopped_by"], Budget.BYTES.value)
        self.assertEqual(summary["advanced"], 0)
        self.assertFalse(any("--download" in a for a in self.args()))
        row = self.engine.store.get(REPO, A)
        assert row is not None
        self.assertEqual((row.stage, row.status), (Stage.PREVIEWED, Status.ACTIVE))
        self.config = replace(self.config, budgets=replace(self.config.budgets, bytes_per_day=17))
        self.reopen()
        summary = self.engine.run(True, limit=0, only=REPO)
        self.assertEqual((summary["done"], summary["stopped_by"]), (1, None))

    def test_each_budget_exception_leaves_row_active_and_does_not_run_next_step(self) -> None:
        for budget in Budget:
            with self.subTest(budget=budget):
                repo = f"owner/{budget.name.lower()}"
                self.queue_preview(repo)
                self.engine.run(only=repo)
                step = FakeStep(Stage.PREVIEWED)
                step.queue("run", BudgetReached(budget.value))
                engine = Engine(self.config, self.engine.store, self.hub, self.cli,
                                self.denylist, [step])
                summary = engine.run(True, limit=0, only=repo)
                self.assertEqual(summary["stopped_by"], budget.value)
                self.assertEqual(self.engine.store.get(repo, A).status, Status.ACTIVE)  # type: ignore[union-attr]
                self.assertEqual(len(step.calls), 1)

    def test_unchanged_skipped_and_new_revision_pushes_previous_head(self) -> None:
        self.script()
        self.assertEqual(self.engine.run(True, only=REPO)["done"], 1)
        count = len(self.cli.calls)
        self.queue_preview()
        summary = self.engine.run(True, only=REPO)
        self.assertEqual((summary["skipped"], summary["advanced"]), (1, 0))
        self.assertEqual(len(self.cli.calls), count + 1)
        self.script(commit=B, existing=True, parent=HEAD1, head=HEAD2, tx=NEXT_TX)
        summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["done"], 1)
        pushes = [a for a in self.args() if a[:2] == ("commit", "push")]
        self.assertEqual(pushes[-1][pushes[-1].index("--parent-hash") + 1], HEAD1)
        self.assertEqual(sum(a[:2] == ("repo", "create") for a in self.args()), 1)
        self.assertEqual(len(self.engine.store.list_repo(REPO)), 2)

    def test_denied_and_takedown_targets_never_preview(self) -> None:
        self.denylist.queue("is_denied", True, REPO)
        self.engine.store.add_tombstone("Other/Model", "removed")
        summary = self.engine.run(True, only=[REPO, "other/model"])
        self.assertEqual(summary["skipped"], 2)
        self.assertEqual(self.cli.calls, [])
        self.assertEqual(self.hub.calls, [])
        self.assertEqual(self.engine.store.list_by_status(), [])

    def test_denylist_rechecked_for_existing_preview(self) -> None:
        self.queue_preview()
        self.engine.run(only=REPO)
        self.denylist.queue("is_denied", True, REPO)
        summary = self.engine.run(True, limit=0)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(len(self.cli.calls), 1)
        self.assertEqual(self.engine.store.get(REPO, A).status, Status.DENIED)  # type: ignore[union-attr]

    def test_cid_mismatch_blocks_registry(self) -> None:
        self.script(returned_cid="bafkother")
        summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(self.chain.calls, [])
        self.assertFalse(any(a[:2] == ("commit", "push") for a in self.args()))
        self.assertEqual(self.engine.store.get(REPO, A).stage, Stage.FILECOIN)  # type: ignore[union-attr]

    def test_expected_and_unexpected_errors_are_isolated_and_redacted(self) -> None:
        for index, exc in enumerate((CliRefusal("licence refused"), CidMismatch("wrong CID"),
                                     AmbiguousOutcome("unknown send"),
                                     RuntimeError("https://user:secret@example/rpc Bearer token eyJhbGci.xxxxx.yyyyy"))):
            with self.subTest(error=type(exc).__name__):
                bad, good = f"owner/bad{index}", f"owner/good{index}"
                self.queue_preview(bad)
                self.queue_preview(good)
                self.engine.run(only=[bad, good])
                step = FakeStep(Stage.PREVIEWED)
                step.queue("run", exc)
                step.queue("run", CliRefusal("second repo reached"))
                engine = Engine(self.config, self.engine.store, self.hub, self.cli, self.denylist, [step])
                summary = engine.run(True, limit=0, only=[bad, good])
                self.assertEqual(len(step.calls), 2)
                self.assertEqual(len(summary["rows"]), 2)
                status = Status.REFUSED if isinstance(exc, CliRefusal) else (
                    Status.FAILED if isinstance(exc, RuntimeError) else Status.BLOCKED)
                self.assertEqual(self.engine.store.get(bad, A).status, status)  # type: ignore[union-attr]
                serialized = json.dumps(summary)
                self.assertNotIn("https://", serialized)
                self.assertNotIn("eyJhbGci", serialized)
                self.assertNotIn("Bearer token", serialized)

    def test_refused_preview_is_recorded_and_next_model_continues(self) -> None:
        self.cli.queue(["hf", "import", REPO], CliResult(1, None,
                       "error: licence other is not in the allowlist https://example/secret"))
        self.hub.queue("revision", Revision(A, 17), REPO)
        self.queue_preview("other/model")
        summary = self.engine.run(only=[REPO, "other/model"])
        self.assertEqual((summary["refused"], summary["planned"]), (1, 1), summary)
        self.assertNotIn("https://", json.dumps(summary))
        self.assertNotIn("https://", self.engine.store.get(REPO, A).last_error or "")  # type: ignore[union-attr]

    def test_only_limit_case_normalization_and_lock(self) -> None:
        self.queue_preview()
        self.queue_preview("other/model")
        summary = self.engine.run(limit=1, only=["Owner/Model", "other/model"])
        self.assertEqual([r["repo"] for r in summary["rows"]], [REPO])
        self.assertEqual(self.args(), [("hf", "import", REPO)])
        with self.engine.store.run_lock():
            with self.assertRaises(LockHeld):
                self.engine.run(only=[])
        self.assertEqual(self.engine.run(only=[])["rows"], [])
        with self.assertRaises(ValueError):
            self.engine.run(limit=-1)
        with self.assertRaises(ValueError):
            self.engine.run(only="../bad")

    def test_slug_uses_cli_lowercase_for_mixed_case_discovery(self) -> None:
        self.script()
        summary = self.engine.run(True, only="Owner/Model")
        self.assertEqual(summary["done"], 1)
        args = next(a for a in self.args() if a[:2] == ("repo", "create"))
        self.assertEqual(args[args.index("--slug") + 1], "archive/owner/model")

    def test_cleanup_rejects_symlink_and_protected_paths(self) -> None:
        row = self.engine.store.advance(self.engine.store.upsert_discovered(REPO, A),
                                        Stage.REGISTERED, {"bundle_cid": CID})
        root = revision_dir(self.config.paths.data_dir, row)
        root.parent.mkdir(parents=True)
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "keep").touch()
        root.symlink_to(outside, target_is_directory=True)
        summary = self.engine.run(True, limit=0)
        self.assertEqual(summary["blocked"], 1)
        self.assertTrue((outside / "keep").exists())

    def test_step_that_makes_no_progress_is_called_once(self) -> None:
        self.queue_preview()
        self.engine.run(only=REPO)
        row = self.engine.store.get(REPO, A)
        assert row is not None
        step = FakeStep(Stage.PREVIEWED)
        step.queue("run", row)
        engine = Engine(self.config, self.engine.store, self.hub, self.cli, self.denylist, [step])
        summary = engine.run(True, limit=0)
        self.assertEqual((summary["blocked"], len(step.calls)), (1, 1))
