"""One HTTP exchange over urllib, behind a callable that tests replace."""

import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import NamedTuple

from ..core.errors import ArchiverError

USER_AGENT = "modelhub-archiver/0.1"
MAX_BODY_BYTES = 64 * 1024 * 1024


class TransportError(ArchiverError):
    """No HTTP reply arrived: connection, TLS, timeout or an oversized body."""


class HttpResponse(NamedTuple):
    status: int
    headers: Mapping[str, str]
    """Header names in lower case."""
    body: bytes


Opener = Callable[[urllib.request.Request, float], HttpResponse]
"""Takes the request and a timeout in seconds. Returns every HTTP status as a response
and raises TransportError when there is none."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def _lower(headers: object) -> dict[str, str]:
    items = getattr(headers, "items", None)
    return {str(k).lower(): str(v) for k, v in items()} if callable(items) else {}


def urllib_opener(request: urllib.request.Request, timeout: float) -> HttpResponse:
    """The real Opener. Follows no redirect, so headers never leave the configured host."""
    director = urllib.request.build_opener(_NoRedirect)
    try:
        try:
            reply = director.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            reply = exc
        with reply:
            body = reply.read(MAX_BODY_BYTES + 1)
            if len(body) > MAX_BODY_BYTES:
                raise TransportError(f"reply larger than {MAX_BODY_BYTES} bytes")
            return HttpResponse(int(reply.status), _lower(reply.headers), body)
    except TransportError:
        raise
    except (OSError, ValueError) as exc:  # URLError and timeouts are OSError
        raise TransportError(f"{type(exc).__name__}: no HTTP reply") from None
