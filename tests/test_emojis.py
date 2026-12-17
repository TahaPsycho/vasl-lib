"""Tests for custom emoji shortcodes."""

import pytest

from vasl import emoji


@pytest.mark.parametrize(
    ("value", "shortcode"),
    [
        ("cats_cutecat", ":cats_cutecat:"),
        ("cats_y", ":cats_y:"),
        (":Cats_CuteCat:", ":cats_cutecat:"),
        ("  :cats_y: ", ":cats_y:"),
    ],
)
def test_emoji_builds_shortcodes(value, shortcode):
    assert emoji(value) == shortcode


@pytest.mark.parametrize("value", ["", ":", "cats cat", "cats-y", ":cats_y"])
def test_emoji_rejects_invalid_names(value):
    with pytest.raises(ValueError, match="invalid custom emoji name"):
        emoji(value)
