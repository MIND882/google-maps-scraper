"""Deterministic rule evaluator for industry profiles."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.models.classification import IndustryProfile, IndustryProfileRule


@dataclass(frozen=True, slots=True)
class RuleEvaluation:
    rule_id: str
    rule_type: str
    field_name: str
    operator: str
    value: str
    matched: bool
    weight: float
    reason: str


@dataclass(slots=True)
class ClassificationResult:
    profile_id: str
    slug: str
    industry: str
    sub_industry: str | None
    confidence: float
    matched_rules: list[RuleEvaluation] = field(default_factory=list)
    classified_at: datetime = field(default_factory=lambda: datetime.now(UTC))


def _get_field_values(context: dict[str, Any], field_name: str) -> list[str]:
    if not field_name:
        return []
    raw = context.get(field_name)
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(v).strip() for v in raw if v is not None and str(v).strip()]
    text = str(raw).strip()
    return [text] if text else []


def evaluate_rule(rule: IndustryProfileRule, context: dict[str, Any]) -> RuleEvaluation:
    """Evaluate a single ``IndustryProfileRule`` defensively against business context."""
    rule_id = str(rule.id)
    weight = float(rule.weight or 0.0)
    field_name = rule.field_name or ""
    operator = (rule.operator or "exists").lower()
    target = (rule.value or "").strip().lower()

    if rule.rule_type == "required_field":
        values = _get_field_values(context, field_name)
        matched = len(values) > 0
        return RuleEvaluation(
            rule_id=rule_id,
            rule_type=rule.rule_type,
            field_name=field_name,
            operator=operator,
            value=rule.value,
            matched=matched,
            weight=weight,
            reason=f"field '{field_name}' present" if matched else f"field '{field_name}' missing",
        )

    if rule.rule_type == "category_match":
        values = [v.lower() for v in _get_field_values(context, field_name or "categories")]
        if operator == "equals":
            matched = any(v == target for v in values)
        else:
            matched = bool(target) and any(target in v for v in values)
        return RuleEvaluation(
            rule_id=rule_id,
            rule_type=rule.rule_type,
            field_name=field_name or "categories",
            operator=operator,
            value=rule.value,
            matched=matched,
            weight=weight,
            reason=(
                f"category matched '{rule.value}'"
                if matched
                else f"category did not match '{rule.value}'"
            ),
        )

    if rule.rule_type == "keyword":
        search_field = field_name or "searchable_text"
        values = [v.lower() for v in _get_field_values(context, search_field)]
        matched = bool(target) and any(target in v for v in values)
        return RuleEvaluation(
            rule_id=rule_id,
            rule_type=rule.rule_type,
            field_name=search_field,
            operator=operator,
            value=rule.value,
            matched=matched,
            weight=weight,
            reason=(
                f"keyword '{rule.value}' found in '{search_field}'"
                if matched
                else f"keyword '{rule.value}' not found in '{search_field}'"
            ),
        )

    return RuleEvaluation(
        rule_id=rule_id,
        rule_type=rule.rule_type,
        field_name=field_name,
        operator=operator,
        value=rule.value,
        matched=False,
        weight=weight,
        reason=f"unsupported rule_type '{rule.rule_type}'",
    )


def evaluate_profile(
    profile: IndustryProfile,
    rules: list[IndustryProfileRule],
    context: dict[str, Any],
) -> ClassificationResult | None:
    """Evaluate all classification rules for a profile deterministically.

    Returns ``None`` if no rule matches or a ``required_field`` rule fails.
    """
    classification_rules = sorted(
        (r for r in rules if r.rule_type in {"required_field", "category_match", "keyword"}),
        key=lambda r: (r.sort_order, str(r.id)),
    )
    if not classification_rules:
        return None

    evaluations = [evaluate_rule(rule, context) for rule in classification_rules]

    # Any failed required_field disqualifies the profile.
    if any(ev.rule_type == "required_field" and not ev.matched for ev in evaluations):
        return None

    matched = [ev for ev in evaluations if ev.matched]
    if not matched:
        return None

    total_weight = sum(max(ev.weight, 0.0) for ev in evaluations)
    matched_weight = sum(max(ev.weight, 0.0) for ev in matched)
    if total_weight > 0:
        confidence = round(min(1.0, matched_weight / total_weight), 4)
    else:
        confidence = round(len(matched) / len(evaluations), 4)

    sub_industry: str | None = None
    for rule in classification_rules:
        if isinstance(rule.config, dict) and rule.config.get("sub_industry"):
            if any(ev.rule_id == str(rule.id) and ev.matched for ev in matched):
                sub_industry = str(rule.config["sub_industry"])
                break

    return ClassificationResult(
        profile_id=str(profile.id),
        slug=profile.slug,
        industry=profile.name,
        sub_industry=sub_industry,
        confidence=confidence,
        matched_rules=matched,
        classified_at=datetime.now(UTC),
    )
