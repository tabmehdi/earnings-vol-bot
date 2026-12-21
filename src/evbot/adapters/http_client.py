import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

import requests

from evbot.adapters.rate_limiter import RateLimiter

RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
# A daily quota can ask for hours: waiting that long would hold up the session's exits.
MAX_RETRY_AFTER_SECONDS = 60.0

Params = Mapping[str, str | int | float]


class HttpRequestError(Exception):
    """Adapters translate this into their port's error. status and body are set when
    the server answered, so an adapter can tell a refusal from an outage."""

    def __init__(self, message: str, status: int | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class JsonGetter(Protocol):
    """What adapters need from an HTTP client, so another library can be plugged in."""

    def get(
        self,
        url: str,
        params: Params | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any: ...


class TextGetter(Protocol):
    def get_text(self, url: str, params: Params | None = None) -> str: ...


class RequestsJsonHttpClient:
    def __init__(
        self,
        session: requests.Session,
        timeout: float,
        max_retries: int,
        backoff_seconds: float,
        sleep: Callable[[float], None] = time.sleep,
        limiter: RateLimiter | None = None,
    ) -> None:
        self._session = session
        self._timeout = timeout
        self._max_retries = max_retries
        self._backoff_seconds = backoff_seconds
        self._sleep = sleep
        self._limiter = limiter
        self._request_count = 0

    @property
    def request_count(self) -> int:
        return self._request_count

    def get(
        self,
        url: str,
        params: Params | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        return self._decoded(self._answer(url, params, headers), url)

    def get_text(self, url: str, params: Params | None = None) -> str:
        response = self._answer(url, params, None)
        self._refuse_errors(response, url)
        return response.content.decode("utf-8-sig", errors="replace")

    def _answer(
        self, url: str, params: Params | None, headers: Mapping[str, str] | None
    ) -> requests.Response:
        failure = "no attempt made"
        last_status: int | None = None
        last_body = ""
        for attempt in range(self._max_retries + 1):
            retry_after: float | None = None
            self._take_token()
            self._request_count += 1
            try:
                response = self._session.get(
                    url, params=params, headers=headers, timeout=self._timeout
                )
            except (
                requests.ConnectionError,
                requests.Timeout,
                requests.exceptions.ChunkedEncodingError,  # the answer was cut short
            ) as error:
                failure = f"{type(error).__name__} calling {url}"
            else:
                if response.status_code not in RETRYABLE_STATUSES:
                    return response
                failure = f"HTTP {response.status_code} from {url}"
                last_status, last_body = response.status_code, response.text[:500]
                retry_after = self._retry_after(response)
            if attempt < self._max_retries:
                self._sleep(retry_after or self._backoff_seconds * 2**attempt)
        raise HttpRequestError(failure, last_status, last_body)

    def _take_token(self) -> None:
        if self._limiter is not None:
            self._limiter.acquire()

    @staticmethod
    def _refuse_errors(response: requests.Response, url: str) -> None:
        if response.status_code >= 400:
            raise HttpRequestError(
                f"HTTP {response.status_code} from {url}",
                response.status_code,
                response.text[:500],
            )

    @classmethod
    def _decoded(cls, response: requests.Response, url: str) -> Any:
        cls._refuse_errors(response, url)
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError as error:
            raise HttpRequestError(f"invalid JSON from {url}") from error

    @staticmethod
    def _retry_after(response: requests.Response) -> float | None:
        try:
            return min(float(response.headers["Retry-After"]), MAX_RETRY_AFTER_SECONDS)
        except (KeyError, ValueError):
            return None
