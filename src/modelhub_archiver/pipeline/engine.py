"""One locked, resumable run. Dry runs perform discovery and HF previews only."""

from __future__ import annotations

import logging
import re
import shutil
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime
from types import TracebackType
from typing import TypedDict

from ..core.config import Config
from ..core.errors import AmbiguousOutcome, ArchiverError, BudgetReached, CidMismatch, CliRefusal
from ..core.model import Row, Stage, Status
from ..core.ports import CliRunner, Denylist, HubClient, Step
from ..ingest import discover, preview_for, revision_dir
from ..state import STAGE_ORDER, BudgetLedger, StateStore
from ._redact import ObservedCli, SafeCli, redact

logger = logging.getLogger(__name__)
_TARGET = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*(?:@[0-9a-f]{40})?")
Settle = Callable[[Row], tuple[Row, bool]]


class StageTiming(TypedDict):
    stage: str
    started_at: str
    ended_at: str
    seconds: float
    outcome: str


class RunLine(TypedDict):
    repo: str
    hf_commit: str | None
    stage: str | None
    status: str | None
    outcome: str
    advanced: bool
    last_error: str | None
    timings: list[StageTiming]


class RunSummary(TypedDict):
    """Plain JSON data. Counts are revisions, not individual stage invocations.

    ``advanced`` counts rows progressing beyond preview in a send run, including
    those also counted as done/blocked. FAILED and pending ACTIVE rows count as
    blocked. Unchanged DONE rows count as skipped. A budget leaves its row ACTIVE.
    """

    planned: int
    advanced: int
    done: int
    skipped: int
    refused: int
    blocked: int
    stopped_by: str | None
    rows: list[RunLine]


class _Run:
    def __init__(self) -> None:
        self.lines: dict[tuple[str, str | None], RunLine] = {}
        self.deferred: set[tuple[str, str]] = set()
        self.resuming: set[tuple[str, str]] = set()
        self.stopped_by: str | None = None

    def line(self, repo: str, commit: str | None) -> RunLine:
        key = (repo, commit)
        if key not in self.lines:
            self.lines[key] = RunLine(
                repo=repo, hf_commit=commit, stage=None, status=None, outcome="blocked",
                advanced=False, last_error=None, timings=[],
            )
        return self.lines[key]

    def row(self, row: Row, outcome: str | None = None) -> RunLine:
        line = self.line(row.repo, row.hf_commit)
        line.update({"stage": row.stage.value, "status": row.status.value,
                     "last_error": None if row.last_error is None else redact(row.last_error)})
        line["outcome"] = outcome or {
            Status.DONE: "done", Status.REFUSED: "refused", Status.DENIED: "skipped",
            Status.SKIPPED: "skipped",
        }.get(row.status, "blocked")
        return line

    def summary(self) -> RunSummary:
        rows = list(self.lines.values())
        return RunSummary(
            planned=sum(r["outcome"] == "planned" for r in rows),
            advanced=sum(r["advanced"] for r in rows),
            done=sum(r["outcome"] == "done" for r in rows),
            skipped=sum(r["outcome"] == "skipped" for r in rows),
            refused=sum(r["outcome"] == "refused" for r in rows),
            blocked=sum(r["outcome"] == "blocked" for r in rows),
            stopped_by=self.stopped_by, rows=rows,
        )


def _target(value: str) -> str:
    if not _TARGET.fullmatch(value) or ".." in value:
        raise ValueError("expected OWNER/NAME or OWNER/NAME@COMMIT (40 lowercase hex digits)")
    # HF ids are case insensitive. Canonical ids also give Row.slug the CLI's
    # default lower-case spelling; the preview is checked before any download.
    return value.lower()


def _selected(row: Row, targets: tuple[str, ...] | None) -> bool:
    if targets is None:
        return True
    return row.repo.lower() in targets or f"{row.repo.lower()}@{row.hf_commit}" in targets


class Engine:
    """Owns its StateStore; close it (or use a context manager) after use.

    Steps persist their own transitions and durable intents. The engine never
    holds a SQLite transaction across a Step. ``limit`` limits discovery targets;
    previously active rows still resume. ``only`` filters both discovery and resume,
    and accepts repo ids or pinned repo@commit targets. Empty ``only`` does no work;
    ``limit=0`` resumes without discovering. Failures require store.retry(repo).
    """

    def __init__(
        self, config: Config, store: StateStore, hub: HubClient, cli: CliRunner,
        denylist: Denylist, steps: Sequence[Step], *, ledger: BudgetLedger | None = None,
        settle: Settle | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.hub = hub
        self.cli: CliRunner = SafeCli(cli)
        self.denylist = denylist
        self.ledger = ledger if ledger is not None else BudgetLedger(store, config.budgets)
        if self.ledger.store is not store:
            raise ValueError("engine and ledger must share their StateStore")
        ordered = sorted(steps, key=lambda step: STAGE_ORDER.index(step.from_stage))
        self.steps: tuple[Step, ...] = tuple(ordered)
        self._steps = {step.from_stage: step for step in self.steps}
        if len(self._steps) != len(self.steps) or Stage.REGISTERED in self._steps:
            raise ValueError("steps need unique nonterminal from_stage values")
        self._settle = settle

    def close(self) -> None:
        self.store.close()

    def __enter__(self) -> Engine:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def run(
        self, send: bool = False, limit: int | None = None,
        only: Iterable[str] | str | None = None,
    ) -> RunSummary:
        """Lock, reconcile, discover, and drive each selected ACTIVE revision.

        No BaseException is caught: interruption releases the lock and the next
        process resumes from durable state. An ordinary per-row error is isolated.
        Configuration, lock and listing errors without a row propagate to the app.
        """
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("limit must be a non-negative integer")
        requested = (only,) if isinstance(only, str) else only
        targets = None if requested is None else tuple(dict.fromkeys(_target(t) for t in requested))
        count = self.config.discovery.limit if limit is None else limit
        run = _Run()
        with self.store.run_lock():
            if send:
                self.config.validate_for_send()
            try:
                active = [r for r in self.store.list_by_status(Status.ACTIVE) if _selected(r, targets)]
                for row in active:
                    run.resuming.add((row.repo, row.hf_commit))
                    run.row(row)
                    if send and self._settle is not None:
                        self._recover(row, run)
                # A crash can leave DISCOVERED rows absent from today's listing.
                for row in self.store.list_by_status(Status.ACTIVE):
                    if _selected(row, targets) and row.stage == Stage.DISCOVERED:
                        self._discover(f"{row.repo}@{row.hf_commit}", run)
                if count:
                    candidates: Iterable[str] = targets if targets is not None else (
                        model.repo for model in self.hub.models(count)
                    )
                    seen: set[str] = set()
                    for target in candidates:
                        target = _target(target)
                        if target in seen:
                            continue
                        if len(seen) == count:
                            break
                        seen.add(target)
                        self._discover(target, run)
                waiting: set[str] = set()
                for row in self.store.list_by_status(Status.ACTIVE):
                    if not _selected(row, targets):
                        continue
                    if (row.repo, row.hf_commit) in run.deferred or row.repo in waiting:
                        waiting.add(row.repo)
                        run.row(row)
                        continue
                    if not send:
                        try:
                            reason = self._denial(row.repo)
                            if reason:
                                run.row(self.store.mark_denied(row, reason))
                            else:
                                run.row(row, "planned")
                        except Exception as exc:
                            self._error(row, exc, run)
                            if isinstance(exc, BudgetReached):
                                raise
                        continue
                    row = self._drive(row, run)
                    if row.status == Status.ACTIVE:
                        waiting.add(row.repo)
            except BudgetReached as exc:
                run.stopped_by = redact(exc.budget)
        return run.summary()

    def _current(self, row: Row) -> Row:
        current = self.store.get(row.repo, row.hf_commit)
        if current is None:
            raise ArchiverError("pipeline row disappeared")
        return current

    def _safe(self, row: Row) -> Row:
        if row.last_error is not None:
            safe = redact(row.last_error)
            if safe != row.last_error:
                return self.store.set_error(row, safe, row.status)
        return row

    def _error(self, row: Row, exc: Exception, run: _Run) -> Row:
        row = self._current(row)
        message = redact(f"{type(exc).__name__}: {exc}")
        if isinstance(exc, BudgetReached):
            row = self.store.set_error(row, message, Status.ACTIVE)
        elif isinstance(exc, CliRefusal):
            row = self.store.mark_refused(row, message)
        elif isinstance(exc, (CidMismatch, AmbiguousOutcome)):
            row = self.store.mark_blocked(row, message)
        else:
            row = self.store.set_error(row, message)
        run.row(row)
        return row

    def _timing(
        self, run: _Run, repo: str, commit: str | None, stage: str,
        start: datetime, outcome: str, detail: str = "",
    ) -> None:
        end = self.store.now()
        timing = StageTiming(stage=stage, started_at=start.isoformat(), ended_at=end.isoformat(),
                             seconds=max(0.0, (end - start).total_seconds()), outcome=outcome)
        run.line(repo, commit)["timings"].append(timing)
        # A separate namespace cannot accidentally close a step's pending intent.
        self.store.log_event(repo, commit or "", f"pipeline.{stage}", start, end,
                             outcome, redact(detail), kind="pipeline")
        logger.info("%s@%s %s: %s (%.3fs)", repo, commit or "?", stage, outcome, timing["seconds"])

    def _denial(self, repo: str) -> str | None:
        if self.denylist.is_denied(repo):
            return "on denylist"
        if any(t.repo.casefold() == repo.casefold() for t in self.store.tombstones()):
            return "takedown"
        return None

    def _recover(self, row: Row, run: _Run) -> None:
        assert self._settle is not None
        start = self.store.now()
        try:
            result, ready = self._settle(row)
            result = self._safe(result)
            line = run.row(result)
            line["advanced"] |= STAGE_ORDER.index(result.stage) > STAGE_ORDER.index(row.stage)
            if not ready:
                run.deferred.add((row.repo, row.hf_commit))
        except Exception as exc:
            result = self._error(row, exc, run)
            if isinstance(exc, BudgetReached):
                raise
        finally:
            current = self._current(row)
            run.row(current)["advanced"] |= STAGE_ORDER.index(current.stage) > STAGE_ORDER.index(row.stage)
            self._timing(run, row.repo, row.hf_commit, "recovery", start,
                         current.status.value, current.last_error or "")

    def _discover(self, target: str, run: _Run) -> None:
        repo, _, pin = target.partition("@")
        rows = self.store.list_repo(repo)
        existing = [r for r in rows if not pin or r.hf_commit == pin]
        active = [r for r in existing if r.stage != Stage.DISCOVERED and (
            r.status == Status.ACTIVE or (r.repo, r.hf_commit) in run.resuming)]
        start = self.store.now()
        commit: str | None = pin or None
        observed = ObservedCli(self.cli)
        attempted = False
        try:
            reason = self._denial(repo)
            if reason:
                if existing:
                    for row in existing:
                        if row.status == Status.ACTIVE:
                            row = self.store.mark_denied(row, reason)
                        run.row(row, "skipped")
                    return
                line = run.line(repo, commit)
                line.update({"outcome": "skipped", "status": Status.DENIED.value, "last_error": reason})
                return
            if active:
                for row in active:
                    run.row(row)
                return
            if pin and existing and all(r.status != Status.ACTIVE for r in existing):
                for row in existing:
                    run.row(self._safe(row), "skipped" if row.status == Status.DONE else None)
                return
            previous = self.store.events(repo)
            last_event = previous[-1].id if previous else 0
            attempted = True
            list(discover(self.config, self.store, self.hub, observed, self.denylist, [target]))
            commit = pin or observed.commit(repo)
            if commit is None:
                events = [e for e in self.store.events(repo) if e.id > last_event
                          and e.stage == Stage.PREVIEWED]
                if events:
                    latest = events[-1]
                    commit = latest.hf_commit or None
                    line = run.line(repo, commit)
                    line.update({"outcome": "refused", "status": Status.REFUSED.value,
                                 "last_error": redact(latest.detail)})
                else:
                    run.line(repo, None).update({"outcome": "skipped", "last_error": "no eligible revision"})
            found = self.store.get(repo, commit) if commit is not None else None
            if found is not None:
                if found.status == Status.ACTIVE and found.stage == Stage.PREVIEWED:
                    if preview_for(self.store, found).slug != found.slug:
                        raise ArchiverError("CLI preview slug differs from the canonical archive slug")
                run.row(self._safe(found), "skipped" if found.status == Status.DONE else None)
        except Exception as exc:
            commit = commit or observed.commit(repo)
            if commit is None:
                try:
                    commit = self.hub.revision(repo).hf_commit
                except Exception:
                    pass
            stored = self.store.get(repo, commit) if commit is not None else None
            if commit is not None and (stored is None or (
                    stored.status == Status.ACTIVE
                    and stored.stage in (Stage.DISCOVERED, Stage.PREVIEWED))):
                self._error(stored or self.store.upsert_discovered(repo, commit), exc, run)
            else:
                # A discovery error never rewrites a completed, denied, skipped,
                # refused, blocked, failed or later-stage row: HF's current
                # revision (hub.revision) is only a guess at what the CLI resolved.
                # The error is reported on a repo-level line and the row is left as is.
                commit = None
                run.line(repo, None).update({
                    "last_error": redact(f"{type(exc).__name__}: {exc}"),
                    "outcome": "refused" if isinstance(exc, CliRefusal) else "blocked",
                })
            if isinstance(exc, BudgetReached):
                raise
        finally:
            # Skipped cached previews are not another completed preview stage.
            if attempted:
                line = run.line(repo, commit)
                self._timing(run, repo, commit, Stage.PREVIEWED.value, start,
                             line["status"] or line["outcome"], line["last_error"] or "")

    def _drive(self, row: Row, run: _Run) -> Row:
        while row.status == Status.ACTIVE:
            target = (STAGE_ORDER[STAGE_ORDER.index(row.stage) + 1].value
                      if row.stage != Stage.REGISTERED else "cleanup")
            start = self.store.now()
            before = row
            try:
                reason = self._denial(row.repo)
                if reason:
                    row = self.store.mark_denied(row, reason)
                elif row.stage == Stage.REGISTERED:
                    self._cleanup(row)
                    row = self.store.mark_done(row)
                else:
                    step = self._steps.get(row.stage)
                    if step is None:
                        raise ArchiverError(f"no step for {row.stage.value}")
                    if row.stage != Stage.PREVIEWED:
                        # Later stages write torrents, manifests and bundles: a
                        # resumed row must not start them above the high-water mark.
                        self.ledger.check_disk(self.config.paths.data_dir, 0)
                    result = step.run(row, True)
                    row = self._current(row)
                    if result != row:
                        raise ArchiverError("step returned an unpersisted row")
                    if STAGE_ORDER.index(row.stage) < STAGE_ORDER.index(before.stage):
                        raise ArchiverError("step moved its row backwards")
                    row = self._safe(row)
                line = run.row(row)
                line["advanced"] |= STAGE_ORDER.index(row.stage) > STAGE_ORDER.index(before.stage)
            except Exception as exc:
                row = self._error(before, exc, run)
                if isinstance(exc, BudgetReached):
                    raise
            finally:
                row = self._current(before)
                run.row(row)["advanced"] |= STAGE_ORDER.index(row.stage) > STAGE_ORDER.index(before.stage)
                self._timing(run, row.repo, row.hf_commit, target, start,
                             row.status.value, row.last_error or "")
            if row.stage == before.stage:
                break  # pending receipt/no progress: never busy-loop a Step
        return row

    def _cleanup(self, row: Row) -> None:
        if self.config.seeding.enabled:
            return
        if row.stage != Stage.REGISTERED or not row.bundle_cid:
            raise ArchiverError("cleanup requires a registered revision and verified bundle CID")
        root = revision_dir(self.config.paths.data_dir, row)
        protected = (self.store.path.resolve(), self.config.paths.watch_dir.resolve(),
                     self.config.paths.denylist.resolve())
        if any(p == root or p.is_relative_to(root) for p in protected):
            raise ArchiverError("managed revision overlaps a protected path")
        if root.exists():
            shutil.rmtree(root)
