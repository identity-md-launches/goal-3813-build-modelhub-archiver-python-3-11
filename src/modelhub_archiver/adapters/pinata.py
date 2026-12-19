"""Pinata pinFileToIPFS upload of the pin bundle."""

import json
import os
import secrets
import urllib.request
from collections.abc import Iterator, Mapping
from pathlib import Path

from ..core.config import Pin
from ..core.errors import ArchiverError
from ..core.ports import BundlePublisher
from .http import USER_AGENT, Opener, TransportError, urllib_opener

_CHUNK = 1024 * 1024
_ENDPOINT = "/pinning/pinFileToIPFS"


class PinataError(ArchiverError):
    """Pinata refused the upload or gave no usable CID. Pinning the same bytes again is safe."""


class PinataBundlePublisher(BundlePublisher):
    """Posts the exact bundle bytes with cidVersion 1 and returns the CID Pinata reports.

    The caller compares that CID with the CLI's and refuses on a difference; this class
    only reports. The JWT is read from the environment variable named by
    pin.pinata_jwt_env at each publish and is sent as a header to pin.pinata_api_url alone.
    """

    def __init__(
        self,
        pin: Pin,
        *,
        opener: Opener = urllib_opener,
        environ: Mapping[str, str] | None = None,
        timeout_seconds: float = 120.0,
        filename: str = "manifest.json",
    ) -> None:
        self._url = pin.pinata_api_url.rstrip("/") + _ENDPOINT
        self._env_name = pin.pinata_jwt_env
        self._opener = opener
        self._environ = environ
        self._timeout = timeout_seconds
        self._filename = filename

    def publish(self, path: Path) -> str:
        """Upload the file at path; return the bare CID (no ipfs:// prefix)."""
        environ = os.environ if self._environ is None else self._environ
        jwt = environ.get(self._env_name, "").strip()
        if not jwt or not jwt.isprintable() or " " in jwt:
            raise PinataError(f"environment variable {self._env_name} holds no Pinata JWT")
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise PinataError(f"bundle {path}: {type(exc).__name__}") from None

        boundary = "----modelhub-archiver-" + secrets.token_hex(16)
        head = (
            _field(boundary, "pinataOptions", json.dumps({"cidVersion": 1}))
            + _field(boundary, "pinataMetadata", json.dumps({"name": self._filename}))
            + f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
              f"filename=\"{self._filename}\"\r\n"
              "Content-Type: application/octet-stream\r\n\r\n".encode()
        )
        tail = f"\r\n--{boundary}--\r\n".encode()

        def body() -> Iterator[bytes]:
            yield head
            sent = 0
            with path.open("rb") as handle:
                while chunk := handle.read(_CHUNK):
                    sent += len(chunk)
                    yield chunk
            if sent != size:
                raise PinataError(f"bundle {path} changed size during upload")
            yield tail

        request = urllib.request.Request(self._url, data=body(), method="POST", headers={
            "Authorization": f"Bearer {jwt}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(head) + size + len(tail)),
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        })
        try:
            reply = self._opener(request, self._timeout)
        except TransportError as exc:
            raise PinataError(f"pinFileToIPFS: {exc}") from None
        if not 200 <= reply.status < 300:
            raise PinataError(f"pinFileToIPFS: HTTP {reply.status}")
        try:
            answer = json.loads(reply.body.decode("utf-8"))
        except (UnicodeError, ValueError):
            raise PinataError("pinFileToIPFS: reply is not JSON") from None
        cid = answer.get("IpfsHash") if isinstance(answer, dict) else None
        if not isinstance(cid, str) or not cid.isascii() or not cid.isalnum():
            raise PinataError("pinFileToIPFS: reply has no IpfsHash")
        return cid


def _field(boundary: str, name: str, value: str) -> bytes:
    return (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
            f"{value}\r\n").encode()
