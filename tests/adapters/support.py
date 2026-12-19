"""Canned HTTP for adapter tests: no socket is opened."""

import json
import urllib.request
from collections.abc import Mapping
from pathlib import Path

from modelhub_archiver.adapters.http import HttpResponse, TransportError
from modelhub_archiver.core.config import Config, load_config

EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "archiver.example.toml"


def example_config() -> Config:
    return load_config(EXAMPLE)


def reply(payload: object, status: int = 200,
          headers: Mapping[str, str] | None = None) -> HttpResponse:
    return HttpResponse(status, dict(headers or {}), json.dumps(payload).encode())


class CannedOpener:
    """Answers each URL from a FIFO of replies or exceptions; records every request."""

    def __init__(self) -> None:
        self.routes: dict[str, list[HttpResponse | Exception]] = {}
        self.requests: list[urllib.request.Request] = []
        self.timeouts: list[float] = []

    def add(self, url: str, *outcomes: HttpResponse | Exception) -> None:
        self.routes.setdefault(url, []).extend(outcomes)

    @property
    def urls(self) -> list[str]:
        return [request.full_url for request in self.requests]

    def __call__(self, request: urllib.request.Request, timeout: float) -> HttpResponse:
        self.requests.append(request)
        self.timeouts.append(timeout)
        queue = self.routes.get(request.full_url)
        if not queue:
            raise AssertionError(f"unexpected request {request.full_url}")
        outcome = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


__all__ = ["CannedOpener", "TransportError", "example_config", "reply"]
