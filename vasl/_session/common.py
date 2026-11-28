"""Helpers shared by the session client and its domain mixins."""

from __future__ import annotations

from typing import Any, List


def _ids(values: Any) -> List[str]:
    """Normalise one id or an iterable of ids into a de-duplicated list."""

    if isinstance(values, (str, bytes)):
        values = [values]
    cleaned = [str(value).strip() for value in (values or []) if str(value).strip()]
    return list(dict.fromkeys(cleaned))
