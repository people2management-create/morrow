from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

LABELS = (
    "supported",
    "partially_supported",
    "unsupported",
    "contradicted",
)
_REQUIRED_FIELDS = {
    "id",
    "question",
    "evidence",
    "answer",
    "label",
    "unsupported_span",
    "note",
}
_DEFAULT_CASES = Path(__file__).with_name("cases.jsonl")
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\d)01[016789]-?\d{3,4}-?\d{4}(?!\d)")
_KOREAN_ID_RE = re.compile(r"(?<!\d)\d{6}-?[1-4]\d{6}(?!\d)")


def validate_cases(cases: list[dict[str, Any]]) -> None:
    """Validate the verifier-set contract and synthetic-only guardrails."""
    if len(cases) < 60:
        raise ValueError(f"expected at least 60 cases, got {len(cases)}")

    seen_case_ids: set[str] = set()
    seen_evidence_ids: set[str] = set()
    counts: Counter[str] = Counter()

    for index, case in enumerate(cases, start=1):
        if not isinstance(case, dict):
            raise ValueError(f"case {index} must be an object")
        missing = _REQUIRED_FIELDS - case.keys()
        if missing:
            raise ValueError(f"case {index} missing fields: {sorted(missing)}")

        case_id = case["id"]
        if not isinstance(case_id, str) or not case_id.strip():
            raise ValueError(f"case {index} has an empty id")
        if case_id in seen_case_ids:
            raise ValueError(f"duplicate case id: {case_id}")
        if not case_id.startswith("synthetic-"):
            raise ValueError(f"case id lacks synthetic marker: {case_id}")
        seen_case_ids.add(case_id)

        label = case["label"]
        if label not in LABELS:
            raise ValueError(f"invalid label for {case_id}: {label!r}")
        counts[label] += 1

        for field in ("question", "answer", "note"):
            value = case[field]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{case_id}.{field} must be a non-empty string")
        if not case["note"].strip().startswith("합성"):
            raise ValueError(f"{case_id} note must identify the case as synthetic")

        evidence = case["evidence"]
        if not isinstance(evidence, list) or not 1 <= len(evidence) <= 4:
            raise ValueError(f"{case_id}.evidence must contain 1–4 chunks")
        case_evidence_ids: set[str] = set()
        for chunk in evidence:
            if not isinstance(chunk, dict) or not {"id", "text"} <= chunk.keys():
                raise ValueError(f"{case_id} has malformed evidence chunk")
            evidence_id = chunk["id"]
            text = chunk["text"]
            if not isinstance(evidence_id, str) or not evidence_id.strip():
                raise ValueError(f"{case_id} has an empty evidence id")
            if evidence_id in case_evidence_ids:
                raise ValueError(f"{case_id} has duplicate evidence id: {evidence_id}")
            if evidence_id in seen_evidence_ids:
                raise ValueError(f"evidence id is reused across cases: {evidence_id}")
            if not isinstance(text, str) or not text.strip():
                raise ValueError(f"{case_id} evidence text must be non-empty")
            case_evidence_ids.add(evidence_id)
            seen_evidence_ids.add(evidence_id)

        unsupported_span = case["unsupported_span"]
        if unsupported_span is not None:
            if not isinstance(unsupported_span, str) or not unsupported_span.strip():
                raise ValueError(f"{case_id}.unsupported_span must be null or non-empty text")
            if unsupported_span not in case["answer"]:
                raise ValueError(f"{case_id}.unsupported_span must occur in answer")
        if label == "supported" and unsupported_span is not None:
            raise ValueError(f"supported case {case_id} must have a null unsupported_span")
        if label != "supported" and unsupported_span is None:
            raise ValueError(f"non-supported case {case_id} needs an unsupported_span")

        all_text = " ".join(
            [case["question"], case["answer"], case["note"]]
            + [chunk["text"] for chunk in evidence]
        )
        if _EMAIL_RE.search(all_text) or _PHONE_RE.search(all_text) or _KOREAN_ID_RE.search(all_text):
            raise ValueError(f"possible personal identifier in synthetic case {case_id}")

    missing_labels = [label for label in LABELS if counts[label] < 12]
    if missing_labels:
        raise ValueError(f"each label needs at least 12 cases: {missing_labels}")


def load_cases(path: Path | None = None) -> list[dict[str, Any]]:
    """Load and validate JSONL cases, defaulting to this package's synthetic set."""
    source = path or _DEFAULT_CASES
    cases: list[dict[str, Any]] = []
    for line_number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON on line {line_number}: {exc.msg}") from exc
        if not isinstance(row, dict):
            raise ValueError(f"line {line_number} must contain a JSON object")
        cases.append(row)
    validate_cases(cases)
    return cases
