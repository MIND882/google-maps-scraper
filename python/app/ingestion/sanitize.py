"""Recursive NUL-character sanitization for PostgreSQL JSONB payloads."""

from typing import Any


def _strip_nul(value: str) -> tuple[str, bool]:
    if "\x00" in value:
        return value.replace("\x00", ""), True
    return value, False


def sanitize_json(data: Any) -> tuple[Any, bool]:
    """Recursively remove NUL bytes (\\x00) from JSON keys and string values.

    Returns ``(sanitized_data, was_sanitized)`` so callers can audit whether
    any character was stripped before storing in PostgreSQL JSONB.
    """
    if isinstance(data, str):
        return _strip_nul(data)

    if isinstance(data, dict):
        changed = False
        cleaned: dict[Any, Any] = {}
        for key, value in data.items():
            new_key = key
            if isinstance(key, str):
                new_key, key_changed = _strip_nul(key)
                changed = changed or key_changed
            new_value, val_changed = sanitize_json(value)
            changed = changed or val_changed
            cleaned[new_key] = new_value
        return cleaned, changed

    if isinstance(data, list):
        changed = False
        cleaned_list: list[Any] = []
        for item in data:
            new_item, item_changed = sanitize_json(item)
            changed = changed or item_changed
            cleaned_list.append(new_item)
        return cleaned_list, changed

    if isinstance(data, tuple):
        changed = False
        cleaned_tuple: list[Any] = []
        for item in data:
            new_item, item_changed = sanitize_json(item)
            changed = changed or item_changed
            cleaned_tuple.append(new_item)
        return cleaned_tuple, changed

    return data, False
