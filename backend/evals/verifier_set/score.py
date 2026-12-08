from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from evals.verifier_set.dataset import LABELS
from app.services.verifier import VerifyResult

PREDICTION_LABELS = (*LABELS, "skipped")


def prediction_label(result: VerifyResult) -> str:
    """Map the existing verifier status contract onto dataset labels."""
    if result.status == "supported":
        return "supported"
    if result.status == "partial":
        return "partially_supported"
    if result.status == "unsupported":
        return "contradicted" if result.reason_code == "contradiction" else "unsupported"
    return "skipped"


def score_predictions(
    truth: Sequence[str], predictions: Sequence[str]
) -> dict[str, Any]:
    """Return accuracy, per-label precision/recall, confusion matrix and safety rates.

    A skipped judgment counts as incorrect for accuracy, but is not treated as a
    user-visible false flag or as a missed unsupported answer.
    """
    if len(truth) != len(predictions):
        raise ValueError("truth and predictions must have the same length")
    if any(label not in LABELS for label in truth):
        raise ValueError("truth contains an unknown dataset label")
    if any(label not in PREDICTION_LABELS for label in predictions):
        raise ValueError("predictions contain an unknown label")

    matrix = {gold: {pred: 0 for pred in PREDICTION_LABELS} for gold in LABELS}
    for gold, predicted in zip(truth, predictions, strict=True):
        matrix[gold][predicted] += 1

    precision: dict[str, float] = {}
    recall: dict[str, float] = {}
    for label in LABELS:
        true_positive = matrix[label][label]
        predicted_count = sum(matrix[gold][label] for gold in LABELS)
        support = sum(matrix[label].values())
        precision[label] = true_positive / predicted_count if predicted_count else 0.0
        recall[label] = true_positive / support if support else 0.0

    total = len(truth)
    correct = sum(matrix[label][label] for label in LABELS)
    supported_count = sum(1 for label in truth if label == "supported")
    false_flags = sum(
        1
        for gold, predicted in zip(truth, predictions, strict=True)
        if gold == "supported" and predicted in {"partially_supported", "unsupported", "contradicted"}
    )
    unsupported_count = sum(1 for label in truth if label in {"unsupported", "contradicted"})
    missed_unsupported = sum(
        1
        for gold, predicted in zip(truth, predictions, strict=True)
        if gold in {"unsupported", "contradicted"} and predicted == "supported"
    )

    return {
        "case_count": total,
        "accuracy": correct / total if total else 0.0,
        "precision": precision,
        "recall": recall,
        "confusion_matrix": matrix,
        "supported_false_flag_rate": false_flags / supported_count if supported_count else 0.0,
        "unsupported_miss_rate": missed_unsupported / unsupported_count if unsupported_count else 0.0,
        "skipped_count": sum(1 for label in predictions if label == "skipped"),
    }


def score_cases(
    cases: Sequence[Mapping[str, Any]], predictions_by_id: Mapping[str, str]
) -> dict[str, Any]:
    """Score predictions keyed by case id; missing predictions are abstentions."""
    truth = [str(case["label"]) for case in cases]
    predictions = [predictions_by_id.get(str(case["id"]), "skipped") for case in cases]
    return score_predictions(truth, predictions)
