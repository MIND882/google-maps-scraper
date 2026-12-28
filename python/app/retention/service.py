"""Retention policy evaluation (raw observations retained permanently by default)."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.models.raw import DataRetentionPolicy


@dataclass(frozen=True, slots=True)
class RetentionDecision:
    data_type: str
    should_act: bool
    action: str
    cutoff: datetime | None
    reason: str


def evaluate_retention_policy(
    policy: DataRetentionPolicy | None,
    *,
    data_type: str = "raw_observations",
    now: datetime | None = None,
) -> RetentionDecision:
    """Evaluate whether records of ``data_type`` are eligible for retention action.

    When no policy exists or ``retain_days`` is ``None``, records are retained
    indefinitely (permanent preservation default).
    """
    if policy is None or policy.retain_days is None:
        return RetentionDecision(
            data_type=data_type,
            should_act=False,
            action="retain",
            cutoff=None,
            reason="permanent retention default (no retain_days configured)",
        )

    if policy.retain_days < 1:
        return RetentionDecision(
            data_type=data_type,
            should_act=False,
            action="retain",
            cutoff=None,
            reason="invalid retain_days; refusing destructive action",
        )

    ref_time = now or datetime.now(UTC)
    cutoff = ref_time - timedelta(days=policy.retain_days)
    return RetentionDecision(
        data_type=policy.data_type,
        should_act=True,
        action=policy.action,
        cutoff=cutoff,
        reason=f"records older than {policy.retain_days} day(s) eligible for '{policy.action}'",
    )
