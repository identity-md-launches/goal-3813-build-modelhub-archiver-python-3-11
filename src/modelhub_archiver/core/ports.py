"""Synchronous contracts. Times are UTC, registry bytes32 values are 0x hex."""

from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import NamedTuple, Protocol

from .model import Row, Stage


class Model(NamedTuple):
    repo: str
    downloads: int
    pipeline_tag: str | None = None


class Revision(NamedTuple):
    hf_commit: str
    size_bytes: int


class HubClient(Protocol):
    def models(self, limit: int) -> Iterable[Model]:
        """Return at most limit models in descending download order."""
        ...

    def revision(self, repo: str) -> Revision: ...


class CliResult(NamedTuple):
    exit_code: int
    json: object | None
    stderr: str


class CliRunner(Protocol):
    def run(self, args: Sequence[str], timeout: int) -> CliResult:
        """Arguments exclude the executable. Timeout is in seconds."""
        ...


class BundlePublisher(Protocol):
    def publish(self, path: Path) -> str: ...


class Receipt(NamedTuple):
    status: int
    gas_used: int
    effective_gas_price: int
    block_time: datetime


class RegistryChain(Protocol):
    def repo_id_of(self, slug: str) -> str: ...
    def repo_exists(self, repo_id: str) -> bool: ...
    def head_of(self, repo_id: str) -> str: ...
    def estimate_fee_wei(self, gas_limit: int) -> int: ...
    def balance_wei(self, address: str) -> int: ...
    def receipt(self, tx: str) -> Receipt | None:
        """Return None while pending."""
        ...


class Clock(Protocol):
    def now(self) -> datetime: ...


class Disk(Protocol):
    def used_fraction(self, path: Path) -> float: ...
    def free_bytes(self, path: Path) -> int: ...


class Denylist(Protocol):
    def is_denied(self, repo: str) -> bool: ...


class Step(Protocol):
    @property
    def from_stage(self) -> Stage: ...

    def run(self, row: Row, send: bool) -> Row: ...
