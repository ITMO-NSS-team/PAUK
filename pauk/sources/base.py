from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import CancelledError
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import requests

from pauk.redaction import redact_url
from pauk.settings import (
    ARXIV_RPS,
    CROSSREF_PUBLIC_CONCURRENCY,
    CROSSREF_PUBLIC_RPS,
    OPENALEX_PUBLIC_RPS,
    ORCID_RPS,
)

from .rate_limit import LONG_WAIT_SECONDS, HostRateLimiter, RateLimit

logger = logging.getLogger(__name__)

PUBLIC_LIMITS = {
    "api.openalex.org": RateLimit(OPENALEX_PUBLIC_RPS),
    "pub.orcid.org": RateLimit(ORCID_RPS),
    "api.crossref.org": RateLimit(CROSSREF_PUBLIC_RPS, CROSSREF_PUBLIC_CONCURRENCY),
    "arxiv.org": RateLimit(ARXIV_RPS, 1),
    "www.arxiv.org": RateLimit(ARXIV_RPS, 1),
    "export.arxiv.org": RateLimit(ARXIV_RPS, 1),
}
RATE_LIMITER = HostRateLimiter()


class HttpRequestError(requests.RequestException):
    """HTTP failure whose public representation contains no request credentials."""

    def __init__(
        self,
        method: str,
        url: str,
        *,
        status_code: int | None = None,
        cause_type: str | None = None,
    ) -> None:
        self.method = method.upper()
        self.url = redact_url(url)
        self.status_code = status_code
        reason = f"HTTP {status_code}" if status_code is not None else (cause_type or "network error")
        super().__init__(f"{self.method} request to {self.url} failed: {reason}")


class HttpClient:
    """Synchronous HTTP client with retry support."""

    RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

    def __init__(
        self, timeout: int, headers: dict[str, str] | None = None, *,
        rate_limits: dict[str, RateLimit] | None = None,
        rate_limiter: HostRateLimiter | None = None,
        cancel: threading.Event | None = None,
    ) -> None:
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(headers or {})
        self.rate_limits = PUBLIC_LIMITS | (rate_limits or {})
        self.rate_limiter = rate_limiter if rate_limiter is not None else RATE_LIMITER
        self.on_wait: Callable[[], None] | None = None
        self._cancel = cancel

    def close(self) -> None:
        self.session.close()

    def get_json(self, url: str, *, params: dict[str, Any] | None = None, retries: int = 3) -> dict[str, Any]:
        """Send a GET request and return its decoded JSON object."""
        return self.request_json("GET", url, params=params, retries=retries)

    def request_json(
        self, method: str, url: str, *, params: dict[str, Any] | None = None, json: Any | None = None, retries: int = 3,
        on_response: Callable[[requests.Response], None] | None = None,
    ) -> dict[str, Any]:
        """Send an HTTP request and retry transient failures, returning decoded JSON."""
        return self._request(method, url, params=params, json=json, retries=retries, on_response=on_response).json()

    def get_bytes(self, url: str, *, retries: int = 3, timeout: int | None = None) -> bytes:
        """Send a GET request and return the raw response body."""
        return self._request("GET", url, retries=retries, timeout=timeout).content

    def get_bytes_with_url(self, url: str, *, retries: int = 3, timeout: int | None = None) -> tuple[bytes, str]:
        """Return the response bytes and final URL after following redirects."""
        response = self._request("GET", url, retries=retries, timeout=timeout)
        return response.content, response.url

    def get_text(self, url: str, *, retries: int = 3, timeout: int | None = None) -> str:
        """Send a GET request and return the decoded response text (charset auto-detected)."""
        return self._request("GET", url, retries=retries, timeout=timeout).text

    def _request(
        self, method: str, url: str, *, params: dict[str, Any] | None = None, json: Any | None = None,
        data: dict[str, Any] | None = None, allow_redirects: bool = True,
        retries: int = 3, timeout: int | None = None,
        on_response: Callable[[requests.Response], None] | None = None,
    ) -> requests.Response:
        method = method.upper()
        safe_url = self._safe_request_url(method, url, params)
        request_kwargs: dict[str, Any] = {"timeout": timeout or self.timeout}
        if params is not None:
            request_kwargs["params"] = params
        if json is not None:
            request_kwargs["json"] = json
        if data is not None:
            request_kwargs["data"] = data
        if not allow_redirects:
            request_kwargs["allow_redirects"] = False

        for attempt in range(retries + 1):
            try:
                response = self._send(method, url, request_kwargs, attempt)
            except requests.RequestException as exc:
                if attempt == retries:
                    raise HttpRequestError(method, safe_url, cause_type=type(exc).__name__) from None
                self._wait(self._backoff_delay(attempt), type(exc).__name__, method, safe_url, attempt, retries,
                           cancel=self._cancel)
                continue

            if on_response is not None:
                on_response(response)
            delay = self._retry_delay(response, attempt)
            if delay is not None and attempt < retries:
                self._wait(delay, self._retry_reason(response), method, safe_url, attempt, retries, cancel=self._cancel)
                continue
            try:
                response.raise_for_status()
            except requests.HTTPError:
                response_url = response.url if isinstance(response.url, str) else safe_url
                raise HttpRequestError(
                    method,
                    response_url,
                    status_code=response.status_code,
                ) from None
            return response
        raise RuntimeError(f"unreachable retry state for {redact_url(url)}")

    def _send(self, method: str, url: str, kwargs: dict, attempt: int) -> requests.Response:
        """Admit each redirect separately, using Requests' prepared next request."""
        prepared = None
        history = []
        while True:
            if self._cancel is not None and self._cancel.is_set():
                raise CancelledError
            if self.on_wait is not None:
                self.on_wait()
            current_url = prepared.url if prepared is not None else url
            try:
                host = urlsplit(current_url).hostname or ""
            except ValueError:
                host = ""
            limit = self.rate_limits.get(host)
            if prepared is not None and limit is not None:
                previous = urlsplit(history[-1].url)
                current = urlsplit(current_url)
                if host in PUBLIC_LIMITS and (previous.scheme, previous.netloc) != (current.scheme, current.netloc):
                    # Requests may have stripped credentials at the origin boundary.
                    limit = limit.stricter(PUBLIC_LIMITS[host])
            if prepared is None and limit is None:
                return self.session.request(method, url, **kwargs)
            with self.rate_limiter.slot(host, limit, on_wait=self.on_wait, cancel=self._cancel):
                if prepared is None:
                    response = self.session.request(method, url, **(kwargs | {"allow_redirects": False}))
                else:
                    send_kwargs = self.session.merge_environment_settings(prepared.url, {}, None, None, None)
                    response = self.session.send(
                        prepared, timeout=kwargs["timeout"], allow_redirects=False, **send_kwargs,
                    )
                if limit is not None:
                    self._observe_limit(host, response, attempt)
            following = (getattr(response, "next", None)
                         if kwargs.get("allow_redirects", True) and getattr(response, "is_redirect", False) else None)
            if following is None:
                if history:
                    response.history = history
                return response
            history.append(response)
            if len(history) > self.session.max_redirects:
                response.close()
                raise requests.TooManyRedirects
            prepared = following

    def _observe_limit(self, host: str, response: requests.Response, attempt: int) -> None:
        count = self._positive_header(response, "X-Rate-Limit-Limit")
        interval = re.fullmatch(r"([\d.]+)s", response.headers.get("X-Rate-Limit-Interval", ""))
        seconds = self._positive_number(interval[1]) if interval is not None else None
        rate = count / seconds if count is not None and seconds is not None else None
        concurrency = self._positive_header(response, "X-Concurrency-Limit")
        self.rate_limiter.restrict(
            host, requests_per_second=rate if rate is not None and math.isfinite(rate) and rate > 0 else None,
            max_concurrent=int(concurrency) if concurrency is not None and concurrency.is_integer() else None,
        )
        if response.status_code in (429, 503) or (
            response.status_code in self.RETRYABLE_STATUS_CODES and response.headers.get("Retry-After")
        ):
            delay = self._retry_delay(response, attempt)
            if delay is not None:
                self.rate_limiter.pause(host, delay)

    @staticmethod
    def _positive_number(value: str | None) -> float | None:
        try:
            number = float(value) if value is not None else 0
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) and number > 0 else None

    @classmethod
    def _positive_header(cls, response: requests.Response, name: str) -> float | None:
        return cls._positive_number(response.headers.get(name))

    @staticmethod
    def _safe_request_url(method: str, url: str, params: dict[str, Any] | None) -> str:
        """Build the diagnostic URL once, redacting it before any request can fail."""
        try:
            prepared = requests.Request(method, url, params=params).prepare()
            return redact_url(prepared.url or url)
        except requests.RequestException:
            return redact_url(url)

    def _wait(self, delay: float, reason: str, method: str, safe_url: str, attempt: int, retries: int, *,
              cancel: threading.Event | None = None) -> None:
        """Report during retry waits, without delaying a requested stop."""
        if delay >= LONG_WAIT_SECONDS:
            resume_at = (datetime.now().astimezone() + timedelta(seconds=delay)).isoformat(timespec="seconds")
            logger.warning(
                "waiting %.0fs until %s before retrying %s %s (%s, retry %d/%d)",
                delay, resume_at, method, safe_url, reason, attempt + 1, retries,
            )
        cancel = cancel if cancel is not None else self._cancel
        if self.on_wait is None:
            if cancel is None:
                time.sleep(delay)
            elif cancel.wait(delay):
                raise CancelledError
            return
        deadline = time.monotonic() + delay
        while True:
            if cancel is not None and cancel.is_set():
                raise CancelledError
            self.on_wait()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            interval = min(1.0, remaining)
            if cancel is None:
                time.sleep(interval)
            elif cancel.wait(interval):
                raise CancelledError

    def _retry_reason(self, response: requests.Response) -> str:
        return f"HTTP {response.status_code}"

    def _retry_delay(self, response: requests.Response, attempt: int) -> float | None:
        """Return the response retry delay, or None if it must not be retried."""
        if response.status_code not in self.RETRYABLE_STATUS_CODES:
            return None
        retry_after = self._parse_retry_after(response.headers.get("Retry-After"))
        return retry_after if retry_after is not None else self._backoff_delay(attempt)

    @staticmethod
    def _parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
        """Return the Retry-After delay for either seconds or an HTTP date."""
        if not value:
            return None
        raw = value.strip()
        try:
            delay = float(raw)
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(raw)
            except (TypeError, ValueError, OverflowError):
                return None
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=UTC)
            current = now or datetime.now(UTC)
            return max(0.0, (retry_at - current).total_seconds())
        return delay if delay >= 0 and math.isfinite(delay) else None

    @staticmethod
    def _backoff_delay(attempt: int) -> float:
        """Return a capped exponential backoff for a zero-based attempt."""
        return float(min(60, 2**attempt))
