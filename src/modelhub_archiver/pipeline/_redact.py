"""Keep remote error text out of durable state and summaries."""

import re
from collections.abc import Sequence

from ..core.ports import CliResult, CliRunner

_URL = re.compile(r"[a-z][a-z0-9+.-]*://[^\s<>\"']+", re.IGNORECASE)
_JWT = re.compile(r"(?<![\w-])[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?![\w-])")
_BEARER = re.compile(r"\bBearer\s+[^\s,;\"']+", re.IGNORECASE)


def redact(message: str, *, limit: int | None = 2000) -> str:
    """Remove URLs, bearer credentials and compact JWTs before truncating."""
    safe = _URL.sub("<url>", message)
    safe = _BEARER.sub("Bearer <redacted>", safe)
    safe = _JWT.sub("<redacted>", safe)
    return safe if limit is None else safe[:limit]


class SafeCli(CliRunner):
    """Sanitize stderr before the existing command parsers persist a refusal."""

    def __init__(self, delegate: CliRunner) -> None:
        self.delegate = delegate

    def run(self, args: Sequence[str], timeout: int) -> CliResult:
        try:
            result = self.delegate.run(args, timeout)
        except OSError as exc:
            if isinstance(exc, TimeoutError):
                raise TimeoutError(redact(str(exc))) from None
            raise OSError(redact(str(exc))) from None
        # Refusal classification reads the last stderr line. Do not truncate it
        # before the command parser has had a chance to recognize that refusal.
        return CliResult(result.exit_code, result.json, redact(result.stderr, limit=None))


class ObservedCli(CliRunner):
    """Remember discovery's result, including revisions it elects not to yield."""

    def __init__(self, delegate: CliRunner) -> None:
        self.delegate = delegate
        self.result: CliResult | None = None

    def run(self, args: Sequence[str], timeout: int) -> CliResult:
        self.result = self.delegate.run(args, timeout)
        return self.result

    def commit(self, repo: str) -> str | None:
        data = self.result.json if self.result is not None else None
        if not isinstance(data, dict) or not isinstance(data.get("repo"), str):
            return None
        if data["repo"].casefold() != repo.casefold():
            return None
        value = data.get("commit")
        return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) else None
