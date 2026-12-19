"""Create verified torrent sources and atomically publish them to a watch directory."""

import hashlib
import json
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..core.config import Config
from ..core.errors import ArchiverError
from ..core.model import Row, Stage, Status
from ..core.ports import CliRunner
from ..modelhub.commands import torrent_create
from ..state import StateStore


def _verified(expected: Path, written: Path | None, digest: str | None) -> bool:
    try:
        return (
            # Compare resolved paths on both sides: temporary and data folders
            # are often reached through a symlink (macOS /var -> /private/var).
            written is not None and written.resolve() == expected.resolve()
            and not expected.is_symlink() and expected.is_file() and expected.stat().st_size > 0
            and hashlib.sha256(expected.read_bytes()).hexdigest() == digest
        )
    except OSError:
        return False


def _publish(source: Path, watch: Path, info_hash: str) -> None:
    # Build ids (often "main") collide across repos. A repeat installs the
    # same name, and a watcher only ever sees a complete .torrent.
    watch.mkdir(parents=True, exist_ok=True)
    target = watch / f"{info_hash}.torrent"
    output = NamedTemporaryFile(dir=watch, prefix=".incoming-", delete=False)
    temporary = Path(output.name)
    try:
        with output, source.open("rb") as stream:
            shutil.copyfileobj(stream, output)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


@dataclass
class TorrentStep:
    config: Config
    store: StateStore
    cli: CliRunner
    root_of: Callable[[Row], Path]

    from_stage = Stage.DOWNLOADED

    def manifest_of(self, row: Row) -> Path:
        return self.root_of(row) / "torrent.json"

    def run(self, row: Row, send: bool = False) -> Row:
        current = self.store.get(row.repo, row.hf_commit)
        if current is None:
            raise ArchiverError("torrent requires a stored download")
        if not send or current.stage != self.from_stage or current.status != Status.ACTIVE:
            return current
        row = current
        root = self.root_of(row)
        directory = root / "torrents"
        manifest = self.manifest_of(row)
        if directory.is_symlink() or manifest.is_symlink():
            raise ArchiverError("unsafe torrent output path")
        directory.mkdir(exist_ok=True)
        start = self.store.now()
        result = torrent_create(
            self.cli, root / "manifest.json", root / "files", out_dir=directory,
            trackers=self.config.torrent.trackers, write_manifest=manifest,
            timeout=self.config.cli.timeout_seconds,
        )
        if not result.torrents or not _verified(
            manifest, result.written_manifest, result.written_manifest_sha256
        ):
            raise ArchiverError("missing torrents or invalid torrent manifest")
        resolved = directory.resolve()
        for item in result.torrents:
            path = item.torrent
            if (path.resolve().parent != resolved or path.is_symlink()
                    or path.suffix != ".torrent" or not path.is_file() or not path.stat().st_size):
                raise ArchiverError("missing or unsafe torrent file")
        if self.config.seeding.enabled:
            for item in result.torrents:
                _publish(item.torrent, self.config.paths.watch_dir, item.info_hash)

        # Row has one primary hash. Keep every build in the event for reporting.
        detail = json.dumps({
            "manifest": str(manifest), "manifest_sha256": result.written_manifest_sha256,
            "torrents": [{"id": t.id, "infoHash": t.info_hash, "torrent": str(t.torrent)}
                         for t in result.torrents],
        })
        with self.store.transaction():
            updated = self.store.advance(row, Stage.TORRENT,
                                         {"info_hash": result.torrents[0].info_hash})
            self.store.log_event(row.repo, row.hf_commit, Stage.TORRENT, start,
                                 self.store.now(), "ok", detail, kind="torrent_create")
            return updated
