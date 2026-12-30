"""Tests for bulk keyword parsing, cleaning and validation (P12 / requirement 4-5)."""

import pytest

from app.bulk.keywords import (
    KeywordLimits,
    clean_keywords,
    detect_keyword_column,
    normalize_keyword,
    parse_keyword_csv,
    parse_keyword_lines,
    parse_keyword_upload,
)

LIMITS = KeywordLimits(max_keywords=5_000, max_keyword_length=200, max_lines=20_000)


def test_trims_collapses_whitespace_and_dedupes_case_insensitively() -> None:
    parsed = parse_keyword_lines(
        "  Dental clinic Mumbai \n"
        "dental   clinic   mumbai\n"   # duplicate after normalization
        "Loan Agency\n"
        "\n"                           # blank
        "   \t  \n"                    # whitespace only
        "LOAN AGENCY\n",               # duplicate, different case
        limits=LIMITS,
    )
    assert parsed.keywords == ("Dental clinic Mumbai", "Loan Agency")
    report = parsed.report
    assert report.accepted == 2
    assert report.duplicate == 2
    assert report.empty == 2
    assert report.rejected == 0
    assert report.lines_read == 6


def test_punctuation_only_lines_are_treated_as_blank() -> None:
    parsed = parse_keyword_lines("---\n,,,\n•\nnail salon\n", limits=LIMITS)
    assert parsed.keywords == ("nail salon",)
    assert parsed.report.empty == 3


def test_overlong_keywords_are_rejected_not_truncated() -> None:
    long_query = "a" * 250
    parsed = parse_keyword_lines(f"{long_query}\nvalid keyword\n", limits=LIMITS)
    # Requirement: never fabricate/alter the user's query by silently shortening it.
    assert parsed.keywords == ("valid keyword",)
    assert parsed.report.too_long == 1
    assert parsed.report.rejected == 1
    assert parsed.report.rejected_samples and long_query.startswith(
        parsed.report.rejected_samples[0][:10]
    )


def test_control_characters_are_invalid_but_invisible_artifacts_are_stripped() -> None:
    assert normalize_keyword("cafe\x00") == ""
    assert normalize_keyword("cafés") == "cafés"
    parsed = parse_keyword_lines("\ufeffGym\n\u200bYoga studio\r\n Pilates\r\n", limits=LIMITS)
    assert parsed.keywords == ("Gym", "Yoga studio", "Pilates")
    assert parsed.report.empty == 0


def test_max_lines_guard_flags_truncation() -> None:
    body = "\n".join(f"keyword {i}" for i in range(50))
    parsed = parse_keyword_lines(body, limits=KeywordLimits(5_000, 200, 10))
    assert parsed.report.truncated is True
    assert parsed.report.accepted <= 11


def test_clean_keywords_accepts_a_json_array_from_the_browser() -> None:
    parsed = clean_keywords(
        ["  Car dealer ", "car  dealer", "", "Spa", 42, "hotel"],
        limits=LIMITS,
    )
    assert parsed.keywords == ("Car dealer", "Spa", "42", "hotel")
    assert parsed.report.duplicate == 1
    assert parsed.report.empty == 1


def test_detect_keyword_column_finds_common_headers() -> None:
    assert detect_keyword_column(["Keyword", "City"]) == 0
    assert detect_keyword_column(["city", "search term", "zip"]) == 1
    assert detect_keyword_column(["City", "Zip"]) is None


def test_csv_uses_detected_header_column() -> None:
    parsed = parse_keyword_csv(
        "city,keyword\nMumbai,loan agency\nPune,Loan  Agency\nDelhi,dentist\n",
        limits=LIMITS,
    )
    assert parsed.keywords == ("loan agency", "dentist")
    assert parsed.report.column_used == 1
    assert parsed.report.duplicate == 1


def test_csv_falls_back_to_first_column_without_header() -> None:
    parsed = parse_keyword_csv("gym mumbai,1\n,2\nspa,3\n", limits=LIMITS)
    assert parsed.keywords == ("gym mumbai", "spa")
    assert parsed.report.column_used == 0
    assert parsed.report.empty == 1


def test_csv_handles_quoted_commas_and_embedded_newlines() -> None:
    parsed = parse_keyword_csv(
        'keyword,notes\n"marketing, advertising",x\n"roofing\n repair",y\n',
        limits=LIMITS,
    )
    assert parsed.keywords == ("marketing, advertising", "roofing repair")


def test_csv_explicit_column_overrides_header_detection() -> None:
    parsed = parse_keyword_csv(
        "city,keyword\nMumbai,dentist\nPune,spa\n",
        limits=LIMITS,
        column=0,
    )
    assert parsed.keywords == ("city", "Mumbai", "Pune")
    assert parsed.report.column_used == 0


def test_empty_and_whitespace_only_csv_yields_nothing() -> None:
    assert parse_keyword_csv("", limits=LIMITS).keywords == ()
    assert parse_keyword_lines("   \n\n", limits=LIMITS).keywords == ()


def test_upload_dispatches_by_file_extension() -> None:
    text_file = parse_keyword_upload("list.TXT", "gym\nyoga\n", limits=LIMITS)
    csv_file = parse_keyword_upload("list.csv", "keyword\nhotel\n", limits=LIMITS)
    assert text_file.keywords == ("gym", "yoga")
    assert csv_file.keywords == ("hotel",)
    assert csv_file.report.column_used == 0


def test_report_is_serialisable_for_api_responses() -> None:
    parsed = parse_keyword_lines("dentist\ndentist\n--\n" + ("x" * 250), limits=LIMITS)
    payload = parsed.report.to_dict()
    assert payload["accepted"] == 1
    assert payload["duplicate"] == 1
    assert payload["empty"] == 1
    assert payload["too_long"] == 1
    assert payload["rejected"] == 1
    assert isinstance(payload["rejected_samples"], list)


def test_scale_one_thousand_keywords_parse_in_order_without_duplicates() -> None:
    body = "\n".join(f"  Keyword {i}  city{i%7} " for i in range(1000))
    # Duplicate every line to prove dedupe holds at agency scale.
    parsed = parse_keyword_lines(body + "\n" + body, limits=LIMITS)
    assert parsed.report.accepted == 1000
    assert parsed.report.duplicate == 1000
    assert parsed.keywords[0] == "Keyword 0 city0"
    assert parsed.keywords[-1] == f"Keyword 999 city{999 % 7}"


def test_scale_five_thousand_keywords_within_hard_ceiling() -> None:
    body = "\n".join(f"plumber in sector {i}" for i in range(5000))
    parsed = parse_keyword_lines(body, limits=LIMITS)
    assert parsed.report.accepted == 5000
    assert len(set(parsed.keywords)) == 5000


@pytest.mark.parametrize("value", [None, 12345, object()])
def test_non_string_values_never_raise(value: object) -> None:
    parsed = clean_keywords([value, "real keyword"], limits=LIMITS)  # type: ignore[list-item]
    assert "real keyword" in parsed.keywords


def test_limits_are_honoured_for_keyword_length_boundary() -> None:
    tight = KeywordLimits(max_keywords=10, max_keyword_length=10, max_lines=100)
    # "exactly10x" is 10 chars (allowed), "exactly10xy" is 11 (rejected).
    parsed = parse_keyword_lines("exactly10x\nexactly10xy\n", limits=tight)
    assert parsed.keywords == ("exactly10x",)
    assert parsed.report.too_long == 1
