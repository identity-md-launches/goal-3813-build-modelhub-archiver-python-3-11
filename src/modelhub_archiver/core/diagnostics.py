"""Sanitize untrusted diagnostic text before it is truncated, logged, stored or shown.

CLI stderr, exception messages and remote error bodies may echo endpoints and
credentials. ``sanitize`` masks:

* URLs (any ``scheme://...``) as ``<url>``, except plain ``ipfs://``/``ipns://``
  content addresses;
* ``Bearer``/``Basic`` credentials and compact JWTs (``eyJ...``) as ``<redacted>``;
* the value after a credential label such as ``api_key``, ``API-Key``,
  ``"apiKey": "..."``, ``Authorization: ...``, ``access_token=...`` or
  ``--api-key VALUE``, keeping the label so the message still says what failed;
* credential query parameters (``?key=...``) in URL-like text without a scheme;
* Hugging Face user tokens (``hf_`` followed by a long run of letters).

Hex digests, transaction hashes, CIDs, slugs, repo ids and refusal wording are
left alone: only labelled values and the shapes above are masked. The module has
no project imports, so every layer can use it without an import cycle.
"""

from __future__ import annotations

import json
import re

__all__ = ["MASK", "URL_MASK", "sanitize", "sanitize_detail"]

MASK = "<redacted>"
URL_MASK = "<url>"

_LABEL = (
    r"(?:x[-_ ]?)?api[-_ ]?key"
    r"|(?:access|auth|refresh|id|bearer|session|api)[-_ ]?token"
    r"|(?:client|api|secret)[-_ ]?secret|secret[-_ ]?key|private[-_ ]?key"
    r"|(?:proxy[-_ ]?)?authorization"
    r"|password|passwd|passkey|secret|token|jwt"
)
_SCHEME = r"(?:(?:Bearer|Basic|Token|Digest)\s+)?"
_LABELLED = re.compile(
    r"(?P<head>(?:(?<![A-Za-z0-9])|(?-i:(?<=[a-z])(?=[A-Z])))(?:" + _LABEL + r")(?![A-Za-z0-9])"
    r"(?:\\?[\"'])?[ \t]*(?:=>|[:=])[ \t]*" + _SCHEME + r")"
    r"(?:(?P<q>\\?[\"'])(?P<quoted>[^\n]*?)(?P=q)"
    r"|(?P<open>\\?[\"'])?(?P<bare>[^\s\"'\\,;&}\])]+))",
    re.IGNORECASE,
)
_FLAG = re.compile(
    r"(?P<head>(?<![A-Za-z0-9-])--(?:" + _LABEL.replace(" ", "") + r")[ \t]+)"
    r"(?P<value>(?!--)[^\s\"'\\]+)",
    re.IGNORECASE,
)
# The scheme is anchored and bounded so a long run of letters is scanned once, not
# once per starting position.
_URL = re.compile(r"(?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,31}://[^\s<>\"'\\]+", re.IGNORECASE)
# A content address such as ipfs://bafy.../file names data, not a place or a secret.
_CONTENT_URI = re.compile(r"(?:ipfs|ipns)://[A-Za-z0-9._/-]+", re.IGNORECASE)
_QUERY = re.compile(
    r"(?P<head>[?&](?:key|api[-_]?key|apikey|token|access[-_]?token|auth|sig|signature"
    r"|passkey|secret)=)(?P<value>[^&\s#\"'\\]+)",
    re.IGNORECASE,
)
_BEARER = re.compile(r"\b(?P<scheme>Bearer|Basic)\s+(?!<redacted>)[^\s,;\"'\\]+", re.IGNORECASE)
_JWT = re.compile(r"(?<![\w-])eyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*(?![\w-])")
_HF_TOKEN = re.compile(r"(?<![A-Za-z0-9])hf_[A-Za-z]{30,}(?![A-Za-z0-9])")


def _url(match: re.Match[str]) -> str:
    found = match.group(0)
    return found if _CONTENT_URI.fullmatch(found) else URL_MASK


def _labelled(match: re.Match[str]) -> str:
    head = match.group("head")
    quote = match.group("q")
    if quote is not None:
        return f"{head}{quote}{MASK}{quote}"
    return f"{head}{match.group('open') or ''}{MASK}"


def sanitize(text: str, *, limit: int | None = None) -> str:
    """``text`` with credentials and endpoints masked, then cut to ``limit`` characters.

    Masking runs before truncation, so a cut never leaves half a secret behind.
    The result is stable: sanitizing it again changes nothing.
    """
    safe = _URL.sub(_url, text)
    safe = _QUERY.sub(lambda m: m.group("head") + MASK, safe)
    safe = _LABELLED.sub(_labelled, safe)
    safe = _FLAG.sub(lambda m: m.group("head") + MASK, safe)
    safe = _BEARER.sub(lambda m: f"{m.group('scheme')} {MASK}", safe)
    safe = _JWT.sub(MASK, safe)
    safe = _HF_TOKEN.sub(MASK, safe)
    return safe if limit is None else safe[:limit]


# A JSON key that is a label, or ends in one after "_", "-", " " or a camelCase hump
# ("pinata_api_key", "pinataApiKey"). "token_count" or "infoHash" are not labels.
_KEY = re.compile(
    r"(?:.*(?:[-_ ]|(?-i:(?<=[a-z])(?=[A-Z]))))?(?:" + _LABEL + r")", re.IGNORECASE
)


def _walk(value: object) -> object:
    if isinstance(value, str):
        return sanitize(value)
    if isinstance(value, list):
        return [_walk(item) for item in value]
    if isinstance(value, dict):
        out: dict[str, object] = {}
        for key, item in value.items():
            name = str(key)
            if _KEY.fullmatch(name):
                out[name] = MASK if item is not None else None
            else:
                out[name] = _walk(item)
        return out
    return value


def sanitize_detail(text: str) -> str:
    """Like ``sanitize`` but keeps a JSON object or array valid JSON.

    Saved send details are parsed again on recovery, so their string values are
    sanitized one by one and values under credential keys are masked; numbers,
    hashes and other fields stay as they were.
    """
    stripped = text.strip()
    if stripped[:1] in ("{", "["):
        try:
            value: object = json.loads(stripped)
        except (ValueError, RecursionError):
            return sanitize(text)
        cleaned = _walk(value)
        return text if cleaned == value else json.dumps(cleaned)
    return sanitize(text)
