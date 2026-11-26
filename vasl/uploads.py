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

from typing import Any, Dict, List, Optional, Tuple

from .errors import APIError, ValidationError
from .http import Transport, put_object
from .models import UploadResult
from .utils import data_of, guess_mime, guess_name, parse_file_id, parse_presign

__all__ = ["read_source", "upload_file"]


def read_source(source: Any, filename: Optional[str] = None) -> Tuple[bytes, str, str]:
    """Return ``(data, safe_filename, detected_mime)`` for a path or bytes."""

    if isinstance(source, (bytes, bytearray)):
        data = bytes(source)
        name = guess_name(filename or "upload.bin")
    else:
        with open(source, "rb") as handle:
            data = handle.read()
        name = guess_name(filename or str(source))
    return data, name, guess_mime(name)


def _accepted(transport: Transport, path: str, bodies: List[Dict[str, Any]]) -> Any:
    """POST the first body the server accepts.

    Only a *validation* rejection moves on to the next spelling: quota,
    permission and rate-limit errors are real answers and must not be retried.
    """

    last: Optional[ValidationError] = None
    for index, body in enumerate(bodies):
        try:
            return transport.post(path, json_body=body)
        except ValidationError as exc:
            last = exc
            if index + 1 == len(bodies):
                raise
    raise last or APIError(f"{path} rejected every request body")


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
) -> UploadResult:
    """Upload bytes or a local file and return the finalized file record.

    ``snake_case`` selects the documented developer-API spelling (with the
    legacy camelCase request as a fallback). ``metadata`` is merged into the
    finalize body (the developer API accepts ``name`` and ``tags``).
    """

    data, name, detected = read_source(source, filename)
    content_type = mime_type or detected

    camel = {"filename": name, "mimeType": content_type, "fileSize": len(data)}
    if snake_case:
        snake = {
            "filename": name,
            "mime_type": content_type,
            "file_size": len(data),
        }
        presign = _accepted(transport, presign_path, [snake, camel])
    else:
        presign = _accepted(transport, presign_path, [camel])

    upload_url, key, public_url = parse_presign(presign)
    if not upload_url or not key:
        raise APIError(
            "presign response had no upload URL/key "
            "(expected uploadUrl/key, upload.url, or storage_key)",
            payload=presign,
        )

    put_object(upload_url, data, content_type, session=transport.session)

    extra = {k: v for k, v in (metadata or {}).items() if v is not None}
    if snake_case:
        bodies = [{**{"storage_key": key}, **extra}, {**{"key": key}, **extra}]
    else:
        bodies = [{**{"key": key}, **extra}]
    finalize = _accepted(transport, finalize_path, bodies)

    final = data_of(finalize)
    if public_url is None and isinstance(final, dict):
        public_url = final.get("publicUrl") or final.get("public_url") or final.get("url")
    return UploadResult(
        file_id=parse_file_id(finalize),
        public_url=public_url,
        key=key,
        content_type=content_type,
        size=len(data),
        presign=presign,
        finalize=finalize,
    )
