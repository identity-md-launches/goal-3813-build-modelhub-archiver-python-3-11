"""Pinned HF imports and crash-safe daily byte accounting."""

import json
import re
from dataclasses import dataclass
from pathlib import Path

from ..core.config import Config
from ..core.errors import ArchiverError, CliRefusal
from ..core.model import Row, Stage, Status
from ..core.ports import CliRunner, Denylist
from ..modelhub.commands import hf_import_download
from ..state import Budget, BudgetLedger, StateStore, tree_bytes
from .discover import _denial, _download_ref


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
        pending = self.ledger.get(ref)
        reason = _denial(self.store, self.denylist, row.repo)
        limit = self.config.discovery.max_bytes_per_repo
        if reason or row.size_bytes > limit:
            with self.store.transaction():
                if pending:
                    self.ledger.release(ref)
                if reason:
                    return self.store.mark_denied(row, reason)
                return self.store.mark_skipped(row, "preview exceeds max_bytes_per_repo")

        data = self.config.paths.data_dir
        root = revision_dir(data, row)
        files, manifest = root / "files", root / "manifest.json"
        # On restart the CLI verifies and keeps matching files. Count those
        # once on disk and reuse the original open byte reservation.
        partial = tree_bytes(files) if pending else 0
        self.ledger.check_disk(data, max(0, row.size_bytes - partial))
        start = self.store.now()
        with self.store.transaction():
            self.ledger.reserve(Budget.BYTES, row.size_bytes, ref)
            root.mkdir(parents=True, exist_ok=True)
        try:
            result = hf_import_download(
                self.cli, row.repo, row.hf_commit, out_dir=files, manifest_out=manifest,
                timeout=self.config.cli.timeout_seconds, max_bytes=limit,
            )
        except CliRefusal as exc:
            with self.store.transaction():
                self.ledger.release(ref)
                return self.store.mark_refused(row, exc.reason)
        if result.commit != row.hf_commit:
            raise ArchiverError("CLI returned a different commit than the pinned revision")
        if (result.repo.casefold() != row.repo.casefold() or result.out_dir.resolve() != files
                or result.manifest.resolve() != manifest):
            raise ArchiverError("CLI returned a different repository or download path")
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
