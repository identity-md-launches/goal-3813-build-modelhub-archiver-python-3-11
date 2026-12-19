"""SubprocessRunner: runs the modelhub program as a child process, never through a shell.

Stdout and stderr are captured, the one JSON object on stdout is parsed whatever the
exit code, and RPC URLs are kept out of log records, error messages and returned stderr.
Logged arguments (endpoint and tracker URLs included) and stderr also pass through
``core.diagnostics.sanitize``, which masks URLs and labelled credentials.
"""

import json
import logging
import shlex
import subprocess
from collections.abc import Callable, Mapping, Sequence

from ..core.diagnostics import sanitize
from ..core.ports import CliResult, CliRunner

__all__ = ["REDACTED", "Spawn", "SubprocessRunner", "parse_stdout", "redact_args", "rpc_urls"]

REDACTED = "<rpc-url>"
_RPC_FLAG = "--rpc-url"
_STDERR_LIMIT = 16_000

logger = logging.getLogger(__name__)

# (argv, timeout seconds, environment or None to inherit) -> finished process.
Spawn = Callable[
    [Sequence[str], float, Mapping[str, str] | None], "subprocess.CompletedProcess[bytes]"
]


def _spawn(
    argv: Sequence[str], timeout: float, env: Mapping[str, str] | None
) -> "subprocess.CompletedProcess[bytes]":
    return subprocess.run(  # noqa: S603 - argument list, no shell
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        timeout=timeout,
        check=False,
        env=None if env is None else dict(env),
    )


def rpc_urls(args: Sequence[str]) -> tuple[str, ...]:
    """The values given to --rpc-url, as ``--rpc-url URL`` or ``--rpc-url=URL``."""
    found: list[str] = []
    for index, arg in enumerate(args):
        if arg == _RPC_FLAG and index + 1 < len(args):
            found.append(args[index + 1])
        elif arg.startswith(_RPC_FLAG + "="):
            found.append(arg[len(_RPC_FLAG) + 1:])
    return tuple(url for url in found if url)


def redact_args(args: Sequence[str]) -> list[str]:
    """A copy of ``args`` that is safe to log: every --rpc-url value is replaced."""
    safe: list[str] = []
    hide = False
    for arg in args:
        if hide:
            safe.append(REDACTED)
            hide = False
        elif arg == _RPC_FLAG:
            safe.append(arg)
            hide = True
        elif arg.startswith(_RPC_FLAG + "="):
            safe.append(f"{_RPC_FLAG}={REDACTED}")
        else:
            safe.append(arg)
    return safe


def parse_stdout(stdout: bytes) -> object | None:
    """The single JSON object printed on stdout, or None when it is absent or malformed."""
    text = stdout.decode("utf-8", "replace").strip()
    if not text:
        return None
    try:
        value: object = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


class SubprocessRunner(CliRunner):
    """Runs ``command`` with an argument list. ``command`` is split like a command
    line (no shell runs it), so ``python3 -m modelhub_cli`` works as well as ``modelhub``.

    ``run`` raises TimeoutError when the child outlives the timeout (it is killed first)
    and OSError when the program cannot be started. ``secrets`` are further strings,
    such as read RPC URLs, to scrub from stderr and messages.
    """

    def __init__(
        self,
        command: str | Sequence[str] = "modelhub",
        *,
        env: Mapping[str, str] | None = None,
        secrets: Sequence[str] = (),
        spawn: Spawn = _spawn,
    ) -> None:
        self._command = shlex.split(command) if isinstance(command, str) else list(command)
        if not self._command:
            raise ValueError("command must name the modelhub program")
        self._env = None if env is None else dict(env)
        self._secrets = tuple(s for s in secrets if s)
        self._spawn = spawn

    def _scrub(self, text: str, args: Sequence[str]) -> str:
        for secret in sorted({*self._secrets, *rpc_urls(args)}, key=len, reverse=True):
            text = text.replace(secret, REDACTED)
        return text

    def run(self, args: Sequence[str], timeout: int) -> CliResult:
        if isinstance(args, str):
            raise TypeError("args must be a list of arguments, not a string")
        if timeout <= 0:
            raise ValueError("timeout must be positive seconds")
        arguments = [str(arg) for arg in args]
        shown = sanitize(self._scrub(shlex.join(redact_args(arguments)), arguments))
        logger.info("modelhub %s", shown)
        try:
            done = self._spawn([*self._command, *arguments], float(timeout), self._env)
        except subprocess.TimeoutExpired:
            logger.warning("modelhub %s: no result after %d s", shown, timeout)
            raise TimeoutError(f"modelhub {shown}: no result after {timeout} s") from None
        except OSError as exc:
            logger.warning("modelhub %s: cannot start (%s)", shown, type(exc).__name__)
            raise OSError(
                f"cannot start {self._command[0]}: {type(exc).__name__}"
            ) from None
        stderr = sanitize(
            self._scrub(bytes(done.stderr or b"").decode("utf-8", "replace"), arguments)
        )
        if len(stderr) > _STDERR_LIMIT:
            stderr = stderr[-_STDERR_LIMIT:]
        parsed = parse_stdout(bytes(done.stdout or b""))
        logger.info(
            "modelhub %s: exit %d, %s", shown, done.returncode,
            "JSON result" if parsed is not None else "no JSON result",
        )
        return CliResult(done.returncode, parsed, stderr)
