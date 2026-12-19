"""CLI transcripts with the pinned CLI's JSON fields and temporary output files."""

import hashlib
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from modelhub_archiver.core.config import Budgets, Calibration, Sepolia, load_config
from modelhub_archiver.core.model import Row
from modelhub_archiver.core.ports import CliResult
from modelhub_archiver.ingest import revision_dir
from modelhub_archiver.modelhub.commands import ZERO_BYTES32
from modelhub_archiver.pipeline import Engine, Ports, build_engine_from
from tests.calibration.fakes import FakeCalibration
from modelhub_archiver.testing.fakes import (
    FakeBundlePublisher, FakeCliRunner, FakeClock, FakeDenylist, FakeDisk,
    FakeHubClient, FakeRegistryChain, commit_pushed, registry_receipt, repo_created,
)

NOW = datetime(2026, 12, 19, 12, tzinfo=UTC)
REPO = "owner/model"
A, B = "a" * 40, "b" * 40
CID = "bafkreitestbundle"
PIECE = "bafkpiecetest"
INFO = "c" * 40
REPO_ID = "0x" + "11" * 32
HEAD1, HEAD2 = "0x" + "22" * 32, "0x" + "33" * 32
CREATE_TX, PUSH_TX, NEXT_TX = ("0x" + c * 64 for c in ("4", "5", "6"))
SENDER, REGISTRY = "0x" + "77" * 20, "0x" + "88" * 20
#: The dedicated Sepolia sender's balance: above each fee estimate, within the caps.
WALLET_WEI = 10**6
DIGEST = hashlib.sha256(b"{}").hexdigest()


def preview(repo: str = REPO, commit: str = A, size: int = 17) -> dict[str, object]:
    return dict(ok=True, repo=repo, revision="main", commit=commit, license="mit",
                gated=False, slug="archive/" + repo.lower(),
                source=f"https://huggingface.co/{repo}/tree/{commit}",
                files=1, totalBytes=size, downloaded=False,
                builds=[dict(id="main", format="safetensors", files=1, sizeBytes=size)])


def filecoin_plan(size: int = 17) -> dict[str, object]:
    return dict(network="calibration", chainId=314159, copies=2, totalBytes=size,
                shards=[dict(label="main/weights", sizeBytes=size, sha256="d" * 64)])


class WritingCli(FakeCliRunner):
    """The fake program writes only the outputs named by its scripted result."""

    def run(self, args: Sequence[str], timeout: int) -> CliResult:
        result = super().run(args, timeout)
        data = result.json
        if result.exit_code == 0 and isinstance(data, dict):
            if data.get("downloaded"):
                files = Path(data["outDir"])
                files.mkdir(parents=True, exist_ok=True)
                (files / "weights.safetensors").write_bytes(b"x" * data["totalBytes"])
                (files / "README.md").write_text("model card", encoding="utf-8")
                Path(data["manifest"]).write_bytes(b"{}")
            if data.get("writtenManifest"):
                Path(data["writtenManifest"]).write_bytes(b"{}")
            for torrent in data.get("torrents", []):
                Path(torrent["torrent"]).write_bytes(b"torrent bytes")
            if "--bundle-out" in args:
                Path(args[args.index("--bundle-out") + 1]).write_bytes(b"{}")
        return result


class PipelineCase(TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Canonical: revision_dir resolves data_dir (macOS /tmp is /private/tmp).
        self.base = Path(tmp.name).resolve()
        config = load_config(Path(__file__).resolve().parents[2] / "config/archiver.example.toml")
        self.config = replace(
            config,
            paths=replace(config.paths, data_dir=self.base / "data", database=self.base / "state.db",
                          watch_dir=self.base / "watch", denylist=self.base / "denylist"),
            chains=replace(config.chains,
                           calibration=Calibration("https://cal-wallet.example", "https://cal-read.example", SENDER),
                           sepolia=Sepolia("https://sep-wallet.example", "https://sep-read.example",
                                           SENDER, REGISTRY, "BASE")),
            budgets=Budgets(10**20, 10**20, 10**9, 10**9),
            seeding=replace(config.seeding, enabled=False),
            pin=replace(config.pin, provider="kubo"),
        )
        self.config.paths.denylist.touch()
        self.cli = WritingCli()
        self.hub = FakeHubClient()
        self.chain = FakeRegistryChain()
        self.clock = FakeClock()
        self.disk = FakeDisk()
        self.denylist = FakeDenylist()
        self.publisher = FakeBundlePublisher()
        for _ in range(2000):
            self.clock.queue("now", NOW)
            self.denylist.queue("is_denied", False)
        for _ in range(100):
            self.disk.queue("free_bytes", 10**12)
        self.calibration = FakeCalibration()
        self.ports = Ports(self.hub, self.cli, self.chain, self.clock, self.disk,
                           self.denylist, self.publisher, calibration=self.calibration)
        self.engines: list[Engine] = []
        self.addCleanup(self.close_all)
        self.engine = self.build()

    def close_all(self) -> None:
        for engine in self.engines:
            engine.close()

    def build(self) -> Engine:
        engine = build_engine_from(self.config, self.ports)
        self.engines.append(engine)
        return engine

    def reopen(self) -> None:
        self.engine.close()
        self.engines.remove(self.engine)
        self.engine = self.build()

    def queue_preview(self, repo: str = REPO, commit: str = A, size: int = 17) -> None:
        self.cli.queue(["hf", "import", repo], CliResult(0, preview(repo, commit, size), ""))

    def script(
        self, repo: str = REPO, commit: str = A, *, existing: bool = False,
        parent: str = ZERO_BYTES32, head: str = HEAD1, tx: str = PUSH_TX,
        returned_cid: str = CID, registry: bool = True,
    ) -> None:
        self.queue_preview(repo, commit)
        root = revision_dir(self.config.paths.data_dir, Row(repo, commit))
        download = dict(preview(repo, commit), downloaded=True, fetched=1, kept=0,
                        hfSha256Matched=1, blobIdMatched=0, outDir=str(root / "files"),
                        manifest=str(root / "manifest.json"), manifestSha256=DIGEST)
        self.cli.queue(["hf", "import", f"{repo}@{commit}"], CliResult(0, download, ""))
        torrent = dict(id="main", infoHash=INFO, name="model", multiFile=True,
                       pieceLength=16, pieces=2, sizeBytes=17, magnet="magnet:?xt=test",
                       torrent=str(root / "torrents" / "main.torrent"))
        self.cli.queue(["torrent", "create", str(root / "manifest.json")], CliResult(0, dict(
            ok=True, manifest=str(root / "manifest.json"), torrents=[torrent],
            writtenManifest=str(root / "torrent.json"), writtenManifestSha256=DIGEST), ""))
        self.cli.queue(["filecoin", "upload", str(root / "torrent.json")], CliResult(
            0, dict(filecoin_plan(), ok=True, sent=False), ""))
        file = dict(label="main/weights", pieceCid=PIECE, size="17", complete=True,
                    requestedCopies=2, copies=[dict(providerId=i, dataSetId=9, pieceId="1", role="primary")
                                              for i in (1, 2)])
        self.cli.queue(["filecoin", "upload", str(root / "torrent.json")], CliResult(0, dict(
            filecoin_plan(), ok=True, sent=True, payer=SENDER, files=[file], fundingTx=None,
            writtenManifest=str(root / "filecoin.json"), writtenManifestSha256=DIGEST), ""))
        self.cli.queue(["pin", str(root / "filecoin.json")], CliResult(0, dict(
            published=False, manifestCID=CID, provider="dry-run"), ""))
        self.cli.queue(["pin", str(root / "filecoin.json")], CliResult(0, dict(
            published=True, manifestCID=returned_cid, provider="ipfs"), ""))
        if not registry:
            return
        slug = "archive/" + repo
        self.chain.queue("repo_id_of", REPO_ID if existing else ZERO_BYTES32, slug)
        if existing:
            self.chain.queue("repo_exists", True, REPO_ID)
        else:
            self.chain.queue("repo_id_of", REPO_ID, slug)
            self.chain.queue("estimate_fee_wei", 1000)
            self.chain.queue("balance_wei", WALLET_WEI, SENDER)
            self.chain.queue("receipt", registry_receipt(
                1, 10, 3, NOW, sender=SENDER, registry=REGISTRY,
                events=[repo_created(REGISTRY, REPO_ID, SENDER, slug)]), CREATE_TX)
            self.cli.queue(["repo", "create"], CliResult(0, dict(
                sent=True, method="createRepo", to=REGISTRY, txHash=CREATE_TX, repoId=REPO_ID), ""))
        self.chain.queue("head_of", parent, REPO_ID)
        self.chain.queue("head_of", head, REPO_ID)
        self.chain.queue("estimate_fee_wei", 1000)
        self.chain.queue("balance_wei", WALLET_WEI, SENDER)
        self.chain.queue("receipt", registry_receipt(
            1, 20, 3, NOW, sender=SENDER, registry=REGISTRY,
            events=[commit_pushed(REGISTRY, REPO_ID, head, parent, SENDER, CID)]), tx)
        self.cli.queue(["commit", "push"], CliResult(0, dict(
            sent=True, method="pushCommit", to=REGISTRY, txHash=tx), ""))

    def args(self) -> list[tuple[str, ...]]:
        return [call.args[0] for call in self.cli.calls]  # type: ignore[misc]
