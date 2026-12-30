"""Tests for configurable bulk limits and workload fan-out math (P12 / req 2, 3, 12)."""

import pytest

from app.bulk.keywords import BulkKeywordError
from app.bulk.scheduling import (
    BulkLimits,
    BulkWorkloadError,
    enforce_keyword_budget,
    enforce_workload,
    estimate_workload,
    resolve_cell_count,
    retry_delay_seconds,
)
from app.core.config import Settings
from app.scraping.grid import BoundingBox, estimate_cell_count


def make_settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


# --- Requirement 2: nothing hardcoded, everything comes from settings ----------


def test_defaults_match_the_agency_scale_targets() -> None:
    limits = BulkLimits.from_settings(make_settings())
    assert limits.max_keywords == 1_000
    assert limits.hard_max_keywords == 5_000
    assert limits.max_keyword_length == 200
    assert limits.max_lines == 20_000
    assert limits.workspace_concurrency == 2
    assert limits.global_concurrency == 8
    assert limits.source == "settings"


def test_environment_style_overrides_are_read_by_settings() -> None:
    limits = BulkLimits.from_settings(
        make_settings(bulk_max_keywords_per_job=2500, bulk_hard_max_keywords_per_job=9000)
    )
    assert limits.max_keywords == 2_500
    assert limits.hard_max_keywords == 9_000


def test_limits_can_be_raised_to_five_thousand_and_beyond() -> None:
    limits = BulkLimits.from_settings(
        make_settings(
            bulk_max_keywords_per_job=5000,
            bulk_hard_max_keywords_per_job=20000,
        )
    )
    assert limits.max_keywords == 5_000
    assert limits.hard_max_keywords == 20_000


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        (
            {"bulk_max_keywords_per_job": 5000, "bulk_hard_max_keywords_per_job": 1000},
            "BULK_HARD_MAX_KEYWORDS_PER_JOB",
        ),
        (
            {"bulk_workspace_concurrency": 50, "bulk_global_concurrency": 2},
            "BULK_GLOBAL_CONCURRENCY",
        ),
        (
            {"bulk_child_timeout_seconds": 600, "bulk_stale_claim_seconds": 600},
            "BULK_STALE_CLAIM_SECONDS",
        ),
    ],
)
def test_settings_reject_self_contradicting_configuration(
    kwargs: dict[str, int], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        make_settings(**kwargs)


# --- Workspace overrides stay inside the platform rails ------------------------


def test_override_cannot_exceed_the_hard_ceiling() -> None:
    limits = BulkLimits.from_settings(make_settings()).with_overrides({"max_keywords": 999_999})
    assert limits.max_keywords == 5_000
    assert limits.source == "override"


def test_override_clamps_workspace_concurrency_to_global() -> None:
    limits = BulkLimits.from_settings(make_settings()).with_overrides(
        {"global_concurrency": 1, "workspace_concurrency": 50}
    )
    assert limits.global_concurrency == 1
    assert limits.workspace_concurrency == 1


def test_override_keeps_stale_claim_longer_than_child_timeout() -> None:
    limits = BulkLimits.from_settings(make_settings()).with_overrides(
        {"child_timeout_seconds": 3000}
    )
    assert limits.stale_claim_seconds >= limits.child_timeout_seconds + 30


def test_absolute_rails_apply_even_to_valid_overrides() -> None:
    limits = BulkLimits.from_settings(make_settings()).with_overrides(
        {"query_batch_size": 100_000, "max_attempts": 99, "stale_claim_seconds": 10_000_000}
    )
    assert limits.query_batch_size == 500
    assert limits.max_attempts == 10
    assert limits.stale_claim_seconds <= 86_400


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"unknown_key": 5},
        {"max_keywords": 0},
        {"max_keywords": -3},
        {"max_keywords": "not-a-number"},
        {"max_keywords": None},
        {"hard_max_keywords": 1},
    ],
)
def test_bogus_overrides_are_ignored(overrides: dict[str, object]) -> None:
    base = BulkLimits.from_settings(make_settings())
    assert base.with_overrides(overrides) == base


def test_hard_ceiling_is_not_overridable() -> None:
    base = BulkLimits.from_settings(make_settings())
    assert base.with_overrides({"hard_max_keywords": 1}).hard_max_keywords == 5_000


def test_keyword_limits_bridge_to_the_parser() -> None:
    limits = BulkLimits.from_settings(make_settings())
    keyword_limits = limits.keyword_limits
    assert keyword_limits.max_keywords == limits.max_keywords
    assert keyword_limits.max_keyword_length == limits.max_keyword_length
    assert keyword_limits.max_lines == limits.max_lines


def test_to_dict_exposes_limits_for_the_ui() -> None:
    payload = BulkLimits.from_settings(make_settings()).to_dict()
    assert payload["max_keywords"] == 1_000
    assert payload["query_batch_size"] == 20


# --- Requirement 12: grid fan-out is counted before scheduling -----------------


def test_grid_mode_off_is_one_request_per_keyword() -> None:
    assert resolve_cell_count(None, 1.0) == 1
    assert resolve_cell_count("   ", 1.0) == 1


def test_grid_mode_multiplies_requests_per_keyword() -> None:
    bbox = "19.00,72.80,19.20,73.00"
    cells = resolve_cell_count(bbox, 1.0)
    assert cells == estimate_cell_count(BoundingBox.parse(bbox), 1.0)
    assert cells > 1

    estimate = estimate_workload(1_000, grid_bbox=bbox, grid_cell_km=1.0)
    assert estimate.keywords == 1_000
    assert estimate.cells_per_keyword == cells
    assert estimate.planned_requests == 1_000 * cells


@pytest.mark.parametrize("bbox", ["19.0,72.8", "a,b,c,d", "19.2,72.8,19.0,73.0"])
def test_malformed_bounding_box_raises_rather_than_silently_degrading(
    bbox: str,
) -> None:
    with pytest.raises(ValueError):
        resolve_cell_count(bbox, 1.0)


def test_workload_cap_rejects_oversized_grid_submissions() -> None:
    limits = BulkLimits.from_settings(make_settings(bulk_max_requests_per_job=100))
    estimate = estimate_workload(50, grid_bbox="19.00,72.80,19.20,73.00", grid_cell_km=1.0)
    with pytest.raises(BulkWorkloadError) as excinfo:
        enforce_workload(estimate, limits)
    assert excinfo.value.limit == 100
    assert excinfo.value.planned_requests == estimate.planned_requests
    assert excinfo.value.to_dict()["planned_requests"] == estimate.planned_requests


def test_workload_within_budget_passes() -> None:
    limits = BulkLimits.from_settings(make_settings(bulk_max_requests_per_job=1_000_000))
    enforce_workload(estimate_workload(1_000), limits)


# --- Keyword ceiling enforcement (typed, machine-readable) ---------------------


def test_keyword_budget_allows_the_configured_amount() -> None:
    limits = BulkLimits.from_settings(make_settings())
    enforce_keyword_budget(1_000, limits)


def test_keyword_budget_rejects_one_over_the_limit() -> None:
    limits = BulkLimits.from_settings(make_settings())
    with pytest.raises(BulkKeywordError) as excinfo:
        enforce_keyword_budget(1_001, limits)
    assert excinfo.value.limit == 1_000
    assert excinfo.value.accepted == 1_001
    assert "platform maximum 5000" in excinfo.value.message
    assert excinfo.value.to_dict()["accepted"] == 1_001


# --- Retry policy -------------------------------------------------------------


def test_retry_backoff_grows_exponentially() -> None:
    limits = BulkLimits.from_settings(make_settings(bulk_retry_backoff_seconds=30))
    assert retry_delay_seconds(1, limits) == 30
    assert retry_delay_seconds(2, limits) == 60
    assert retry_delay_seconds(3, limits) == 120


def test_retry_backoff_is_capped() -> None:
    limits = BulkLimits.from_settings(make_settings(bulk_retry_backoff_seconds=3600))
    assert retry_delay_seconds(10, limits) == 3600
