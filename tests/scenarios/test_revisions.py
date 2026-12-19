"""Revision identity, terminal outcomes and transfer limits across discovery and resume.

Real app, engine and reopened SQLite for every invocation; HF, the CLI and chains are
scripted fakes. No network.
"""

from dataclasses import replace

from modelhub_archiver.core.model import Stage
from modelhub_archiver.core.ports import CliResult, Revision
from modelhub_archiver.state import Budget

from .support import A, REPO, SIZE, Crash, ScenarioCase, preview

HASH_REFUSAL = ("error: main/weights.safetensors does not match Hugging Face's hash;"
                " nothing was kept")
LICENCE_REFUSAL = "error: licence 'other:restricted' is not in the allowlist"


class TerminalRowsSurviveDiscoveryErrors(ScenarioCase):
    def transient_preview_error(self) -> None:
        # The CLI fails without a commit; HF's current revision points at the stored row.
        self.queue_preview(result=RuntimeError("upstream 503 while resolving the revision"))
        self.hub.queue("revision", Revision(A, SIZE), REPO)

    def test_transient_preview_error_never_turns_a_done_row_into_failed(self) -> None:
        self.script()
        self.assert_done(self.run_send())
        original = self.row()
        downloads = len(self.args("hf", "import", REPO + "@" + A))
        self.transient_preview_error()
        result = self.run_send()
        self.assertEqual(result.json()["blocked"], 1)
        self.assertEqual(self.row(), original)
        self.assertEqual(self.row()["status"], "done")
        # The unchanged revision is still skipped on the next healthy run.
        self.queue_preview()
        again = self.run_send()
        self.assertEqual(again.code, 0)
        self.assertEqual(again.json()["skipped"], 1)
        self.assertEqual(self.row(), original)
        self.assertEqual(len(self.args("hf", "import", REPO + "@" + A)), downloads)
        self.assertEqual(self.invoke("retry", REPO).stdout.strip(), "re-armed 0 row(s) for " + REPO)

    def test_transient_preview_error_keeps_a_refused_row_terminal(self) -> None:
        self.queue_preview(result=CliResult(1, None, LICENCE_REFUSAL))
        self.hub.queue("revision", Revision(A, SIZE), REPO)
        self.assertEqual(self.run_send().json()["refused"], 1)
        refused = self.row()
        self.transient_preview_error()
        self.run_send()
        self.assertEqual(self.row(), refused)
        self.assertEqual(self.row()["status"], "refused")
        self.assertEqual(self.args("hf", "import", REPO + "@" + A), [])

    def test_transient_preview_error_keeps_an_oversized_skip(self) -> None:
        self.config = replace(self.config, discovery=replace(self.config.discovery,
                                                             max_bytes_per_repo=SIZE - 1))
        self.queue_preview()
        self.run_send()
        skipped = self.row()
        self.assertEqual(skipped["status"], "skipped")
        self.transient_preview_error()
        self.run_send()
        self.assertEqual(self.row(), skipped)


class SlugDriftScenarios(ScenarioCase):
    def drifted(self) -> CliResult:
        return CliResult(0, dict(preview(), slug="archive/someone/else"), "")

    def test_slug_drift_is_never_saved_and_retry_re_previews_before_download(self) -> None:
        self.queue_preview(result=self.drifted())
        self.run_send()
        row = self.row()
        self.assertEqual((row["stage"], row["status"]), ("discovered", "failed"))
        self.assertFalse(any(e.kind == "hf_preview" for e in self.events()))
        self.assertFalse(any("--download" in args for args in self.args()))
        # Retry re-arms the discovery, not a saved plan: the pinned preview runs again.
        self.assertIn("re-armed 1", self.invoke("retry", REPO).stdout)
        self.queue_preview(pinned=True, result=self.drifted())
        self.invoke("run", "--send", "--limit", "0")
        self.assertEqual((self.row()["stage"], self.row()["status"]), ("discovered", "failed"))
        self.assertFalse(any("--download" in args for args in self.args()))
        self.assertFalse(self.root().exists())
        # Once the CLI agrees on the slug the revision completes on that slug.
        self.assertIn("re-armed 1", self.invoke("retry", REPO).stdout)
        self.queue_preview(pinned=True)
        self.queue_download()
        self.queue_torrent()
        self.queue_filecoin()
        self.queue_pin()
        self.queue_registry()
        self.assert_done(self.invoke("run", "--send", "--limit", "0"))
        creates = self.args("repo", "create")
        self.assertEqual(creates[0][creates[0].index("--slug") + 1], "archive/" + REPO)


class DownloadOutcomeScenarios(ScenarioCase):
    def test_hash_mismatch_is_terminal_releases_bytes_and_is_never_retried(self) -> None:
        self.queue_preview()
        self.queue_download(result=CliResult(1, None, HASH_REFUSAL))
        result = self.run_send()
        self.assertEqual(result.json()["refused"], 1)
        row = self.row()
        self.assertEqual((row["stage"], row["status"]), ("previewed", "refused"))
        self.assertIn("hash", str(row["last_error"]))
        self.assertEqual(self.budget(Budget.BYTES)["reserved"], "0")
        self.assertEqual(self.invoke("retry", REPO).stdout.strip(), "re-armed 0 row(s) for " + REPO)
        self.queue_preview()
        self.run_send()
        self.assertEqual(self.row()["status"], "refused")
        self.assertEqual(len([a for a in self.args() if "--download" in a]), 1)
        self.assertEqual(self.args("torrent"), [])

    def test_reduced_repo_limit_after_preview_skips_without_downloading(self) -> None:
        self.queue_preview()
        self.assertEqual(self.invoke("run", "--only", REPO).json()["planned"], 1)
        self.config = replace(self.config, discovery=replace(self.config.discovery,
                                                             max_bytes_per_repo=SIZE - 1))
        result = self.invoke("run", "--send", "--limit", "0")
        self.assertEqual(result.code, 0)
        self.assertEqual(self.row()["status"], "skipped")
        self.assertFalse(any("--download" in args for args in self.args()))
        self.assertEqual(self.budget(Budget.BYTES)["reserved"], "0")

    def test_reduced_daily_bytes_stop_then_progress_with_bounded_max_bytes(self) -> None:
        self.queue_preview()
        self.invoke("run", "--only", REPO)
        self.set_budget(Budget.BYTES.value, SIZE - 1)
        stopped = self.invoke("run", "--send", "--limit", "0")
        self.assert_budget_stop(stopped, Budget.BYTES.value, Stage.PREVIEWED)
        self.assertFalse(any("--download" in args for args in self.args()))
        self.set_budget(Budget.BYTES.value, 10**9)
        self.queue_download()
        self.queue_torrent()
        self.queue_filecoin()
        self.queue_pin()
        self.queue_registry()
        self.assert_done(self.invoke("run", "--send", "--limit", "0"))
        download = next(args for args in self.args() if "--download" in args)
        # Pinned to the SHA and bounded by the preview, not only by the config cap.
        self.assertEqual(download[2], REPO + "@" + A)
        self.assertEqual(download[download.index("--max-bytes") + 1], str(SIZE))


class ResumeAdmissionScenarios(ScenarioCase):
    def crash_during_download(self) -> None:
        self.queue_preview()
        self.queue_download(result=Crash("killed mid-download"))
        with self.assertRaises(Crash):
            self.run_send()
        # The byte hold survives the crash and the reopened database.
        self.assertEqual(self.budget(Budget.BYTES)["reserved"], str(SIZE))

    def finish(self) -> None:
        self.queue_download()
        self.queue_torrent()
        self.queue_filecoin()
        self.queue_pin()
        self.queue_registry()

    def test_partial_restart_credits_kept_payload_but_not_stale_temporaries(self) -> None:
        self.crash_during_download()
        files = self.root() / "files"
        files.mkdir(parents=True, exist_ok=True)
        (files / "weights.safetensors.incomplete").write_bytes(b"p" * 200)
        # 200 bytes on disk + 256 planned > 300; crediting the temporary would admit it.
        self.set_budget(Budget.DISK.value, 300)
        stopped = self.invoke("run", "--send", "--limit", "0")
        self.assert_budget_stop(stopped, Budget.DISK.value, Stage.PREVIEWED)
        self.assertEqual(self.budget(Budget.BYTES)["reserved"], str(SIZE))
        self.assertEqual(len([a for a in self.args() if "--download" in a]), 1)
        # A kept payload file is reused: 100 on disk + 156 still to fetch fits 300.
        (files / "weights.safetensors.incomplete").unlink()
        (files / "weights.safetensors").write_bytes(b"x" * 100)
        self.finish()
        self.assert_done(self.invoke("run", "--send", "--limit", "0"))
        self.assertEqual(self.budget(Budget.BYTES)["reserved"], "0")
        self.assertEqual(self.budget(Budget.BYTES)["spent"], str(SIZE))
        self.assertFalse(self.root().exists())  # seeding off: cleaned after verification

    def test_unrelated_oversized_file_is_not_credited(self) -> None:
        self.crash_during_download()
        files = self.root() / "files"
        files.mkdir(parents=True, exist_ok=True)
        (files / "unrelated.bin").write_bytes(b"u" * (SIZE + 1))
        self.set_budget(Budget.DISK.value, 2 * SIZE)
        stopped = self.invoke("run", "--send", "--limit", "0")
        self.assert_budget_stop(stopped, Budget.DISK.value, Stage.PREVIEWED)

    def test_disk_already_full_at_resume_stops_before_torrent_writes(self) -> None:
        self.script()
        self.crash_at = Stage.DOWNLOADED
        with self.assertRaises(Crash):
            self.run_send()
        self.assertEqual(self.row()["stage"], "downloaded")
        self.set_budget(Budget.DISK.value, SIZE)  # payload + manifest already exceed it
        stopped = self.invoke("run", "--send", "--limit", "0")
        self.assert_budget_stop(stopped, Budget.DISK.value, Stage.DOWNLOADED)
        self.assertEqual(self.args("torrent"), [])
        self.set_budget(Budget.DISK.value, 10**9)
        self.assert_done(self.invoke("run", "--send", "--limit", "0"))
        self.assertEqual(len(self.args("torrent")), 1)
