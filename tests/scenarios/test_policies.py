"""Denylist/takedown, CID verification, revision lineage and licence rules."""

from dataclasses import replace

from modelhub_archiver.core.model import Stage
from modelhub_archiver.core.ports import CliResult, Revision
from modelhub_archiver.state import Budget

from .support import (
    A, B, CID, HEAD1, HEAD2, NEXT_TX, OTHER, OTHER_CID, REPO, REPO_ID, SIZE,
    Crash, ScenarioCase,
)


class DenylistAndTakedownScenarios(ScenarioCase):
    def test_denied_repo_is_never_previewed_or_downloaded_and_next_model_runs(self) -> None:
        self.config.paths.denylist.write_text("# operator exclusions\nScEnArIo/MoDeL\n", encoding="utf-8")
        self.queue_listing(REPO, OTHER)
        self.script(OTHER)
        result = self.invoke("run", "--send")
        self.assert_done(result)
        self.assertEqual(result.json()["skipped"], 1)
        self.assertEqual([args[2] for args in self.args("hf", "import")], [OTHER, OTHER + "@" + A])
        self.assertFalse(self.root().exists())
        self.assertEqual(self.report()["totals"]["revisions"], 1)

    def test_denylist_changed_between_runs_stops_an_already_previewed_row(self) -> None:
        self.queue_preview()
        self.assertEqual(self.invoke("run", "--only", REPO).json()["planned"], 1)
        before = list(self.args())
        self.config.paths.denylist.write_text(REPO + "\n", encoding="utf-8")
        result = self.invoke("run", "--send", "--limit", "0")
        self.assertEqual(result.code, 0)
        self.assertEqual(result.json()["skipped"], 1)
        self.assertEqual(self.row()["status"], "denied")
        self.assertEqual(self.args(), before)
        retry = self.invoke("retry", REPO)
        self.assertEqual(retry.code, 2)
        self.assertIn("denied", retry.stderr)

    def test_takedown_survives_restart_and_prevents_a_new_revision_or_retry(self) -> None:
        self.script()
        self.assert_done(self.run_send())
        before = list(self.args())
        taken = self.invoke("takedown", "Scenario/Model")
        self.assertEqual(taken.code, 0)
        self.assertIn("takedown recorded", taken.stdout)
        # A newly advertised revision is refused even when explicitly pinned.
        result = self.run_send(REPO + "@" + B)
        self.assertEqual(result.code, 0)
        self.assertEqual(result.json()["skipped"], 1)
        self.assertEqual(self.args(), before)
        self.assertFalse(self.root(commit=B).exists())
        self.assertEqual(self.report()["totals"]["revisions"], 1)
        retry = self.invoke("retry", REPO)
        self.assertEqual(retry.code, 2)
        self.assertIn("tombstoned", retry.stderr)

    def test_takedown_before_registry_prevents_publication_of_an_active_revision(self) -> None:
        self.script(registry=False)
        self.crash_at = Stage.PINNED
        with self.assertRaises(Crash):
            self.run_send()
        self.assertEqual(self.invoke("takedown", REPO).code, 0)
        before = list(self.args())
        self.assertEqual(self.invoke("run", "--send", "--limit", "0").code, 0)
        self.assertEqual(self.row()["status"], "denied")
        self.assertEqual(self.args(), before)
        self.assertEqual(self.chain.calls, [])


class PinCidVerificationScenarios(ScenarioCase):
    def mismatch(self, provider: str) -> None:
        self.config = replace(self.config, pin=replace(self.config.pin, provider=provider))
        self.script(returned=OTHER_CID, registry=False)
        result = self.run_send()
        self.assertEqual(result.code, 0)
        self.assertEqual(result.json()["blocked"], 1)
        row = self.row()
        self.assertEqual((row["stage"], row["status"]), ("filecoin", "blocked"))
        self.assertIn("CLI built", str(row["last_error"]))
        self.assertIsNone(row["bundle_cid"])
        self.assertEqual(self.chain.calls, [])
        self.assertEqual(self.args("repo", "create"), [])
        self.assertEqual(self.args("commit", "push"), [])
        # The mismatch is durable; the next normal run must not publish again.
        before, published = list(self.args()), list(self.publisher.calls)
        self.assertEqual(self.invoke("run", "--send", "--limit", "0").code, 0)
        self.assertEqual(self.args(), before)
        self.assertEqual(self.publisher.calls, published)

    def test_kubo_cid_mismatch_blocks_without_any_registry_read_or_write(self) -> None:
        self.mismatch("kubo")

    def test_pinata_cid_mismatch_blocks_without_any_registry_read_or_write(self) -> None:
        self.mismatch("pinata")
        self.assertEqual(len(self.publisher.calls), 1)
        self.assertFalse(any("--send" in args for args in self.args("pin")))

    def test_matching_pinata_cid_allows_registry_publication(self) -> None:
        self.config = replace(self.config, pin=replace(self.config.pin, provider="pinata"))
        self.script()
        self.assert_done(self.run_send())
        self.assertEqual(self.row()["bundle_cid"], CID)
        self.assertEqual(len(self.publisher.calls), 1)
        self.assertEqual(len(self.args("commit", "push")), 1)


class RevisionLineageScenarios(ScenarioCase):
    def test_new_hf_commit_is_a_new_row_and_registry_commit_parented_to_old_head(self) -> None:
        self.script()
        self.assert_done(self.run_send("Scenario/Model"))
        original = self.row()
        self.script(commit=B, existing=True, parent=HEAD1, head=HEAD2, tx=NEXT_TX, cid=OTHER_CID)
        self.assert_done(self.run_send())
        current = self.row(commit=B)
        self.assertEqual(current["commit_push_tx"], NEXT_TX)
        self.assertEqual(current["bundle_cid"], OTHER_CID)
        self.assertEqual(current["status"], "done")
        self.assertIsNone(current["repo_create_tx"])
        self.assertEqual(self.row(), original)
        self.assertEqual(self.report()["totals"]["revisions"], 2)
        self.assertEqual(len(self.args("repo", "create")), 1)
        creates = self.args("repo", "create")[0]
        self.assertEqual(creates[creates.index("--slug") + 1], "archive/" + REPO)
        self.assertEqual(creates[creates.index("--relation") + 1], "BASE")
        pushes = self.args("commit", "push")
        self.assertEqual(len(pushes), 2)
        self.assertEqual(pushes[1][pushes[1].index("--parent-hash") + 1], HEAD1)
        self.assertEqual(pushes[1][pushes[1].index("--repo-id") + 1], REPO_ID)
        self.assertEqual(pushes[1][pushes[1].index("--manifest-cid") + 1], OTHER_CID)
        downloads = [args[2] for args in self.args("hf", "import") if "--download" in args]
        self.assertEqual(downloads, [REPO + "@" + A, REPO + "@" + B])

    def test_unchanged_hf_commit_is_skipped_without_another_download_or_send(self) -> None:
        self.script()
        self.assert_done(self.run_send())
        original = self.row()
        before, chain_before = list(self.args()), list(self.chain.calls)
        self.queue_preview()
        result = self.run_send()
        self.assertEqual(result.code, 0)
        self.assertEqual(result.json()["skipped"], 1)
        self.assertEqual(result.json()["advanced"], 0)
        self.assertEqual(self.args()[len(before):], [("hf", "import", REPO)])
        self.assertEqual(self.chain.calls, chain_before)
        self.assertEqual(self.row(), original)
        self.assertEqual(self.report()["totals"]["revisions"], 1)


class LicenceRefusalScenarios(ScenarioCase):
    refusal = "error: licence 'other:restricted' is not in the allowlist; read its terms and pass --allow-license other if it allows redistribution"

    def test_preview_licence_refusal_is_logged_skipped_and_never_overridden(self) -> None:
        self.queue_listing(REPO, OTHER)
        self.queue_preview(result=CliResult(1, None, self.refusal))
        self.hub.queue("revision", Revision(A, SIZE), REPO)
        self.script(OTHER)
        result = self.invoke("run", "--send")
        self.assert_done(result)
        self.assertEqual(result.json()["refused"], 1)
        refused = self.row()
        self.assertEqual(refused["status"], "refused")
        self.assertIn("allowlist", str(refused["last_error"]))
        self.assertTrue(any("allowlist" in event.detail for event in self.events()))
        self.assertIn("refused", result.stderr)
        self.assertFalse(any("--allow-license" in args for args in self.args()))
        self.assertFalse(any(args[2].startswith(REPO + "@") for args in self.args("hf", "import")))
        self.assertEqual(self.invoke("retry", REPO).stdout.strip(), "re-armed 0 row(s) for " + REPO)
        before = list(self.args())
        self.assertEqual(self.run_send(REPO + "@" + A).json()["refused"], 1)
        self.assertEqual(self.args(), before)

    def test_download_licence_refusal_releases_bytes_and_leaves_other_models_eligible(self) -> None:
        self.queue_preview()
        self.queue_download(result=CliResult(1, None, self.refusal))
        self.script(OTHER)
        result = self.run_send(REPO, OTHER)
        self.assert_done(result)
        self.assertEqual(result.json()["refused"], 1)
        self.assertEqual(self.row()["status"], "refused")
        self.assertEqual(self.row()["downloaded_bytes"], 0)
        self.assertEqual(self.budget(Budget.BYTES)["reserved"], "0")
        self.assertEqual(self.budget(Budget.BYTES)["spent"], str(SIZE))
        self.assertFalse(any("--allow-license" in args for args in self.args()))
