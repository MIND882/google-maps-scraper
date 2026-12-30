"""Decoding what the Go engine actually prints, and what it must never be told to do."""

import json

from app.scraping.goengine.protocol import (
    GoEngineLogRecord,
    classify_record,
    entry_to_place_entry,
    failure_reason,
    parse_duration_ms,
    parse_entry_line,
    parse_log_line,
    places_found_delta,
)
from app.scraping.schemas import PlaceEntry

# A real gmaps.Entry as jsonwriter emits it (untagged Review fields stay PascalCase because
# gmaps.Review has no JSON struct tags; Entry.MarshalJSON emits both longitude spellings).
GO_ENTRY = {
    "search_query": "cafes mumbai",
    "input_id": "2a1b9c7e-0000-4000-8000-00000000abcd",
    "link": "https://www.google.com/maps/place/Cafe+Colico/@18.9327,72.8272,17z",
    "cid": "15764046393911575924",
    "title": "Cafe Colico",
    "categories": ["Cafe", "Breakfast restaurant"],
    "category": "Cafe",
    "address": "C2, Ground Floor, Hope Island, Mumbai",
    "open_hours": {"Monday": ["7:30 AM - 11:30 PM"], "Tuesday": []},
    "popular_times": {"Monday": {"9": 30, "20": 11}},
    "web_site": "https://cafe-colico.example",
    "phone": "09820098200",
    "plus_code": "7MJ9+P3 Mumbai",
    "review_count": 3140,
    "review_rating": 4.5,
    "reviews_per_rating": {5: 1800, 4: 800, 3: 300},
    "latitude": 18.9326824,
    "longtitude": 72.8271934,
    "longitude": 72.8271934,
    "status": "OPERATIONAL",
    "description": "Colico is one of the most iconic Irani cafes",
    "reviews_link": "https://search.google.com/local/reviews?placeid=",
    "thumbnail": "https://lh5.googleusercontent.com/p/x",
    "timezone": "Asia/Kolkata",
    "price_range": "₹100 - ₹500",
    "data_id": "0x3be7ce4c6b3b4155:0xda9b1c2f0a1b2c3d",
    "street_view_url": "",
    "place_id": "ChIJeck8b0zO6jcRCxGhGizNO2o",
    "images": [{"title": "Front", "image": "https://lh5.googleusercontent.com/p/1"}],
    "reservations": [{"link": "https://zomato.com/x", "source": "Zomato"}],
    "order_online": [],
    "menu": {"link": "https://cafe.example/menu", "source": "Website"},
    "owner": {"id": "108553986668032242351", "name": "Cafe Colico", "link": "https://g.page/x"},
    "complete_address": {
        "borough": "C2",
        "street": "Ground Floor, Hope Island",
        "city": "Mumbai",
        "postal_code": "400078",
        "state": "Maharashtra",
        "country": "IN",
    },
    "credit_cards_accepted": ["VISA", "MASTERCARD"],
    "about": [
        {"id": "IUEJmKfz", "name": "Best with customers", "options": [
            {"name": "Groups", "enabled": True, "values": []}]}
    ],
    "user_reviews": [
        {"Name": "Asha R", "ProfilePicture": "https://lh3.googleusercontent.com/a/1",
         "Rating": 5, "Description": "Great filter coffee", "Images": [],
         "When": "2 weeks ago", "review_id": "AAJfY6w", "source": "google"},
        {"name": "Legacy", "rating": 4, "description": "snake case too"},
    ],
    "user_reviews_extended": [],
    "emails": ["book@cafe-colico.example"],
}


def line(payload: dict) -> str:
    return json.dumps(payload)


def test_entry_line_is_recognised_and_shaped_things_are_not() -> None:
    assert parse_entry_line(line(GO_ENTRY)) is not None
    assert parse_entry_line("") is None
    assert parse_entry_line("not json") is None
    assert parse_entry_line(json.dumps([1, 2, 3])) is None
    # A log record must never be mistaken for business data.
    finished = line({"level": "INFO", "msg": "job finished", "status": "success"})
    assert parse_entry_line(finished) is None


def test_go_entry_fills_the_platform_schema_including_fields_the_port_never_had() -> None:
    entry = entry_to_place_entry(GO_ENTRY, job_id="ignored", keyword="ignored")
    assert isinstance(entry, PlaceEntry)
    assert entry.title == "Cafe Colico"
    # Both longitude spellings are present in Go output; the schema must not end up at 0.0.
    assert entry.longitude == 72.8271934
    assert entry.latitude == 18.9326824
    assert entry.input_id == GO_ENTRY["input_id"]
    assert entry.open_hours["Monday"] == ["7:30 AM - 11:30 PM"]
    assert entry.popular_times["Monday"][9] == 30
    assert entry.reviews_per_rating[5] == 1800
    assert entry.complete_address.postal_code == "400078"
    assert [r.source for r in entry.reservations] == ["Zomato"]
    assert entry.menu.link == "https://cafe.example/menu"
    assert entry.owner is not None and entry.owner.name == "Cafe Colico"
    assert entry.emails == ["book@cafe-colico.example"]
    # New in P15: Go's photos and About attributes were silently discarded by the port schema.
    assert entry.images[0].image.endswith("/1")
    assert entry.about[0].options[0].name == "Groups"


def test_pascal_case_reviews_survive_validation() -> None:
    # gmaps.Review has no JSON tags on its first six fields, so Go emits "Name"/"Rating"/...
    # Without aliases every review from the engine validated into an empty object.
    entry = entry_to_place_entry(GO_ENTRY)
    assert entry is not None
    first, second = entry.user_reviews
    assert (first.name, first.rating, first.description, first.when) == (
        "Asha R", 5, "Great filter coffee", "2 weeks ago",
    )
    assert first.profile_picture.endswith("/a/1")
    # snake_case still works, so the Python port's own payloads are unaffected.
    assert (second.name, second.rating, second.description) == ("Legacy", 4, "snake case too")


def test_provenance_is_backfilled_rather_than_lost() -> None:
    payload = {"title": "No Id Cafe", "link": "https://google.com/maps/place/x"}
    entry = entry_to_place_entry(payload, job_id="job-77", keyword="cafes")
    assert entry is not None
    assert entry.input_id == "job-77"
    assert entry.search_query == "cafes"


def test_unusable_entry_lines_are_rejected_not_fatal() -> None:
    assert entry_to_place_entry({"unexpected": True}) is None
    assert parse_entry_line('{"title":"broken') is None


def slog(level: str, msg: str, **fields: object) -> str:
    return json.dumps({"time": "2026-01-01T00:00:00.000Z", "level": level, "msg": msg, **fields})


def test_slog_json_lines_parse_into_records() -> None:
    raw = slog("INFO", "job finished", jobid="seed-1", status="success", duration="1.234s")
    record = parse_log_line(raw)
    assert record is not None
    assert (record.level, record.msg, record.job_id, record.duration) == (
        "INFO", "job finished", "seed-1", "1.234s",
    )
    assert record.is_error is False


def test_failed_job_line_carries_the_status_code_the_fetcher_reported() -> None:
    # scrapemate doFetch(): ans.Error = fmt.Errorf("status code %d", ans.StatusCode)
    raw = slog("ERROR", "job finished", jobid="seed-1", status="failed", error="status code 429")
    record = parse_log_line(raw)
    assert record is not None and record.status == 429
    state = classify_record(record)
    assert state is not None and state.kind == "rate_limited" and state.is_rate_limited
    assert state.evidence == ("HTTP 429",)


def test_sorry_url_is_a_block_not_a_parse_failure() -> None:
    raw = slog(
        "ERROR", "job finished", status="failed",
        error="could not convert to goquery document",
        url="https://www.google.com/sorry/index?continue=https://www.google.com/maps",
    )
    record = parse_log_line(raw)
    state = classify_record(record) if record else None
    assert state is not None and state.kind == "blocked"
    assert failure_reason([record])[0] == "blocked"  # type: ignore[arg-type]


def test_consent_redirect_is_named_as_consent() -> None:
    raw = slog("ERROR", "job finished", status="failed",
               error="could not convert to goquery document",
               url="https://consent.google.com/maps?hl=en")
    record = parse_log_line(raw)
    state = classify_record(record) if record else None
    assert state is not None and state.kind == "consent"


def test_plain_text_output_is_still_classified() -> None:
    record = parse_log_line('2026/01/01 00:00:00 too many requests: status code 503')
    assert record is not None
    assert record.status == 503
    assert classify_record(record) is not None


def test_banner_and_noise_lines_are_kept_as_info_only() -> None:
    record = parse_log_line("🌍 Google Maps Scraper")
    assert record is not None and record.is_error is False
    assert classify_record(record) is None


def test_malformed_json_falls_back_to_text_instead_of_beating_itself_up() -> None:
    record = parse_log_line('{"level":"ERROR","msg":"unterminated')
    assert record is not None
    assert record.msg.startswith('{"level"')


def test_places_found_and_durations_are_extracted() -> None:
    record = parse_log_line(slog("INFO", "12 places found", jobid="seed-1"))
    assert record is not None and places_found_delta(record) == 12
    assert parse_log_line(slog("INFO", "job finished")) is not None
    assert places_found_delta(GoEngineLogRecord(msg="nothing here")) is None
    assert parse_duration_ms("1.234s") == 1234
    assert parse_duration_ms("45ms") == 45
    assert parse_duration_ms("2m5s") == 125_000
    assert parse_duration_ms("") is None
    assert parse_duration_ms("banana") is None


def test_failure_reason_prefers_the_external_condition_over_generic_errors() -> None:
    records = [
        parse_log_line(slog("ERROR", "job finished", error="context deadline exceeded")),
        parse_log_line(slog("ERROR", "job finished", error="status code 429")),
    ]
    reason, message = failure_reason([r for r in records if r is not None])
    assert reason == "rate_limited"
    # Same sentence the Python port produces, so one dashboard explains both engines.
    assert "rate-limited" in message and "NOT a parsing" in message


def test_failure_reason_reports_silence_honestly() -> None:
    assert failure_reason([])[0] == "engine_silent"


def test_generic_error_without_google_evidence_is_not_called_rate_limiting() -> None:
    record = parse_log_line(slog("ERROR", "error while processing job",
                                 error="failed to unmarshal JSON"))
    assert record is not None
    assert classify_record(record) is None
    assert failure_reason([record])[0] == "engine_error"
