"""Unit tests for P4 normalization utilities."""

from app.normalization.address import normalize_address
from app.normalization.business import normalize_business_name, normalize_entry
from app.normalization.phone import normalize_phone
from app.normalization.url import canonicalize_url, extract_domain
from app.scraping.schemas import Address, PlaceEntry


def test_phone_normalization_to_e164() -> None:
    assert normalize_phone("+91 98200 12345") == "+919820012345"
    assert normalize_phone("098200 12345", default_region="IN") == "+919820012345"
    assert normalize_phone("not-a-phone") is None
    assert normalize_phone("") is None


def test_url_canonicalization_and_domain() -> None:
    raw = (
        "https://www.google.com/url?q="
        "https%3A%2F%2Fwww.Example.com%2Fabout%2F%3Futm_source%3Dmaps%26page%3D1"
    )
    assert canonicalize_url(raw) == "https://example.com/about?page=1"
    assert extract_domain(raw) == "example.com"
    assert canonicalize_url("example.com/") == "https://example.com"
    assert canonicalize_url("ftp://example.com") is None


def test_address_normalization() -> None:
    assert normalize_address("  123   Main St ,Mumbai ,  400001  ") == "123 Main St, Mumbai, 400001"
    assert normalize_address("") == ""


def test_business_name_normalization_preserves_original() -> None:
    entry = PlaceEntry(
        title="  Brew & Bean — Mumbai!  ",
        phone="+91 98200 12345",
        web_site="https://www.brewandbean.in/?utm_medium=social",
        address="  14,  Linking Rd ,  Bandra  ",
        category="Cafe",
        categories=["Cafe", "Bakery"],
        latitude=19.06,
        longitude=72.83,
        place_id="ChIJBREW",
        complete_address=Address(street="14 Linking Rd", city="Mumbai", country="India"),
    )
    norm = normalize_entry(entry)
    assert norm.canonical_name == "Brew & Bean — Mumbai!"
    assert norm.normalized_name == "brew bean mumbai"
    assert norm.phone_raw == "+91 98200 12345"
    assert norm.phone_normalized == "+919820012345"
    assert norm.website_normalized == "https://brewandbean.in"
    assert norm.address_normalized == "14, Linking Rd, Bandra"
    assert normalize_business_name("Acme, Inc.") == "acme inc"
