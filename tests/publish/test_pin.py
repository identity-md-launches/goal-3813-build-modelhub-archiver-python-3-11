from __future__ import annotations

from pathlib import Path

from modelhub_archiver.core.model import Row, Stage, Status
from modelhub_archiver.core.ports import CliResult
from modelhub_archiver.publish import PinStep
from modelhub_archiver.publish.pin import KUBO, PINATA
from modelhub_archiver.testing.fakes import FakeBundlePublisher, FakeCliRunner

from .support import CID, PublishCase, fail, ok

BUILT = ok({"published": False, "manifestCID": CID, "provider": "dry-run"})


def kubo_reply(cid: str) -> CliResult:
    return ok({"published": True, "manifestCID": cid, "provider": "ipfs"})


class PinTests(PublishCase):
    def setUp(self) -> None:
        super().setUp()
        self.runner = FakeCliRunner()
        self.publisher = FakeBundlePublisher()
        self.manifest = self.dir / "dl" / "manifest.json"
        self.readme = self.dir / "dl" / "README.md"
        self.bundles = self.dir / "bundles"

    def step(self, provider: str = KUBO) -> PinStep:
        return PinStep(
            self.store, self.runner, provider=provider,
            manifest_of=lambda row: self.manifest, readme_of=lambda row: self.readme,
            bundle_dir=self.bundles, timeout=60,
            kubo_api_url="http://127.0.0.1:5001" if provider == KUBO else None,
            publisher=self.publisher if provider == PINATA else None,
        )

    def row(self) -> Row:
        return self.row_at(Stage.FILECOIN)

    def test_kubo_prefixed_cid_matches(self) -> None:
        self.runner.queue(("pin",), BUILT)
        self.runner.queue(("pin",), kubo_reply("ipfs://" + CID))
        out = self.step().run(self.row(), send=True)
        self.assertEqual((out.stage, out.status, out.bundle_cid),
                         (Stage.PINNED, Status.ACTIVE, CID))
        build_args = self.runner.calls[0].args[0]
        assert isinstance(build_args, tuple)
        self.assertIn("--bundle-out", build_args)
        self.assertIn(str(self.readme), build_args)
        ipfs_args = self.runner.calls[1].args[0]
        assert isinstance(ipfs_args, tuple)
        self.assertEqual(ipfs_args[-1], "--send")

    def test_kubo_mismatch_blocks(self) -> None:
        self.runner.queue(("pin",), BUILT)
        self.runner.queue(("pin",), kubo_reply("ipfs://other"))
        out = self.step().run(self.row(), send=True)
        self.assertEqual((out.stage, out.status), (Stage.FILECOIN, Status.BLOCKED))
        self.assertIsNone(out.bundle_cid)
        self.assertIn("other", out.last_error or "")

    def test_only_one_prefix_removed(self) -> None:
        self.runner.queue(("pin",), BUILT)
        self.runner.queue(("pin",), kubo_reply("ipfs://ipfs://" + CID))
        self.assertEqual(self.step().run(self.row(), send=True).status, Status.BLOCKED)

    def test_pinata_match_and_stale_bundle_removed(self) -> None:
        row = self.row()
        step = self.step(PINATA)
        stale = step.bundle_path(row)
        stale.parent.mkdir(parents=True)
        stale.write_text("left by a crash")
        self.runner.queue(("pin",), BUILT)
        self.publisher.queue("publish", CID, stale)
        out = step.run(row, send=True)
        self.assertEqual(out.stage, Stage.PINNED)
        self.assertFalse(stale.exists())  # removed before the (fake) CLI ran

    def test_pinata_mismatch_blocks(self) -> None:
        self.runner.queue(("pin",), BUILT)
        self.publisher.queue("publish", "bafkother")
        out = self.step(PINATA).run(self.row(), send=True)
        self.assertEqual(out.status, Status.BLOCKED)

    def test_dry_run_and_other_stages_untouched(self) -> None:
        row = self.row()
        self.assertEqual(self.step().run(row, send=False), row)
        pinned = self.store.advance(row, Stage.PINNED, {"bundle_cid": CID})
        self.assertEqual(self.step().run(pinned, send=True), pinned)
        self.assertEqual(self.runner.calls, [])

    def test_resume_after_cli_failure(self) -> None:
        from modelhub_archiver.modelhub.commands import CliFailure
        self.runner.queue(("pin",), fail("manifest missing"))
        row = self.row()
        with self.assertRaises(CliFailure):
            self.step().run(row, send=True)
        self.assertEqual(self.store.get(row.repo, row.hf_commit), row)
        self.runner.queue(("pin",), BUILT)
        self.runner.queue(("pin",), kubo_reply(CID))
        self.assertEqual(self.step().run(row, send=True).stage, Stage.PINNED)

    def test_bad_configuration(self) -> None:
        for provider, kubo in (("kubo", None), ("pinata", "http://x.y"), ("s3", "http://x.y")):
            with self.assertRaises(ValueError):
                PinStep(self.store, self.runner, provider=provider,
                        manifest_of=lambda r: Path("m"), readme_of=lambda r: None,
                        bundle_dir=self.bundles, timeout=1, kubo_api_url=kubo)

    def test_from_stage(self) -> None:
        self.assertEqual(self.step().from_stage, Stage.FILECOIN)
