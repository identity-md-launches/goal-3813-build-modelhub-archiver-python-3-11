"""Operator command line for modelhub-archiver."""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC
from typing import Any, NoReturn, TextIO

from .core.config import Config, ConfigError, load_config
from .core.errors import ArchiverError
from .core.model import Row, Status
from .pipeline import Engine, RunSummary, build_engine
from .pipeline._redact import redact
from .state import Budget, LockHeld, tree_bytes
from .state.store import EVENT_INTENT, Event

logger = logging.getLogger("modelhub_archiver")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*\Z")
EngineFactory = Callable[[Config], Engine]

#: Durable event stages whose structured fields the report may expose.
REGISTRY_STAGES: tuple[str, ...] = ("registry.create", "registry.push")
#: Registry event outcomes mapped to the reported transaction status.
_TX_STATUS: dict[str, str] = {"sent": "pending", "mined": "mined", "reverted": "reverted"}
_FINAL_TX: frozenset[str] = frozenset({"mined", "reverted"})
_TX_HASH = re.compile(r"0x[0-9a-fA-F]{64}\Z")
_TIMING_STAGE = re.compile(r"[a-z][a-z_]{0,31}\Z")
_TIMING_OUTCOMES: frozenset[str] = frozenset(status.value for status in Status)
_PIPELINE_PREFIX = "pipeline."


class _Parser(argparse.ArgumentParser):
    """Make argparse's normal usage errors return through ``main`` as code 2.

    Long options must be spelled out in full: ``--s``, ``--se`` or ``--sen`` are
    usage errors, never consent to ``--send``. Subparsers inherit this class.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs["allow_abbrev"] = False
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="modelhub-archiver", description="Mirror eligible Hugging Face models.")
    parser.add_argument("--config", required=True, metavar="FILE")
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    run = commands.add_parser("run", help="discover and process models")
    run.add_argument("--send", action="store_true", help="perform configured uploads and registry writes")
    run.add_argument("--limit", type=int, metavar="N")
    run.add_argument("--only", nargs="+", metavar="REPO[@COMMIT]")
    commands.add_parser("status", help="show stored revisions")
    retry = commands.add_parser("retry", help="re-arm failed or blocked revisions")
    retry.add_argument("repo")
    takedown = commands.add_parser("takedown", help="tombstone a repository")
    takedown.add_argument("repo")
    commands.add_parser("report", help="emit stored state and budget totals as JSON")
    return parser


def _repo(value: str) -> str:
    if not _REPO.fullmatch(value) or ".." in value:
        raise ValueError("repo must be OWNER/NAME")
    return value.lower()


def _row_fields(row: Row) -> dict[str, object]:
    return {
        "repo": row.repo, "hf_commit": row.hf_commit,
        "stage": row.stage.value, "status": row.status.value,
        "size_bytes": row.size_bytes, "downloaded_bytes": row.downloaded_bytes,
        "uploaded_bytes": row.uploaded_bytes, "info_hash": row.info_hash,
        "piece_cids": list(row.piece_cids), "bundle_cid": row.bundle_cid,
        "filecoin_txs": list(row.filecoin_txs), "repo_create_tx": row.repo_create_tx,
        "commit_push_tx": row.commit_push_tx, "usdfc_spent": row.usdfc_spent,
        "gas_wei": row.gas_wei,
        "last_error": None if row.last_error is None else redact(row.last_error),
    }


def _safe(value: str | None) -> str:
    if value is None:
        return ""
    return redact(value).replace("\r", " ").replace("\n", " ").replace("\t", " ")


def _status(engine: Engine, output: TextIO) -> None:
    for row in engine.store.list_by_status():
        print(f"{row.repo}\t{row.hf_commit}\t{row.stage.value}\t{row.status.value}\t{_safe(row.last_error)}", file=output)


def _detail(event: Event) -> dict[str, object]:
    try:
        decoded: object = json.loads(event.detail)
    except ValueError:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _cost(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _progress(events: Sequence[Event]) -> dict[str, object]:
    """Allowlisted, structured progress for one revision's durable events.

    Only registry tx hashes (0x + 64 hex), their status, paid gas (from mined or
    reverted receipts) and pipeline stage timings are read; event details are
    never copied. Transactions are deduplicated by hash and a settled status is
    never downgraded by a later ``sent`` record.
    """
    txs: dict[str, dict[str, object]] = {}
    last_kind: dict[str, str] = {}
    timings: list[dict[str, object]] = []
    for event in events:
        if event.stage in REGISTRY_STAGES:
            last_kind[event.stage] = event.kind
            status = _TX_STATUS.get(event.outcome)
            if event.kind == EVENT_INTENT or status is None:
                continue
            tx = _detail(event).get("tx")
            if not isinstance(tx, str) or not _TX_HASH.fullmatch(tx):
                continue
            key = tx.lower()
            entry = txs.setdefault(key, {"stage": event.stage, "tx": tx, "status": "pending",
                                         "gas_paid_wei": None})
            if entry["status"] in _FINAL_TX:
                continue
            entry["status"] = status
            if status in _FINAL_TX:
                entry["gas_paid_wei"] = _cost(_detail(event).get("cost"))
        elif event.kind == "pipeline" and event.stage.startswith(_PIPELINE_PREFIX):
            name = event.stage[len(_PIPELINE_PREFIX):]
            if not _TIMING_STAGE.fullmatch(name):
                continue
            timings.append({
                "stage": name,
                "started_at": event.started_at.astimezone(UTC).isoformat(),
                "ended_at": event.ended_at.astimezone(UTC).isoformat(),
                "seconds": max(0.0, event.seconds),
                "outcome": event.outcome if event.outcome in _TIMING_OUTCOMES else "unknown",
            })
    transactions = list(txs.values())
    return {
        "transactions": transactions,
        "observed_gas_wei": sum(
            cost for entry in transactions if isinstance(cost := entry["gas_paid_wei"], int)
        ),
        "unresolved_intents": sorted(s for s, kind in last_kind.items() if kind == EVENT_INTENT),
        "stage_timings": timings,
    }


def _report(engine: Engine, output: TextIO) -> None:
    records = engine.store.list_by_status()
    grouped: dict[tuple[str, str], list[Event]] = {}
    for event in engine.store.events():
        grouped.setdefault((event.repo, event.hf_commit), []).append(event)
    metadata = {
        (str(record["repo"]), str(record["hf_commit"])): {
            "discovered_at": str(record["discovered_at"]),
            "updated_at": str(record["updated_at"]),
            "seq": int(record["seq"]),
        }
        for record in engine.store.connection.execute(
            "SELECT repo, hf_commit, discovered_at, updated_at, seq FROM revisions"
        ).fetchall()
    }
    rows: list[dict[str, object]] = []
    progress_rows: list[dict[str, object]] = []
    seen_txs: dict[str, dict[str, object]] = {}
    for row in records:
        rendered = _row_fields(row)
        rendered.update(metadata[(row.repo, row.hf_commit)])
        rows.append(rendered)
        progress = _progress(grouped.get((row.repo, row.hf_commit), []))
        transactions = progress["transactions"]
        assert isinstance(transactions, list)
        for entry in transactions:
            seen_txs.setdefault(str(entry["tx"]).lower(), entry)
        progress_rows.append({
            "repo": row.repo, "hf_commit": row.hf_commit,
            "stage": row.stage.value, "status": row.status.value, **progress,
        })
    tx_counts = Counter(str(entry["status"]) for entry in seen_txs.values())
    counts = Counter(row.status.value for row in records)
    budgets = engine.ledger.report_json()
    disk_cap = engine.ledger.cap(Budget.DISK)
    disk_used = tree_bytes(engine.config.paths.data_dir)
    budgets[Budget.DISK.value] = {
        "budget": Budget.DISK.value,
        "cap": str(disk_cap),
        "used": str(disk_used),
        "remaining": str(max(0, disk_cap - disk_used)),
        "reached": disk_used >= disk_cap,
    }
    payload = {
        "generated_at": engine.store.now().astimezone(UTC).isoformat(),
        "rows": rows,
        "budgets": budgets,
        "totals": {
            "revisions": len(records),
            "by_status": dict(sorted(counts.items())),
            "size_bytes": sum(row.size_bytes for row in records),
            "downloaded_bytes": sum(row.downloaded_bytes for row in records),
            "uploaded_bytes": sum(row.uploaded_bytes for row in records),
            "usdfc_spent": sum(row.usdfc_spent for row in records),
            "gas_wei": sum(row.gas_wei for row in records),
        },
        # Additive: durable transaction evidence and stage timings, one entry per row
        # in the same order as ``rows``; existing row and total fields are unchanged.
        "progress": {
            "rows": progress_rows,
            "totals": {
                "observed_gas_wei": sum(
                    cost for entry in seen_txs.values()
                    if isinstance(cost := entry["gas_paid_wei"], int)
                ),
                "transactions": {
                    status: tx_counts.get(status, 0) for status in ("mined", "pending", "reverted")
                },
            },
        },
    }
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")), file=output)


def _run(engine: Engine, args: argparse.Namespace, output: TextIO) -> int:
    # Only the exact ``--send`` flag sets True; anything else stays a plan.
    send = args.send is True
    summary: RunSummary = engine.run(send=send, limit=args.limit, only=args.only)
    print(json.dumps(summary, sort_keys=True, separators=(",", ":")), file=output)
    return 3 if summary["stopped_by"] is not None else 0


def main(args: Sequence[str] | None = None, factory: EngineFactory | None = None) -> int:
    """Run the operator CLI and return its process exit code.

    ``factory`` receives the loaded configuration and returns an Engine whose
    ``close`` method is called before returning.
    """
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(message)s", force=True)
    try:
        parsed = _parser().parse_args(args)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    engine: Engine | None = None
    try:
        config = load_config(parsed.config)
        engine = (build_engine if factory is None else factory)(config)
        if parsed.command == "run":
            return _run(engine, parsed, sys.stdout)
        if parsed.command == "status":
            _status(engine, sys.stdout)
            return 0
        if parsed.command == "report":
            _report(engine, sys.stdout)
            return 0

        repo = _repo(parsed.repo)
        if parsed.command == "retry":
            if engine.store.has_tombstone(repo):
                raise ValueError("cannot retry a tombstoned repository")
            if engine.denylist.is_denied(repo):
                raise ValueError("cannot retry a denied repository")
            with engine.store.run_lock():
                armed = engine.store.retry(repo)
            print(f"re-armed {len(armed)} row(s) for {repo}")
            return 0
        if parsed.command == "takedown":
            with engine.store.run_lock():
                engine.store.add_tombstone(repo, "operator takedown")
            print(f"takedown recorded for {repo}")
            return 0
        return 2
    except LockHeld:
        logger.error("another run holds the lock")
        return 4
    except (ConfigError, ValueError, ArchiverError, OSError) as exc:
        logger.error("%s", redact(f"{type(exc).__name__}: {exc}"))
        return 2 if isinstance(exc, (ConfigError, ValueError)) else 1
    except Exception:
        logger.error("command failed")
        return 1
    finally:
        if engine is not None:
            engine.close()


__all__ = ["EngineFactory", "main"]
