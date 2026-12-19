"""Hugging Face model listing and revision lookup over urllib."""

import heapq
import json
import re
import time
import urllib.request
from collections.abc import Callable, Iterator
from urllib.parse import quote, urlencode, urljoin, urlsplit

from ..core.config import Discovery
from ..core.errors import ArchiverError
from ..core.ports import HubClient, Model, Revision
from .http import USER_AGENT, HttpResponse, Opener, TransportError, urllib_opener

_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_NEXT = re.compile(r'<([^>]+)>\s*;[^,]*\brel="?next"?')
_RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


class HubError(ArchiverError):
    """Hugging Face did not give a usable answer."""


class HfHubClient(HubClient):
    """Lists models by downloads, descending, and resolves a repo's head commit and size.

    Sends no token: only public repositories are seen. Sleeps only through `sleep`.
    """

    def __init__(
        self,
        discovery: Discovery,
        *,
        opener: Opener = urllib_opener,
        sleep: Callable[[float], None] = time.sleep,
        retries: int = 4,
        backoff_seconds: float = 2.0,
        max_backoff_seconds: float = 60.0,
        timeout_seconds: float = 30.0,
        page_size: int = 100,
        max_pages: int = 20,
    ) -> None:
        if retries < 0 or page_size < 1 or max_pages < 1:
            raise ValueError("retries >= 0, page_size >= 1 and max_pages >= 1 are required")
        self._discovery = discovery
        self._base = discovery.hf_api_url.rstrip("/")
        self._opener = opener
        self._sleep = sleep
        self._retries = retries
        self._backoff = backoff_seconds
        self._max_backoff = max_backoff_seconds
        self._timeout = timeout_seconds
        self._page_size = page_size
        self._max_pages = max_pages

    # -- port -----------------------------------------------------------------

    def models(self, limit: int) -> Iterator[Model]:
        """At most min(limit, discovery.limit) models, most downloaded first.

        Lazy: pages and sizes are fetched as the result is consumed. Drops private,
        disabled and owner-less repos, those under min_downloads, those without one of
        pipeline_tags (empty accepts any) and those whose head revision is larger than
        max_bytes_per_repo. A repo whose revision cannot be read is dropped too.
        """
        wanted = min(limit, self._discovery.limit)
        if wanted <= 0:
            return
        tags: tuple[str | None, ...] = tuple(dict.fromkeys(self._discovery.pipeline_tags)) or (None,)
        streams = [self._listing(tag) for tag in tags]
        seen: set[str] = set()
        count = 0
        for model in heapq.merge(*streams, key=lambda m: -m.downloads):
            key = model.repo.casefold()
            if key in seen:
                continue
            seen.add(key)
            try:
                size = self.revision(model.repo).size_bytes
            except HubError:
                continue
            if size > self._discovery.max_bytes_per_repo:
                continue
            yield model
            count += 1
            if count >= wanted:
                return

    def revision(self, repo: str) -> Revision:
        """Head commit of the default branch and the byte total of all its files."""
        if not _REPO.fullmatch(repo):
            raise HubError(f"{repo!r}: not an owner/name repo id")
        info = self._get_json(f"{self._base}/{quote(repo, safe='/')}?blobs=true")
        if not isinstance(info, dict):
            raise HubError(f"{repo}: unexpected reply")
        if info.get("private") is True or info.get("disabled") is True:
            raise HubError(f"{repo}: private or disabled")
        commit = info.get("sha")
        siblings = info.get("siblings")
        if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
            raise HubError(f"{repo}: reply has no commit sha")
        if not isinstance(siblings, list):
            raise HubError(f"{repo}: reply has no file list")
        total = 0
        for entry in siblings:
            lfs = entry.get("lfs") if isinstance(entry, dict) else None
            size = lfs.get("size") if isinstance(lfs, dict) else (
                entry.get("size") if isinstance(entry, dict) else None)
            if type(size) is not int or size < 0:
                raise HubError(f"{repo}: a file has no size")
            total += size
        return Revision(commit, total)

    # -- listing --------------------------------------------------------------

    def _listing(self, tag: str | None) -> Iterator[Model]:
        params = {"sort": self._discovery.sort, "direction": "-1",
                  "limit": str(self._page_size)}
        if tag is not None:
            params["pipeline_tag"] = tag
        url: str | None = f"{self._base}?{urlencode(params)}"
        for _ in range(self._max_pages):
            if url is None:
                return
            reply = self._get(url)
            items = _decode(reply, url)
            if not isinstance(items, list):
                raise HubError("model listing is not an array")
            for item in items:
                model = _model(item)
                if model is None or not isinstance(item, dict):
                    continue
                if model.downloads < self._discovery.min_downloads:
                    return
                if item.get("private") is True or item.get("disabled") is True:
                    continue
                if tag is not None and model.pipeline_tag != tag:
                    continue
                yield model
            if not items:
                return
            url = self._next_url(url, reply.headers.get("link", ""))

    def _next_url(self, current: str, link: str) -> str | None:
        match = _NEXT.search(link)
        if match is None:
            return None
        target = urljoin(current, match.group(1))
        here, there = urlsplit(self._base), urlsplit(target)
        if (there.scheme, there.netloc) != (here.scheme, here.netloc):
            raise HubError("next page link leaves the configured Hugging Face host")
        return target

    # -- transport ------------------------------------------------------------

    def _get_json(self, url: str) -> object:
        return _decode(self._get(url), url)

    def _get(self, url: str) -> HttpResponse:
        path = urlsplit(url).path
        failure = "no attempt"
        for attempt in range(self._retries + 1):
            request = urllib.request.Request(
                url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
            wait = min(self._max_backoff, self._backoff * (2 ** attempt))
            try:
                reply = self._opener(request, self._timeout)
            except TransportError as exc:
                failure = str(exc)
            else:
                if 200 <= reply.status < 300:
                    return reply
                failure = f"HTTP {reply.status}"
                if reply.status not in _RETRY_STATUS:
                    break
                after = reply.headers.get("retry-after", "")
                if after.isdigit():
                    wait = min(self._max_backoff, max(wait, float(after)))
            if attempt < self._retries:
                self._sleep(wait)
        raise HubError(f"GET {path}: {failure}")


def _decode(reply: HttpResponse, url: str) -> object:
    try:
        return json.loads(reply.body.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise HubError(f"GET {urlsplit(url).path}: reply is not JSON") from None


def _model(item: object) -> Model | None:
    """A listing entry as a Model, or None when it has no owner/name id or download count."""
    if not isinstance(item, dict):
        return None
    repo = item.get("id", item.get("modelId"))
    downloads = item.get("downloads")
    tag = item.get("pipeline_tag")
    if not isinstance(repo, str) or not _REPO.fullmatch(repo):
        return None
    if type(downloads) is not int or downloads < 0:
        return None
    return Model(repo, downloads, tag if isinstance(tag, str) else None)
