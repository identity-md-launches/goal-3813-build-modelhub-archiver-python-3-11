"""Plan safety, local retention and operator commands over the same SQLite DB."""

from dataclasses import replace
from typing import cast

from modelhub_archiver.core.config import Budgets
from modelhub_archiver.core.model import Stage
from modelhub_archiver.core.ports import CliResult
from modelhub_archiver.state import Budget

from .support import (
    A, CID, CREATE_COST, CREATE_TX, INFO, OTHER, OTHER_CID, PIECE, PUSH_COST, PUSH_TX,
    REPO, SIZE, TORRENT_BYTES, WEIGHTS, Crash, ScenarioCase,
)


class DefaultPlanModeScenarios(ScenarioCase):
    def test_default_run_plans_with_no_download_send_publish_or_wallet_configuration(self) -> None:
        self.config = replace(
            self.config, budgets=Budgets(0, 0, 0, 0),
            chains=replace(self.config.chains,
                           calibration=replace(self.config.chains.calibration, wallet_rpc_url="REPLACE-wallet"),
                           sepolia=replace(self.config.chains.sepolia, wallet_rpc_url="REPLACE-wallet")),
        )
        self.queue_listing(REPO, OTHER)
        self.queue_preview()
        self.queue_preview(OTHER)
        result = self.invoke("run")
        self.assertEqual(result.code, 0)
        summary = result.json()
        self.assertEqual((summary["planned"], summary["advanced"], summary["done"]), (2, 0, 0))
        self.assertIsNone(summary["stopped_by"])
        self.assertEqual(self.args(), [("hf", "import", REPO), ("hf", "import", OTHER)])
        self.assertEqual(self.chain.calls, [])
        self.assertEqual(self.publisher.calls, [])
        self.assertEqual(self.disk.calls, [])
        self.assertFalse(self.config.paths.data_dir.exists())
        self.assertFalse(self.config.paths.watch_dir.exists())
        for row in cast(list[dict[str, object]], self.report()["rows"]):
            self.assertEqual((row["stage"], row["status"]), ("previewed", "active"))
            self.assertEqual((row["downloaded_bytes"], row["uploaded_bytes"], row["gas_wei"]), (0, 0, 0))

    def test_plan_of_partially_archived_row_preserves_files_and_spends_nothing(self) -> None:
        self.script()
        self.crash_at = Stage.FILECOIN
        with self.assertRaises(Crash):
            self.run_send()
        before = list(self.args())
        budgets = self.report()["budgets"]
        result = self.invoke("run", "--limit", "0")
        self.assertEqual(result.code, 0)
        self.assertEqual(result.json()["planned"], 1)
        self.assertEqual(self.args(), before)
        self.assertEqual(self.chain.calls, [])
        self.assertEqual(self.publisher.calls, [])
        self.assertEqual(self.report()["budgets"], budgets)
        self.assertTrue((self.root() / "files" / "weights.safetensors").exists())


class LocalFileRetentionScenarios(ScenarioCase):
    def test_seeding_retains_files_and_copies_torrent_into_watch_directory(self) -> None:
        self.config = replace(self.config, seeding=replace(self.config.seeding, enabled=True))
        self.script()
        self.assert_done(self.run_send())
        self.assertEqual((self.root() / "files" / "weights.safetensors").read_bytes(), WEIGHTS)
        self.assertEqual((self.root() / "torrents" / "main.torrent").read_bytes(), TORRENT_BYTES)
        watched = self.config.paths.watch_dir / (INFO + ".torrent")
        self.assertEqual(watched.read_bytes(), TORRENT_BYTES)
        self.assertEqual(list(self.config.paths.watch_dir.iterdir()), [watched])
        self.queue_preview()
        self.assertEqual(self.run_send().json()["skipped"], 1)
        self.assertTrue((self.root() / "files" / "weights.safetensors").exists())

    def test_without_seeding_verified_success_deletes_only_that_revision(self) -> None:
        unrelated = self.config.paths.data_dir / "unrelated" / "keep.txt"
        unrelated.parent.mkdir(parents=True)
        unrelated.write_text("keep", encoding="utf-8")
        self.script()
        self.crash_at = Stage.REGISTERED
        with self.assertRaises(Crash):
            self.run_send()
        self.assertEqual(self.row()["bundle_cid"], CID)
        self.assertEqual(self.row()["commit_push_tx"], PUSH_TX)
        self.assertTrue((self.root() / "files" / "weights.safetensors").is_file())
        self.assert_done(self.invoke("run", "--send", "--limit", "0"))
        self.assertFalse(self.root().exists())
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "keep")
        self.assertFalse(self.config.paths.watch_dir.exists())
        self.assertTrue(self.config.paths.database.exists())
        self.assertTrue(self.config.paths.denylist.exists())

    def test_unverified_pin_keeps_local_files_even_with_seeding_off(self) -> None:
        self.script(returned=OTHER_CID, registry=False)
        self.assertEqual(self.run_send().json()["blocked"], 1)
        self.assertEqual(self.row()["status"], "blocked")
        self.assertEqual((self.root() / "files" / "weights.safetensors").read_bytes(), WEIGHTS)
        self.assertEqual(self.chain.calls, [])

    def test_incomplete_upload_keeps_files_and_never_pins_or_registers(self) -> None:
        self.queue_preview()
        self.queue_download()
        self.queue_torrent()
        self.queue_filecoin(complete=False)
        result = self.run_send()
        self.assertEqual(result.code, 0)
        self.assertEqual(result.json()["blocked"], 1)
        self.assertIn("incomplete", str(self.row()["last_error"]))
        self.assertTrue((self.root() / "files" / "weights.safetensors").is_file())
        self.assertEqual(self.args("pin"), [])
        self.assertEqual(self.chain.calls, [])


class StatusRetryReportScenarios(ScenarioCase):
    def test_commands_share_state_and_retry_resumes_from_failed_stage(self) -> None:
        self.queue_preview()
        self.queue_download()
        self.queue_torrent(result=CliResult(1, None, "error: could not write torrent file"))
        first = self.run_send()
        self.assertEqual(first.code, 0)
        self.assertEqual(first.json()["blocked"], 1)
        status = self.invoke("status")
        self.assertEqual(status.code, 0)
        self.assertIn(REPO + "\t" + A + "\tdownloaded\tfailed", status.stdout)
        failed = self.row()
        self.assertEqual(failed["downloaded_bytes"], SIZE)
        self.assertIn("could not write torrent", str(failed["last_error"]))
        self.assertEqual(self.invoke("retry", REPO).stdout.strip(), "re-armed 1 row(s) for " + REPO)
        active = self.row()
        self.assertEqual((active["stage"], active["status"], active["last_error"]), ("downloaded", "active", None))
        self.assertEqual(active["downloaded_bytes"], SIZE)
        self.assertTrue(any("could not write torrent" in event.detail for event in self.events()))
        self.queue_torrent()
        self.queue_filecoin()
        self.queue_pin()
        self.queue_registry()
        self.assert_done(self.invoke("run", "--send", "--limit", "0"))
        final_status = self.invoke("status")
        self.assertIn(REPO + "\t" + A + "\tregistered\tdone", final_status.stdout)
        report = self.report()
        self.assertEqual(report["totals"], dict(revisions=1, by_status={"done": 1}, size_bytes=SIZE,
                                              downloaded_bytes=SIZE, uploaded_bytes=SIZE,
                                              usdfc_spent=0, gas_wei=CREATE_COST + PUSH_COST))
        row = self.row()
        self.assertEqual((row["info_hash"], row["piece_cids"], row["bundle_cid"]), (INFO, [PIECE], CID))
        self.assertEqual((row["repo_create_tx"], row["commit_push_tx"]), (CREATE_TX, PUSH_TX))
        for name in ("generated_at",):
            self.assertTrue(str(report[name]).endswith("+00:00"))
        for name in ("discovered_at", "updated_at"):
            self.assertTrue(str(row[name]).endswith("+00:00"))
        self.assertIsInstance(row["seq"], int)
        self.assertEqual(set(cast(dict[str, object], report["budgets"])), {budget.value for budget in Budget})
        self.assertEqual(sum("--download" in args for args in self.args()), 1)
        self.assertEqual(len(self.args("torrent", "create")), 2)
        self.assertGreater(self.engines_built, 5)

    def test_status_and_report_are_read_only_and_retry_of_done_is_a_noop(self) -> None:
        self.script()
        self.assert_done(self.run_send())
        before, chain_before, hub_before = list(self.args()), list(self.chain.calls), list(self.hub.calls)
        original = self.row()
        self.assertEqual(self.invoke("status").code, 0)
        self.assertEqual(self.invoke("retry", REPO).stdout.strip(), "re-armed 0 row(s) for " + REPO)
        self.assertEqual(self.row(), original)
        self.assertEqual(self.args(), before)
        self.assertEqual(self.chain.calls, chain_before)
        self.assertEqual(self.hub.calls, hub_before)
