"""Configurable, explainable industry classification."""

from app.classification.rules import (
    ClassificationResult,
    RuleEvaluation,
    evaluate_profile,
    evaluate_rule,
)
from app.classification.service import IndustryClassificationService

__all__ = [
    "ClassificationResult",
    "IndustryClassificationService",
    "RuleEvaluation",
    "evaluate_profile",
    "evaluate_rule",
]
