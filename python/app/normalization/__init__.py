"""Data normalization utilities for scraped business records."""

from app.normalization.address import normalize_address, normalize_text
from app.normalization.business import NormalizedBusiness, normalize_business_name, normalize_entry
from app.normalization.phone import normalize_phone
from app.normalization.url import canonicalize_url, extract_domain

__all__ = [
    "NormalizedBusiness",
    "canonicalize_url",
    "extract_domain",
    "normalize_address",
    "normalize_business_name",
    "normalize_entry",
    "normalize_phone",
    "normalize_text",
]
