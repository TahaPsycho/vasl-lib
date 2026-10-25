"""The presign → PUT → finalize upload flow, shared by both API surfaces.

The official developer API and the internal session API expose the same three
steps under different paths, so the logic lives here once.
"""

from __future__ import annotations

from typing import Any, Optional, Tuple

from .errors import APIError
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


def upload_file(
    transport: Transport,
    source: Any,
    *,
    presign_path: str,
    finalize_path: str,
    filename: Optional[str] = None,
    mime_type: Optional[str] = None,
) -> UploadResult:
    """Upload bytes or a local file and return the finalized file record."""

    data, name, detected = read_source(source, filename)
    content_type = mime_type or detected

    presign = transport.post(
        presign_path,
        json_body={
            "filename": name,
            "mimeType": content_type,
            "fileSize": len(data),
        },
    )
    upload_url, key, public_url = parse_presign(presign)
    if not upload_url or not key:
        raise APIError(
            "presign response did not include uploadUrl/key", payload=presign
        )

    put_object(upload_url, data, content_type, session=transport.session)
    finalize = transport.post(finalize_path, json_body={"key": key})

    final = data_of(finalize)
    if public_url is None and isinstance(final, dict):
        public_url = final.get("publicUrl")
    return UploadResult(
        file_id=parse_file_id(finalize),
        public_url=public_url,
        key=key,
        content_type=content_type,
        size=len(data),
        presign=presign,
        finalize=finalize,
    )
