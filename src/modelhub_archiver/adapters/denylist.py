"""Denylist file: one Hugging Face repo id per line."""

from pathlib import Path

from ..core.errors import ArchiverError
from ..core.ports import Denylist

_PREFIXES = ("https://huggingface.co/", "http://huggingface.co/", "hf.co/", "archive/")


class DenylistError(ArchiverError):
    """The denylist cannot be read, so nothing may be archived."""


def _normalise(text: str) -> str:
    value = text.strip().casefold()
    for prefix in _PREFIXES:
        if value.startswith(prefix):
            value = value[len(prefix):]
    return value.strip("/")


class FileDenylist(Denylist):
    """Re-reads the file on every check, so a takedown applies without a restart.

    Blank lines and lines starting with # are ignored, as is anything after " #".
    Matching ignores case. An entry may be owner/name, its huggingface.co URL or its
    archive/owner/name slug; "owner/*" denies every repo of that owner.
    A missing, unreadable or non-UTF-8 file raises DenylistError: it never reads as empty.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def entries(self) -> frozenset[str]:
        try:
            text = self.path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise DenylistError(
                f"denylist {self.path}: {type(exc).__name__}; refusing to continue"
            ) from exc
        found: set[str] = set()
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            for marker in (" #", "\t#"):
                line = line.split(marker, 1)[0]
            entry = _normalise(line)
            if entry:
                found.add(entry)
        return frozenset(found)

    def is_denied(self, repo: str) -> bool:
        entries = self.entries()
        wanted = _normalise(repo)
        if not wanted:
            return True
        owner = wanted.split("/", 1)[0]
        return wanted in entries or f"{owner}/*" in entries
