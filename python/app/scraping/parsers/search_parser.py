"""Defensive parser for Google Maps tbm=map search responses (Go gmaps/multiple.go)."""

import json
from typing import Any

from app.scraping.schemas import PlaceEntry


def safe_get(data: Any, *indexes: int, default: Any = None) -> Any:
    """Safely traverse nested JSON arrays without raising IndexError/TypeError."""
    current = data
    for idx in indexes:
        if isinstance(current, list) and 0 <= idx < len(current):
            current = current[idx]
        else:
            return default
    return current if current is not None else default


def _to_str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _to_str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _to_float(value: Any) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return 0.0


def _to_int(value: Any) -> int:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    return 0


def strip_xssi_prefix(raw: bytes | str) -> str:
    """Remove Google's leading anti-XSSI line (e.g. ``)]}'\\n``) if present."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    if text.startswith(")]}'"):
        nl = text.find("\n")
        return text[nl + 1 :] if nl != -1 else ""
    return text


def parse_search_results(raw: bytes | str, *, search_query: str = "") -> list[PlaceEntry]:
    """Parse a Google Maps ``tbm=map`` JSON response into ``PlaceEntry`` records."""
    cleaned = strip_xssi_prefix(raw).strip()
    if not cleaned:
        return []

    data = json.loads(cleaned)
    if not isinstance(data, list) or not data:
        return []

    container = data[0]
    items = safe_get(container, 1, default=[])
    if not isinstance(items, list) or len(items) < 2:
        return []

    entries: list[PlaceEntry] = []
    for item in items[1:]:
        business = safe_get(item, 14)
        if not isinstance(business, list):
            continue

        addr_parts = _to_str_list(safe_get(business, 2, default=[]))
        categories = _to_str_list(safe_get(business, 13, default=[]))

        entry = PlaceEntry(
            search_query=search_query,
            input_id=_to_str(safe_get(business, 0)),
            title=_to_str(safe_get(business, 11)),
            categories=categories,
            category=categories[0] if categories else "",
            address=", ".join(addr_parts),
            web_site=_to_str(safe_get(business, 7, 0)),
            review_rating=_to_float(safe_get(business, 4, 7)),
            review_count=_to_int(safe_get(business, 4, 8)),
            latitude=_to_float(safe_get(business, 9, 2)),
            longitude=_to_float(safe_get(business, 9, 3)),
            data_id=_to_str(safe_get(business, 10)),
            place_id=_to_str(safe_get(business, 78)),
            plus_code=_to_str(safe_get(business, 183, 2, 2, 0)),
            phone=_to_str(safe_get(business, 178, 0, 0)),
            timezone=_to_str(safe_get(business, 30)),
        )
        if entry.title or entry.place_id or entry.data_id:
            entries.append(entry)

    return entries
