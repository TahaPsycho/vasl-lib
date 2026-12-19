"""The presign → PUT → finalize upload flow, shared by both API surfaces.

The official developer API and the internal session API expose the same three
steps under different paths, so the logic lives here once.

The two surfaces spell the presign fields differently, and the developer API
moved to ``snake_case`` (``mime_type`` / ``file_size`` / ``storage_key``) in
the 2026-11 docs. Older deployments still expect the camelCase names, so the
developer path sends the documented shape first and retries the legacy one
only when the server rejects it as invalid.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Dict, Optional, Tuple

from .errors import APIError, ValidationError
from .http import Transport, put_object
from .models import UploadResult
from .utils import data_of, guess_mime, guess_name, parse_file_id, parse_presign

__all__ = ["read_source", "read_source_meta", "upload_file"]


def read_source(source: Any, filename: Optional[str] = None) -> Tuple[bytes, str, str]:
    """Return ``(data, safe_filename, detected_mime)`` for a path or bytes."""

    if isinstance(source, (bytes, bytearray)):
        data = bytes(source)
        name = guess_name(filename or "upload.bin")
    elif hasattr(source, "read"):
        raw = source.read()
        data = raw if isinstance(raw, bytes) else bytes(str(raw), "utf-8")
        name = guess_name(
            filename or getattr(source, "name", "upload.bin") or "upload.bin"
        )
    else:
        with open(source, "rb") as handle:
            data = handle.read()
        name = guess_name(filename or str(source))
    return data, name, guess_mime(name)


def read_source_meta(
    source: Any, filename: Optional[str] = None
) -> Tuple[Any, str, str, int]:
    """Return ``(payload, safe_filename, detected_mime, size)``.

    A filesystem path is returned unchanged with its size from ``os.stat`` so
    large files can stream from disk without loading them into memory. Bytes
    pass through as ``bytes``. ``read_source`` still returns bytes for callers
    that need a multipart payload.
    """

    if isinstance(source, (bytes, bytearray)):
        data = bytes(source)
        name = guess_name(filename or "upload.bin")
        return data, name, guess_mime(name), len(data)
    if hasattr(source, "read"):
        raw = source.read()
        data = (
            bytes(raw)
            if isinstance(raw, (bytes, bytearray))
            else bytes(str(raw), "utf-8")
        )
        name = guess_name(
            filename or getattr(source, "name", "upload.bin") or "upload.bin"
        )
        return data, name, guess_mime(name), len(data)
    path = os.fspath(source)
    size = os.stat(path).st_size
    name = guess_name(filename or str(source))
    return path, name, guess_mime(name), size


def _with_fallback(
    transport: Transport,
    path: str,
    body: Dict[str, Any],
    legacy: Optional[Dict[str, Any]] = None,
) -> Any:
    """POST ``body``, retrying once with ``legacy`` on a validation rejection.

    Only an *invalid body* rejection moves on to the other spelling: quota,
    permission and rate-limit errors are real answers and are raised as-is.
    """

    try:
        return transport.post(path, json_body=body)
    except ValidationError:
        if legacy is None:
            raise
        return transport.post(path, json_body=legacy)


def upload_file(
    transport: Transport,
    source: Any,
    *,
    presign_path: str,
    finalize_path: str,
    filename: Optional[str] = None,
    mime_type: Optional[str] = None,
    snake_case: bool = False,
    metadata: Optional[Dict[str, Any]] = None,
    progress: Optional[Callable[[int, int], Any]] = None,
    retries: int = 3,
) -> UploadResult:
    """Upload bytes or a local file and return the finalized file record.

    ``snake_case`` selects the documented developer-API spelling (with the
    legacy camelCase request as a fallback). ``metadata`` is merged into the
    finalize body (the developer API accepts ``name`` and ``tags``).
    ``progress`` is called as ``progress(sent, total)`` while the PUT streams;
    the storage PUT is retried up to ``retries`` times on transient failures.
    """

    data, name, detected, size = read_source_meta(source, filename)
    content_type = mime_type or detected

    camel = {"filename": name, "mimeType": content_type, "fileSize": size}
    if snake_case:
        primary = {
            "filename": name,
            "mime_type": content_type,
            "file_size": size,
        }
        presign = _with_fallback(transport, presign_path, primary, camel)
    else:
        presign = _with_fallback(transport, presign_path, camel)

    upload_url, key, public_url = parse_presign(presign)
    if not upload_url or not key:
        raise APIError(
            "presign response had no upload URL/key "
            "(expected uploadUrl/key, upload.url, or storage_key)",
            payload=presign,
        )

    put_object(
        upload_url,
        data,
        content_type,
        session=transport.session,
        progress=progress,
        retries=retries,
    )

    extra = {k: v for k, v in (metadata or {}).items() if v is not None}
    if snake_case:
        finalize = _with_fallback(
            transport,
            finalize_path,
            {**extra, "storage_key": key},
            {**extra, "key": key},
        )
    else:
        finalize = _with_fallback(transport, finalize_path, {**extra, "key": key})

    final = data_of(finalize)
    if public_url is None and isinstance(final, dict):
        public_url = (
            final.get("publicUrl") or final.get("public_url") or final.get("url")
        )
    return UploadResult(
        file_id=parse_file_id(finalize),
        public_url=public_url,
        key=key,
        content_type=content_type,
        size=size,
        presign=presign,
        finalize=finalize,
    )
