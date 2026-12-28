"""Whitespace and formatting normalization for text and addresses."""

import re

_WHITESPACE_RE = re.compile(r"\s+")
_COMMA_SPACING_RE = re.compile(r"\s*,\s*")


def normalize_text(value: str | None) -> str:
    """Collapse internal whitespace and strip leading/trailing spaces."""
    if not value:
        return ""
    return _WHITESPACE_RE.sub(" ", value).strip()


def normalize_address(value: str | None) -> str:
    """Normalize address spacing and comma formatting without losing tokens."""
    collapsed = normalize_text(value)
    if not collapsed:
        return ""
    spaced = _COMMA_SPACING_RE.sub(", ", collapsed)
    return spaced.strip(", ").strip()
