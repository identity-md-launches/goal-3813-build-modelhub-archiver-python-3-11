"""Strict TOML configuration. Loading never contacts a service or reads secrets."""

import re
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path
from urllib.parse import urlsplit

from .errors import ArchiverError


class ConfigError(ArchiverError):
    """Invalid or missing configuration value."""


@dataclass(frozen=True)
class Discovery:
    hf_api_url: str
    sort: str
    limit: int
    pipeline_tags: tuple[str, ...]
    min_downloads: int
    max_bytes_per_repo: int


@dataclass(frozen=True)
class Paths:
    data_dir: Path
    database: Path
    denylist: Path
    watch_dir: Path


@dataclass(frozen=True)
class Torrent:
    trackers: tuple[str, ...]


@dataclass(frozen=True)
class Seeding:
    enabled: bool


@dataclass(frozen=True)
class Cli:
    command: str
    timeout_seconds: int


@dataclass(frozen=True)
class Filecoin:
    network: str
    parallel: int
    https_mirrors: bool
    fund: bool


@dataclass(frozen=True)
class Pin:
    provider: str
    kubo_api_url: str
    pinata_api_url: str
    pinata_jwt_env: str


@dataclass(frozen=True)
class Calibration:
    wallet_rpc_url: str
    read_rpc_url: str
    sender_address: str


@dataclass(frozen=True)
class Sepolia(Calibration):
    registry_address: str
    relation: str


@dataclass(frozen=True)
class Chains:
    calibration: Calibration
    sepolia: Sepolia


@dataclass(frozen=True)
class Budgets:
    usdfc_per_month: int
    eth_gas_per_day: int
    bytes_per_day: int
    disk_high_water_bytes: int


@dataclass(frozen=True)
class Config:
    discovery: Discovery
    paths: Paths
    torrent: Torrent
    seeding: Seeding
    cli: Cli
    filecoin: Filecoin
    pin: Pin
    chains: Chains
    budgets: Budgets

    def validate_for_send(self) -> None:
        """Call before starting a live run with a loaded configuration."""
        for name, chain in (("calibration", self.chains.calibration),
                            ("sepolia", self.chains.sepolia)):
            for field in fields(chain):
                if getattr(chain, field.name).startswith("REPLACE-"):
                    raise ConfigError(f"chains.{name}.{field.name}: unresolved placeholder")


def _text(value: object, key: str) -> str:
    if (not isinstance(value, str) or not value or value != value.strip()
            or not value.isprintable()):
        raise ConfigError(f"{key}: expected nonempty printable string")
    return value


def _url(value: str, key: str, *, tracker: bool = False) -> str:
    schemes = ("http", "https", "udp") if tracker else ("http", "https")
    try:
        parts = urlsplit(value)
        if (parts.scheme in schemes and parts.hostname and parts.port != 0
                and not parts.netloc.endswith(":") and " " not in value
                and "\\" not in value):
            return value
    except ValueError:
        pass
    raise ConfigError(f"{key}: invalid URL")


class _Table:
    def __init__(self, data: dict[str, object], prefix: str = "") -> None:
        self.data = data
        self.prefix = prefix

    def take(self, key: str) -> object:
        if key not in self.data:
            raise ConfigError(f"{self.prefix}{key}: required")
        return self.data.pop(key)

    def section(self, key: str) -> "_Table":
        value = self.take(key)
        if not isinstance(value, dict):
            raise ConfigError(f"{self.prefix}{key}: expected table")
        return _Table(value, self.prefix + key + ".")

    def finish(self) -> None:
        if self.data:
            raise ConfigError(f"{self.prefix}{next(iter(self.data))}: unknown key")

    def string(self, key: str, *choices: str) -> str:
        value = _text(self.take(key), self.prefix + key)
        if choices and value not in choices:
            raise ConfigError(f"{self.prefix}{key}: expected one of {choices}")
        return value

    def strings(self, key: str) -> tuple[str, ...]:
        items = self.take(key)
        if not isinstance(items, list):
            raise ConfigError(f"{self.prefix}{key}: expected array")
        return tuple(_text(item, f"{self.prefix}{key}[{i}]") for i, item in enumerate(items))

    def integer(self, key: str, minimum: int = 0) -> int:
        value = self.take(key)
        if type(value) is not int or value < minimum:
            raise ConfigError(f"{self.prefix}{key}: expected integer >= {minimum}")
        return value

    def boolean(self, key: str) -> bool:
        value = self.take(key)
        if not isinstance(value, bool):
            raise ConfigError(f"{self.prefix}{key}: expected boolean")
        return value

    def url(self, key: str, *, rpc: bool = False) -> str:
        value = self.string(key)
        if rpc and value.startswith("REPLACE-"):
            return value
        return _url(value, self.prefix + key)

    def address(self, key: str) -> str:
        value = self.string(key)
        if value.startswith("REPLACE-"):
            return value
        if not re.fullmatch(r"0x[0-9a-fA-F]{40}", value) or int(value, 16) == 0:
            raise ConfigError(f"{self.prefix}{key}: expected nonzero EVM address")
        return value


def load_config(path: str | Path) -> Config:
    try:
        root = _Table(tomllib.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc

    d = root.section("discovery")
    p = root.section("paths")
    t = root.section("torrent")
    s = root.section("seeding")
    cli = root.section("cli")
    f = root.section("filecoin")
    pin = root.section("pin")
    chains = root.section("chains")
    cal = chains.section("calibration")
    sep = chains.section("sepolia")
    b = root.section("budgets")

    trackers = t.strings("trackers")
    if not trackers:
        raise ConfigError("torrent.trackers: expected at least one tracker")
    for i, tracker in enumerate(trackers):
        _url(tracker, f"torrent.trackers[{i}]", tracker=True)
    env = pin.string("pinata_jwt_env")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env):
        raise ConfigError("pin.pinata_jwt_env: expected environment variable name")

    config = Config(
        discovery=Discovery(
            d.url("hf_api_url"), d.string("sort", "downloads"), d.integer("limit", 1),
            d.strings("pipeline_tags"), d.integer("min_downloads"),
            d.integer("max_bytes_per_repo", 1),
        ),
        paths=Paths(Path(p.string("data_dir")), Path(p.string("database")),
                    Path(p.string("denylist")), Path(p.string("watch_dir"))),
        torrent=Torrent(trackers),
        seeding=Seeding(s.boolean("enabled")),
        cli=Cli(cli.string("command"), cli.integer("timeout_seconds", 1)),
        filecoin=Filecoin(f.string("network", "calibration"), f.integer("parallel", 1),
                          f.boolean("https_mirrors"), f.boolean("fund")),
        pin=Pin(pin.string("provider", "kubo", "pinata"), pin.url("kubo_api_url"),
                pin.url("pinata_api_url"), env),
        chains=Chains(
            Calibration(cal.url("wallet_rpc_url", rpc=True), cal.url("read_rpc_url", rpc=True),
                        cal.address("sender_address")),
            Sepolia(sep.url("wallet_rpc_url", rpc=True), sep.url("read_rpc_url", rpc=True),
                    sep.address("sender_address"), sep.address("registry_address"),
                    sep.string("relation", "BASE")),
        ),
        budgets=Budgets(b.integer("usdfc_per_month"), b.integer("eth_gas_per_day"),
                        b.integer("bytes_per_day"), b.integer("disk_high_water_bytes")),
    )
    for table in (root, d, p, t, s, cli, f, pin, chains, cal, sep, b):
        table.finish()
    return config
