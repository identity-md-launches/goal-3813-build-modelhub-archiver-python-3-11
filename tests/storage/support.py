"""Tiny CLI transcripts backed by real temporary files and SQLite."""

import hashlib
from dataclasses import replace
from pathlib import Path

from modelhub_archiver.core.config import Calibration, load_config
from modelhub_archiver.core.model import Stage
from modelhub_archiver.core.ports import CliResult
from modelhub_archiver.testing.fakes import FakeCliRunner
from tests.state.helpers import StoreCase

DIGEST = hashlib.sha256(b"{}").hexdigest()


class StorageCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.root = self.dir / "revision"
        (self.root / "files").mkdir(parents=True)
        (self.root / "manifest.json").write_bytes(b"{}")
        self.watch = self.dir / "watch"
        config = load_config(Path(__file__).resolve().parents[2] / "config/archiver.example.toml")
        chain = Calibration("https://wallet.example", "https://read.example", "0x" + "ab" * 20)
        self.config = replace(
            config, paths=replace(config.paths, data_dir=self.dir, watch_dir=self.watch),
            chains=replace(config.chains, calibration=chain),
            filecoin=replace(config.filecoin, fund=True),
            seeding=replace(config.seeding, enabled=True),
            torrent=replace(config.torrent, trackers=("udp://tracker.example", "https://two.example")),
        )
        self.row = self.store.advance(
            self.store.upsert_discovered("org/model", "a" * 40, 17), Stage.DOWNLOADED,
            {"downloaded_bytes": 17},
        )
        self.cli = FakeCliRunner()

    def args(self):
        return [call.args[0] for call in self.cli.calls]

    def events(self):
        return self.store.events(self.row.repo, self.row.hf_commit)

    def queue(self, payload, code=0):
        self.cli.queue([], CliResult(code, payload, ""))
