"""Real app/engine/SQLite; scripted external ports and temporary local files.

CLI fields/arguments follow modelhub-cli at
52fa7147737b82518e279953b16fff5dee46dcd4 (hf.py, torrent.py, filecoin.py,
pin.py and registry.py). Values below are offline fixtures, never credentials.
No command builder or pipeline stage is replaced by this harness.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
from collections.abc import Sequence
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest import TestCase
from unittest.mock import patch

from modelhub_archiver.app import main
from modelhub_archiver.adapters import FileDenylist
from modelhub_archiver.core.config import Budgets, Calibration, Config, Sepolia, load_config
from modelhub_archiver.core.model import Row, Stage
from modelhub_archiver.core.ports import CliResult, Model, Receipt
from modelhub_archiver.ingest import revision_dir
from modelhub_archiver.modelhub.commands import ZERO_BYTES32
from modelhub_archiver.pipeline import Engine, Ports, build_engine_from
from modelhub_archiver.publish.registry import DEFAULT_CREATE_GAS, DEFAULT_PUSH_GAS
from modelhub_archiver.state import Event, StateStore
from tests.calibration.fakes import FakeCalibration
from modelhub_archiver.testing.fakes import (
    FakeBundlePublisher, FakeCliRunner, FakeClock, FakeDisk, FakeHubClient, FakeRegistryChain,
    commit_pushed, registry_receipt, repo_created,
)

PROJECT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
REPO, OTHER = "scenario/model", "scenario/second"
A, B = "a" * 40, "b" * 40
SIZE = 256  # above the CLI's minimum Filecoin piece size
MANIFEST = b"{}"
DIGEST = hashlib.sha256(MANIFEST).hexdigest()
WEIGHTS = b"x" * SIZE
WEIGHTS_SHA = hashlib.sha256(WEIGHTS).hexdigest()
INFO = "c" * 40
# Real-shaped immutable identifiers returned by the offline transcripts.
CID = "bafkreiet5yke4muhclkxo224lv77imzbqmmjbhr6apd4ibzd3oshc4zyze"
OTHER_CID = "bafkreihdwdcefgh4dqkjv67uzcmw7ojee6xedzdetojuzjevtenxquvyku"
PIECE = "bafkzcib" + "a" * 52
REPO_ID = "0x" + "11" * 32
HEAD1, HEAD2 = "0x" + "22" * 32, "0x" + "33" * 32
CREATE_TX, PUSH_TX, NEXT_TX, FUND_TX = ("0x" + digit * 64 for digit in ("4", "5", "6", "9"))
SENDER, REGISTRY = "0x" + "77" * 20, "0x" + "88" * 20
CREATE_COST, PUSH_COST, DEPOSIT = 30, 60, 10**15
TORRENT_BYTES = b"offline torrent fixture"


def preview(repo: str = REPO, commit: str = A, size: int = SIZE) -> dict[str, object]:
    return dict(ok=True, repo=repo, revision="main", commit=commit, license="mit",
                gated=False, slug="archive/" + repo.lower(),
                source=f"https://huggingface.co/{repo}/tree/{commit}",
                files=1, totalBytes=size, downloaded=False,
                builds=[dict(id="main", format="safetensors", files=1, sizeBytes=size)])


def filecoin_plan() -> dict[str, object]:
    return dict(network="calibration", chainId=314159, copies=2, totalBytes=SIZE,
                shards=[dict(label="main/weights", sizeBytes=SIZE, sha256=WEIGHTS_SHA)])


class Crash(BaseException):
    """An interruption that normal per-row Exception handling must not swallow."""


class MovingClock(FakeClock):
    """An explicitly movable UTC clock, without sleeping or an expiring queue."""

    def __init__(self) -> None:
        super().__init__()
        self.instant = NOW

    def now(self) -> datetime:
        self.queue("now", self.instant)
        return super().now()


class AvailableDisk(FakeDisk):
    def free_bytes(self, path: Path) -> int:
        self.queue("free_bytes", 10**12, path)
        return super().free_bytes(path)


class TranscriptCli(FakeCliRunner):
    """Reject nonexact argv; successful scripted replies create named local outputs."""

    def __init__(self) -> None:
        super().__init__()
        self.expected: set[tuple[str, ...]] = set()

    def expect(self, args: Sequence[str], result: CliResult | BaseException) -> None:
        self.expected.add(tuple(args))
        self.queue(args, result)

    def run(self, args: Sequence[str], timeout: int) -> CliResult:
        if tuple(args) not in self.expected:
            raise AssertionError("CLI arguments differ from the scripted command")
        result = super().run(args, timeout)
        data = result.json
        if result.exit_code == 0 and isinstance(data, dict):
            if data.get("downloaded") is True:
                directory = Path(data["outDir"])
                directory.mkdir(parents=True, exist_ok=True)
                (directory / "weights.safetensors").write_bytes(WEIGHTS)
                Path(data["manifest"]).write_bytes(MANIFEST)
            if data.get("writtenManifest"):
                Path(data["writtenManifest"]).write_bytes(MANIFEST)
            for torrent in data.get("torrents", []):
                Path(torrent["torrent"]).write_bytes(TORRENT_BYTES)
            if "--bundle-out" in args:
                Path(args[args.index("--bundle-out") + 1]).write_bytes(MANIFEST)
        return result


@dataclass(frozen=True)
class Invocation:
    code: int
    stdout: str
    stderr: str

    def json(self) -> dict[str, object]:
        value: object = json.loads(self.stdout)
        if not isinstance(value, dict):
            raise AssertionError("expected a JSON object")
        return cast(dict[str, object], value)


class ScenarioCase(TestCase):
    """A new engine and DB connection for every invocation of the real app."""

    def setUp(self) -> None:
        scratch = PROJECT / "test" / "scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        temporary = TemporaryDirectory(prefix="scenario-", dir=scratch)
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        base = load_config(PROJECT / "config" / "archiver.example.toml")
        self.config = replace(
            base,
            paths=replace(base.paths, data_dir=self.base / "data", database=self.base / "state.db",
                          watch_dir=self.base / "watch", denylist=self.base / "denylist"),
            chains=replace(base.chains,
                           calibration=Calibration("https://cal-wallet.invalid/scenario-rpc",
                                                   "https://cal-read.invalid/scenario-rpc", SENDER),
                           sepolia=Sepolia("https://sep-wallet.invalid/scenario-rpc",
                                           "https://sep-read.invalid/scenario-rpc", SENDER, REGISTRY, "BASE")),
            budgets=Budgets(10**20, 10**20, 10**9, 10**9),
            seeding=replace(base.seeding, enabled=False),
            filecoin=replace(base.filecoin, fund=True),
            pin=replace(base.pin, provider="kubo", kubo_api_url="https://kubo.invalid"),
        )
        self.config.paths.denylist.write_text("", encoding="utf-8")
        self.config_path = self.base / "archiver.toml"
        self.cli = TranscriptCli()
        self.hub = FakeHubClient()
        self.chain = FakeRegistryChain()
        self.clock = MovingClock()
        self.disk = AvailableDisk()
        self.publisher = FakeBundlePublisher()
        # The payer holds exactly one deposit; the Pay account starts empty and each
        # funded upload locks its whole verified deposit (FUND_TX moves DEPOSIT).
        self.calibration = FakeCalibration(wallet=DEPOSIT, deposits={FUND_TX: DEPOSIT})
        self.ports = Ports(self.hub, self.cli, self.chain, self.clock, self.disk,
                           FileDenylist(self.config.paths.denylist), self.publisher,
                           calibration=self.calibration)
        self.invocations: list[Invocation] = []
        self.engines_built = 0
        self.crash_at: Stage | None = None
        # A regression in wiring must fail locally, never touch a real service.
        guards = ExitStack()
        self.addCleanup(guards.close)
        for target in ("socket.socket.connect", "socket.socket.connect_ex",
                       "urllib.request.urlopen", "subprocess.Popen", "time.sleep",
                       "modelhub_archiver.modelhub.runner.SubprocessRunner.run"):
            guards.enter_context(patch(target, side_effect=AssertionError("external effect in scenario")))

    def write_config(self) -> None:
        sections: list[str] = []

        def table(name: str, values: dict[str, object]) -> None:
            sections.append(f"[{name}]")
            for key, value in values.items():
                if not isinstance(value, dict):
                    sections.append(f"{key} = {json.dumps(str(value) if isinstance(value, Path) else value)}")
            for key, value in values.items():
                if isinstance(value, dict):
                    table(name + "." + key, value)

        for name, value in asdict(self.config).items():
            table(name, value)
        self.config_path.write_text("\n".join(sections) + "\n", encoding="utf-8")

    def invoke(self, *args: str) -> Invocation:
        self.write_config()
        stdout, stderr = io.StringIO(), io.StringIO()
        root_logger = logging.getLogger()
        handlers, level = root_logger.handlers[:], root_logger.level
        with ExitStack() as stack:
            def factory(config: Config) -> Engine:
                self.assertEqual(config, self.config)
                engine = build_engine_from(config, self.ports)
                self.engines_built += 1
                if self.crash_at is not None:
                    original = engine.store.log_event

                    def event(repo: str, hf_commit: str, stage: str, started_at: datetime,
                              ended_at: datetime, outcome: str, detail: str = "", kind: str = "stage") -> int:
                        result = original(repo, hf_commit, stage, started_at, ended_at, outcome, detail, kind)
                        if kind == "pipeline" and stage == f"pipeline.{self.crash_at}":
                            self.assertFalse(engine.store.connection.in_transaction)
                            self.crash_at = None
                            raise Crash("interrupted after a durable stage")
                        return result

                    stack.enter_context(patch.object(engine.store, "log_event", side_effect=event))
                return engine

            try:
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    code = main(("--config", str(self.config_path), *args), factory)
            finally:
                # app.main configures root logging; leave other test classes' handlers intact.
                for handler in root_logger.handlers[:]:
                    root_logger.removeHandler(handler)
                    handler.close()
                root_logger.handlers = handlers
                root_logger.setLevel(level)
        result = Invocation(code, stdout.getvalue(), stderr.getvalue())
        self.invocations.append(result)
        return result

    def run_send(self, *repos: str) -> Invocation:
        return self.invoke("run", "--send", "--only", *(repos or (REPO,)))

    def report(self) -> dict[str, object]:
        result = self.invoke("report")
        self.assertEqual(result.code, 0, result.stderr)
        return result.json()

    def row(self, repo: str = REPO, commit: str = A) -> dict[str, object]:
        rows = cast(list[dict[str, object]], self.report()["rows"])
        found = [row for row in rows if row["repo"] == repo and row["hf_commit"] == commit]
        self.assertEqual(len(found), 1)
        return found[0]

    def events(self, repo: str = REPO, commit: str = A) -> list[Event]:
        # Read-only observation of the durable log, never stage fabrication.
        store = StateStore(self.config.paths.database, self.clock)
        try:
            return store.events(repo, commit)
        finally:
            store.close()

    def root(self, repo: str = REPO, commit: str = A) -> Path:
        return revision_dir(self.config.paths.data_dir, Row(repo, commit))

    def args(self, *prefix: str) -> list[tuple[str, ...]]:
        commands = [cast(tuple[str, ...], call.args[0]) for call in self.cli.calls]
        return [args for args in commands if args[:len(prefix)] == prefix]

    def set_budget(self, name: str, cap: int) -> None:
        self.config = replace(self.config, budgets=replace(self.config.budgets, **{name: cap}))

    def totals(self) -> dict[str, object]:
        return cast(dict[str, dict[str, object]], self.report())["totals"]

    def budget(self, name: str) -> dict[str, object]:
        return cast(dict[str, dict[str, object]], self.report()["budgets"])[name]

    def queue_listing(self, *repos: str) -> None:
        self.hub.queue("models", [Model(repo, 1000 - index, "text-generation")
                                  for index, repo in enumerate(repos)], self.config.discovery.limit)

    def queue_preview(self, repo: str = REPO, commit: str = A, *, pinned: bool = False,
                      result: CliResult | BaseException | None = None) -> None:
        self.cli.expect(["hf", "import", f"{repo}@{commit}" if pinned else repo],
                        result or CliResult(0, preview(repo, commit), ""))

    def download_args(self, repo: str = REPO, commit: str = A, size: int = SIZE) -> list[str]:
        # --max-bytes is bounded by the persisted preview size and the current config.
        root = self.root(repo, commit)
        bound = min(size, self.config.discovery.max_bytes_per_repo)
        return ["hf", "import", f"{repo}@{commit}", "--max-bytes", str(bound),
                "--out-dir", str(root / "files"), "--manifest-out", str(root / "manifest.json"), "--download"]

    def queue_download(self, repo: str = REPO, commit: str = A,
                       result: CliResult | BaseException | None = None) -> None:
        root = self.root(repo, commit)
        data = dict(preview(repo, commit), downloaded=True, fetched=1, kept=0, hfSha256Matched=1,
                    blobIdMatched=0, outDir=str(root / "files"), manifest=str(root / "manifest.json"),
                    manifestSha256=DIGEST)
        self.cli.expect(self.download_args(repo, commit), result or CliResult(0, data, ""))

    def queue_torrent(self, repo: str = REPO, commit: str = A,
                      result: CliResult | BaseException | None = None) -> None:
        root = self.root(repo, commit)
        args = ["torrent", "create", str(root / "manifest.json"), str(root / "files"),
                "--out-dir", str(root / "torrents")]
        for tracker in self.config.torrent.trackers:
            args += ["--tracker", tracker]
        args += ["--write-manifest", str(root / "torrent.json")]
        data = dict(ok=True, manifest=str(root / "manifest.json"), torrents=[dict(
            id="main", infoHash=INFO, name="model", multiFile=True, pieceLength=262144,
            pieces=1, sizeBytes=SIZE, magnet="magnet:?xt=urn:btih:" + INFO,
            torrent=str(root / "torrents" / "main.torrent"))],
            writtenManifest=str(root / "torrent.json"), writtenManifestSha256=DIGEST)
        self.cli.expect(args, result or CliResult(0, data, ""))

    def filecoin_args(self, repo: str = REPO, commit: str = A, *, send: bool = True,
                      fund: bool = False) -> list[str]:
        root = self.root(repo, commit)
        args = ["filecoin", "upload", str(root / "torrent.json"), str(root / "files"),
                "--network", "calibration"]
        if not send:
            return args + ["--dry-run"]
        args += ["--send", "--parallel", "4", "--https-mirrors", "--write-manifest", str(root / "filecoin.json"),
                 "--rpc-url", self.config.chains.calibration.wallet_rpc_url, "--from", SENDER]
        return args + (["--fund"] if fund else [])

    def queue_filecoin(self, repo: str = REPO, commit: str = A, *, deposit: int | None = None,
                       funded: bool = True, complete: bool = True) -> None:
        root = self.root(repo, commit)
        self.cli.expect(self.filecoin_args(repo, commit, send=False),
                        CliResult(0, dict(filecoin_plan(), ok=True, sent=False), ""))
        if deposit is not None:
            self.cli.expect(self.filecoin_args(repo, commit), CliResult(1, dict(
                filecoin_plan(), ok=False, sent=False,
                funding=dict(depositUSDFCBaseUnits=str(deposit), includesApproval=True)),
                "error: nothing was uploaded. Re-run with --fund to allow it."))
            if not funded:
                return
        data = dict(filecoin_plan(), ok=complete, sent=True, payer=SENDER,
                    fundingTx=FUND_TX if deposit is not None else None,
                    files=[dict(label="main/weights", pieceCid=PIECE, size=str(SIZE), complete=complete,
                                requestedCopies=2, failedAttempts=[], copies=[dict(
                                    providerId=i, dataSetId=9, pieceId="1", role="primary" if i == 1 else "secondary",
                                    retrievalUrl=f"https://provider{i}.invalid/piece")
                                    for i in ((1, 2) if complete else (1,))])],
                    writtenManifest=str(root / "filecoin.json") if complete else None,
                    writtenManifestSha256=DIGEST if complete else None)
        if not complete:
            data["incomplete"] = ["main/weights"]
        self.cli.expect(self.filecoin_args(repo, commit, fund=deposit is not None),
                        CliResult(0 if complete else 1, data, ""))

    def queue_pin(self, repo: str = REPO, commit: str = A, *, cid: str = CID,
                  returned: str | None = None) -> None:
        root = self.root(repo, commit)
        bundle = root / f"{repo.replace('/', '--')}@{commit}.bundle.json"
        self.cli.expect(["pin", str(root / "filecoin.json"), "--provider", "dry-run", "--bundle-out", str(bundle)],
                        CliResult(0, dict(published=False, manifestCID=cid, provider="dry-run"), ""))
        if self.config.pin.provider == "pinata":
            self.publisher.queue("publish", returned or cid, bundle)
        else:
            self.cli.expect(["pin", str(root / "filecoin.json"), "--provider", "ipfs",
                             "--endpoint", self.config.pin.kubo_api_url, "--send"],
                            CliResult(0, dict(published=True, manifestCID=returned or "ipfs://" + cid,
                                              provider="ipfs"), ""))

    def queue_registry(self, repo: str = REPO, *, existing: bool = False, parent: str = ZERO_BYTES32,
                       head: str = HEAD1, tx: str = PUSH_TX, cid: str = CID,
                       stop: bool = False, pending: bool = False,
                       sender_balance: int | None = None) -> None:
        """Script one registry publication. ``sender_balance`` is the dedicated sender's
        balance at the first read; by default exactly what this revision's writes
        cost, and every write is bounded by it (publish/registry.py)."""
        balance = sender_balance if sender_balance is not None else (
            PUSH_COST if existing else CREATE_COST + PUSH_COST)
        self.chain.queue("repo_id_of", REPO_ID if existing else ZERO_BYTES32, "archive/" + repo)
        wallet = ["--rpc-url", self.config.chains.sepolia.wallet_rpc_url,
                  "--from", SENDER, "--registry", REGISTRY, "--send"]
        if existing:
            self.chain.queue("repo_exists", True, REPO_ID)
        else:
            self.chain.queue("estimate_fee_wei", CREATE_COST, DEFAULT_CREATE_GAS)
            self.chain.queue("balance_wei", balance, SENDER)
            balance -= CREATE_COST
            if stop:
                return
            self.chain.queue("receipt", registry_receipt(
                1, 10, 3, self.clock.instant, sender=SENDER, registry=REGISTRY,
                events=[repo_created(REGISTRY, REPO_ID, SENDER, "archive/" + repo)]), CREATE_TX)
            self.chain.queue("repo_id_of", REPO_ID, "archive/" + repo)
            self.cli.expect(["repo", "create", "--slug", "archive/" + repo, "--relation", "BASE", *wallet],
                            CliResult(0, dict(sent=True, method="createRepo", to=REGISTRY,
                                              txHash=CREATE_TX, repoId=REPO_ID), ""))
        self.chain.queue("head_of", parent, REPO_ID)
        self.chain.queue("estimate_fee_wei", PUSH_COST, DEFAULT_PUSH_GAS)
        self.chain.queue("balance_wei", balance, SENDER)
        if stop:
            return
        self.chain.queue("receipt", None if pending else registry_receipt(
            1, 20, 3, self.clock.instant, sender=SENDER, registry=REGISTRY,
            events=[commit_pushed(REGISTRY, REPO_ID, head, parent, SENDER, cid)]), tx)
        if not pending:
            self.chain.queue("head_of", head, REPO_ID)
        self.cli.expect(["commit", "push", "--repo-id", REPO_ID, "--parent-hash", parent,
                         "--manifest-cid", cid, *wallet],
                        CliResult(0, dict(sent=True, method="pushCommit", to=REGISTRY, txHash=tx), ""))

    def script(self, repo: str = REPO, commit: str = A, *, existing: bool = False,
               parent: str = ZERO_BYTES32, head: str = HEAD1, tx: str = PUSH_TX,
               cid: str = CID, returned: str | None = None, registry: bool = True,
               deposit: int | None = None) -> None:
        self.queue_preview(repo, commit)
        self.queue_download(repo, commit)
        self.queue_torrent(repo, commit)
        self.queue_filecoin(repo, commit, deposit=deposit)
        self.queue_pin(repo, commit, cid=cid, returned=returned)
        if registry:
            self.queue_registry(repo, existing=existing, parent=parent, head=head, tx=tx, cid=cid)

    def assert_done(self, result: Invocation, count: int = 1) -> None:
        self.assertEqual(result.code, 0, result.stderr + result.stdout)
        summary = result.json()
        self.assertEqual(summary["done"], count, result.stdout)
        self.assertEqual(summary["blocked"], 0, result.stdout)
        self.assertIsNone(summary["stopped_by"])

    def assert_budget_stop(self, result: Invocation, name: str, stage: Stage,
                           repo: str = REPO, commit: str = A) -> None:
        self.assertEqual(result.code, 3, result.stderr + result.stdout)
        self.assertEqual(result.json()["stopped_by"], name)
        row = self.row(repo, commit)
        self.assertEqual((row["stage"], row["status"]), (stage.value, "active"))
        self.assertIn(name, str(row["last_error"]))
        self.assertNotIn("Traceback", result.stderr)


def push_receipt(at: datetime, *, parent: str = ZERO_BYTES32, head: str = HEAD1,
                 cid: str = CID, gas: int = 20, price: int = 3) -> Receipt:
    """A mined commit push of the scenario repo with its CommitPushed evidence."""
    return registry_receipt(1, gas, price, at, sender=SENDER, registry=REGISTRY,
                            events=[commit_pushed(REGISTRY, REPO_ID, head, parent, SENDER, cid)])
