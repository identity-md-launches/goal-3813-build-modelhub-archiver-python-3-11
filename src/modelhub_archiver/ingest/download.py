"""Pinned HF imports and crash-safe daily byte accounting."""

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from ..core.config import Config
from ..core.errors import ArchiverError, CliRefusal
from ..core.model import Row, Stage, Status
from ..core.ports import CliRunner, Denylist
from ..modelhub.commands import hf_import_download
from ..state import Budget, BudgetLedger, StateStore
from .discover import _denial, _download_ref, check_preview, preview_for


def revision_dir(data_dir: Path, row: Row) -> Path:
    """Directory containing files/ and its sibling manifest.json."""
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", row.repo) or not re.fullmatch(
        "[0-9a-f]{40}", row.hf_commit
    ):
        raise ValueError("invalid revision path")
    base = data_dir.resolve()
    path = base / row.repo / row.hf_commit
    for part in (path / "files", path / "manifest.json"):
        if part.resolve() != part or not part.is_relative_to(base):
            raise ArchiverError("unsafe revision path")
    return path


_PARTIAL_SUFFIXES = (".part", ".partial", ".incomplete", ".tmp", ".download", ".lock")


def reusable_bytes(files: Path, size_bytes: int) -> int:
    """Bytes under files/ that a resumed CLI download may verify and keep.

    Only regular, non-hidden files that are not in-progress temporaries count, a
    file larger than the selected size cannot be payload, and the credit never
    exceeds the selected size. Symlinks and the directory itself being a link
    count as nothing. The CLI still verifies every kept file by hash.
    """
    if size_bytes <= 0 or files.is_symlink() or not files.is_dir():
        return 0
    total = 0
    for dirpath, dirnames, filenames in os.walk(files):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            if name.startswith(".") or name.endswith(_PARTIAL_SUFFIXES):
                continue
            try:
                info = os.lstat(os.path.join(dirpath, name))
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_size <= size_bytes:
                total += info.st_size
    return min(total, size_bytes)


@dataclass
class DownloadStep:
    """Use the same StateStore for the ledger and stage transitions."""

    config: Config
    store: StateStore
    cli: CliRunner
    denylist: Denylist
    ledger: BudgetLedger

    @property
    def from_stage(self) -> Stage:
        return Stage.PREVIEWED

    def run(self, row: Row, send: bool = False) -> Row:
        if self.ledger.store is not self.store:
            raise ValueError("download ledger must share the state transaction")
        current = self.store.get(row.repo, row.hf_commit)
        if current is None:
            raise ArchiverError("download requires a stored preview")
        if not send or current.stage != self.from_stage or current.status != Status.ACTIVE:
            return current
        row = current
        ref = _download_ref(row)
        held = self.ledger.get(ref)
        # Only an open hold is this revision's in-flight reservation.
        pending = held if held is not None and held.state == "open" else None
        reason = _denial(self.store, self.denylist, row.repo)
        limit = self.config.discovery.max_bytes_per_repo
        if reason or row.size_bytes > limit:
            with self.store.transaction():
                if pending:
                    self.ledger.release(ref)
                if reason:
                    return self.store.mark_denied(row, reason)
                return self.store.mark_skipped(row, "preview exceeds max_bytes_per_repo")

        # Every download, including retry and resume, needs the persisted preview of
        # exactly this repo, SHA, CLI slug and selected size.
        plan = check_preview(row, preview_for(self.store, row))
        if row.size_bytes <= 0:
            raise ArchiverError("persisted preview selects no bytes")
        # --max-bytes never exceeds the reserved preview size or today's config.
        max_bytes = min(limit, row.size_bytes)
        data = self.config.paths.data_dir
        root = revision_dir(data, row)
        files, manifest = root / "files", root / "manifest.json"
        # On restart the CLI verifies and keeps matching files. Only an open hold for
        # this same preview makes local files candidates for reuse; see reusable_bytes.
        stale = pending is None or pending.amount != row.size_bytes
        reuse = 0 if stale else reusable_bytes(files, row.size_bytes)
        self.ledger.check_disk(data, row.size_bytes - reuse)
        start = self.store.now()
        with self.store.transaction():
            self.ledger.reserve(Budget.BYTES, row.size_bytes, ref)
            root.mkdir(parents=True, exist_ok=True)
        try:
            result = hf_import_download(
                self.cli, row.repo, row.hf_commit, out_dir=files, manifest_out=manifest,
                timeout=self.config.cli.timeout_seconds, max_bytes=max_bytes,
            )
        except CliRefusal as exc:
            # Licence and HF hash refusals are terminal; they are never overridden.
            with self.store.transaction():
                self.ledger.release(ref)
                return self.store.mark_refused(row, exc.reason)
        # Drift is rejected before torrent creation. The byte hold stays open: the
        # bytes may be on disk, and a retry reuses the same reservation.
        if result.commit != row.hf_commit:
            raise ArchiverError("CLI returned a different commit than the pinned revision")
        if (result.repo.casefold() != row.repo.casefold() or result.out_dir.resolve() != files
                or result.manifest.resolve() != manifest):
            raise ArchiverError("CLI returned a different repository or download path")
        if result.slug != plan.slug or result.total_bytes != plan.total_bytes:
            raise ArchiverError("CLI download differs from the persisted preview")
        reason = _denial(self.store, self.denylist, row.repo)
        if reason:
            with self.store.transaction():
                self.ledger.settle(ref, result.total_bytes)
                return self.store.mark_denied(row, reason)
        # hf_import_download also checks the returned commit against the pin.
        with self.store.transaction():
            self.ledger.settle(ref, result.total_bytes)
            updated = self.store.advance(row, Stage.DOWNLOADED,
                                         {"downloaded_bytes": result.total_bytes})
            self.store.log_event(row.repo, row.hf_commit, Stage.DOWNLOADED, start,
                                 self.store.now(), "ok", json.dumps({
                                     "manifest": str(manifest), "out_dir": str(files),
                                     "manifest_sha256": result.manifest_sha256,
                                     "downloaded_bytes": result.total_bytes,
                                 }), kind="hf_download")
            return updated
