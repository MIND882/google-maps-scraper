"""Defensive parser for Google Maps place detail JSON (Go gmaps/entry.go)."""

import json
from typing import Any

from app.scraping.parsers.search_parser import safe_get, strip_xssi_prefix
from app.scraping.schemas import Address, PlaceEntry, Review


def _parse_reviews(raw_reviews: Any) -> list[Review]:
    if not isinstance(raw_reviews, list):
        return []
    reviews: list[Review] = []
    for el in raw_reviews:
        if not isinstance(el, list):
            continue
        author = safe_get(el, 0, 1, default="")
        rating = safe_get(el, 4, default=0)
        description = safe_get(el, 3, default="")
        when = safe_get(el, 1, default="")
        pic = safe_get(el, 0, 2, default="")
        if not isinstance(author, str):
            author = ""
        if not isinstance(description, str):
            description = ""
        if not isinstance(when, str):
            when = ""
        if not isinstance(pic, str):
            pic = ""
        rating_int = int(rating) if isinstance(rating, (int, float)) else 0
        if author or description:
            reviews.append(
                Review(
                    name=author,
                    profile_picture=pic,
                    rating=rating_int,
                    description=description,
                    when=when,
                )
            )
    return reviews


def parse_place_json(
    raw: bytes | str,
    *,
    search_query: str = "",
    link: str = "",
) -> PlaceEntry | None:
    """Parse Google Maps ``APP_INITIALIZATION_STATE`` place JSON defensively."""
    cleaned = strip_xssi_prefix(raw).strip()
    if not cleaned:
        return None

    data = json.loads(cleaned)
    darray = safe_get(data, 6)
    if not isinstance(darray, list):
        return None

    categories = safe_get(darray, 13, default=[])
    cat_list = [c for c in categories if isinstance(c, str)] if isinstance(categories, list) else []

    complete_addr = Address(
        borough=str(safe_get(darray, 183, 1, 0, default="")),
        street=str(safe_get(darray, 183, 1, 1, default="")),
        city=str(safe_get(darray, 183, 1, 3, default="")),
        postal_code=str(safe_get(darray, 183, 1, 4, default="")),
        state=str(safe_get(darray, 183, 1, 5, default="")),
        country=str(safe_get(darray, 183, 1, 6, default="")),
    )

    lat = safe_get(darray, 9, 2, default=0.0)
    lon = safe_get(darray, 9, 3, default=0.0)
    rating = safe_get(darray, 4, 7, default=0.0)
    review_count = safe_get(darray, 4, 8, default=0)

    entry = PlaceEntry(
        search_query=search_query,
        link=link or str(safe_get(darray, 27, default="")),
        cid=str(safe_get(darray, 37, 0, 0, 29, 1, default="")),
        title=str(safe_get(darray, 11, default="")),
        categories=cat_list,
        category=cat_list[0] if cat_list else "",
        address=str(safe_get(darray, 18, default="")),
        web_site=str(safe_get(darray, 7, 0, default="")),
        phone=str(safe_get(darray, 178, 0, 0, default="")),
        plus_code=str(safe_get(darray, 183, 2, 2, 0, default="")),
        review_rating=float(rating) if isinstance(rating, (int, float)) else 0.0,
        review_count=int(review_count) if isinstance(review_count, (int, float)) else 0,
        latitude=float(lat) if isinstance(lat, (int, float)) else 0.0,
        longitude=float(lon) if isinstance(lon, (int, float)) else 0.0,
        description=str(safe_get(darray, 32, 1, 1, default="")),
        timezone=str(safe_get(darray, 30, default="")),
        data_id=str(safe_get(darray, 10, default="")),
        place_id=str(safe_get(darray, 78, default="")),
        complete_address=complete_addr,
        user_reviews=_parse_reviews(safe_get(darray, 175, 9, 0, 0, default=[])),
    )
    return entry if (entry.title or entry.place_id or entry.data_id) else None
