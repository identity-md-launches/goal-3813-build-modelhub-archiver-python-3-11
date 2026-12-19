"""Check real Step wiring with fake CLI, chain, disk and pin providers."""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from modelhub_archiver.core.model import Row, Stage, Status
from modelhub_archiver.core.ports import CliResult, Revision
from modelhub_archiver.ingest import revision_dir
from modelhub_archiver.pipeline import build_engine_from
from modelhub_archiver.state import Budget

from .support import A, CID, REPO, PipelineCase, filecoin_plan, preview


class BuildTests(PipelineCase):
    def test_pinata_publishes_exact_cli_bundle_and_cleans_managed_files(self) -> None:
        self.config = replace(self.config, pin=replace(self.config.pin, provider="pinata"))
        self.reopen()
        self.script()
        self.publisher.queue("publish", CID)
        publish = self.publisher.publish

        def verify(path: Path) -> str:
            self.assertEqual(path.read_bytes(), b"{}")
            return publish(path)

        with patch.object(self.publisher, "publish", side_effect=verify):
            summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(len(self.publisher.calls), 1)
        path = self.publisher.calls[0].args[0]
        self.assertEqual(path.parent, self.config.paths.data_dir / REPO / A)  # type: ignore[union-attr]
        self.assertFalse(any(a[0] == "pin" and "--send" in a for a in self.args()))
        self.assertFalse(self.config.paths.data_dir.joinpath(REPO, A).exists())

    def test_pinata_missing_publisher_rejected_before_creating_database(self) -> None:
        config = replace(self.config, pin=replace(self.config.pin, provider="pinata"),
                         paths=replace(self.config.paths, database=self.base / "new" / "state.db"))
        with self.assertRaises(ValueError):
            build_engine_from(config, replace(self.ports, publisher=None))
        self.assertFalse(config.paths.database.exists())

    def test_cid_mismatch_does_not_stop_next_repository(self) -> None:
        self.script(returned_cid="bafkother", registry=False)
        self.script("other/model")
        summary = self.engine.run(True, only=[REPO, "other/model"])
        self.assertEqual((summary["done"], summary["blocked"]), (1, 1))
        self.assertEqual([r["outcome"] for r in summary["rows"]], ["blocked", "done"])
        creates = [a for a in self.args() if a[:2] == ("repo", "create")]
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0][creates[0].index("--slug") + 1], "archive/other/model")
        self.assertTrue(revision_dir(self.config.paths.data_dir, Row(REPO, A)).exists())

    def test_disk_cap_stops_before_download(self) -> None:
        self.config = replace(self.config, budgets=replace(self.config.budgets, disk_high_water_bytes=16))
        self.reopen()
        self.queue_preview()
        summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["stopped_by"], Budget.DISK.value)
        self.assertEqual(self.engine.store.get(REPO, A).status, Status.ACTIVE)  # type: ignore[union-attr]
        self.assertEqual(self.args(), [("hf", "import", REPO)])
        self.assertEqual(self.engine.ledger.open_reservations(), [])

    def test_gas_cap_stops_before_registry_send(self) -> None:
        self.config = replace(self.config, budgets=replace(self.config.budgets, eth_gas_per_day=999))
        self.reopen()
        self.script()
        summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["stopped_by"], Budget.GAS.value)
        row = self.engine.store.get(REPO, A)
        assert row is not None
        self.assertEqual((row.stage, row.status), (Stage.PINNED, Status.ACTIVE))
        self.assertFalse(any(a[:2] in (("repo", "create"), ("commit", "push")) for a in self.args()))
        self.assertTrue(revision_dir(self.config.paths.data_dir, row).exists())

    def test_usdfc_cap_stops_before_funding(self) -> None:
        self.config = replace(self.config, filecoin=replace(self.config.filecoin, fund=True),
                              budgets=replace(self.config.budgets, usdfc_per_month=499))
        self.reopen()
        self.script()
        root = revision_dir(self.config.paths.data_dir, Row(REPO, A))
        self.cli.queue(["filecoin", "upload", str(root / "torrent.json"), str(root / "files"),
                        "--network", "calibration", "--send"], CliResult(1, dict(
                            filecoin_plan(), ok=False, sent=False,
                            funding=dict(depositUSDFCBaseUnits="500", includesApproval=True)), ""))
        summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["stopped_by"], Budget.USDFC.value)
        self.assertEqual(self.engine.store.get(REPO, A).stage, Stage.TORRENT)  # type: ignore[union-attr]
        self.assertFalse(any("--fund" in a for a in self.args()))
        self.assertEqual(self.engine.ledger.status(Budget.USDFC).spent, 0)
        self.assertEqual(self.engine.ledger.open_reservations(), [])

    def test_preview_exception_is_attributed_logged_redacted_and_isolated(self) -> None:
        self.cli.queue(["hf", "import", REPO], OSError("https://rpc.example/secret eyJhbGci.payload.signature"))
        self.hub.queue("revision", Revision(A, 17), REPO)
        self.queue_preview("other/model")
        summary = self.engine.run(only=[REPO, "other/model"])
        self.assertEqual((summary["blocked"], summary["planned"]), (1, 1))
        row = self.engine.store.get(REPO, A)
        assert row is not None
        self.assertEqual(row.status, Status.FAILED)
        self.assertNotIn("https://", row.last_error or "")
        self.assertNotIn("eyJhbGci", json.dumps(summary))
        events = self.engine.store.events(REPO, A)
        self.assertEqual(events[-1].stage, "pipeline.previewed")

    def test_unattributable_preview_error_keeps_no_invented_revision(self) -> None:
        self.cli.queue(["hf", "import", REPO], RuntimeError("https://example/secret"))
        self.hub.queue("revision", RuntimeError("unavailable"), REPO)
        summary = self.engine.run(only=REPO)
        self.assertEqual(summary["blocked"], 1)
        self.assertIsNone(summary["rows"][0]["hf_commit"])
        self.assertEqual(self.engine.store.list_by_status(), [])
        self.assertEqual(self.engine.store.events(REPO)[-1].stage, "pipeline.previewed")

    def test_slug_mismatch_prevents_download(self) -> None:
        self.cli.queue(["hf", "import", REPO], CliResult(0, dict(preview(), slug="archive/wrong/model"), ""))
        summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(self.args(), [("hf", "import", REPO)])
        self.assertEqual(self.engine.store.get(REPO, A).status, Status.FAILED)  # type: ignore[union-attr]

    def test_long_stderr_keeps_final_cli_refusal_classification(self) -> None:
        self.cli.queue(["hf", "import", REPO], CliResult(1, None,
                       "progress\n" * 1000 + "error: licence other is not in the allowlist"))
        self.hub.queue("revision", Revision(A, 17), REPO)
        summary = self.engine.run(only=REPO)
        self.assertEqual(summary["refused"], 1)
        self.assertEqual(self.engine.store.get(REPO, A).status, Status.REFUSED)  # type: ignore[union-attr]
