"""HTTP transport shared by both API surfaces.

One ``Transport`` owns a ``requests.Session``, applies authentication (Bearer
token or HMAC-signed API key), retries safe requests with backoff, honours
``Retry-After`` and converts every non-2xx response into an SDK exception.

``Transport`` is deliberately injectable: pass ``session=`` any object with a
``request(method, url, **kwargs)`` method to test against a fake.
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, Iterator, Optional
from urllib.parse import urlsplit

import requests

from .config import USER_AGENT
from .errors import (
    APIError,
    AuthenticationError,
    TransportError,
    error_from_response,
)
from .signing import canonical_query, path_with_query, sign_headers, split_key

_UNSET = object()
# PUT and DELETE are idempotent by definition: replaying an ``unlike``,
# ``edit_message`` or ``delete_message`` hits the same end state, so a 5xx is
# safe to retry. POST is only replayed on 429 (the server rejected it before
# processing) and never on 5xx, where a message or ban could be duplicated.
_IDEMPOTENT = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
_RETRY_STATUS = frozenset({408, 429, 500, 502, 503, 504})

__all__ = ["BearerAuth", "SignedAuth", "Transport", "put_object"]


class BearerAuth:
    """``Authorization: Bearer <token>`` — session JWT or level-1 API key."""

    def __init__(self, token: Optional[str] = None) -> None:
        self.token = token

    def apply(
        self, headers: Dict[str, str], method: str, path_query: str, body: bytes
    ) -> None:
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"


class SignedAuth:
    """Header set for level-2+ keys: key id on the wire, secret stays local."""

    def __init__(self, api_key: str) -> None:
        self.key_id, self.secret = split_key(api_key)
        if not self.secret:
            raise ValueError(
                "signed auth needs a full key of the form vsk_live_<id>_<secret>"
            )

    def apply(
        self, headers: Dict[str, str], method: str, path_query: str, body: bytes
    ) -> None:
        headers.update(sign_headers(self.key_id, self.secret, method, path_query, body))


class Transport:
    """Thin, predictable layer over ``requests``."""

    def __init__(
        self,
        base_url: str,
        *,
        auth: Any = None,
        timeout: float = 20.0,
        retries: int = 2,
        backoff: float = 0.6,
        max_retry_after: float = 30.0,
        session: Any = None,
        user_agent: str = USER_AGENT,
        require_auth: Any = None,
        on_auth_error: Any = None,
        min_interval: float = 0.0,
        jitter: float = 0.25,
        log: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> None:
        self.base_url = (base_url or "").rstrip("/")
        # Signed requests cover the on-the-wire path, including the base's
        # prefix (e.g. "/api/v1/me"), not the path relative to base_url.
        self._base_path = urlsplit(self.base_url).path.rstrip("/")
        self.auth = auth
        self.timeout = timeout
        self.retries = max(0, int(retries))
        self.backoff = backoff
        self.max_retry_after = max_retry_after
        self.user_agent = user_agent
        # Optional callable run before every authenticated request so a missing
        # token fails locally instead of as a server-side 401.
        self.require_auth = require_auth
        # Optional callback run once after an expired-session/401 rejection.
        # It receives the rejected bearer token (or None) and returns truthy
        # when the request should be replayed with the refreshed credentials.
        self.on_auth_error = on_auth_error
        self.min_interval = max(0.0, float(min_interval))
        self.jitter = min(1.0, max(0.0, float(jitter)))
        self.log = log
        self._rate_lock = threading.Lock()
        self._next_request_at = 0.0
        self._session = session if session is not None else requests.Session()

    # -- lifecycle ---------------------------------------------------------

    @property
    def session(self) -> Any:
        """The underlying ``requests.Session`` (or an injected fake)."""

        return self._session

    def close(self) -> None:
        close = getattr(self._session, "close", None)
        if callable(close):
            close()

    def __enter__(self) -> "Transport":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- request building --------------------------------------------------

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        if not path.startswith("/"):
            path = "/" + path
        return self.base_url + path

    def _wire_path(self, path_query: str) -> str:
        """The request path as the server sees it (used for signing)."""

        if path_query.startswith("http://") or path_query.startswith("https://"):
            parts = urlsplit(path_query)
            target = parts.path + (f"?{parts.query}" if parts.query else "")
            return canonical_query(target)
        return canonical_query(self._base_path + path_query)

    def _headers(
        self,
        method: str,
        path_query: str,
        body: bytes,
        extra: Optional[Dict[str, str]],
        use_auth: bool,
    ) -> Dict[str, str]:
        headers: Dict[str, str] = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        }
        if extra:
            headers.update({k: v for k, v in extra.items() if v is not None})
        if use_auth and self.auth is not None:
            self.auth.apply(headers, method, path_query, body)
        return headers

    # -- pacing, logging and retries --------------------------------------

    def _throttle(self) -> None:
        """Reserve the next request slot when client-side pacing is enabled."""

        if self.min_interval <= 0:
            return
        with self._rate_lock:
            now = time.monotonic()
            scheduled = max(now, self._next_request_at)
            self._next_request_at = scheduled + self.min_interval
        wait = scheduled - now
        if wait > 0:
            time.sleep(wait)

    def _defer(self, delay: float) -> None:
        if delay <= 0:
            return
        with self._rate_lock:
            target = time.monotonic() + delay
            if target > self._next_request_at:
                self._next_request_at = target

    @staticmethod
    def _backoff_delay(base: float, attempt: int, jitter: float) -> float:
        delay = max(0.0, base) * (2**attempt)
        if delay and jitter > 0:
            delay += random.uniform(0.0, delay * jitter)
        return delay

    def _emit_log(self, event: str, **fields: Any) -> None:
        if self.log is None:
            return
        record: Dict[str, Any] = {"event": event, **fields}
        try:
            self.log(record)
        except Exception:  # pragma: no cover - logging must never break a call
            pass

    @staticmethod
    def _request_id(response: Any) -> Optional[str]:
        headers = getattr(response, "headers", {}) or {}
        try:
            items = headers.items()
        except AttributeError:  # pragma: no cover - exotic mapping
            return None
        for key, value in items:
            if str(key).lower() in ("x-request-id", "request-id", "x-correlation-id"):
                if value:
                    return str(value)
        return None

    @staticmethod
    def _bearer_token(headers: Dict[str, str]) -> Optional[str]:
        value = headers.get("Authorization", "")
        return value[7:] if value.startswith("Bearer ") else None

    def _try_refresh_auth(self, stale_token: Optional[str]) -> bool:
        if self.on_auth_error is None:
            return False
        try:
            return bool(self.on_auth_error(stale_token))
        except Exception as exc:
            self._emit_log("http_auth_refresh_failed", error=type(exc).__name__)
            return False

    @staticmethod
    def _close_response(response: Any) -> None:
        close = getattr(response, "close", None)
        if callable(close):
            close()

    # -- public API --------------------------------------------------------

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Any = _UNSET,
        data: Any = None,
        files: Any = None,
        headers: Optional[Dict[str, str]] = None,
        auth: bool = True,
        timeout: Optional[float] = None,
        retries: Optional[int] = None,
        stream: bool = False,
        retry_unsafe: bool = False,
    ) -> requests.Response:
        method = method.upper()
        path_query = path_with_query(path, params)
        url = self._url(path_query)
        sign_path = self._wire_path(path_query)

        body: Optional[bytes]
        if files is not None:
            # requests builds the multipart body (and its boundary header).
            body = None
        elif json_body is not _UNSET:
            body = json.dumps(
                json_body, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        elif isinstance(data, (bytes, bytearray)):
            body = bytes(data)
        elif isinstance(data, str):
            body = data.encode("utf-8")
        else:
            body = data

        if auth and self.require_auth is not None:
            self.require_auth()

        attempts = (self.retries if retries is None else max(0, int(retries))) + 1
        idempotent = method in _IDEMPOTENT or retry_unsafe
        attempt = 0
        auth_retried = False

        while True:
            self._throttle()
            request_headers = self._headers(
                method, sign_path, body or b"", headers, auth
            )
            stale_token = self._bearer_token(request_headers) if auth else None
            if json_body is not _UNSET and files is None:
                request_headers.setdefault("Content-Type", "application/json")
            # With files, ``body`` is None but form fields still travel in
            # ``data`` (requests builds the multipart envelope and header).
            request_data = body if files is None else data
            started = time.monotonic()
            try:
                response = self._session.request(
                    method,
                    url,
                    data=request_data,
                    files=files,
                    headers=request_headers,
                    timeout=timeout or self.timeout,
                    stream=stream,
                    allow_redirects=True,
                )
            except requests.RequestException as exc:
                duration_ms = int((time.monotonic() - started) * 1000)
                if attempt + 1 < attempts and idempotent:
                    delay = self._backoff_delay(self.backoff, attempt, self.jitter)
                    self._defer(delay)
                    self._emit_log(
                        "http_retry",
                        method=method,
                        path=path,
                        attempt=attempt + 1,
                        error=type(exc).__name__,
                        retry_in=delay,
                        duration_ms=duration_ms,
                    )
                    time.sleep(delay)
                    attempt += 1
                    continue
                self._emit_log(
                    "http_error",
                    method=method,
                    path=path,
                    attempt=attempt + 1,
                    error=type(exc).__name__,
                    status=None,
                    duration_ms=duration_ms,
                )
                raise TransportError(
                    f"{type(exc).__name__}: {exc}", status=None
                ) from exc

            status = int(getattr(response, "status_code", 0) or 0)
            request_id = self._request_id(response)
            duration_ms = int((time.monotonic() - started) * 1000)
            if status < 400:
                self._emit_log(
                    "http_response",
                    method=method,
                    path=path,
                    attempt=attempt + 1,
                    status=status,
                    duration_ms=duration_ms,
                    request_id=request_id,
                )
                return response

            error = error_from_response(response)
            request_id = error.request_id or request_id
            if (
                auth
                and not auth_retried
                and isinstance(error, AuthenticationError)
                and self.on_auth_error is not None
            ):
                self._close_response(response)
                if self._try_refresh_auth(stale_token):
                    auth_retried = True
                    self._emit_log(
                        "http_auth_retry",
                        method=method,
                        path=path,
                        attempt=attempt + 1,
                        status=status,
                        code=error.code,
                        request_id=request_id,
                        duration_ms=duration_ms,
                    )
                    continue

            if (
                status in _RETRY_STATUS
                and (idempotent or status == 429)
                and attempt + 1 < attempts
            ):
                delay = self._retry_delay(response, attempt)
                self._defer(delay)
                self._emit_log(
                    "http_retry",
                    method=method,
                    path=path,
                    attempt=attempt + 1,
                    status=status,
                    code=error.code,
                    request_id=request_id,
                    retry_in=delay,
                    duration_ms=duration_ms,
                )
                self._close_response(response)
                time.sleep(delay)
                attempt += 1
                continue

            self._emit_log(
                "http_error",
                method=method,
                path=path,
                attempt=attempt + 1,
                status=status,
                code=error.code,
                request_id=request_id,
                duration_ms=duration_ms,
            )
            self._close_response(response)
            raise error

    def _retry_delay(self, response: requests.Response, attempt: int) -> float:
        headers = getattr(response, "headers", {}) or {}
        header = None
        try:
            for key, value in headers.items():
                if str(key).lower() == "retry-after":
                    header = value
                    break
        except AttributeError:  # pragma: no cover - exotic mapping
            header = headers.get("Retry-After")
        if header:
            try:
                delay = float(header)
            except (TypeError, ValueError):
                try:
                    target = parsedate_to_datetime(str(header))
                    if target.tzinfo is None:
                        target = target.replace(tzinfo=timezone.utc)
                    delay = (target - datetime.now(timezone.utc)).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    delay = None
            if delay is not None:
                return max(0.0, min(delay, self.max_retry_after))
        return self._backoff_delay(self.backoff, attempt, self.jitter)

    def request_json(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Any = _UNSET,
        **kwargs: Any,
    ) -> Any:
        response = self.request(
            method, path, params=params, json_body=json_body, **kwargs
        )
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise APIError(
                f"expected JSON from {method} {path}, got "
                f"{response.headers.get('Content-Type', 'unknown content type')}",
                status=response.status_code,
                text=getattr(response, "text", "")[:500],
            ) from exc

    def get(self, path: str, **kwargs: Any) -> Any:
        return self.request_json("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> Any:
        return self.request_json("POST", path, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> Any:
        return self.request_json("PATCH", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> Any:
        return self.request_json("DELETE", path, **kwargs)


def put_object(
    upload_url: str,
    data: Any,
    content_type: str,
    *,
    timeout: float = 120.0,
    session: Any = None,
    retries: int = 3,
    backoff: float = 0.5,
    chunk_size: int = 262144,
    progress: Optional[Callable[[int, int], Any]] = None,
) -> int:
    """PUT bytes or a filesystem path to a presigned storage URL.

    No auth header is sent — the URL carries the authorization. A path is
    streamed in ``chunk_size`` pieces from disk and sent with an explicit
    ``Content-Length`` (no full-file read, no chunked transfer encoding).
    Retries transient failures (network errors, ``408``, ``429`` and ``5xx``)
    from byte zero; a file is reopened on each attempt. When ``progress`` is
    given it is called as ``progress(bytes_sent, total_bytes)`` while the body
    streams and once with the final totals after success.
    """

    step = max(1, int(chunk_size))
    path: Optional[str] = None
    payload: Optional[bytes] = None
    if isinstance(data, (bytes, bytearray)):
        payload = bytes(data)
        total = len(payload)
    elif hasattr(data, "read"):
        raw = data.read()
        payload = bytes(raw)
        total = len(payload)
    else:
        path = os.fspath(data)
        total = os.path.getsize(path)
    owns_session = session is None
    sender = session if session is not None else requests.Session()
    attempts = max(1, int(retries) + 1)
    headers = {"Content-Type": content_type, "Content-Length": str(total)}
    streamed = path is not None or (progress is not None and total > 0)

    def body() -> Iterator[bytes]:
        sent = 0
        if path is not None:
            with open(path, "rb") as handle:
                while True:
                    chunk = handle.read(step)
                    if not chunk:
                        break
                    sent += len(chunk)
                    if progress is not None:
                        progress(sent, total)
                    yield chunk
            return
        assert payload is not None
        for start in range(0, total, step):
            chunk = payload[start : start + step]
            sent += len(chunk)
            if progress is not None:
                progress(sent, total)
            yield chunk

    def retry_delay(response: Any, attempt: int) -> float:
        header = None
        response_headers = getattr(response, "headers", {}) or {}
        try:
            for key, value in response_headers.items():
                if str(key).lower() == "retry-after":
                    header = value
                    break
        except AttributeError:  # pragma: no cover - exotic mapping
            pass
        if header:
            try:
                return max(0.0, min(float(header), 30.0))
            except (TypeError, ValueError):
                pass
        delay = max(0.0, backoff) * (2**attempt)
        return delay + random.uniform(0.0, delay * 0.25) if delay else 0.0

    try:
        for attempt in range(attempts):
            if progress is not None:
                progress(0, total)
            try:
                response = sender.put(
                    upload_url,
                    data=(body() if streamed else payload),
                    headers=dict(headers),
                    timeout=timeout,
                )
            except requests.RequestException as exc:
                if attempt + 1 >= attempts:
                    raise TransportError(
                        f"upload failed: {type(exc).__name__}: {exc}"
                    ) from exc
                delay = retry_delay(None, attempt)
                if delay:
                    time.sleep(delay)
                continue
            status = int(getattr(response, "status_code", 0) or 0)
            if status in _RETRY_STATUS and attempt + 1 < attempts:
                delay = retry_delay(response, attempt)
                close = getattr(response, "close", None)
                if callable(close):
                    close()
                if delay:
                    time.sleep(delay)
                continue
            if status >= 400:
                text = ""
                try:
                    text = (response.text or "")[:300]
                except Exception:  # pragma: no cover - defensive
                    pass
                raise APIError(
                    f"storage rejected the upload (HTTP {status})"
                    + (f": {text}" if text else ""),
                    status=status,
                )
            if progress is not None:
                progress(total, total)
            return status
        raise TransportError(
            "upload failed"
        )  # pragma: no cover - loop returns or raises
    finally:
        # A temporary session must not leak its connection pool.
        if owns_session:
            close = getattr(sender, "close", None)
            if callable(close):
                close()
