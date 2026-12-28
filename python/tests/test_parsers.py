"""Tests for PlaceEntry schema and defensive Google Maps parsers (P3)."""

import json

from app.scraping.parsers.place_parser import parse_place_json
from app.scraping.parsers.search_parser import parse_search_results, safe_get
from app.scraping.schemas import PlaceEntry


def test_place_entry_accepts_legacy_longtitude() -> None:
    entry = PlaceEntry.model_validate(
        {"title": "Legacy Cafe", "latitude": 19.07, "longtitude": 72.87}
    )
    assert entry.longitude == 72.87
    payload = entry.to_raw_payload()
    assert payload["longitude"] == 72.87


def test_safe_get_handles_missing_and_wrong_types() -> None:
    assert safe_get([1, [2, 3]], 1, 0) == 2
    assert safe_get([1, None], 1, 0, default="fallback") == "fallback"
    assert safe_get([1], 5, default="missing") == "missing"


def test_parse_search_results_with_xssi_prefix() -> None:
    business = [None] * 80
    business[0] = "input-1"
    business[2] = ["123 Main St", "Mumbai"]
    business[4] = [None] * 9
    business[4][7] = 4.6
    business[4][8] = 142
    business[7] = ["https://example.com"]
    business[9] = [None, None, 19.076, 72.877]
    business[10] = "0x1:0x2"
    business[11] = "Brew House"
    business[13] = ["Cafe", "Bakery"]
    business[78] = "ChIJ12345"

    item = [None] * 15
    item[14] = business
    raw = ")]}'\n" + json.dumps([[None, [None, item]]])

    entries = parse_search_results(raw, search_query="cafes mumbai")
    assert len(entries) == 1
    e = entries[0]
    assert e.title == "Brew House"
    assert e.place_id == "ChIJ12345"
    assert e.data_id == "0x1:0x2"
    assert e.review_rating == 4.6
    assert e.review_count == 142
    assert e.categories == ["Cafe", "Bakery"]
    assert e.latitude == 19.076
    assert e.longitude == 72.877
    assert e.web_site == "https://example.com"


def test_parse_place_json_defensive() -> None:
    darray = [None] * 184
    darray[7] = ["https://acme.example"]
    darray[9] = [None, None, 19.1, 72.9]
    darray[10] = "0xabc:0xdef"
    darray[11] = "Acme Agency"
    darray[13] = ["Marketing agency"]
    darray[18] = "45 Park Rd, Mumbai"
    darray[78] = "ChIJACME"

    raw = ")]}'\n" + json.dumps([None, None, None, None, None, None, darray])
    entry = parse_place_json(raw, search_query="marketing", link="https://maps.google.com/?q=acme")
    assert entry is not None
    assert entry.title == "Acme Agency"
    assert entry.place_id == "ChIJACME"
    assert entry.category == "Marketing agency"
    assert entry.web_site == "https://acme.example"
