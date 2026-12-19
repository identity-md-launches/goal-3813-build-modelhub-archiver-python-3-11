"""The real clock and disk."""

import shutil
from datetime import UTC, datetime
from pathlib import Path

from ..core.ports import Clock, Disk


class SystemClock(Clock):
    def now(self) -> datetime:
        """Current time, timezone-aware UTC."""
        return datetime.now(UTC)


def _existing(path: Path) -> Path:
    """The path, or its nearest existing parent: a data directory may not exist yet."""
    current = path.absolute()
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


class SystemDisk(Disk):
    """Figures for the filesystem holding the path, as an unprivileged process sees it."""

    def used_fraction(self, path: Path) -> float:
        usage = shutil.disk_usage(_existing(path))
        if usage.total <= 0:
            return 1.0
        return min(1.0, max(0.0, 1.0 - usage.free / usage.total))

    def free_bytes(self, path: Path) -> int:
        return int(shutil.disk_usage(_existing(path)).free)

    def tree_bytes(self, path: Path) -> int:
        """Bytes of regular files under path (0 when absent). Symlinks are not followed."""
        if not path.exists():
            return 0
        if path.is_file() and not path.is_symlink():
            return path.stat().st_size
        total = 0
        for child in path.rglob("*"):
            try:
                if child.is_file() and not child.is_symlink():
                    total += child.lstat().st_size
            except OSError:
                continue
        return total
