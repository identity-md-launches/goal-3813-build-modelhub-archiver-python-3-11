"""Step FILECOIN -> PINNED: build the bundle with the CLI, publish it, compare CIDs.

The CLI's CID (``pin --bundle-out``, offline) is the one kept. The bundle is published
through Kubo (``pin --provider ipfs --send``) or a BundlePublisher (Pinata). A returned
CID differing from the CLI's, after removing at most one ``ipfs://`` prefix, blocks the
row with CidMismatch and leaves the registry untouched.

With ``manifest_digest_of`` (the production wiring), the Filecoin manifest on disk must
still hash to the sha256 the Filecoin step recorded, also after a restart; otherwise the
row is blocked before any pin command runs.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path

from ..core.errors import CidMismatch
from ..core.model import Row, Stage, Status
from ..core.ports import BundlePublisher, CliRunner, Step
from ..modelhub.commands import bare_cid, pin_bundle, pin_ipfs
from ..state.store import StateStore

__all__ = ["PinStep", "KUBO", "PINATA", "bundle_name"]

KUBO = "kubo"
PINATA = "pinata"


def bundle_name(row: Row) -> str:
    """File name of the bundle for row: one per (repo, HF commit)."""
    return f"{row.repo.replace('/', '--')}@{row.hf_commit}.bundle.json"


class PinStep(Step):
    """``manifest_of(row)`` is the manifest the filecoin step wrote, ``readme_of(row)``
    the downloaded README (or None). Bundles go to ``bundle_dir``. ``provider`` is
    ``"kubo"`` (needs ``kubo_api_url``) or ``"pinata"`` (needs ``publisher``)."""

    def __init__(
        self,
        store: StateStore,
        runner: CliRunner,
        *,
        provider: str,
        manifest_of: Callable[[Row], Path],
        readme_of: Callable[[Row], Path | None],
        bundle_dir: Path,
        timeout: int,
        kubo_api_url: str | None = None,
        publisher: BundlePublisher | None = None,
        manifest_digest_of: Callable[[Row], str | None] | None = None,
    ) -> None:
        if provider == KUBO and not kubo_api_url:
            raise ValueError("kubo provider needs kubo_api_url")
        if provider == PINATA and publisher is None:
            raise ValueError("pinata provider needs a publisher")
        if provider not in (KUBO, PINATA):
            raise ValueError(f"unknown pin provider {provider!r}")
        self._store = store
        self._runner = runner
        self._provider = provider
        self._manifest_of = manifest_of
        self._digest_of = manifest_digest_of
        self._readme_of = readme_of
        self._bundle_dir = bundle_dir
        self._timeout = timeout
        self._kubo = kubo_api_url
        self._publisher = publisher

    @property
    def from_stage(self) -> Stage:
        return Stage.FILECOIN

    def bundle_path(self, row: Row) -> Path:
        return self._bundle_dir / bundle_name(row)

    def run(self, row: Row, send: bool) -> Row:
        if row.stage is not Stage.FILECOIN or row.status is not Status.ACTIVE:
            return row
        if not send:
            return row
        manifest = self._manifest_of(row)
        problem = self._manifest_problem(row, manifest)
        if problem is not None:
            return self._store.mark_blocked(row, problem)
        readme = self._readme_of(row)
        bundle = self.bundle_path(row)
        self._bundle_dir.mkdir(parents=True, exist_ok=True)
        bundle.unlink(missing_ok=True)  # left by a crashed run; the CLI will not overwrite
        built = pin_bundle(self._runner, manifest, bundle_out=bundle,
                           timeout=self._timeout, readme=readme)
        expected = bare_cid(built.manifest_cid)
        if self._provider == KUBO:
            assert self._kubo is not None
            returned = pin_ipfs(self._runner, manifest, endpoint=self._kubo,
                                timeout=self._timeout, readme=readme).manifest_cid
        else:
            assert self._publisher is not None
            returned = self._publisher.publish(bundle)
        if bare_cid(returned) != expected:
            error = CidMismatch(
                f"{self._provider} returned {returned!r}, the CLI built {expected!r}")
            return self._store.mark_blocked(row, str(error))
        return self._store.advance(row, Stage.PINNED, {"bundle_cid": expected})

    def _manifest_problem(self, row: Row, manifest: Path) -> str | None:
        """Why the persisted Filecoin manifest cannot be pinned, or None when it matches
        the digest recorded by the Filecoin step (or no check is configured)."""
        if self._digest_of is None:
            return None
        expected = self._digest_of(row)
        if expected is None:
            return "Filecoin manifest digest was not recorded; not pinned"
        try:
            if manifest.is_symlink() or not manifest.is_file():
                return "Filecoin manifest is missing; not pinned"
            actual = hashlib.sha256(manifest.read_bytes()).hexdigest()
        except OSError as exc:
            return f"Filecoin manifest unreadable ({type(exc).__name__}); not pinned"
        if actual != expected.lower():
            return "Filecoin manifest differs from the recorded sha256; not pinned"
        return None
