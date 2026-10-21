"""One HTTP client for every connector: timeouts, careful retries, rate-limit handling, and nothing secret in an error or a log line.

Retried: network failures, 429 (waiting as long as the server asks, up to a cap), and 502, 503 and 504. Not retried: any other
4xx, because repeating a refused or invalid request cannot help. After the retries are used up an HttpError is raised, and the
connector turns it into a SourceError, so the job reports a failed read and posts nothing.

Errors and logs carry the method, the path without its query string, and the status. Never a header, a token or a query value.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

class _RedactQueryStrings(logging.Filter):
    """httpx logs every request's full URL, query string included. Keep the request lines and drop what follows the '?'."""

    _QUERY = re.compile(r"\?[^\s\"']*")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(self._clean(a) for a in record.args)
        record.msg = self._clean(record.msg)
        return True

    def _clean(self, value: Any) -> Any:
        if isinstance(value, httpx.URL):
            return str(value.copy_with(query=None))
        if isinstance(value, str):
            return self._QUERY.sub("", value)
        return value


def _install_log_redaction() -> None:
    target = logging.getLogger("httpx")
    if not any(isinstance(f, _RedactQueryStrings) for f in target.filters):
        target.addFilter(_RedactQueryStrings())


RETRY_STATUSES = frozenset({429, 502, 503, 504})
MAX_RETRY_WAIT_SECONDS = 60.0


class HttpError(Exception):
    """A request failed for good. `status` is the HTTP status, or None for a network failure."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _where(method: str, url: str) -> str:
    parts = urlsplit(url)
    return f"{method} {parts.path or '/'}"


class HttpClient:
    def __init__(
        self,
        base_url: str,
        *,
        auth: httpx.Auth | tuple[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 30.0,
        max_retries: int = 3,
        backoff_seconds: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        _install_log_redaction()
        self._base_url = base_url.rstrip("/")
        self._max_retries = max_retries
        self._backoff = backoff_seconds
        self._sleep = sleep
        self._client = httpx.Client(auth=auth, headers=headers, timeout=timeout, transport=transport, follow_redirects=False)

    def close(self) -> None:
        self._client.close()

    def _absolute(self, path_or_url: str) -> str:
        if path_or_url.startswith(("http://", "https://")):
            if not path_or_url.startswith(self._base_url):
                raise HttpError(f"refusing to follow a link outside {urlsplit(self._base_url).netloc}")
            return path_or_url
        return f"{self._base_url}/{path_or_url.lstrip('/')}"

    def request(self, method: str, path_or_url: str, *, params: dict[str, Any] | None = None, json: Any = None) -> httpx.Response:
        url = self._absolute(path_or_url)
        where = _where(method, url)
        for attempt in range(self._max_retries + 1):
            try:
                response = self._client.request(method, url, params=params, json=json)
            except httpx.TransportError as exc:
                if attempt == self._max_retries:
                    raise HttpError(f"{where}: could not reach the server ({type(exc).__name__})") from None
                self._wait(attempt, None, where, type(exc).__name__)
                continue
            if response.status_code in RETRY_STATUSES and attempt < self._max_retries:
                self._wait(attempt, response.headers.get("Retry-After"), where, str(response.status_code))
                continue
            if response.status_code >= 400:
                raise HttpError(f"{where}: HTTP {response.status_code}", response.status_code)
            return response
        raise HttpError(f"{where}: gave up after {self._max_retries} retries")  # pragma: no cover -- the loop always returns or raises

    def _wait(self, attempt: int, retry_after: str | None, where: str, why: str) -> None:
        wait = self._backoff * (2**attempt)
        if retry_after:
            try:
                wait = max(wait, float(retry_after))
            except ValueError:
                pass
        wait = min(wait, MAX_RETRY_WAIT_SECONDS)
        logger.warning("retrying %s in %.1fs (%s)", where, wait, why)
        self._sleep(wait)

    def get_json(self, path_or_url: str, *, params: dict[str, Any] | None = None) -> Any:
        return self._json(self.request("GET", path_or_url, params=params), "GET", path_or_url)

    def post_json(self, path_or_url: str, *, json: Any) -> Any:
        return self._json(self.request("POST", path_or_url, json=json), "POST", path_or_url)

    def _json(self, response: httpx.Response, method: str, path_or_url: str) -> Any:
        try:
            return response.json()
        except ValueError:
            raise HttpError(f"{_where(method, self._absolute(path_or_url))}: the reply was not JSON", response.status_code) from None
