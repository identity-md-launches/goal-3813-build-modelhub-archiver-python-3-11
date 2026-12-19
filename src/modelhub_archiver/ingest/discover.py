"""Discover revisions using the CLI's resolved import plan."""

import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import asdict

from ..core.config import Config
from ..core.errors import ArchiverError, CliRefusal
from ..core.model import Row, Stage, Status
from ..core.ports import CliRunner, Denylist, HubClient
from ..modelhub.commands import HfBuild, HfPreview, hf_import_preview
from ..state import BudgetLedger, StateStore


def _download_ref(row: Row) -> str:
    return f"download:{row.repo}@{row.hf_commit}"


def _cancel_download(config: Config, store: StateStore, row: Row) -> None:
    """A terminal preview decision also ends any interrupted download."""
    ledger = BudgetLedger(store, config.budgets)
    ref = _download_ref(row)
    held = ledger.get(ref)
    if held is not None and held.state == "open":
        ledger.release(ref)


def _denial(store: StateStore, denylist: Denylist, repo: str) -> str | None:
    if denylist.is_denied(repo):
        return "on denylist"
    if any(t.repo.casefold() == repo.casefold() for t in store.tombstones()):
        return "takedown"
    return None


def cli_slug(repo: str) -> str:
    """The registry slug modelhub-cli derives for an HF repo id (lower-case)."""
    return "archive/" + repo.lower()


def check_preview(row: Row, plan: HfPreview) -> HfPreview:
    """Raise unless plan is the persisted identity of row: repo, SHA, slug and size."""
    if plan.repo.casefold() != row.repo.casefold():
        raise ArchiverError(f"preview repository differs for {row.repo}@{row.hf_commit}")
    if plan.commit != row.hf_commit:
        raise ArchiverError(f"preview commit differs for {row.repo}@{row.hf_commit}")
    if plan.slug != cli_slug(row.repo):
        raise ArchiverError("CLI preview slug differs from the canonical archive slug")
    if plan.total_bytes != row.size_bytes:
        raise ArchiverError(f"preview size differs for {row.repo}@{row.hf_commit}")
    return plan


def preview_for(store: StateStore, row: Row) -> HfPreview:
    """Recover the CLI slug, licence and builds even after a restart."""
    for event in reversed(store.events(row.repo, row.hf_commit)):
        if event.kind == "hf_preview":
            fields = json.loads(event.detail)
            fields["builds"] = tuple(HfBuild(**b) for b in fields["builds"])
            return HfPreview(**fields)
    raise ArchiverError(f"missing preview for {row.repo}@{row.hf_commit}")


def discover(
    config: Config, store: StateStore, hub: HubClient, cli: CliRunner,
    denylist: Denylist, only: Iterable[str] | None = None,
) -> Iterator[Row]:
    """Yield active previewed rows in candidate order. None selects the hub listing.

    The HubClient applies listing filters. Explicit targets bypass those filters
    but still require a permitted preview within the per-repository size cap.
    """
    targets = only if only is not None else (
        model.repo for model in hub.models(config.discovery.limit)
    )
    seen: set[tuple[str, str]] = set()
    for target in targets:
        repo, sep, pin = target.partition("@")
        if _denial(store, denylist, repo):
            continue
        if sep and not re.fullmatch("[0-9a-f]{40}", pin):
            raise ValueError("expected REPO or REPO@COMMIT (40 lowercase hex digits)")
        if pin:
            existing = store.get(repo, pin)
            if existing and existing.status != Status.ACTIVE:
                continue
        start = store.now()
        try:
            plan = hf_import_preview(cli, repo, revision=pin or None,
                                     timeout=config.cli.timeout_seconds)
        except CliRefusal as exc:
            # Refusals have stderr but no preview JSON. Only use HF metadata
            # for attribution when there is no explicit commit.
            try:
                commit = pin or hub.revision(repo).hf_commit
            except ArchiverError:
                # Private/disabled repositories can lack a readable revision.
                store.log_event(repo, "", Stage.PREVIEWED, start, store.now(),
                                Status.REFUSED, exc.reason)
                continue
            with store.transaction():
                row = store.upsert_discovered(repo, commit)
                if row.status == Status.ACTIVE and row.stage in (Stage.DISCOVERED, Stage.PREVIEWED):
                    _cancel_download(config, store, row)
                    store.mark_refused(row, exc.reason)
                store.log_event(repo, commit, Stage.PREVIEWED, start, store.now(),
                                Status.REFUSED, exc.reason)
            continue

        if plan.repo.casefold() != repo.casefold() or (pin and plan.commit != pin):
            raise ArchiverError(f"preview differs from requested target {target}")
        key = (repo, plan.commit)
        if key in seen:
            continue
        seen.add(key)
        with store.transaction():
            found = store.get(*key)
            if found is not None and (found.status != Status.ACTIVE
                                      or found.stage not in (Stage.DISCOVERED, Stage.PREVIEWED)):
                # Completed, denied, skipped, refused and later-stage rows keep their state.
                continue
            if plan.slug != cli_slug(repo):
                # Rejected before any preview is saved, so retry re-previews instead
                # of driving a download from a drifted plan.
                raise ArchiverError("CLI preview slug differs from the canonical archive slug")
            row = found or store.upsert_discovered(*key)
            if row.stage == Stage.PREVIEWED:
                check_preview(row, preview_for(store, row))
            if row.stage == Stage.DISCOVERED:
                row = store.advance(row, Stage.PREVIEWED, {"size_bytes": plan.total_bytes})
                store.log_event(*key, Stage.PREVIEWED, start, store.now(), "ok",
                                json.dumps(asdict(plan)), kind="hf_preview")
            elif row.size_bytes != plan.total_bytes:
                raise ArchiverError(f"preview size changed for {repo}@{plan.commit}")
            if plan.total_bytes > config.discovery.max_bytes_per_repo:
                _cancel_download(config, store, row)
                store.mark_skipped(row, "preview exceeds max_bytes_per_repo")
                continue
        yield row
