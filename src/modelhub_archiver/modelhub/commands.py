"""One typed function per modelhub CLI call of the archiver's pipeline.

Each function builds the exact argument list (flag names as in the CLI's source),
runs it through a CliRunner and returns a frozen dataclass parsed from the JSON object
the CLI prints. Every other outcome is raised:

* ``Refusal`` (a ``CliRefusal``): ``hf import`` refused the repository (licence, hash,
  gated, private, disabled, max-bytes). ``reason`` is the CLI's own message.
* ``FundingNeeded``: ``filecoin upload --send`` without ``--fund`` needs a deposit;
  nothing was uploaded. ``deposit_base_units`` is USDFC in base units (18 decimals).
* ``IncompleteUpload``: the upload ran but not every requested copy was made; the parsed
  result is attached and no manifest was written.
* ``CliAmbiguous`` (an ``AmbiguousOutcome``): a timeout, or missing or malformed JSON
  after ``--send``. A side effect may have happened: reconcile before retrying.
* ``CliFailure``: a plain failure; nothing was sent.

Amounts are integers in base units. No function takes or passes a private key:
signing happens in the wallet behind ``--rpc-url``.
"""

import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

from ..core.errors import AmbiguousOutcome, ArchiverError, CliRefusal
from ..core.ports import CliResult, CliRunner
from .runner import redact_args

__all__ = [
    "CliAmbiguous", "CliFailure", "FilecoinCopy", "FilecoinFile", "FilecoinPlan",
    "FilecoinShard", "FilecoinUpload", "FundingNeeded", "HfBuild", "HfDownload",
    "HfPreview", "IncompleteUpload", "PinResult", "Refusal", "RegistryTx", "Torrent",
    "TorrentSet", "ZERO_BYTES32", "bare_cid", "commit_push_preview", "commit_push_send",
    "filecoin_upload_preview", "filecoin_upload_send", "hf_import_download",
    "hf_import_preview", "pin_bundle", "pin_ipfs", "repo_create_preview",
    "repo_create_send", "torrent_create",
]

ZERO_BYTES32 = "0x" + "00" * 32
SLUG_PREFIX = "archive/"
FILECOIN_PARALLEL = 4

_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}")
_REV_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_BYTES32_RE = re.compile(r"0x[0-9a-fA-F]{64}")
_ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]{40}")
_CID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9:/._-]{0,127}")

T = TypeVar("T")


# --- outcomes ---------------------------------------------------------------
class CliFailure(ArchiverError):
    """The CLI failed and nothing was sent. ``exit_code`` is None if it never started."""

    def __init__(self, command: str, exit_code: int | None, reason: str) -> None:
        self.command = command
        self.exit_code = exit_code
        self.reason = reason
        super().__init__(f"modelhub {command} failed: {reason}")


class Refusal(CliRefusal):
    """``hf import`` refused the repository. Log it and skip; never override it.

    ``kind`` is one of licence, hash, gated, private, disabled, max-bytes;
    ``reason`` is the CLI's message.
    """

    def __init__(self, kind: str, reason: str) -> None:
        self.kind = kind
        super().__init__(reason)


class FundingNeeded(ArchiverError):
    """The payer's Filecoin Pay account needs a deposit; nothing was uploaded."""

    def __init__(self, deposit_base_units: int, includes_approval: bool) -> None:
        self.deposit_base_units = deposit_base_units
        self.includes_approval = includes_approval
        super().__init__(
            f"Filecoin upload needs a deposit of {deposit_base_units} USDFC base units"
            + (" and the operator approval" if includes_approval else "")
        )


class CliAmbiguous(AmbiguousOutcome):
    """A timeout, or no usable JSON after --send. ``sent`` tells whether --send was given."""

    def __init__(self, command: str, sent: bool, timed_out: bool, reason: str) -> None:
        self.command = command
        self.sent = sent
        self.timed_out = timed_out
        self.reason = reason
        super().__init__(f"modelhub {command}: outcome unknown: {reason}")


# --- results ----------------------------------------------------------------
@dataclass(frozen=True)
class HfBuild:
    id: str
    format: str
    files: int
    size_bytes: int
    quantization: str | None


@dataclass(frozen=True)
class HfPreview:
    repo: str
    revision: str
    commit: str
    license: str
    gated: bool
    slug: str
    source: str
    files: int
    total_bytes: int
    builds: tuple[HfBuild, ...]


@dataclass(frozen=True)
class HfDownload(HfPreview):
    out_dir: Path
    manifest: Path
    manifest_sha256: str
    fetched: int
    kept: int
    hf_sha256_matched: int
    blob_id_matched: int
    ignored_local_files: tuple[str, ...]


@dataclass(frozen=True)
class Torrent:
    id: str
    info_hash: str
    name: str
    multi_file: bool
    piece_length: int
    pieces: int
    size_bytes: int
    magnet: str
    torrent: Path


@dataclass(frozen=True)
class TorrentSet:
    manifest: Path
    torrents: tuple[Torrent, ...]
    written_manifest: Path
    written_manifest_sha256: str


@dataclass(frozen=True)
class FilecoinShard:
    label: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class FilecoinPlan:
    network: str
    chain_id: int
    copies: int
    shards: tuple[FilecoinShard, ...]
    total_bytes: int


@dataclass(frozen=True)
class FilecoinCopy:
    provider_id: str
    data_set_id: str
    piece_id: str
    role: str
    retrieval_url: str | None


@dataclass(frozen=True)
class FilecoinFile:
    label: str
    piece_cid: str
    size_bytes: int
    complete: bool
    requested_copies: int
    copies: tuple[FilecoinCopy, ...]
    failed_attempts: int


@dataclass(frozen=True)
class FilecoinUpload(FilecoinPlan):
    payer: str | None
    funding_tx: str | None
    files: tuple[FilecoinFile, ...]
    incomplete: tuple[str, ...]
    written_manifest: Path | None
    written_manifest_sha256: str | None

    @property
    def piece_cids(self) -> tuple[str, ...]:
        return tuple(f.piece_cid for f in self.files)


class IncompleteUpload(ArchiverError):
    """Shards were uploaded but not every requested copy was made; no manifest written."""

    def __init__(self, result: FilecoinUpload) -> None:
        self.result = result
        super().__init__(
            "Filecoin upload incomplete for: " + ", ".join(result.incomplete)
        )


@dataclass(frozen=True)
class PinResult:
    manifest_cid: str
    provider: str
    published: bool


@dataclass(frozen=True)
class RegistryTx:
    sent: bool
    to: str
    method: str
    data: str | None
    tx_hash: str | None
    repo_id: str | None


# --- argument checks --------------------------------------------------------
def _path(value: str | Path) -> str:
    text = os.fspath(value)
    if not text:
        raise ValueError("empty path")
    return "./" + text if text.startswith("-") else text


def _match(pattern: "re.Pattern[str]", value: str, what: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"invalid {what}")
    return value


def _http_url(value: str, what: str) -> str:
    if (not isinstance(value, str) or not value.startswith(("http://", "https://"))
            or any(c.isspace() for c in value)):
        raise ValueError(f"{what} must be an http(s) URL")
    return value


def _slug(value: str) -> str:
    if (not isinstance(value, str) or not value.startswith(SLUG_PREFIX)
            or value != value.lower() or any(c.isspace() for c in value)):
        raise ValueError("slug must be archive/<owner>/<name>, lower case")
    return value


def _repo(value: str) -> str:
    if ".." in value:
        raise ValueError("invalid Hugging Face model id")
    return _match(_REPO_RE, value, "Hugging Face model id")


# --- running and classifying ------------------------------------------------
_REFUSALS: tuple[tuple[str, str], ...] = (
    ("is not in the allowlist", "licence"),
    ("does not match Hugging Face's hash", "hash"),
    ("changed on disk after it was verified", "hash"),
    ("is larger than Hugging Face says", "hash"),
    ("is gated or private", "gated"),
    ("is private; only public models are archived", "private"),
    ("is disabled on Hugging Face", "disabled"),
    ("over --max-bytes", "max-bytes"),
)
# After --send these messages may follow a wallet request or an upload.
_MAYBE_SENT: tuple[str, ...] = (
    "Chain operation failed", "Wallet request failed", "Wallet returned",
    "Filecoin upload failed:", "the Filecoin bridge", "upload failed:",
    "provider returned", "handler returned",
)
# After --send these messages are printed before anything leaves the machine.
_NOT_SENT: tuple[str, ...] = (
    "Preflight refused, nothing was sent",
    "stale --parent-hash",
    "does not exist on the target registry",
    "repo has no commits yet",
    "A sender is required to send",
    "An RPC URL is required",
    "RPC URL must be an HTTP(S) endpoint",
    "RPC chain must be Ethereum Sepolia",
    "No deployed code at effective",
    "is required to send",
    "--rpc-url must be an http(s) URL",
    "has no node_modules/@filoz/synapse-sdk",
    "sha256 differs from the manifest",
    "nothing was uploaded",
    "--send requires --endpoint",
    "expected an HTTP(S) endpoint",
    "pin file error:",
    "invalid JSON in",
)
EXIT_USAGE = 2


class _Malformed(Exception):
    pass


def _reason(result: CliResult) -> str:
    lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith("error: "):
            return line[len("error: "):][:500]
    return lines[-1][:500] if lines else f"exit code {result.exit_code}"


def _not_sent(result: CliResult, reason: str) -> bool:
    if result.exit_code == EXIT_USAGE:
        return True
    if reason.startswith(_MAYBE_SENT):
        return False
    return any(marker in reason for marker in _NOT_SENT)


def _name(args: Sequence[str]) -> str:
    return " ".join(redact_args(args)[:2])


def _run(runner: CliRunner, args: Sequence[str], timeout: int, send: bool) -> CliResult:
    try:
        return runner.run(list(args), timeout)
    except TimeoutError:
        raise CliAmbiguous(_name(args), send, True, f"no result after {timeout} s") from None
    except OSError as exc:
        raise CliFailure(_name(args), None, f"could not run: {exc}") from None


def _payload(result: CliResult) -> dict[str, object] | None:
    value = result.json
    if not isinstance(value, dict):
        return None
    return {str(key): item for key, item in value.items()}


def _fail(
    result: CliResult, args: Sequence[str], send: bool, *, refusals: bool = False
) -> ArchiverError:
    """The error for a non-zero exit that no command-specific rule explained."""
    reason = _reason(result)
    if refusals:
        for marker, kind in _REFUSALS:
            if marker in reason:
                return Refusal(kind, reason)
    if send and not _not_sent(result, reason):
        return CliAmbiguous(_name(args), True, False, reason)
    return CliFailure(_name(args), result.exit_code, reason)


def _parsed(
    result: CliResult, args: Sequence[str], send: bool,
    parse: Callable[[dict[str, object]], T],
) -> T:
    """Parse the JSON of a zero exit; missing or malformed JSON is ambiguous after --send."""
    payload = _payload(result)
    try:
        if payload is None:
            raise _Malformed("no JSON object on stdout")
        return parse(payload)
    except _Malformed as exc:
        reason = f"malformed JSON result: {exc}"
        if send:
            raise CliAmbiguous(_name(args), True, False, reason) from None
        raise CliFailure(_name(args), result.exit_code, reason) from None


def _ok(
    runner: CliRunner, args: Sequence[str], timeout: int, send: bool,
    parse: Callable[[dict[str, object]], T], *, refusals: bool = False,
) -> T:
    result = _run(runner, args, timeout, send)
    if result.exit_code != 0:
        raise _fail(result, args, send, refusals=refusals)
    return _parsed(result, args, send, parse)


# --- JSON field readers -----------------------------------------------------
def _str(data: dict[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise _Malformed(f"{key}: expected a string")
    return value


def _opt_str(data: dict[str, object], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Malformed(f"{key}: expected a string or null")
    return value


def _int(data: dict[str, object], key: str) -> int:
    value = data.get(key)
    if type(value) is not int or value < 0:
        raise _Malformed(f"{key}: expected a non-negative integer")
    return value


def _amount(value: object, key: str) -> int:
    """A non-negative integer the Node bridge may have printed as a decimal string."""
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    raise _Malformed(f"{key}: expected a non-negative integer")


def _ident(data: dict[str, object], key: str) -> str:
    return str(_amount(data.get(key), key))


def _bool(data: dict[str, object], key: str) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise _Malformed(f"{key}: expected a boolean")
    return value


def _is(data: dict[str, object], key: str, expected: bool) -> None:
    if _bool(data, key) is not expected:
        raise _Malformed(f"{key}: expected {str(expected).lower()}")


def _objects(data: dict[str, object], key: str) -> list[dict[str, object]]:
    value = data.get(key)
    if not isinstance(value, list):
        raise _Malformed(f"{key}: expected a list")
    items: list[dict[str, object]] = []
    for item in value:
        if not isinstance(item, dict):
            raise _Malformed(f"{key}: expected a list of objects")
        items.append({str(k): v for k, v in item.items()})
    return items


def _hex(data: dict[str, object], key: str, pattern: "re.Pattern[str]") -> str:
    value = _str(data, key)
    if not pattern.fullmatch(value):
        raise _Malformed(f"{key}: malformed hex value")
    return value


# --- hf import --------------------------------------------------------------
def _hf_preview(data: dict[str, object]) -> HfPreview:
    _is(data, "ok", True)
    builds = tuple(
        HfBuild(_str(b, "id"), _str(b, "format"), _int(b, "files"), _int(b, "sizeBytes"),
                _opt_str(b, "quantization"))
        for b in _objects(data, "builds")
    )
    commit = _str(data, "commit")
    if not _COMMIT_RE.fullmatch(commit):
        raise _Malformed("commit: expected 40 hex digits")
    return HfPreview(
        repo=_str(data, "repo"), revision=_str(data, "revision"), commit=commit,
        license=_str(data, "license"), gated=_bool(data, "gated"), slug=_str(data, "slug"),
        source=_str(data, "source"), files=_int(data, "files"),
        total_bytes=_int(data, "totalBytes"), builds=builds,
    )


def _hf_args(target: str, max_bytes: int | None) -> list[str]:
    args = ["hf", "import", target]
    if max_bytes is not None:
        if max_bytes < 0:
            raise ValueError("max_bytes must not be negative")
        args += ["--max-bytes", str(max_bytes)]
    return args


def hf_import_preview(
    runner: CliRunner, repo: str, *, timeout: int,
    revision: str | None = None, max_bytes: int | None = None,
) -> HfPreview:
    """``hf import OWNER/NAME[@REV]``: resolve the commit, check the licence, plan.

    Nothing is downloaded. No ``--allow-license`` is ever passed.
    """
    target = _repo(repo)
    if revision is not None:
        if ".." in revision:
            raise ValueError("invalid revision")
        target += "@" + _match(_REV_RE, revision, "revision")
    args = _hf_args(target, max_bytes)

    def parse(data: dict[str, object]) -> HfPreview:
        _is(data, "downloaded", False)
        return _hf_preview(data)

    return _ok(runner, args, timeout, False, parse, refusals=True)


def hf_import_download(
    runner: CliRunner, repo: str, commit: str, *, out_dir: str | Path,
    manifest_out: str | Path, timeout: int, max_bytes: int | None = None,
) -> HfDownload:
    """``hf import OWNER/NAME@COMMIT --out-dir DIR --manifest-out PATH --download``.

    ``commit`` is the full 40-digit commit, so the download is pinned to it; a result
    for any other commit is a failure. ``manifest_out`` must be outside ``out_dir``.
    """
    pinned = _match(_COMMIT_RE, commit, "commit (40 lower-case hex digits)")
    args = _hf_args(f"{_repo(repo)}@{pinned}", max_bytes)
    args += ["--out-dir", _path(out_dir), "--manifest-out", _path(manifest_out), "--download"]

    def parse(data: dict[str, object]) -> HfDownload:
        _is(data, "downloaded", True)
        base = _hf_preview(data)
        if base.commit != pinned:
            raise _Malformed("commit: differs from the pinned commit")
        ignored = data.get("ignoredLocalFiles", [])
        if not isinstance(ignored, list) or not all(isinstance(i, str) for i in ignored):
            raise _Malformed("ignoredLocalFiles: expected a list of strings")
        return HfDownload(
            repo=base.repo, revision=base.revision, commit=base.commit, license=base.license,
            gated=base.gated, slug=base.slug, source=base.source, files=base.files,
            total_bytes=base.total_bytes, builds=base.builds,
            out_dir=Path(_str(data, "outDir")), manifest=Path(_str(data, "manifest")),
            manifest_sha256=_str(data, "manifestSha256"), fetched=_int(data, "fetched"),
            kept=_int(data, "kept"), hf_sha256_matched=_int(data, "hfSha256Matched"),
            blob_id_matched=_int(data, "blobIdMatched"),
            ignored_local_files=tuple(str(i) for i in ignored),
        )

    return _ok(runner, args, timeout, False, parse, refusals=True)


# --- torrent create ---------------------------------------------------------
def torrent_create(
    runner: CliRunner, manifest: str | Path, shard_dir: str | Path, *,
    out_dir: str | Path, write_manifest: str | Path, trackers: Sequence[str], timeout: int,
) -> TorrentSet:
    """``torrent create MANIFEST DIR --out-dir DIR --tracker URL... --write-manifest PATH``.

    Writes ``<build-id>.torrent`` per build into ``out_dir`` (which must exist).
    """
    args = ["torrent", "create", _path(manifest), _path(shard_dir), "--out-dir", _path(out_dir)]
    for tracker in trackers:
        if not isinstance(tracker, str) or "://" not in tracker or tracker.startswith("-"):
            raise ValueError("tracker must be an announce URL")
        args += ["--tracker", tracker]
    args += ["--write-manifest", _path(write_manifest)]

    def parse(data: dict[str, object]) -> TorrentSet:
        _is(data, "ok", True)
        torrents = tuple(
            Torrent(
                id=_str(t, "id"), info_hash=_str(t, "infoHash"), name=_str(t, "name"),
                multi_file=_bool(t, "multiFile"), piece_length=_int(t, "pieceLength"),
                pieces=_int(t, "pieces"), size_bytes=_int(t, "sizeBytes"),
                magnet=_str(t, "magnet"), torrent=Path(_str(t, "torrent")),
            )
            for t in _objects(data, "torrents")
        )
        for torrent in torrents:
            if not _COMMIT_RE.fullmatch(torrent.info_hash):
                raise _Malformed("infoHash: expected 40 hex digits")
        return TorrentSet(
            manifest=Path(_str(data, "manifest")), torrents=torrents,
            written_manifest=Path(_str(data, "writtenManifest")),
            written_manifest_sha256=_str(data, "writtenManifestSha256"),
        )

    return _ok(runner, args, timeout, False, parse)


# --- filecoin upload --------------------------------------------------------
def _plan(data: dict[str, object]) -> FilecoinPlan:
    shards = tuple(
        FilecoinShard(_str(s, "label"), _int(s, "sizeBytes"), _str(s, "sha256"))
        for s in _objects(data, "shards")
    )
    return FilecoinPlan(
        network=_str(data, "network"), chain_id=_int(data, "chainId"),
        copies=_int(data, "copies"), shards=shards, total_bytes=_int(data, "totalBytes"),
    )


def _filecoin_file(data: dict[str, object]) -> FilecoinFile:
    copies = tuple(
        FilecoinCopy(_ident(c, "providerId"), _ident(c, "dataSetId"), _ident(c, "pieceId"),
                     _str(c, "role"), _opt_str(c, "retrievalUrl"))
        for c in _objects(data, "copies")
    )
    failed = data.get("failedAttempts", [])
    if not isinstance(failed, list):
        raise _Malformed("failedAttempts: expected a list")
    return FilecoinFile(
        label=_str(data, "label"), piece_cid=_str(data, "pieceCid"),
        size_bytes=_amount(data.get("size"), "size"), complete=_bool(data, "complete"),
        requested_copies=_amount(data.get("requestedCopies"), "requestedCopies"),
        copies=copies, failed_attempts=len(failed),
    )


def _upload(data: dict[str, object]) -> FilecoinUpload:
    _is(data, "sent", True)
    plan = _plan(data)
    files = tuple(_filecoin_file(f) for f in _objects(data, "files"))
    labels = data.get("incomplete", [])
    if not isinstance(labels, list) or not all(isinstance(i, str) for i in labels):
        raise _Malformed("incomplete: expected a list of labels")
    incomplete = tuple(str(i) for i in labels)
    if _bool(data, "ok") is bool(incomplete) or len(files) != len(plan.shards):
        raise _Malformed("ok, incomplete and files disagree")
    written = _opt_str(data, "writtenManifest")
    digest = _opt_str(data, "writtenManifestSha256")
    if not incomplete and (not written or not digest):
        raise _Malformed("writtenManifest: missing after a complete upload")
    return FilecoinUpload(
        network=plan.network, chain_id=plan.chain_id, copies=plan.copies, shards=plan.shards,
        total_bytes=plan.total_bytes, payer=_opt_str(data, "payer"),
        funding_tx=_opt_str(data, "fundingTx"), files=files, incomplete=incomplete,
        written_manifest=Path(written) if written else None,
        written_manifest_sha256=digest if written else None,
    )


def filecoin_upload_preview(
    runner: CliRunner, manifest: str | Path, shard_dir: str | Path, *,
    timeout: int, network: str = "calibration",
) -> FilecoinPlan:
    """``filecoin upload MANIFEST DIR --network NAME --dry-run``: offline re-check and plan."""
    args = ["filecoin", "upload", _path(manifest), _path(shard_dir),
            "--network", _match(re.compile("calibration"), network, "network"), "--dry-run"]

    def parse(data: dict[str, object]) -> FilecoinPlan:
        _is(data, "ok", True)
        _is(data, "sent", False)
        return _plan(data)

    return _ok(runner, args, timeout, False, parse)


def filecoin_upload_send(
    runner: CliRunner, manifest: str | Path, shard_dir: str | Path, *,
    write_manifest: str | Path, rpc_url: str, sender: str, timeout: int,
    fund: bool = False, synapse_dir: str | Path | None = None,
    network: str = "calibration", https_mirrors: bool = True,
    parallel: int = FILECOIN_PARALLEL,
) -> FilecoinUpload:
    """``filecoin upload MANIFEST DIR --network NAME --send --parallel 4 --https-mirrors
    --write-manifest PATH --rpc-url URL --from ADDRESS [--synapse-dir DIR] [--fund]``.

    Without ``fund`` a needed deposit raises FundingNeeded and nothing is uploaded: check
    its ``deposit_base_units`` against the budget, then call again with ``fund=True``.
    The CLI's success JSON carries ``fundingTx`` but not the amount deposited.
    Without ``synapse_dir`` the CLI reads MODELHUB_SYNAPSE_DIR.
    """
    if type(parallel) is not int or not 1 <= parallel <= 16:
        raise ValueError("parallel must be from 1 to 16")
    args = ["filecoin", "upload", _path(manifest), _path(shard_dir),
            "--network", _match(re.compile("calibration"), network, "network"),
            "--send", "--parallel", str(parallel)]
    if https_mirrors:
        args.append("--https-mirrors")
    args += ["--write-manifest", _path(write_manifest),
             "--rpc-url", _http_url(rpc_url, "rpc_url"),
             "--from", _match(_ADDRESS_RE, sender, "sender address")]
    if synapse_dir is not None:
        args += ["--synapse-dir", _path(synapse_dir)]
    if fund:
        args.append("--fund")

    result = _run(runner, args, timeout, True)
    if result.exit_code == 0:
        upload = _parsed(result, args, True, _upload)
        if upload.incomplete:
            raise IncompleteUpload(upload)
        return upload
    payload = _payload(result)
    if payload is None:
        raise _fail(result, args, True)
    if payload.get("sent") is False and "funding" in payload:
        # The bridge stopped before any upload: this outcome is certain.
        funding = payload["funding"]
        try:
            if not isinstance(funding, dict):
                raise _Malformed("funding: expected an object")
            deposit = _amount(funding.get("depositUSDFCBaseUnits"), "depositUSDFCBaseUnits")
        except _Malformed as exc:
            raise CliFailure(_name(args), result.exit_code,
                             f"funding needed, amount unreadable: {exc}") from None
        raise FundingNeeded(deposit, funding.get("includesApproval") is True)
    upload = _parsed(result, args, True, _upload)
    if not upload.incomplete:
        raise CliAmbiguous(_name(args), True, False, _reason(result))
    raise IncompleteUpload(upload)


# --- pin --------------------------------------------------------------------
def bare_cid(cid: str) -> str:
    """The CID without its ``ipfs://`` prefix: ``pin --send`` prints the prefixed form,
    the offline preview and other pinning services the bare one."""
    return cid.removeprefix("ipfs://")


def _pin(published: bool, provider: str) -> Callable[[dict[str, object]], PinResult]:
    def parse(data: dict[str, object]) -> PinResult:
        _is(data, "published", published)
        result = PinResult(_str(data, "manifestCID"), _str(data, "provider"), published)
        if result.provider != provider:
            raise _Malformed("provider: differs from the one requested")
        return result
    return parse


def _pin_args(manifest: str | Path, provider: str, readme: str | Path | None) -> list[str]:
    args = ["pin", _path(manifest), "--provider", provider]
    if readme is not None:
        args += ["--readme", _path(readme)]
    return args


def pin_bundle(
    runner: CliRunner, manifest: str | Path, *, bundle_out: str | Path, timeout: int,
    readme: str | Path | None = None,
) -> PinResult:
    """``pin MANIFEST --provider dry-run [--readme PATH] --bundle-out PATH``.

    Offline: writes the bundle and returns its bare CIDv1. ``bundle_out`` must not
    exist (the CLI creates it exclusively). README defaults to the one beside MANIFEST.
    """
    args = _pin_args(manifest, "dry-run", readme) + ["--bundle-out", _path(bundle_out)]
    return _ok(runner, args, timeout, False, _pin(False, "dry-run"))


def pin_ipfs(
    runner: CliRunner, manifest: str | Path, *, endpoint: str, timeout: int,
    readme: str | Path | None = None,
) -> PinResult:
    """``pin MANIFEST --provider ipfs [--readme PATH] --endpoint URL --send``: add the
    bundle to a Kubo node. The CID comes back as ``ipfs://...``; compare with bare_cid."""
    args = _pin_args(manifest, "ipfs", readme)
    args += ["--endpoint", _http_url(endpoint, "endpoint"), "--send"]
    return _ok(runner, args, timeout, True, _pin(True, "ipfs"))


# --- registry ---------------------------------------------------------------
def _registry_tx(sent: bool, method: str) -> Callable[[dict[str, object]], RegistryTx]:
    def parse(data: dict[str, object]) -> RegistryTx:
        _is(data, "sent", sent)
        if _str(data, "method") != method:
            raise _Malformed("method: differs from the one requested")
        repo_id = _hex(data, "repoId", _BYTES32_RE) if method == "createRepo" else None
        return RegistryTx(
            sent=sent, to=_hex(data, "to", _ADDRESS_RE), method=method,
            data=None if sent else _str(data, "data"),
            tx_hash=_hex(data, "txHash", _BYTES32_RE) if sent else None,
            repo_id=repo_id,
        )
    return parse


def _wallet(rpc_url: str, sender: str, registry: str | None) -> list[str]:
    args = ["--rpc-url", _http_url(rpc_url, "rpc_url"),
            "--from", _match(_ADDRESS_RE, sender, "sender address")]
    return args + _registry(registry)


def _registry(registry: str | None) -> list[str]:
    if registry is None:
        return []
    return ["--registry", _match(_ADDRESS_RE, registry, "registry address")]


def repo_create_preview(
    runner: CliRunner, slug: str, *, timeout: int, registry: str | None = None,
) -> RegistryTx:
    """``repo create --slug SLUG --relation BASE [--registry ADDRESS] --dry-run``:
    the unsigned createRepo call and the repoId, offline."""
    args = ["repo", "create", "--slug", _slug(slug), "--relation", "BASE"]
    args += _registry(registry) + ["--dry-run"]
    return _ok(runner, args, timeout, False, _registry_tx(False, "createRepo"))


def repo_create_send(
    runner: CliRunner, slug: str, *, rpc_url: str, sender: str, timeout: int,
    registry: str | None = None,
) -> RegistryTx:
    """``repo create --slug SLUG --relation BASE --rpc-url URL --from ADDRESS
    [--registry ADDRESS] --send``: the wallet behind the RPC signs createRepo."""
    args = ["repo", "create", "--slug", _slug(slug), "--relation", "BASE"]
    args += _wallet(rpc_url, sender, registry) + ["--send"]
    return _ok(runner, args, timeout, True, _registry_tx(True, "createRepo"))


def _push_args(repo_id: str, parent_hash: str, manifest_cid: str) -> list[str]:
    cid = _match(_CID_RE, manifest_cid, "manifest CID")
    return ["commit", "push", "--repo-id", _match(_BYTES32_RE, repo_id, "repo id"),
            "--parent-hash", _match(_BYTES32_RE, parent_hash, "parent hash"),
            "--manifest-cid", cid]


def commit_push_preview(
    runner: CliRunner, repo_id: str, parent_hash: str, manifest_cid: str, *,
    timeout: int, registry: str | None = None,
) -> RegistryTx:
    """``commit push --repo-id HEX --parent-hash HEX --manifest-cid CID
    [--registry ADDRESS] --dry-run``. ``parent_hash`` is the repo's head, or
    ZERO_BYTES32 for the first commit."""
    args = _push_args(repo_id, parent_hash, manifest_cid) + _registry(registry) + ["--dry-run"]
    return _ok(runner, args, timeout, False, _registry_tx(False, "pushCommit"))


def commit_push_send(
    runner: CliRunner, repo_id: str, parent_hash: str, manifest_cid: str, *,
    rpc_url: str, sender: str, timeout: int, registry: str | None = None,
) -> RegistryTx:
    """``commit push --repo-id HEX --parent-hash HEX --manifest-cid CID --rpc-url URL
    --from ADDRESS [--registry ADDRESS] --send``. The CLI refuses a stale parent
    before sending (a CliFailure)."""
    args = _push_args(repo_id, parent_hash, manifest_cid)
    args += _wallet(rpc_url, sender, registry) + ["--send"]
    return _ok(runner, args, timeout, True, _registry_tx(True, "pushCommit"))
