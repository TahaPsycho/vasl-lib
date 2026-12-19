"""Async HTTP transport backed by ``httpx.AsyncClient``.

Mirrors :class:`vasl.http.Transport`: same retry rules, auth schemes, pacing,
jitter, structured logs and auth-replay hook. Install the optional extra::

    pip install "vasl-lib[async]"

The client is injectable for tests: pass any object with an ``async def
request(method, url, **kwargs)`` method returning a response-like object.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, AsyncIterator, Callable, Dict, Optional
from urllib.parse import urlsplit

from .config import USER_AGENT
from .errors import (
    APIError,
    AuthenticationError,
    TransportError,
    VaslError,
    error_from_response,
)
from .http import _IDEMPOTENT, _RETRY_STATUS, _UNSET, Transport
from .signing import canonical_query, path_with_query

__all__ = ["AsyncTransport", "put_object_async"]


class AsyncTransport:
    """Async counterpart of :class:`vasl.http.Transport`."""

    def __init__(
        self,
        base_url: str,
        *,
        auth: Any = None,
        timeout: float = 20.0,
        retries: int = 2,
        backoff: float = 0.6,
        max_retry_after: float = 30.0,
        client: Any = None,
        user_agent: str = USER_AGENT,
        require_auth: Any = None,
        on_auth_error: Any = None,
        min_interval: float = 0.0,
        jitter: float = 0.25,
        log: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.auth = auth
        self.timeout = timeout
        self.retries = max(0, int(retries))
        self.backoff = backoff
        self.max_retry_after = max_retry_after
        self.user_agent = user_agent
        self.require_auth = require_auth
        self.on_auth_error = on_auth_error
        self.min_interval = max(0.0, float(min_interval))
        self.jitter = min(1.0, max(0.0, float(jitter)))
        self.log = log
        self._client = client
        self._owns_client = client is None
        self._rate_lock: Optional[asyncio.Lock] = None
        self._next_request_at = 0.0

    # -- lifecycle ---------------------------------------------------------

    @property
    def client(self) -> Any:
        if self._client is None:
            try:
                import httpx
            except ImportError as exc:  # pragma: no cover - depends on extras
                raise TransportError(
                    'async support needs httpx: pip install "vasl-lib[async]"'
                ) from exc
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    async def close(self) -> None:
        client = self._client
        if client is None:
            return
        if self._owns_client:
            close = getattr(client, "aclose", None) or getattr(client, "close", None)
            if callable(close):
                result = close()
                if hasattr(result, "__await__"):
                    await result
        self._client = None

    async def __aenter__(self) -> "AsyncTransport":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    # -- request building --------------------------------------------------

    def _throttle_lock(self) -> asyncio.Lock:
        if self._rate_lock is None:
            self._rate_lock = asyncio.Lock()
        return self._rate_lock

    async def _throttle(self) -> None:
        if self.min_interval <= 0:
            return
        async with self._throttle_lock():
            now = time.monotonic()
            scheduled = max(now, self._next_request_at)
            self._next_request_at = scheduled + self.min_interval
        wait = scheduled - now
        if wait > 0:
            await asyncio.sleep(wait)

    async def _defer(self, delay: float) -> None:
        if delay <= 0:
            return
        async with self._throttle_lock():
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
        try:
            self.log({"event": event, **fields})
        except Exception:  # pragma: no cover - logging must never break a call
            pass

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        if not path.startswith("/"):
            path = "/" + path
        return self.base_url + path

    def _wire_path(self, path_query: str) -> str:
        if path_query.startswith("http://") or path_query.startswith("https://"):
            parts = urlsplit(path_query)
            target = parts.path + (f"?{parts.query}" if parts.query else "")
            return canonical_query(target)
        base_path = urlsplit(self.base_url).path.rstrip("/")
        return canonical_query(base_path + path_query)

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

    @staticmethod
    def _bearer_token(headers: Dict[str, str]) -> Optional[str]:
        value = headers.get("Authorization", "")
        return value[7:] if value.startswith("Bearer ") else None

    async def _try_refresh_auth(self, stale_token: Optional[str]) -> bool:
        if self.on_auth_error is None:
            return False
        try:
            result = self.on_auth_error(stale_token)
            if hasattr(result, "__await__"):
                result = await result
            return bool(result)
        except Exception as exc:
            self._emit_log("http_auth_refresh_failed", error=type(exc).__name__)
            return False

    def _retry_delay(self, response: Any, attempt: int) -> float:
        headers = getattr(response, "headers", {}) or {}
        header = None
        try:
            for key, value in headers.items():
                if str(key).lower() == "retry-after":
                    header = value
                    break
        except AttributeError:
            pass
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

    # -- public API --------------------------------------------------------

    async def request(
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
        retry_unsafe: bool = False,
    ) -> Any:
        method = method.upper()
        path_query = path_with_query(path, params)
        url = self._url(path_query)
        sign_path = self._wire_path(path_query)

        body: Optional[bytes]
        if files is not None:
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
            result = self.require_auth()
            if hasattr(result, "__await__"):
                await result

        attempts = (self.retries if retries is None else max(0, int(retries))) + 1
        idempotent = method in _IDEMPOTENT or retry_unsafe
        attempt = 0
        auth_retried = False
        sender = self.client

        while True:
            await self._throttle()
            request_headers = self._headers(
                method, sign_path, body or b"", headers, auth
            )
            stale_token = self._bearer_token(request_headers) if auth else None
            if json_body is not _UNSET and files is None:
                request_headers.setdefault("Content-Type", "application/json")
            started = time.monotonic()
            request_kwargs: Dict[str, Any] = {
                "headers": request_headers,
                "timeout": timeout or self.timeout,
            }
            if files is not None:
                request_kwargs["data"] = data
                request_kwargs["files"] = files
            else:
                request_kwargs["content"] = body
            try:
                response = await sender.request(method, url, **request_kwargs)
            except VaslError:
                raise
            except Exception as exc:
                duration_ms = int((time.monotonic() - started) * 1000)
                retryable = _is_transport_exception(exc)
                if retryable and attempt + 1 < attempts and idempotent:
                    delay = self._backoff_delay(self.backoff, attempt, self.jitter)
                    await self._defer(delay)
                    self._emit_log(
                        "http_retry",
                        method=method,
                        path=path,
                        attempt=attempt + 1,
                        error=type(exc).__name__,
                        retry_in=delay,
                        duration_ms=duration_ms,
                    )
                    await asyncio.sleep(delay)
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
            request_id = Transport._request_id(response)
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
                await _aclose(response)
                if await self._try_refresh_auth(stale_token):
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
                await self._defer(delay)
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
                await _aclose(response)
                await asyncio.sleep(delay)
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
            await _aclose(response)
            raise error

    async def request_json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self.request(method, path, **kwargs)
        content = getattr(response, "content", None)
        if content is None:
            content = getattr(response, "text", "") or ""
            if isinstance(content, str):
                content = content.encode("utf-8")
        if response.status_code == 204 or not content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise APIError(
                f"expected JSON from {method} {path}, got "
                f"{getattr(response, 'headers', {}).get('Content-Type', 'unknown content type')}",
                status=response.status_code,
                text=getattr(response, "text", "")[:500],
            ) from exc

    async def get(self, path: str, **kwargs: Any) -> Any:
        return await self.request_json("GET", path, **kwargs)

    async def post(self, path: str, **kwargs: Any) -> Any:
        return await self.request_json("POST", path, **kwargs)

    async def patch(self, path: str, **kwargs: Any) -> Any:
        return await self.request_json("PATCH", path, **kwargs)

    async def delete(self, path: str, **kwargs: Any) -> Any:
        return await self.request_json("DELETE", path, **kwargs)


async def _aclose(response: Any) -> None:
    close = getattr(response, "aclose", None) or getattr(response, "close", None)
    if callable(close):
        result = close()
        if hasattr(result, "__await__"):
            await result


def _is_transport_exception(exc: BaseException) -> bool:
    """Network/client exceptions worth retrying (httpx and friends)."""

    module = type(exc).__module__.lower()
    return module.startswith(
        ("httpx", "httpcore", "anyio", "ssl", "socket")
    ) or isinstance(exc, (OSError, TimeoutError, ConnectionError))


async def put_object_async(
    upload_url: str,
    data: Any,
    content_type: str,
    *,
    timeout: float = 120.0,
    client: Any = None,
    retries: int = 3,
    backoff: float = 0.5,
    chunk_size: int = 262144,
    progress: Optional[Callable[[int, int], Any]] = None,
) -> int:
    """Async PUT to a presigned URL with retries and real chunked progress.

    ``data`` is bytes or a filesystem path. Files are read in ``chunk_size``
    pieces in a worker thread, so large uploads do not block the event loop
    or load the whole file into memory. Each retry restarts from byte zero.
    """

    step = max(1, int(chunk_size))
    payload: Optional[bytes] = None
    path: Optional[str] = None
    if isinstance(data, (bytes, bytearray)):
        raw = bytes(data)
        payload = raw
        total = len(raw)
    else:
        path = os.fspath(data)
        total = await asyncio.to_thread(os.path.getsize, path)

    owns_client = client is None
    if owns_client:
        try:
            import httpx
        except ImportError as exc:  # pragma: no cover - depends on extras
            raise TransportError(
                'async support needs httpx: pip install "vasl-lib[async]"'
            ) from exc
        sender = httpx.AsyncClient(timeout=timeout)
    else:
        sender = client
    attempts = max(1, int(retries) + 1)
    headers = {"Content-Type": content_type, "Content-Length": str(total)}

    def body() -> AsyncIterator[bytes]:
        if payload is not None:

            async def chunks() -> AsyncIterator[bytes]:
                sent = 0
                for start in range(0, total, step):
                    chunk = payload[start : start + step]
                    sent += len(chunk)
                    if progress is not None:
                        progress(sent, total)
                    yield chunk

            return chunks()

        assert path is not None
        file_path = path

        async def file_chunks() -> AsyncIterator[bytes]:
            handle = await asyncio.to_thread(open, file_path, "rb")
            sent = 0
            try:
                while True:
                    chunk = await asyncio.to_thread(handle.read, step)
                    if not chunk:
                        break
                    sent += len(chunk)
                    if progress is not None:
                        progress(sent, total)
                    yield chunk
            finally:
                await asyncio.to_thread(handle.close)

        return file_chunks()

    try:
        for attempt in range(attempts):
            if progress is not None:
                progress(0, total)
            content: Any = b"" if total == 0 else body()
            try:
                response = await sender.put(
                    upload_url,
                    content=content,
                    headers=dict(headers),
                    timeout=timeout,
                )
            except Exception as exc:
                if attempt + 1 >= attempts or not _is_transport_exception(exc):
                    raise TransportError(
                        f"upload failed: {type(exc).__name__}: {exc}"
                    ) from exc
                await asyncio.sleep(max(0.0, backoff) * (2**attempt))
                continue
            status = int(getattr(response, "status_code", 0) or 0)
            if status in _RETRY_STATUS and attempt + 1 < attempts:
                await _aclose(response)
                await asyncio.sleep(max(0.0, backoff) * (2**attempt))
                continue
            if status >= 400:
                text = getattr(response, "text", "") or ""
                raise APIError(
                    f"storage rejected the upload (HTTP {status})"
                    + (f": {text[:300]}" if text else ""),
                    status=status,
                )
            if progress is not None:
                progress(total, total)
            return status
        raise TransportError("upload failed")
    finally:
        if owns_client:
            close = getattr(sender, "aclose", None) or getattr(sender, "close", None)
            if callable(close):
                result = close()
                if hasattr(result, "__await__"):
                    await result
