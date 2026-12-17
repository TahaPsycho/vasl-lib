"""Custom (image) emoji shortcodes used by vasl.social chat.

The apps render shortcodes such as ``:cats_y:`` or ``:cats_cutecat:`` as
inline images. The server stores them unchanged, so put the shortcode in
message text, reactions or the profile emoji field.
"""

from __future__ import annotations

import re

__all__ = ["emoji"]

_NAME_RE = re.compile(r"[a-z0-9_]{1,64}")


def emoji(value: str) -> str:
    """Return the ``:name:`` shortcode for a custom emoji."""

    name = str(value or "").strip().lower()
    if name.startswith(":") and name.endswith(":"):
        name = name[1:-1]
    if not _NAME_RE.fullmatch(name):
        raise ValueError(f"invalid custom emoji name: {value!r}")
    return f":{name}:"
