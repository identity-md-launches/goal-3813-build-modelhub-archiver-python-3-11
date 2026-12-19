#!/usr/bin/env python3
"""Run the two-model Calibration and Sepolia acceptance exercise.

The default is deliberately a no-network plan.  A live exercise needs both a
configuration file and ``--send``; signing remains in the wallet RPCs named by
that configuration.  This wrapper never accepts, reads, or prints a key.

Run it from an installed checkout, for example::

    python3 -B scripts/e2e_testnet.py --config /secure/archiver.toml --send

The underlying archiver persists its normal resumable state.  Re-running this
script therefore resumes an interrupted exercise instead of creating a new
unrelated workflow.

After the send pass, pins whose only problem is a pending registry receipt get
at most ``--resume-attempts`` look-ups (``--resume-wait`` seconds apart) through
the same archiver with ``run --send --limit 0 --only <pending pins>``: saved
hashes are looked up, never re-sent, and other rows are not touched. If they are
still pending, an exact ``resume`` instruction is printed. Exit codes: 0 both
pins completed, 1 failed, 3 budget stop, 5 blocked, 6 receipts still pending,
2 usage/configuration/preflight refusal.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn, TextIO
from urllib.error import URLError
from urllib.request import Request, urlopen

# Let an operator run this checked-in script before installing the package,
# without affecting an installed package's normal import precedence.
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from modelhub_archiver.app import main as archiver_main
from modelhub_archiver.core.config import Config, ConfigError, load_config
from modelhub_archiver.core.errors import ArchiverError
from modelhub_archiver.modelhub.commands import HfPreview, Refusal, hf_import_preview
from modelhub_archiver.modelhub.runner import SubprocessRunner
from modelhub_archiver.pipeline._redact import redact


MAX_TOTAL_BYTES = 1_000_000_000
MIN_DISCOVERY_LIMIT = 2
DIAGNOSTIC_LIMIT = 300
MIN_PIECE_BYTES = 127
CALIBRATION_CHAIN_ID = 314159
SEPOLIA_CHAIN_ID = 11155111
DEFAULT_RESUME_ATTEMPTS = 3
MAX_RESUME_ATTEMPTS = 20
DEFAULT_RESUME_WAIT = 30.0
MAX_RESUME_WAIT = 600.0

#: Per-model outcomes, worst first; the process exit code follows the worst one.
PENDING = "pending"
BUDGET_STOP = "budget_stop"
BLOCKED = "blocked"
FAILED = "failed"
COMPLETED = "completed"
EXIT_CODES: dict[str, int] = {FAILED: 1, BLOCKED: 5, BUDGET_STOP: 3, PENDING: 6, COMPLETED: 0}
_SEVERITY: tuple[str, ...] = (FAILED, BLOCKED, BUDGET_STOP, PENDING, COMPLETED)
_TX_HASH_CHARS = frozenset("0123456789abcdefABCDEF")
_PROGRESS_FIELDS: tuple[str, ...] = ("transactions", "unresolved_intents", "stage_timings")


@dataclass(frozen=True)
class TestModel:
    """One immutable testnet target and its expected selected-byte count."""

    __test__ = False  # a data record, not a pytest test class

    repo: str
    commit: str
    selected_bytes: int

    @property
    def target(self) -> str:
        """The pinned ``OWNER/NAME@COMMIT`` target accepted by the archiver."""
        return f"{self.repo}@{self.commit}"


MODELS: tuple[TestModel, TestModel] = (
    TestModel(
        "timm/mobilenetv3_small_100.lamb_in1k",
        "76b303ec28c466e9df37f4745dfb7aef20ab87ae",
        10_246_897,
    ),
    TestModel(
        "timm/resnet18.a1_in1k",
        "491b427b45c94c7fb0e78b5474cc919aff584bbf",
        46_846_617,
    ),
)


class E2EError(RuntimeError):
    """An exercise precondition or an archiver transcript is not trustworthy."""


class PreflightError(E2EError):
    """A pinned Hugging Face preview no longer matches this calibration fixture."""


class LimitError(E2EError):
    """The configuration cannot run both pinned models; refused before any contact."""


@dataclass(frozen=True)
class ArchiveResult:
    """The JSON transcripts from one send run and its immediately following report."""

    exit_code: int
    run: dict[str, object]
    report: dict[str, object]


ConfigLoader = Callable[[str | Path], Config]
Previewer = Callable[[Config, TestModel], HfPreview]
ArchiveRunner = Callable[[Path, tuple[str, ...]], ArchiveResult]
ChainIdReader = Callable[[str], int]
MonotonicClock = Callable[[], float]
Sleeper = Callable[[float], None]


class _Parser(argparse.ArgumentParser):
    """Exact long options only; usage errors return through ``run`` as code 2.

    ``--s``, ``--se`` and ``--sen`` are rejected instead of being read as ``--send``.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs["allow_abbrev"] = False
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="e2e_testnet.py",
        description="Exercise two fixed model archives on Calibration and Sepolia.",
    )
    parser.add_argument("--config", required=True, metavar="FILE")
    parser.add_argument("--send", action="store_true", help="perform the testnet exercise")
    parser.add_argument(
        "--resume-attempts", type=_attempts, default=DEFAULT_RESUME_ATTEMPTS, metavar="N",
        help=f"receipt look-ups for pending pins after the send pass (0-{MAX_RESUME_ATTEMPTS})",
    )
    parser.add_argument(
        "--resume-wait", type=_wait, default=DEFAULT_RESUME_WAIT, metavar="SECONDS",
        help=f"pause before each pending look-up (0-{MAX_RESUME_WAIT:g})",
    )
    return parser


def _attempts(value: str) -> int:
    number = int(value)
    if not 0 <= number <= MAX_RESUME_ATTEMPTS:
        raise argparse.ArgumentTypeError(f"must be 0..{MAX_RESUME_ATTEMPTS}")
    return number


def _wait(value: str) -> float:
    number = float(value)
    if not 0.0 <= number <= MAX_RESUME_WAIT:  # also rejects nan
        raise argparse.ArgumentTypeError(f"must be 0..{MAX_RESUME_WAIT:g}")
    return number


def rpc_chain_id(rpc_url: str) -> int:
    """Read ``eth_chainId`` through a wallet RPC without exposing its URL in errors."""
    request = Request(
        rpc_url,
        data=b'{"jsonrpc":"2.0","id":1,"method":"eth_chainId","params":[]}',
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=20) as response:  # noqa: S310 - operator supplied RPC URL
            raw = response.read(65_536)
    except (OSError, URLError) as exc:
        raise E2EError(f"wallet RPC chain-id request failed ({type(exc).__name__})") from None
    try:
        decoded = json.loads(raw.decode("utf-8"))
        value = decoded["result"] if isinstance(decoded, dict) else None
        if not isinstance(value, str):
            raise ValueError("result is not a hex string")
        return int(value, 16)
    except (UnicodeDecodeError, ValueError, KeyError, TypeError):
        raise E2EError("wallet RPC returned an invalid eth_chainId response") from None


def check_limits(config: Config) -> None:
    """Refuse a configuration whose discovery or size limits cannot fit both pins.

    Runs before any chain, CLI or archiver contact. ``archiver_send`` passes no
    ``--limit``, so ``discovery.limit`` caps the pinned targets; each pinned
    selection must fit ``max_bytes_per_repo`` and the pair must fit the daily
    byte budget and the disk high-water mark.
    """
    largest = max(model.selected_bytes for model in MODELS)
    total = sum(model.selected_bytes for model in MODELS)
    if config.discovery.limit < MIN_DISCOVERY_LIMIT:
        raise LimitError(
            f"discovery.limit is {config.discovery.limit}; the exercise needs at least {MIN_DISCOVERY_LIMIT}"
        )
    if config.discovery.max_bytes_per_repo < largest:
        raise LimitError(
            f"discovery.max_bytes_per_repo is {config.discovery.max_bytes_per_repo}; "
            f"the larger pinned model needs {largest}"
        )
    if config.budgets.bytes_per_day < total:
        raise LimitError(
            f"budgets.bytes_per_day is {config.budgets.bytes_per_day}; the pinned pair needs {total}"
        )
    if config.budgets.disk_high_water_bytes < total:
        raise LimitError(
            f"budgets.disk_high_water_bytes is {config.budgets.disk_high_water_bytes}; "
            f"the pinned pair needs {total}"
        )


def check_chains(config: Config, chain_id: ChainIdReader = rpc_chain_id) -> None:
    """Refuse anything except Filecoin Calibration and Ethereum Sepolia."""
    if config.filecoin.network != "calibration":
        raise E2EError("filecoin.network must be calibration for this exercise")
    actual_calibration = chain_id(config.chains.calibration.wallet_rpc_url)
    if actual_calibration != CALIBRATION_CHAIN_ID:
        raise E2EError(
            f"Calibration wallet RPC returned chain {actual_calibration}, expected {CALIBRATION_CHAIN_ID}"
        )
    actual_sepolia = chain_id(config.chains.sepolia.wallet_rpc_url)
    if actual_sepolia != SEPOLIA_CHAIN_ID:
        raise E2EError(
            f"Sepolia wallet RPC returned chain {actual_sepolia}, expected {SEPOLIA_CHAIN_ID}"
        )


def modelhub_previewer(config: Config, model: TestModel) -> HfPreview:
    """Use the pinned external CLI for one no-download import preview."""
    secrets = (
        config.chains.calibration.wallet_rpc_url,
        config.chains.calibration.read_rpc_url,
        config.chains.sepolia.wallet_rpc_url,
        config.chains.sepolia.read_rpc_url,
    )
    runner = SubprocessRunner(config.cli.command, secrets=secrets)
    return hf_import_preview(
        runner,
        model.repo,
        revision=model.commit,
        max_bytes=model.selected_bytes,
        timeout=config.cli.timeout_seconds,
    )


def validate_previews(previews: Sequence[tuple[TestModel, HfPreview]]) -> None:
    """Check both immutable HF selections before the pipeline may download either one.

    ``hf import`` reports selected build sizes.  The pipeline's subsequent
    Filecoin dry-run checks each actual manifest shard (including the CLI's
    127-byte lower bound) before its send call; a too-small selected build is
    rejected here as the earliest available preview signal.
    """
    if len(previews) != len(MODELS):
        raise PreflightError("both fixed models must be previewed")
    total = 0
    expected = {model.target for model in MODELS}
    actual = {model.target for model, _ in previews}
    if actual != expected:
        raise PreflightError("previews do not cover exactly the fixed model pins")
    for model, preview in previews:
        if preview.repo.casefold() != model.repo.casefold():
            raise PreflightError(f"{model.repo}: CLI returned a different repository")
        if preview.commit != model.commit:
            raise PreflightError(f"{model.repo}: commit drifted from the pinned revision")
        if preview.license.casefold() != "apache-2.0":
            raise PreflightError(f"{model.repo}: expected apache-2.0, got {preview.license!r}")
        if preview.gated:
            raise PreflightError(f"{model.repo}: gated repositories are not accepted")
        if preview.slug != f"archive/{model.repo.lower()}":
            raise PreflightError(f"{model.repo}: archive slug drifted")
        if preview.total_bytes != model.selected_bytes:
            raise PreflightError(
                f"{model.repo}: selected bytes drifted ({preview.total_bytes} != {model.selected_bytes})"
            )
        if preview.total_bytes >= MAX_TOTAL_BYTES:
            raise PreflightError(f"{model.repo}: selected bytes reach the 1 GB exercise limit")
        if not preview.builds:
            raise PreflightError(f"{model.repo}: preview selected no builds")
        for build in preview.builds:
            if build.size_bytes < MIN_PIECE_BYTES:
                raise PreflightError(
                    f"{model.repo}: selected build {build.id!r} is below {MIN_PIECE_BYTES} bytes"
                )
        total += preview.total_bytes
    if total >= MAX_TOTAL_BYTES:
        raise PreflightError(f"both selections total {total} bytes, reaching the 1 GB exercise limit")


def _json_output(call: Sequence[str]) -> tuple[int, dict[str, object]]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        exit_code = archiver_main(call)
    try:
        decoded = json.loads(buffer.getvalue())
    except json.JSONDecodeError as exc:
        raise E2EError("archiver did not print one JSON result") from exc
    if not isinstance(decoded, dict):
        raise E2EError("archiver JSON result was not an object")
    return exit_code, {str(key): value for key, value in decoded.items()}


def archiver_send(config_path: Path, targets: tuple[str, ...]) -> ArchiveResult:
    """Drive exactly ``targets`` through the installed archiver, then read its report."""
    run_code, run = _json_output(("--config", str(config_path), "run", "--send", "--only", *targets))
    report_code, report = _json_output(("--config", str(config_path), "report"))
    if report_code != 0:
        raise E2EError(f"archiver report exited {report_code}")
    return ArchiveResult(run_code, run, report)


def resume_command(config_path: Path, targets: Sequence[str]) -> list[str]:
    """The exact archiver call that only looks up and continues ``targets``.

    ``--limit 0`` disables discovery and ``--only`` restricts the run to the
    pending pins; saved transaction hashes are looked up, never re-sent.
    """
    return ["modelhub-archiver", "--config", str(config_path), "run", "--send",
            "--limit", "0", "--only", *targets]


def archiver_resume(config_path: Path, targets: tuple[str, ...]) -> ArchiveResult:
    """One bounded resume pass of the same archiver, restricted to ``targets``."""
    run_code, run = _json_output(resume_command(config_path, targets)[1:])
    report_code, report = _json_output(("--config", str(config_path), "report"))
    if report_code != 0:
        raise E2EError(f"archiver report exited {report_code}")
    return ArchiveResult(run_code, run, report)


def _rows(report: dict[str, object]) -> dict[tuple[str, str], dict[str, object]]:
    raw_rows = report.get("rows")
    if not isinstance(raw_rows, list):
        raise E2EError("archiver report has no rows list")
    found: dict[tuple[str, str], dict[str, object]] = {}
    for raw in raw_rows:
        if not isinstance(raw, dict):
            raise E2EError("archiver report contains a non-object row")
        repo, commit = raw.get("repo"), raw.get("hf_commit")
        if isinstance(repo, str) and isinstance(commit, str):
            found[(repo.casefold(), commit)] = {str(key): value for key, value in raw.items()}
    # Additive durable evidence (``report.progress.rows``); older reports lack it.
    progress = report.get("progress")
    extra = progress.get("rows") if isinstance(progress, dict) else None
    for raw in extra if isinstance(extra, list) else []:
        if not isinstance(raw, dict):
            continue
        repo, commit = raw.get("repo"), raw.get("hf_commit")
        if not isinstance(repo, str) or not isinstance(commit, str):
            continue
        row = found.get((repo.casefold(), commit))
        if row is not None:
            for key in _PROGRESS_FIELDS:
                if key in raw:
                    row[key] = raw[key]
    return found


def _timings(run: dict[str, object]) -> dict[tuple[str, str], list[dict[str, object]]]:
    raw_rows = run.get("rows")
    if not isinstance(raw_rows, list):
        raise E2EError("archiver run has no rows list")
    found: dict[tuple[str, str], list[dict[str, object]]] = {}
    for raw in raw_rows:
        if not isinstance(raw, dict):
            continue
        repo, commit, stages = raw.get("repo"), raw.get("hf_commit"), raw.get("timings")
        if not isinstance(repo, str) or not isinstance(commit, str) or not isinstance(stages, list):
            continue
        parsed = [{str(key): value for key, value in stage.items()} for stage in stages if isinstance(stage, dict)]
        found[(repo.casefold(), commit)] = parsed
    return found


def _tx_hashes(row: dict[str, object]) -> dict[str, list[str]]:
    def strings(value: object) -> list[str]:
        return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []

    hashes = {
        "filecoin": strings(row.get("filecoin_txs")),
        "repoCreate": strings([row.get("repo_create_tx")]),
        "commitPush": strings([row.get("commit_push_tx")]),
    }
    return {key: value for key, value in hashes.items() if value}


def _is_tx(value: object) -> bool:
    return (isinstance(value, str) and len(value) == 66 and value.startswith("0x")
            and all(char in _TX_HASH_CHARS for char in value[2:]))


def _transactions(row: dict[str, object] | None) -> list[dict[str, object]]:
    """Observed registry transactions from the report, one per hash.

    Only ``stage``, ``tx``, ``status`` and ``gas_paid_wei`` are read; extra proof
    fields are ignored. Malformed entries are dropped, never repaired or invented.
    """
    raw = None if row is None else row.get("transactions")
    if not isinstance(raw, list):
        return []
    found: dict[str, dict[str, object]] = {}
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        tx, status, stage = entry.get("tx"), entry.get("status"), entry.get("stage")
        if not _is_tx(tx) or status not in ("pending", "mined", "reverted"):
            continue
        assert isinstance(tx, str)
        gas = entry.get("gas_paid_wei")
        found.setdefault(tx.lower(), {
            "stage": stage if isinstance(stage, str) else None,
            "tx": tx,
            "status": status,
            "gasPaidWei": gas if type(gas) is int and gas >= 0 else None,
        })
    return list(found.values())


def _persisted_timings(row: dict[str, object] | None) -> list[dict[str, object]]:
    raw = None if row is None else row.get("stage_timings")
    if not isinstance(raw, list):
        return []
    keep = ("stage", "started_at", "ended_at", "seconds", "outcome")
    return [{key: entry.get(key) for key in keep} for entry in raw if isinstance(entry, dict)]


def classify(row: dict[str, object] | None, stopped_by: object) -> str:
    """One of completed, pending, budget_stop, blocked or failed for a report row."""
    if row is None:
        return FAILED
    stage, status = row.get("stage"), row.get("status")
    if stage == "registered" and status == "done":
        return COMPLETED
    if status == "blocked":
        return BLOCKED
    if status != "active":
        return FAILED
    intents = row.get("unresolved_intents")
    if isinstance(intents, list) and intents:
        return BLOCKED  # a send with no saved hash: never guessed or re-sent
    if any(tx["status"] == "pending" for tx in _transactions(row)):
        return PENDING
    if stopped_by is not None:
        return BUDGET_STOP
    return BLOCKED


def outcomes(archive: ArchiveResult) -> dict[str, str]:
    """Classify each fixed pin by ``target`` from one report."""
    rows = _rows(archive.report)
    stopped_by = archive.run.get("stopped_by")
    return {
        model.target: classify(rows.get((model.repo.casefold(), model.commit)), stopped_by)
        for model in MODELS
    }


def overall(states: dict[str, str]) -> str:
    """The worst per-model outcome."""
    for outcome in _SEVERITY:
        if outcome in states.values():
            return outcome
    return FAILED


def render_results(
    archive: ArchiveResult,
    preflight_seconds: dict[tuple[str, str], float],
    output: TextIO,
    *,
    resumes: Sequence[ArchiveResult] = (),
) -> bool:
    """Print per-stage and per-model JSON records, then one final JSON summary.

    The return value says whether every pinned row reached the registry; callers
    should return a non-zero process status when it is false.
    """
    final = resumes[-1] if resumes else archive
    report_rows = _rows(final.report)
    timings = _timings(archive.run)
    for later in resumes:
        for key, extra in _timings(later.run).items():
            timings[key] = [*timings.get(key, []), *extra]
    states = outcomes(final) if resumes else outcomes(archive)
    rendered: list[dict[str, object]] = []
    all_registered = True
    for model in MODELS:
        key = (model.repo.casefold(), model.commit)
        stages = [
            {"stage": "preflight", "seconds": preflight_seconds[key], "outcome": "ok"},
            *timings.get(key, []),
        ]
        for stage in stages:
            seconds = stage.get("seconds")
            print(json.dumps({"event": "stage", "repo": model.repo, **stage}, sort_keys=True), file=output)
            if not isinstance(seconds, (int, float)):
                all_registered = False
        row = report_rows.get(key)
        registered = bool(
            row is not None and row.get("stage") == "registered" and row.get("status") == "done"
        )
        all_registered &= registered
        record: dict[str, object] = {
            "event": "model",
            "repo": model.repo,
            "commit": model.commit,
            "registered": registered,
            "infoHash": None if row is None else row.get("info_hash"),
            "pieceCIDs": [] if row is None else row.get("piece_cids"),
            "bundleCID": None if row is None else row.get("bundle_cid"),
            "txHashes": {} if row is None else _tx_hashes(row),
            "stages": stages,
            "outcome": states[model.target],
            "transactions": _transactions(row),
            "persistedStages": _persisted_timings(row),
            "lastError": None if row is None or not isinstance(row.get("last_error"), str)
            else redact(str(row.get("last_error"))),
        }
        rendered.append(record)
        print(json.dumps(record, sort_keys=True), file=output)
    summary = {
        "event": "summary",
        "archiverExitCode": archive.exit_code,
        "resumeExitCodes": [later.exit_code for later in resumes],
        "registered": all_registered,
        "outcome": overall(states),
        "stoppedBy": final.run.get("stopped_by") if isinstance(final.run.get("stopped_by"), str) else None,
        "models": rendered,
    }
    print(json.dumps(summary, sort_keys=True), file=output)
    return all_registered


def resume_pending(
    archive: ArchiveResult,
    config_path: Path,
    attempts: int,
    wait: float,
    resume_runner: ArchiveRunner,
    sleep: Sleeper,
    output: TextIO,
) -> list[ArchiveResult]:
    """Bounded receipt look-ups for pins whose only problem is a pending receipt.

    Each pass runs the same archiver restricted to the pending pins with discovery
    off. Rows that are blocked, failed, budget-stopped or done are never touched,
    and nothing is resumed once any pin is in a worse state than pending.
    """
    results: list[ArchiveResult] = []
    current = archive
    for attempt in range(1, attempts + 1):
        states = outcomes(current)
        pending = tuple(target for target, outcome in states.items() if outcome == PENDING)
        if not pending or any(outcome not in (PENDING, COMPLETED) for outcome in states.values()):
            break
        sleep(wait)
        print(json.dumps({"event": "resume_attempt", "attempt": attempt, "targets": list(pending)},
                         sort_keys=True), file=output)
        try:
            current = resume_runner(config_path, pending)
        except (E2EError, ArchiverError, OSError, ValueError) as exc:
            # Stop looking; the last durable report still stands and the exact
            # resume instruction is printed by the caller.
            print(json.dumps({"event": "resume_error", "attempt": attempt,
                              "error": diagnostic(exc)}, sort_keys=True), file=output)
            break
        results.append(current)
    return results


def _secrets(config: Config | None) -> tuple[str, ...]:
    if config is None:
        return ()
    values = (
        config.chains.calibration.wallet_rpc_url,
        config.chains.calibration.read_rpc_url,
        config.chains.sepolia.wallet_rpc_url,
        config.chains.sepolia.read_rpc_url,
    )
    return tuple(sorted({value for value in values if value}, key=len, reverse=True))


def diagnostic(exc: BaseException, config: Config | None = None) -> str:
    """One short line naming the failure, with RPC URLs and other URLs removed."""
    if isinstance(exc, Refusal):
        text = f"preview refused ({exc.kind}): {exc}"
    elif isinstance(exc, (ConfigError, E2EError, ValueError, ArchiverError, OSError)):
        text = f"{type(exc).__name__}: {exc}"
    else:
        text = f"{type(exc).__name__}: unexpected failure"
    for secret in _secrets(config):
        text = text.replace(secret, "<redacted>")
    text = " ".join(redact(text).split())
    if len(text) > DIAGNOSTIC_LIMIT:
        text = text[: DIAGNOSTIC_LIMIT - 3] + "..."
    return text


def run(
    args: Sequence[str] | None = None,
    *,
    config_loader: ConfigLoader = load_config,
    previewer: Previewer = modelhub_previewer,
    archive_runner: ArchiveRunner = archiver_send,
    chain_id: ChainIdReader = rpc_chain_id,
    monotonic: MonotonicClock = time.monotonic,
    output: TextIO | None = None,
    resume_runner: ArchiveRunner = archiver_resume,
    sleep: Sleeper = time.sleep,
) -> int:
    """Execute the script with injectable ports for fake-only unit tests."""
    stream = sys.stdout if output is None else output
    try:
        parsed = _parser().parse_args(args)
    except SystemExit as exc:
        # Usage errors (including abbreviated --send) stop before any port is built.
        return exc.code if isinstance(exc.code, int) else 2
    config: Config | None = None
    try:
        config_path = Path(parsed.config)
        config = config_loader(config_path)
        if parsed.send is not True:
            plan = {
                "event": "plan",
                "sendRequired": True,
                "models": [
                    {"repo": model.repo, "commit": model.commit, "selectedBytes": model.selected_bytes}
                    for model in MODELS
                ],
                "chains": {"calibration": CALIBRATION_CHAIN_ID, "sepolia": SEPOLIA_CHAIN_ID},
            }
            print(json.dumps(plan, sort_keys=True), file=stream)
            return 0

        config.validate_for_send()
        check_limits(config)
        check_chains(config, chain_id)
        previews: list[tuple[TestModel, HfPreview]] = []
        preflight_seconds: dict[tuple[str, str], float] = {}
        for model in MODELS:
            start = monotonic()
            preview = previewer(config, model)
            elapsed = monotonic() - start
            previews.append((model, preview))
            preflight_seconds[(model.repo.casefold(), model.commit)] = max(0.0, elapsed)
        validate_previews(previews)
        archive = archive_runner(config_path, tuple(model.target for model in MODELS))
        resumes = resume_pending(
            archive, config_path, parsed.resume_attempts, parsed.resume_wait,
            resume_runner, sleep, stream,
        )
        final = resumes[-1] if resumes else archive
        state = overall(outcomes(final))
        if state == PENDING:
            # Printed before the per-model records so the summary stays the last line.
            pending = [target for target, outcome in outcomes(final).items() if outcome == PENDING]
            print(json.dumps({
                "event": "resume",
                "reason": "receipts still pending after bounded look-ups",
                "pending": pending,
                "command": resume_command(config_path, pending),
                "note": "re-run only this command later; it looks up saved hashes and never re-sends",
            }, sort_keys=True), file=stream)
        registered = render_results(archive, preflight_seconds, stream, resumes=resumes)
        if state == COMPLETED and registered and final.exit_code == 0:
            return 0
        return EXIT_CODES[state] if state != COMPLETED else 1
    except (ConfigError, E2EError, ValueError, Refusal) as exc:
        print(f"e2e error: {diagnostic(exc, config)}", file=sys.stderr)
        return 2
    except (ArchiverError, OSError) as exc:
        # CLI failures, ambiguous CLI outcomes and transport errors: no traceback.
        print(f"e2e error: {diagnostic(exc, config)}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - last-resort sanitized diagnostic
        print(f"e2e error: {diagnostic(exc, config)}", file=sys.stderr)
        return 1


def main() -> int:
    """Console entry point."""
    return run()


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ArchiveResult", "CALIBRATION_CHAIN_ID", "E2EError", "LimitError", "MIN_DISCOVERY_LIMIT",
    "MODELS", "MIN_PIECE_BYTES", "PreflightError", "SEPOLIA_CHAIN_ID", "TestModel",
    "archiver_resume", "archiver_send", "check_chains", "classify", "outcomes", "overall",
    "resume_command", "resume_pending", "BLOCKED", "BUDGET_STOP", "COMPLETED", "EXIT_CODES",
    "FAILED", "PENDING", "check_limits", "diagnostic", "modelhub_previewer", "render_results", "rpc_chain_id", "run", "validate_previews",
]
