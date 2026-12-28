"""Business name and PlaceEntry normalization preserving original values."""

import re
from dataclasses import dataclass, field

from app.normalization.address import normalize_address, normalize_text
from app.normalization.phone import normalize_phone
from app.normalization.url import canonicalize_url
from app.scraping.schemas import PlaceEntry

_PUNCT_RE = re.compile(r"[^\w\s]", flags=re.UNICODE)
_MULTI_SPACE_RE = re.compile(r"\s+")


def normalize_business_name(name: str | None) -> str:
    """Lowercase, strip punctuation, and collapse whitespace for matching only."""
    if not name:
        return ""
    lowered = name.lower().strip()
    no_punct = _PUNCT_RE.sub(" ", lowered)
    return _MULTI_SPACE_RE.sub(" ", no_punct).strip()


@dataclass(slots=True)
class NormalizedBusiness:
    """Normalized candidate derived from a PlaceEntry without mutating raw input."""

    canonical_name: str
    normalized_name: str
    primary_category: str | None = None
    categories: list[str] = field(default_factory=list)
    street: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None
    country: str | None = None
    address_normalized: str = ""
    latitude: float | None = None
    longitude: float | None = None
    phone_raw: str | None = None
    phone_normalized: str | None = None
    website_raw: str | None = None
    website_normalized: str | None = None
    place_id: str | None = None
    data_id: str | None = None
    cid: str | None = None
    link: str | None = None
    plus_code: str | None = None
    review_count: int = 0
    review_rating: float | None = None


def _opt_str(value: str | None) -> str | None:
    cleaned = normalize_text(value)
    return cleaned or None


def normalize_entry(entry: PlaceEntry, *, default_region: str = "IN") -> NormalizedBusiness:
    """Convert a PlaceEntry into a NormalizedBusiness candidate."""
    canonical_name = normalize_text(entry.title) or "Unnamed Business"
    addr = entry.complete_address
    categories = [normalize_text(c) for c in entry.categories if normalize_text(c)]
    primary_cat = _opt_str(entry.category) or (categories[0] if categories else None)

    lat = entry.latitude if entry.latitude != 0.0 else None
    lon = entry.longitude if entry.longitude != 0.0 else None
    rating = entry.review_rating if entry.review_rating > 0.0 else None

    return NormalizedBusiness(
        canonical_name=canonical_name,
        normalized_name=normalize_business_name(canonical_name),
        primary_category=primary_cat,
        categories=categories,
        street=_opt_str(addr.street),
        city=_opt_str(addr.city),
        state=_opt_str(addr.state),
        postal_code=_opt_str(addr.postal_code),
        country=_opt_str(addr.country),
        address_normalized=normalize_address(entry.address),
        latitude=lat,
        longitude=lon,
        phone_raw=_opt_str(entry.phone),
        phone_normalized=normalize_phone(entry.phone, default_region=default_region),
        website_raw=_opt_str(entry.web_site),
        website_normalized=canonicalize_url(entry.web_site),
        place_id=_opt_str(entry.place_id),
        data_id=_opt_str(entry.data_id),
        cid=_opt_str(entry.cid),
        link=canonicalize_url(entry.link),
        plus_code=_opt_str(entry.plus_code),
        review_count=max(0, entry.review_count),
        review_rating=rating,
    )
