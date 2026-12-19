"""Deterministic port doubles.

queue(method, outcome, *args) matches exact arguments, or any if omitted.
The CLI instead takes queue(prefix, outcome) and ignores timeout for matching.
More specific scripts win. Each matching queue is FIFO. Unscripted calls fail
and are recorded, as are calls that raise a queued exception.
"""

from collections import deque
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import NamedTuple, cast

from ..core.model import Row, Stage
from ..core.ports import (
    BundlePublisher, CliResult, CliRunner, Clock, Denylist, Disk, HubClient,
    Model, Receipt, RegistryChain, RegistryEvent, Revision, Step,
)

#: Sepolia, the only chain registry receipts are accepted from.
SEPOLIA_CHAIN_ID = 11155111
_ZERO32 = "0x" + "00" * 32


class Call(NamedTuple):
    method: str
    args: tuple[object, ...]


class _Script:
    def __init__(self) -> None:
        self.calls: list[Call] = []
        self._queues: dict[Call, deque[object]] = {}

    def _enqueue(self, key: Call, outcome: object) -> None:
        self._queues.setdefault(key, deque()).append(outcome)

    def _dispatch(self, call: Call, keys: Iterable[Call]) -> object:
        self.calls.append(call)
        for key in keys:
            queue = self._queues.get(key)
            if queue:
                outcome = queue.popleft()
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome
        raise AssertionError(f"Unscripted call to {call.method}")


class _Methods(_Script):
    def queue(self, method: str, outcome: object, *args: object) -> None:
        self._enqueue(Call(method, args), outcome)

    def _call(self, method: str, *args: object) -> object:
        call = Call(method, args)
        return self._dispatch(call, (call, Call(method, ())))


class FakeHubClient(_Methods, HubClient):
    def models(self, limit: int) -> Iterable[Model]:
        return cast(Iterable[Model], self._call("models", limit))

    def revision(self, repo: str) -> Revision:
        return cast(Revision, self._call("revision", repo))


class FakeCliRunner(_Script, CliRunner):
    def queue(self, prefix: Sequence[str], outcome: CliResult | BaseException) -> None:
        self._enqueue(Call("run", tuple(prefix)), outcome)

    def run(self, args: Sequence[str], timeout: int) -> CliResult:
        argv = tuple(args)
        keys = (Call("run", argv[:i]) for i in range(len(argv), -1, -1))
        return cast(CliResult, self._dispatch(Call("run", (argv, timeout)), keys))


class FakeBundlePublisher(_Methods, BundlePublisher):
    def publish(self, path: Path) -> str:
        return cast(str, self._call("publish", path))


class FakeRegistryChain(_Methods, RegistryChain):
    def repo_id_of(self, slug: str) -> str:
        return cast(str, self._call("repo_id_of", slug))

    def repo_exists(self, repo_id: str) -> bool:
        return cast(bool, self._call("repo_exists", repo_id))

    def head_of(self, repo_id: str) -> str:
        return cast(str, self._call("head_of", repo_id))

    def estimate_fee_wei(self, gas_limit: int) -> int:
        return cast(int, self._call("estimate_fee_wei", gas_limit))

    def balance_wei(self, address: str) -> int:
        return cast(int, self._call("balance_wei", address))

    def receipt(self, tx: str) -> Receipt | None:
        return cast(Receipt | None, self._call("receipt", tx))


class FakeClock(_Methods, Clock):
    def now(self) -> datetime:
        return cast(datetime, self._call("now"))


class FakeDisk(_Methods, Disk):
    def used_fraction(self, path: Path) -> float:
        return cast(float, self._call("used_fraction", path))

    def free_bytes(self, path: Path) -> int:
        return cast(int, self._call("free_bytes", path))


class FakeDenylist(_Methods, Denylist):
    def is_denied(self, repo: str) -> bool:
        return cast(bool, self._call("is_denied", repo))


class FakeStep(_Methods, Step):
    def __init__(self, from_stage: Stage) -> None:
        super().__init__()
        self._from_stage = from_stage

    @property
    def from_stage(self) -> Stage:
        return self._from_stage

    def run(self, row: Row, send: bool) -> Row:
        return cast(Row, self._call("run", row, send))


# -- registry receipt evidence ---------------------------------------------------------

def repo_created(registry: str, repo_id: str, owner: str, slug: str, *,
                 base_repo_id: str = _ZERO32, relation: int = 0,
                 log_index: int = 0) -> RegistryEvent:
    """A decoded ``RepoCreated`` log as Web3RegistryChain returns it (BASE = 0)."""
    return RegistryEvent("RepoCreated", registry.lower(), {
        "repoId": repo_id.lower(), "owner": owner.lower(), "baseRepoId": base_repo_id.lower(),
        "relation": relation, "slug": slug,
    }, log_index)


def commit_pushed(registry: str, repo_id: str, commit: str, parent: str, author: str,
                  cid: str, *, index: int = 0, log_index: int = 0) -> RegistryEvent:
    """A decoded ``CommitPushed`` log as Web3RegistryChain returns it."""
    return RegistryEvent("CommitPushed", registry.lower(), {
        "repoId": repo_id.lower(), "commitHash": commit.lower(), "parentHash": parent.lower(),
        "author": author.lower(), "index": index, "timestamp": 0, "manifestCID": cid,
        "changelogURI": "",
    }, log_index)


def registry_receipt(status: int, gas_used: int, price: int, at: datetime, *,
                     sender: str, registry: str, events: Sequence[RegistryEvent] = (),
                     chain_id: int | None = SEPOLIA_CHAIN_ID, to: str | None = None,
                     block_number: int = 1) -> Receipt:
    """A mined registry receipt carrying verification evidence; ``to`` defaults to
    the registry."""
    return Receipt(status, gas_used, price, at, chain_id, sender.lower(),
                   (to or registry).lower(), registry.lower(), tuple(events), block_number)
