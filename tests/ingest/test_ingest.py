"""Exercise the real CLI parsers and a temporary SQLite database offline."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from modelhub_archiver.adapters.denylist import FileDenylist
from modelhub_archiver.core.config import Budgets, load_config
from modelhub_archiver.core.errors import ArchiverError, BudgetReached
from modelhub_archiver.core.model import Row, Stage, Status
from modelhub_archiver.core.ports import CliResult, Model, Revision, Step
from modelhub_archiver.ingest import DownloadStep, discover, preview_for, revision_dir
from modelhub_archiver.ingest.download import reusable_bytes
from modelhub_archiver.state import Budget, BudgetLedger, StateStore
from modelhub_archiver.testing.fakes import FakeCliRunner, FakeHubClient

REPO = "Org/Model"
A = "a" * 40
B = "b" * 40


class Clock:
    def now(self) -> datetime:
        return datetime(2026, 1, 1, tzinfo=UTC)


def preview(commit: str = A, size: int = 10, repo: str = REPO) -> dict[str, object]:
    return {
        "ok": True, "repo": repo, "revision": "main", "commit": commit,
        "license": "mit", "gated": False, "slug": "archive/" + repo.lower(),
        "source": f"https://huggingface.co/{repo}/tree/{commit}",
        "files": 1, "totalBytes": size, "downloaded": False,
        "builds": [{"id": "main", "format": "safetensors", "files": 1, "sizeBytes": size}],
    }


class IngestCase(TestCase):
    """Temporary data, a reopenable SQLite store and fake HF/CLI ports."""

    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Canonical: revision_dir resolves data_dir (macOS /tmp is /private/tmp).
        self.base = Path(tmp.name).resolve()
        self.data = self.base / "data"
        self.block = self.base / "deny"
        self.block.touch()
        self.denylist = FileDenylist(self.block)
        self.hub = FakeHubClient()
        self.cli = FakeCliRunner()
        cfg = load_config(Path(__file__).resolve().parents[2] / "config/archiver.example.toml")
        self.config = replace(cfg, paths=replace(cfg.paths, data_dir=self.data),
                              budgets=Budgets(0, 0, 10, 10),
                              discovery=replace(cfg.discovery, max_bytes_per_repo=10))
        self.open_store()

    def open_store(self) -> None:
        self.store = StateStore(self.base / "state.db", Clock())
        self.addCleanup(self.store.close)
        self.ledger = BudgetLedger(self.store, self.config.budgets)
        self.step: Step = DownloadStep(self.config, self.store, self.cli, self.denylist, self.ledger)

    def rows(self, only: list[str] | None = None) -> list[Row]:
        return list(discover(self.config, self.store, self.hub, self.cli, self.denylist, only))

    def plan(self, commit: str = A) -> Row:
        self.cli.queue(["hf", "import", REPO], CliResult(0, preview(commit), ""))
        return self.rows([REPO])[0]

    def download(self, row: Row, size: int = 10, commit: str = A) -> None:
        root = revision_dir(self.data, row)
        body = preview(commit, size)
        body.update(downloaded=True, fetched=1, kept=0, hfSha256Matched=1, blobIdMatched=0,
                    outDir=str(root / "files"), manifest=str(root / "manifest.json"),
                    manifestSha256="d" * 64)
        self.cli.queue(["hf", "import", f"{REPO}@{row.hf_commit}"], CliResult(0, body, ""))


class IngestTests(IngestCase):
    def test_denied_and_tombstoned_before_preview(self) -> None:
        self.block.write_text("org/*")
        self.store.add_tombstone("x/y", "removed")
        self.assertEqual(self.rows([f"{REPO}@{A}", "X/Y"]), [])
        self.assertEqual(self.hub.calls, [])
        self.assertEqual(self.cli.calls, [])
        self.assertEqual(self.store.list_by_status(), [])

    def test_listing_order_and_metadata(self) -> None:
        self.hub.queue("models", [Model(REPO, 50000), Model("x/y", 40000)],
                       self.config.discovery.limit)
        for repo in (REPO, "x/y"):
            self.cli.queue(["hf", "import", repo], CliResult(0, preview(repo=repo), ""))
        rows = self.rows()
        self.assertEqual([row.repo for row in rows], [REPO, "x/y"])
        self.assertEqual(len(self.hub.calls), 1)
        row = rows[0]
        self.assertEqual((row.stage, row.hf_commit, row.size_bytes), (Stage.PREVIEWED, A, 10))
        plan = preview_for(self.store, row)
        self.assertEqual((plan.slug, plan.license), ("archive/org/model", "mit"))
        self.assertEqual(plan.builds[0].size_bytes, 10)

    def test_done_skipped_new_commit_inserted(self) -> None:
        done = self.store.mark_done(self.plan())
        self.cli.queue(["hf"], CliResult(0, preview(), ""))
        self.assertEqual(self.rows([REPO]), [])
        second = self.plan(B)
        self.assertEqual(self.store.list_repo(REPO), [done, second])
        self.assertNotEqual(revision_dir(self.data, done), revision_dir(self.data, second))

    def test_pinned_preview_mismatch(self) -> None:
        self.cli.queue(["hf", "import", f"{REPO}@{B}"], CliResult(0, preview(), ""))
        with self.assertRaises(ArchiverError):
            self.rows([f"{REPO}@{B}"])
        self.assertEqual(self.store.list_by_status(), [])

    def test_licence_refusal(self) -> None:
        reason = "license other is not in the allowlist"
        self.cli.queue(["hf"], CliResult(1, None, "error: " + reason))
        self.hub.queue("revision", Revision(A, 99), REPO)
        self.assertEqual(self.rows([REPO]), [])
        refused, = self.store.list_by_status(Status.REFUSED)
        self.assertEqual((refused.hf_commit, refused.last_error), (A, reason))
        self.assertEqual(self.store.retry(REPO), [])
        self.assertEqual(self.rows([f"{REPO}@{A}"]), [])
        self.assertEqual(len(self.cli.calls), 1)
        self.assertEqual(self.cli.calls[0].args[0], ("hf", "import", REPO))

    def test_size_cap_uses_preview(self) -> None:
        self.cli.queue(["hf"], CliResult(0, preview(size=11), ""))
        self.assertEqual(self.rows([REPO]), [])
        skipped, = self.store.list_by_status(Status.SKIPPED)
        self.assertEqual(skipped.size_bytes, 11)

    def test_dry_run_and_live_denylist_change(self) -> None:
        row = self.plan()
        self.assertEqual(self.step.run(row, False), row)
        self.block.write_text(REPO)
        self.assertEqual(self.step.run(row, True).status, Status.DENIED)
        self.assertFalse(self.data.exists())
        self.assertEqual(len(self.cli.calls), 1)
        self.assertEqual(self.ledger.open_reservations(), [])

    def test_takedown_after_preview(self) -> None:
        row = self.plan()
        self.store.add_tombstone(REPO, "removed")
        self.assertEqual(self.step.run(row, True).status, Status.DENIED)
        self.assertEqual(len(self.cli.calls), 1)

    def test_byte_stop(self) -> None:
        row = self.plan()
        self.ledger.reserve(Budget.BYTES, 1, "prior")
        with self.assertRaises(BudgetReached) as caught:
            self.step.run(row, True)
        self.assertEqual(caught.exception.budget, Budget.BYTES)
        self.assertEqual(self.ledger.status(Budget.BYTES).reserved, 1)
        self.assertEqual(len(self.cli.calls), 1)

    def test_disk_stop(self) -> None:
        row = self.plan()
        self.data.mkdir()
        (self.data / "other").write_bytes(b"x")
        with self.assertRaises(BudgetReached) as caught:
            self.step.run(row, True)
        self.assertEqual(caught.exception.budget, Budget.DISK)
        self.assertEqual(self.ledger.open_reservations(), [])
        self.assertEqual(len(self.cli.calls), 1)

    def test_exact_fit_settle_actual_and_record_paths(self) -> None:
        row = self.plan()
        self.download(row, 10)
        downloaded = self.step.run(row, True)
        self.assertEqual((downloaded.stage, downloaded.downloaded_bytes), (Stage.DOWNLOADED, 10))
        self.assertEqual(self.ledger.status(Budget.BYTES).spent, 10)
        root = self.data / REPO / A
        detail = json.loads(self.store.events(REPO, A)[-1].detail)
        self.assertEqual(detail["manifest"], str(root / "manifest.json"))
        self.assertEqual(detail["out_dir"], str(root / "files"))
        self.assertEqual(self.step.run(row, True), downloaded)
        self.assertEqual(len(self.cli.calls), 2)

    def test_wrong_download_commit_never_advances(self) -> None:
        row = self.plan()
        self.download(row, commit=B)
        with self.assertRaises(ArchiverError):
            self.step.run(row, True)
        self.assertEqual(self.store.get(REPO, A), row)

    def test_adapter_result_commit_is_checked_at_ingest_boundary(self) -> None:
        row = self.plan()
        root = revision_dir(self.data, row)
        # The command parser normally enforces this. This test documents the
        # ingest step's invariant for alternate/fake adapters as well.
        from unittest.mock import patch
        from modelhub_archiver.modelhub.commands import HfDownload

        original = HfDownload(**{
            "repo": REPO, "revision": "main", "commit": B, "license": "mit",
            "gated": False, "slug": "archive/org/model", "source": "source",
            "files": 1, "total_bytes": 10, "builds": (), "out_dir": root / "files",
            "manifest": root / "manifest.json", "manifest_sha256": "d" * 64,
            "fetched": 1, "kept": 0, "hf_sha256_matched": 1,
            "blob_id_matched": 0, "ignored_local_files": (),
        })
        with patch("modelhub_archiver.ingest.download.hf_import_download", return_value=original):
            with self.assertRaises(ArchiverError):
                self.step.run(row, True)
        self.assertEqual(self.store.get(REPO, A), row)

    def test_hash_refusal(self) -> None:
        row = self.plan()
        self.cli.queue(["hf"], CliResult(1, None, "error: file does not match Hugging Face's hash"))
        self.assertEqual(self.step.run(row, True).status, Status.REFUSED)
        self.assertEqual(self.ledger.open_reservations(), [])
        self.assertEqual(self.store.retry(REPO), [])

    def test_restart_mid_download(self) -> None:
        row = self.plan()
        self.cli.queue(["hf"], KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.step.run(row, True)
        files = revision_dir(self.data, row) / "files"
        files.mkdir()
        (files / "partial").write_bytes(b"abc")
        self.store.close()
        self.open_store()
        self.assertEqual(self.ledger.status(Budget.BYTES).reserved, 10)
        active, = self.store.list_by_status(Status.ACTIVE)
        self.assertEqual(active, row)
        self.download(active)
        self.assertEqual(self.step.run(active, True).stage, Stage.DOWNLOADED)
        self.assertEqual(self.cli.calls[-1].args, self.cli.calls[-2].args)
        self.assertEqual(self.ledger.open_reservations(), [])
        self.assertEqual(self.ledger.status(Budget.BYTES).spent, 10)

    def test_preview_refusal_cancels_interrupted_download(self) -> None:
        row = self.plan()
        self.cli.queue(["hf"], KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.step.run(row, True)
        self.cli.queue(["hf"], CliResult(1, None, "error: repo is gated or private"))
        self.assertEqual(self.rows([f"{REPO}@{A}"]), [])
        self.assertEqual(self.ledger.open_reservations(), [])
        self.assertEqual(len(self.store.list_by_status(Status.REFUSED)), 1)

    def test_unreadable_private_revision_preserves_refusal_reason(self) -> None:
        reason = "repo is gated or private"
        self.cli.queue(["hf"], CliResult(1, None, "error: " + reason))
        self.hub.queue("revision", ArchiverError("private"))
        self.assertEqual(self.rows([REPO]), [])
        event, = self.store.events(REPO)
        self.assertEqual((event.outcome, event.detail), (Status.REFUSED, reason))
        self.assertEqual(self.store.list_repo(REPO), [])

    def test_symlink_cannot_redirect_download(self) -> None:
        row = self.plan()
        self.data.mkdir()
        (self.data / "Org").symlink_to(self.base, target_is_directory=True)
        with self.assertRaises(ArchiverError):
            self.step.run(row, True)
        self.assertEqual(len(self.cli.calls), 1)
        self.assertEqual(self.ledger.open_reservations(), [])


class RevisionIdentityTests(IngestCase):
    """Every download needs the persisted repo, SHA, CLI slug and selected size."""

    def downloads(self) -> list[tuple[str, ...]]:
        return [tuple(c.args[0]) for c in self.cli.calls if "--download" in c.args[0]]

    def test_discover_rejects_slug_drift_before_saving_a_preview(self) -> None:
        self.cli.queue(["hf", "import", REPO],
                       CliResult(0, dict(preview(), slug="archive/other/model"), ""))
        with self.assertRaises(ArchiverError):
            self.rows([REPO])
        self.assertIsNone(self.store.get(REPO, A))
        self.assertEqual(self.store.events(REPO), [])

    def test_saved_preview_with_drifted_slug_never_downloads(self) -> None:
        row = self.plan()
        plan = json.loads(self.store.events(REPO, A)[-1].detail)
        plan["slug"] = "archive/other/model"
        now = self.store.now()
        self.store.log_event(REPO, A, Stage.PREVIEWED, now, now, "ok", json.dumps(plan),
                             kind="hf_preview")
        self.download(row)
        with self.assertRaises(ArchiverError):
            self.step.run(row, True)
        self.assertEqual(self.downloads(), [])
        self.assertEqual(self.ledger.open_reservations(), [])

    def test_missing_preview_never_downloads(self) -> None:
        row = self.store.advance(self.store.upsert_discovered(REPO, A), Stage.PREVIEWED,
                                 {"size_bytes": 10})
        with self.assertRaises(ArchiverError):
            self.step.run(row, True)
        self.assertEqual(self.cli.calls, [])

    def test_max_bytes_is_pinned_and_bounded_by_the_preview(self) -> None:
        self.cli.queue(["hf", "import", REPO], CliResult(0, preview(size=7), ""))
        row = self.rows([REPO])[0]
        self.download(row, 7)
        self.assertEqual(self.step.run(row, True).stage, Stage.DOWNLOADED)
        args = self.downloads()[0]
        self.assertEqual(args[2], f"{REPO}@{A}")
        self.assertEqual(args[args.index("--max-bytes") + 1], "7")

    def test_download_size_drift_keeps_the_hold_and_never_advances(self) -> None:
        row = self.plan()
        self.download(row, 9)
        with self.assertRaises(ArchiverError):
            self.step.run(row, True)
        self.assertEqual(self.store.get(REPO, A), row)
        self.assertEqual(self.ledger.status(Budget.BYTES).reserved, 10)
        self.assertEqual(self.ledger.status(Budget.BYTES).spent, 0)
        # The retry reuses the same open hold instead of failing on a closed ref.
        self.download(row)
        self.assertEqual(self.step.run(row, True).stage, Stage.DOWNLOADED)
        self.assertEqual(self.ledger.status(Budget.BYTES).spent, 10)

    def test_denylist_added_during_download_settles_bytes_and_denies(self) -> None:
        row = self.plan()
        self.download(row)
        original = self.cli.run

        def deny_then_run(args: object, timeout: int) -> CliResult:
            self.block.write_text(REPO)
            return original(args, timeout)  # type: ignore[arg-type]

        self.cli.run = deny_then_run  # type: ignore[method-assign]
        result = self.step.run(row, True)
        self.assertEqual(result.status, Status.DENIED)
        self.assertEqual(result.stage, Stage.PREVIEWED)
        self.assertEqual(self.ledger.open_reservations(), [])
        self.assertEqual(self.ledger.status(Budget.BYTES).spent, 10)

    def test_disk_admission_without_an_open_hold_credits_no_local_files(self) -> None:
        row = self.plan()
        files = revision_dir(self.data, row) / "files"
        files.mkdir(parents=True)
        (files / "weights.safetensors").write_bytes(b"x" * 5)
        # 5 stale bytes + 10 planned exceed the 10-byte mark; nothing was ever reserved.
        with self.assertRaises(BudgetReached):
            self.step.run(row, True)
        self.assertEqual(self.cli.calls[1:], [])

    def test_reusable_bytes_ignores_temporaries_links_hidden_and_oversized(self) -> None:
        files = self.base / "files"
        (files / ".cache").mkdir(parents=True)
        (files / "a.safetensors").write_bytes(b"a" * 4)
        (files / "b.part").write_bytes(b"b" * 4)
        (files / "c.incomplete").write_bytes(b"c" * 4)
        (files / ".hidden").write_bytes(b"h" * 4)
        (files / ".cache" / "blob").write_bytes(b"h" * 4)
        (files / "huge.bin").write_bytes(b"u" * 11)
        (files / "link").symlink_to(files / "a.safetensors")
        self.assertEqual(reusable_bytes(files, 10), 4)
        self.assertEqual(reusable_bytes(files, 3), 0)
        self.assertEqual(reusable_bytes(self.base / "absent", 10), 0)
        (files / "d.safetensors").write_bytes(b"d" * 9)
        self.assertEqual(reusable_bytes(files, 10), 10)  # never above the selected size
