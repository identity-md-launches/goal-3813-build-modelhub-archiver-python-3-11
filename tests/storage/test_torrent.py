import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from modelhub_archiver.core.errors import ArchiverError
from modelhub_archiver.core.model import Stage
from modelhub_archiver.storage import TorrentStep

from .support import DIGEST, StorageCase


class TorrentTests(StorageCase):
    def setUp(self):
        super().setUp()
        self.step = TorrentStep(self.config, self.store, self.cli, lambda row: self.root)
        self.directory = self.root / "torrents"
        self.directory.mkdir()
        self.path = self.directory / "main.torrent"
        self.path.write_bytes(b"torrent data")
        self.manifest = self.root / "torrent.json"
        self.manifest.write_bytes(b"{}")
        self.info = "b" * 40
        self.item = dict(id="main", infoHash=self.info, name="model", multiFile=True,
                         pieceLength=16, pieces=2, sizeBytes=17, magnet="magnet:?xt=example",
                         torrent=str(self.path))
        self.body = dict(ok=True, manifest=str(self.root / "manifest.json"),
                         torrents=[self.item], writtenManifest=str(self.manifest),
                         writtenManifestSha256=DIGEST)

    def test_trackers_and_atomic_install(self):
        self.queue(self.body)
        target = self.watch / f"{self.info}.torrent"
        self.watch.mkdir()
        target.write_bytes(b"old")
        rename = Path.replace
        calls = []

        def observe(temp, final):
            self.assertEqual(temp.parent, self.watch)
            self.assertNotEqual(temp.suffix, ".torrent")
            self.assertEqual(final, target)
            self.assertEqual(final.read_bytes(), b"old")
            self.assertEqual(temp.read_bytes(), self.path.read_bytes())
            calls.append(final)
            return rename(temp, final)

        with patch.object(Path, "replace", observe):
            row = self.step.run(self.row, True)
        self.assertEqual(calls, [target])
        self.assertEqual((row.stage, row.info_hash), (Stage.TORRENT, self.info))
        self.assertEqual(json.loads(self.events()[-1].detail)["manifest"], str(self.manifest))
        self.assertEqual(target.read_bytes(), self.path.read_bytes())
        self.assertEqual(self.args(), [(
            "torrent", "create", str(self.root / "manifest.json"), str(self.root / "files"),
            "--out-dir", str(self.directory), "--tracker", "udp://tracker.example",
            "--tracker", "https://two.example", "--write-manifest", str(self.manifest),
        )])
        self.assertEqual(self.step.run(self.row, True), row)
        self.assertEqual(len(self.args()), 1)

    def test_crash_after_copy_repeats_without_duplicate_files(self):
        self.queue(self.body)
        self.queue(self.body)
        with patch.object(self.store, "advance", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.step.run(self.row, True)
        self.step.store = self.reopen()
        self.assertEqual(self.step.run(self.row, True).stage, Stage.TORRENT)
        self.assertEqual(len(list(self.watch.iterdir())), 1)

    def test_failed_rename_removes_temporary(self):
        self.queue(self.body)
        with patch.object(Path, "replace", side_effect=OSError), self.assertRaises(OSError):
            self.step.run(self.row, True)
        self.assertEqual(list(self.watch.iterdir()), [])
        self.assertEqual(self.store.get(self.row.repo, self.row.hf_commit), self.row)

    def test_all_builds_reach_watch_folder(self):
        other = self.directory / "other.torrent"
        other.write_bytes(b"more")
        self.body["torrents"].append(dict(self.item, id="other", infoHash="c" * 40,
                                          torrent=str(other)))
        self.queue(self.body)
        self.step.run(self.row, True)
        self.assertEqual({p.read_bytes() for p in self.watch.iterdir()}, {b"torrent data", b"more"})
        self.assertEqual(len(json.loads(self.events()[-1].detail)["torrents"]), 2)

    def test_plan_and_disabled_seeding(self):
        self.assertEqual(self.step.run(self.row), self.row)
        self.assertFalse(self.args())
        self.step.config = replace(self.config, seeding=replace(self.config.seeding, enabled=False))
        self.queue(self.body)
        self.assertEqual(self.step.run(self.row, True).stage, Stage.TORRENT)
        self.assertFalse(self.watch.exists())

    def test_invalid_manifest_or_empty_set(self):
        for bad in (dict(self.body, torrents=[]), dict(self.body, writtenManifestSha256="wrong")):
            self.queue(bad)
            with self.assertRaises(ArchiverError):
                self.step.run(self.row, True)
        self.assertFalse(self.watch.exists())

    def test_data_dir_reached_through_symlink_is_accepted(self):
        # The CLI reports resolved or unresolved paths; macOS temp and data folders
        # sit behind /var -> /private/var. Both sides are compared resolved.
        alias = self.dir / "alias"
        alias.symlink_to(self.dir, target_is_directory=True)
        self.step.root_of = lambda row: alias / "revision"
        self.queue(self.body)
        row = self.step.run(self.row, True)
        self.assertEqual((row.stage, row.info_hash), (Stage.TORRENT, self.info))
        self.assertTrue((self.watch / f"{self.info}.torrent").is_file())

    def test_torrent_outside_output_folder_is_refused(self):
        stray = self.dir / "stray.torrent"
        stray.write_bytes(b"x")
        self.queue(dict(self.body, torrents=[dict(self.item, torrent=str(stray))]))
        with self.assertRaises(ArchiverError):
            self.step.run(self.row, True)
        self.assertEqual(self.store.get(self.row.repo, self.row.hf_commit), self.row)
