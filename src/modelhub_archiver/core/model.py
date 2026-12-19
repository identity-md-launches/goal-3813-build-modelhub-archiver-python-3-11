"""Durable state for one Hugging Face revision."""

from dataclasses import dataclass
from enum import StrEnum, auto


class Stage(StrEnum):
    DISCOVERED = auto()
    PREVIEWED = auto()
    DOWNLOADED = auto()
    TORRENT = auto()
    FILECOIN = auto()
    PINNED = auto()
    REGISTERED = auto()


class Status(StrEnum):
    ACTIVE = auto()
    DONE = auto()
    SKIPPED = auto()
    REFUSED = auto()
    DENIED = auto()
    BLOCKED = auto()
    FAILED = auto()


@dataclass(frozen=True)
class Row:
    """Stage is the last completed stage. Use dataclasses.replace to advance.

    Monetary amounts are cumulative for this revision, in base units.
    Preserve transaction hashes even while waiting for confirmation.
    """

    repo: str
    hf_commit: str
    stage: Stage = Stage.DISCOVERED
    status: Status = Status.ACTIVE
    size_bytes: int = 0
    downloaded_bytes: int = 0
    uploaded_bytes: int = 0
    info_hash: str | None = None
    piece_cids: tuple[str, ...] = ()
    bundle_cid: str | None = None
    filecoin_txs: tuple[str, ...] = ()
    repo_create_tx: str | None = None
    commit_push_tx: str | None = None
    usdfc_spent: int = 0
    gas_wei: int = 0
    last_error: str | None = None

    @property
    def slug(self) -> str:
        return f"archive/{self.repo}"
