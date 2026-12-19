"""Storage steps. Supply root_of(row) = ingest.revision_dir(config.paths.data_dir, row)."""

from .filecoin import FilecoinStep
from .torrent import TorrentStep

__all__ = ["TorrentStep", "FilecoinStep"]
