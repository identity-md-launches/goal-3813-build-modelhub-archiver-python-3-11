"""Wire the landed adapters and Steps; construction never connects to a chain."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..adapters.calibration import CalibrationReads, JsonRpcCalibration, LazyCalibration
from ..adapters import (
    FileDenylist, HfHubClient, PinataBundlePublisher, SystemClock, SystemDisk,
    Web3RegistryChain,
)
from ..core.config import Config
from ..core.errors import ArchiverError
from ..core.model import Row, Stage
from ..core.ports import (
    BundlePublisher, CliRunner, Clock, Denylist, Disk, HubClient, Receipt,
    RegistryChain, Step,
)
from ..ingest import DownloadStep, revision_dir
from ..modelhub.runner import SubprocessRunner
from ..publish import PinStep, RegistryStep
from ..state import BudgetLedger, StateStore
from ..storage import FilecoinStep, TorrentStep
from ._recovery import Recovery
from ._redact import SafeCli
from .engine import Engine


@dataclass(frozen=True)
class Ports:
    """All external effects, supplied explicitly for offline tests.

    SQLite and managed files remain real, under Config.paths (use a temporary
    directory in tests). A publisher is required only for the pinata provider.
    Without ``calibration`` the Filecoin step reads Calibration through a lazy
    JSON-RPC reader on ``chains.calibration.read_rpc_url``, built on first send.
    """

    hub: HubClient
    cli: CliRunner
    chain: RegistryChain
    clock: Clock
    disk: Disk
    denylist: Denylist
    publisher: BundlePublisher | None = None
    calibration: CalibrationReads | None = None


class _LazyChain(RegistryChain):
    def __init__(self, factory: Callable[[], RegistryChain]) -> None:
        self._factory = factory
        self._value: RegistryChain | None = None

    def _get(self) -> RegistryChain:
        if self._value is None:
            self._value = self._factory()
        return self._value

    def repo_id_of(self, slug: str) -> str:
        return self._get().repo_id_of(slug)

    def repo_exists(self, repo_id: str) -> bool:
        return self._get().repo_exists(repo_id)

    def head_of(self, repo_id: str) -> str:
        return self._get().head_of(repo_id)

    def estimate_fee_wei(self, gas_limit: int) -> int:
        return self._get().estimate_fee_wei(gas_limit)

    def balance_wei(self, address: str) -> int:
        return self._get().balance_wei(address)

    def receipt(self, tx: str) -> Receipt | None:
        return self._get().receipt(tx)


@dataclass
class _RevisionPin(Step):
    config: Config
    store: StateStore
    cli: CliRunner
    publisher: BundlePublisher | None
    manifest_of: Callable[[Row], Path]
    digest_of: Callable[[Row], str | None]

    @property
    def from_stage(self) -> Stage:
        return Stage.FILECOIN

    def run(self, row: Row, send: bool) -> Row:
        root = revision_dir(self.config.paths.data_dir, row)
        readme = root / "files" / "README.md"
        if readme.resolve() != readme:
            raise ArchiverError("unsafe downloaded README path")
        step = PinStep(
            self.store, self.cli, provider=self.config.pin.provider,
            manifest_of=self.manifest_of,
            readme_of=lambda _: readme if readme.is_file() else None,
            bundle_dir=root, timeout=self.config.cli.timeout_seconds,
            kubo_api_url=self.config.pin.kubo_api_url, publisher=self.publisher,
            manifest_digest_of=self.digest_of,
        )
        return step.run(row, send)


def build_engine_from(config: Config, ports: Ports) -> Engine:
    """Build the real Steps with supplied ports; the returned engine owns the DB."""
    if config.pin.provider == "pinata" and ports.publisher is None:
        raise ValueError("pinata provider requires Ports.publisher")
    config.paths.database.parent.mkdir(parents=True, exist_ok=True)
    store = StateStore(config.paths.database, ports.clock)
    try:
        ledger = BudgetLedger(store, config.budgets, ports.clock, ports.disk)
        cli = SafeCli(ports.cli)

        def root_of(row: Row) -> Path:
            return revision_dir(config.paths.data_dir, row)

        download = DownloadStep(config, store, cli, ports.denylist, ledger)
        torrent = TorrentStep(config, store, cli, root_of)
        reads = ports.calibration
        if reads is None:
            read_url = config.chains.calibration.read_rpc_url
            reads = LazyCalibration(lambda: JsonRpcCalibration(read_url))
        filecoin = FilecoinStep(config, store, cli, ledger, root_of, reads)
        pin = _RevisionPin(config, store, cli, ports.publisher, filecoin.manifest_of,
                           filecoin.manifest_digest_of)
        chain = config.chains.sepolia
        registry = RegistryStep(
            store, ledger, cli, ports.chain, ports.denylist,
            rpc_url=chain.wallet_rpc_url, sender=chain.sender_address,
            timeout=config.cli.timeout_seconds, registry=chain.registry_address,
            # The daily ETH cap is enforced by bounding each write with the dedicated
            # sender's balance (see publish/registry.py); never a fee estimate alone.
            require_balance=True,
            # One lookup per run. Pending receipts stay ACTIVE for the next run;
            # no polling/sleep occurs in orchestration or fake-port tests.
            max_polls=1,
        )
        return Engine(
            config, store, ports.hub, cli, ports.denylist,
            (download, torrent, filecoin, pin, registry), ledger=ledger,
            settle=Recovery(store, ledger, ports.chain, registry),
        )
    except BaseException:
        store.close()
        raise


def build_engine(config: Config) -> Engine:
    """Use production ports. Dry runs require neither wallet settings nor web3."""
    chain = config.chains
    secrets = (chain.calibration.wallet_rpc_url, chain.calibration.read_rpc_url,
               chain.sepolia.wallet_rpc_url, chain.sepolia.read_rpc_url)
    ports = Ports(
        hub=HfHubClient(config.discovery),
        cli=SubprocessRunner(config.cli.command, secrets=secrets),
        chain=_LazyChain(lambda: Web3RegistryChain(chain.sepolia)),
        clock=SystemClock(), disk=SystemDisk(), denylist=FileDenylist(config.paths.denylist),
        publisher=PinataBundlePublisher(config.pin) if config.pin.provider == "pinata" else None,
    )
    return build_engine_from(config, ports)


__all__ = ["Ports", "build_engine", "build_engine_from"]
