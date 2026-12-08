#!/usr/bin/env python3
"""Summarize J3 shadow audit snapshots without exposing query or chunk text.

Examples (run from ``backend/``)::

    python scripts/judge_shadow_report.py --db-copy /path/to/scrubbed-copy.sqlite3
    python scripts/judge_shadow_report.py --db-copy snapshot.sqlite3 \
        --labels evals/judge_bench/data/shadow_labels.sample.jsonl --output report.md
    python scripts/judge_shadow_report.py --replay-candidates evals/judge_bench/candidates.sample.jsonl

Database inputs are opened with SQLite ``mode=ro``. The script never connects to
an application endpoint. ``--replay-candidates`` is an explicit, separate opt-in
that calls the J3-perchunk ``judge_client`` configured in the caller's environment;
it is not used by the audit analysis or by tests.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import math
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

ACTION = "rag.judge.shadow"
LLM_PURPOSE = "rag_judge"
DEFAULT_THRESHOLD = 0.5
THRESHOLDS = (0.3, 0.4, 0.5, 0.6, 0.7)
STATUSES = ("ok", "timeout", "error", "circuit_open")
SHAPES = ("per_chunk", "legacy")
_LABEL_PATH = Path(__file__).resolve().parents[1] / "evals" / "judge_bench" / "data" / "shadow_labels.sample.jsonl"
_TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "evals" / "judge_bench" / "data" / "shadow_report_template.md"


class ReportInputError(ValueError):
    """Raised for malformed or unsafe evaluation inputs without echoing their data."""


def _finite_unit(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and 0.0 <= number <= 1.0 else None


def _safe_nonnegative_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0 or not number.is_integer():
        return None
    return int(number)


def _contains_raw_text_key(value: Any) -> bool:
    """Reject raw text fields from audit details; hashes and lengths are allowed."""
    forbidden = {"query", "query_text", "question", "prompt", "state", "text", "chunk_text", "answer"}
    if isinstance(value, Mapping):
        for key, nested in value.items():
            normalized = str(key).strip().casefold().replace("-", "_")
            if normalized in forbidden or _contains_raw_text_key(nested):
                return True
    elif isinstance(value, list):
        return any(_contains_raw_text_key(item) for item in value)
    return False


def open_snapshot_readonly(path: str | Path) -> sqlite3.Connection:
    """Open an existing SQLite snapshot read-only; never create or migrate a DB."""
    db_path = Path(path).expanduser().resolve()
    if not db_path.is_file():
        raise ReportInputError("DB snapshot is unavailable")
    uri = f"file:{quote(db_path.as_posix(), safe='/:')}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        return connection
    except sqlite3.Error as exc:
        raise ReportInputError("DB snapshot could not be opened read-only") from exc


def _table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
    ).fetchone()
    return row is not None


def load_snapshot(path: str | Path) -> dict[str, Any]:
    """Read only the aggregate fields needed from a database copy."""
    try:
        connection = open_snapshot_readonly(path)
    except (sqlite3.Error, ReportInputError):
        raise
    try:
        if not _table_exists(connection, "audit_log"):
            raise ReportInputError("DB snapshot has no audit_log table")
        audit_rows = [
            dict(row)
            for row in connection.execute(
                "SELECT id, action, details_json FROM audit_log WHERE action=? ORDER BY created_at, id",
                (ACTION,),
            )
        ]
        llm_rows: list[dict[str, Any]] = []
        if _table_exists(connection, "llm_calls"):
            llm_rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT status, total_ms FROM llm_calls WHERE purpose=? ORDER BY created_at, id",
                    (LLM_PURPOSE,),
                )
            ]
        document_by_chunk: dict[str, str] = {}
        if _table_exists(connection, "document_chunks"):
            document_by_chunk = {
                str(row["id"]): str(row["document_id"])
                for row in connection.execute("SELECT id, document_id FROM document_chunks")
            }
        return {
            "audit_rows": audit_rows,
            "llm_rows": llm_rows,
            "document_by_chunk": document_by_chunk,
            "llm_table_available": bool(llm_rows) or _table_exists(connection, "llm_calls"),
            "document_table_available": _table_exists(connection, "document_chunks"),
        }
    except sqlite3.Error as exc:
        raise ReportInputError("DB snapshot could not be read") from exc
    finally:
        connection.close()


def _parse_details(row: Mapping[str, Any]) -> dict[str, Any]:
    raw = row.get("details_json", "{}")
    try:
        details = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError) as exc:
        raise ReportInputError("A shadow audit details field is malformed") from exc
    if not isinstance(details, dict):
        raise ReportInputError("A shadow audit details field is not an object")
    if _contains_raw_text_key(details):
        raise ReportInputError("Raw query or chunk text fields are not accepted")
    mode = details.get("mode")
    if mode not in (None, "shadow"):
        raise ReportInputError("Only shadow-mode audit rows are accepted")
    return details


def _status(value: Any) -> str:
    return value if value in STATUSES else "unknown"


def _shape(value: Any) -> str:
    return "per_chunk" if value == "per_chunk" else "legacy"


def _parse_audit_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for row in rows:
        if row.get("action") != ACTION:
            continue
        audit_id = str(row.get("id") or "")
        if not audit_id or audit_id in seen_ids:
            raise ReportInputError("Shadow audit rows need unique non-empty IDs")
        seen_ids.add(audit_id)
        details = _parse_details(row)
        query_hash = details.get("query_sha256_12")
        if query_hash is not None:
            if not isinstance(query_hash, str) or len(query_hash) != 12 or any(ch not in "0123456789abcdef" for ch in query_hash):
                raise ReportInputError("A shadow query hash has an invalid format")
        raw_scores = details.get("scores", [])
        if not isinstance(raw_scores, list):
            raise ReportInputError("A shadow scores field is malformed")
        candidates: list[dict[str, Any]] = []
        candidate_ids: set[str] = set()
        for item in raw_scores:
            if not isinstance(item, dict):
                raise ReportInputError("A shadow score row is malformed")
            chunk_id = item.get("chunk_id")
            score = _finite_unit(item.get("score"))
            if not isinstance(chunk_id, str) or not chunk_id or score is None:
                raise ReportInputError("A shadow score row has invalid fields")
            if chunk_id in candidate_ids:
                raise ReportInputError("A shadow event contains duplicate chunk IDs")
            candidate_ids.add(chunk_id)
            threshold = _finite_unit(details.get("threshold", DEFAULT_THRESHOLD))
            if threshold is None:
                raise ReportInputError("A shadow threshold is outside the valid range")
            candidates.append({
                "query_hash": query_hash,
                "chunk_id": chunk_id,
                "score": score,
                "threshold": threshold,
                "document_id": item.get("document_id"),
            })
        chunk_results = details.get("chunk_results", [])
        if chunk_results is not None and not isinstance(chunk_results, list):
            raise ReportInputError("A shadow chunk result field is malformed")
        per_chunk_statuses = []
        for result in chunk_results or []:
            if isinstance(result, dict):
                per_chunk_statuses.append(_status(result.get("status")))
        latency_ms = _safe_nonnegative_int(details.get("latency_ms"))
        events.append({
            "status": _status(details.get("status")),
            "shape": _shape(details.get("request_shape")),
            "latency_ms": latency_ms,
            "query_hash": query_hash,
            "candidates": candidates,
            "chunk_statuses": per_chunk_statuses,
        })
    return events


def parse_labels(rows: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], bool]:
    """Return (query hash, chunk ID) -> relevant labels; never accept raw text."""
    labels: dict[tuple[str, str], bool] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise ReportInputError("A label row is malformed")
        if _contains_raw_text_key(row):
            raise ReportInputError("Raw query or chunk text fields are not accepted in labels")
        query_hash = row.get("query_sha256_12")
        chunk_id = row.get("chunk_id")
        relevant = row.get("relevant")
        if (
            not isinstance(query_hash, str)
            or len(query_hash) != 12
            or any(ch not in "0123456789abcdef" for ch in query_hash)
            or not isinstance(chunk_id, str)
            or not chunk_id
            or not isinstance(relevant, bool)
        ):
            raise ReportInputError("A label row has invalid fields")
        key = (query_hash, chunk_id)
        if key in labels:
            raise ReportInputError("The label set contains a duplicate key")
        labels[key] = relevant
    if not labels:
        raise ReportInputError("The label set is empty")
    return labels


def load_jsonl(path: str | Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        with Path(path).expanduser().open("r", encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ReportInputError(f"Invalid JSONL row {line_number}") from exc
                if not isinstance(value, dict):
                    raise ReportInputError(f"JSONL row {line_number} must be an object")
                rows.append(value)
    except OSError as exc:
        raise ReportInputError("An input file could not be read") from exc
    return rows


def _percentile(values: Sequence[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(percentile * len(ordered)) - 1))
    return float(ordered[index])


def _latency_stats(values: Sequence[int]) -> dict[str, float | None]:
    floats = [float(value) for value in values]
    return {
        "count": len(floats),
        "p50_ms": _percentile(floats, 0.50),
        "p95_ms": _percentile(floats, 0.95),
        "mean_ms": statistics.fmean(floats) if floats else None,
    }


def _document_key(document_id: Any) -> str:
    if not isinstance(document_id, str) or not document_id:
        return "unknown"
    return "doc-" + hashlib.sha256(document_id.encode("utf-8", "replace")).hexdigest()[:8]


def summarize_snapshot(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    events = _parse_audit_rows(snapshot.get("audit_rows", []))
    llm_rows = list(snapshot.get("llm_rows", []))
    audit_status = Counter(event["status"] for event in events)
    shape_counts = Counter(event["shape"] for event in events)
    chunk_status = Counter(status for event in events for status in event["chunk_statuses"])
    audit_latencies = [event["latency_ms"] for event in events if event["latency_ms"] is not None]
    llm_status = Counter(_status(row.get("status")) for row in llm_rows)
    llm_latencies = [
        duration for row in llm_rows
        if (duration := _safe_nonnegative_int(row.get("total_ms"))) is not None
    ]
    document_by_chunk = snapshot.get("document_by_chunk", {})
    scores: list[dict[str, Any]] = []
    by_document: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        for candidate in event["candidates"]:
            document_id = candidate.get("document_id") or document_by_chunk.get(candidate["chunk_id"])
            candidate = {**candidate, "document_key": _document_key(document_id)}
            scores.append(candidate)
            by_document[candidate["document_key"]].append(candidate)
    filtered_count = sum(item["score"] < item["threshold"] for item in scores)

    def filter_summary(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        filtered = sum(float(item["score"]) < float(item["threshold"]) for item in items)
        return {
            "candidate_count": len(items),
            "would_filter_count": filtered,
            "would_filter_rate": filtered / len(items) if items else None,
        }

    document_summary = {
        key: filter_summary(values)
        for key, values in sorted(by_document.items())
    }
    score_values = [item["score"] for item in scores]
    return {
        "audit_event_count": len(events),
        "audit_status_counts": dict(sorted(audit_status.items())),
        "audit_success_rate": audit_status.get("ok", 0) / len(events) if events else None,
        "audit_timeout_rate": audit_status.get("timeout", 0) / len(events) if events else None,
        "chunk_status_counts": dict(sorted(chunk_status.items())),
        "request_shape_counts": dict(sorted(shape_counts.items())),
        "audit_latency": _latency_stats(audit_latencies),
        "llm_call_count": len(llm_rows),
        "llm_status_counts": dict(sorted(llm_status.items())),
        "llm_success_rate": llm_status.get("ok", 0) / len(llm_rows) if llm_rows else None,
        "llm_timeout_rate": llm_status.get("timeout", 0) / len(llm_rows) if llm_rows else None,
        "llm_latency": _latency_stats(llm_latencies),
        "score_count": len(scores),
        "score_min": min(score_values) if score_values else None,
        "score_median": statistics.median(score_values) if score_values else None,
        "score_mean": statistics.fmean(score_values) if score_values else None,
        "score_max": max(score_values) if score_values else None,
        "would_filter_count": filtered_count,
        "would_filter_rate": filtered_count / len(scores) if scores else None,
        "document_filter_summary": document_summary,
        "document_mapping_available": bool(snapshot.get("document_table_available")),
    }


def evaluate_precision(
    events: Sequence[Mapping[str, Any]],
    labels: Mapping[tuple[str, str], bool],
    thresholds: Sequence[float] = THRESHOLDS,
) -> dict[str, Any]:
    """Compare would-drop decisions with relevance labels for each threshold.

    A truly irrelevant chunk (``relevant=False``) is a positive drop. A would-drop
    of a relevant chunk is a relevant-chunk loss and a false positive.
    """
    candidates: list[dict[str, Any]] = []
    for event in events:
        query_hash = event.get("query_hash")
        if not isinstance(query_hash, str):
            continue
        for candidate in event.get("candidates", []):
            key = (query_hash, str(candidate["chunk_id"]))
            if key in labels:
                candidates.append({"query_hash": query_hash, **candidate, "relevant": labels[key]})
    matched_keys = {(item.get("query_hash"), item["chunk_id"]) for item in candidates}
    matched_label_keys = {key for key in labels if key in matched_keys}
    rows: list[dict[str, Any]] = []
    for threshold in thresholds:
        if _finite_unit(threshold) is None:
            raise ReportInputError("A reporting threshold is outside the valid range")
        tp = fp = fn = tn = 0
        for candidate in candidates:
            would_drop = float(candidate["score"]) < float(threshold)
            gold_drop = not bool(candidate["relevant"])
            if would_drop and gold_drop:
                tp += 1
            elif would_drop and not gold_drop:
                fp += 1
            elif not would_drop and gold_drop:
                fn += 1
            else:
                tn += 1
        rows.append({
            "threshold": float(threshold),
            "evaluated_count": len(candidates),
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "tn": tn,
            "would_drop_precision": tp / (tp + fp) if tp + fp else None,
            "would_drop_recall": tp / (tp + fn) if tp + fn else None,
            "relevant_chunk_loss_count": fp,
        })
    all_candidates = [candidate for event in events for candidate in event.get("candidates", [])]
    unique_seen_keys = {
        (event.get("query_hash"), candidate["chunk_id"])
        for event in events
        for candidate in event.get("candidates", [])
        if isinstance(event.get("query_hash"), str)
    }
    return {
        "rows": rows,
        "matched_count": len(candidates),
        "unmatched_candidate_count": len(all_candidates) - len(candidates),
        "unmatched_label_count": len(labels) - len(matched_label_keys),
        "label_count": len(labels),
        "candidate_count": len(all_candidates),
        "unique_candidate_key_count": len(unique_seen_keys),
    }


def load_replay_candidates(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Normalize the existing J1 candidate JSONL shape for optional replay."""
    candidates: list[dict[str, Any]] = []
    for row in rows:
        query = row.get("query")
        text = row.get("text")
        chunk_id = row.get("chunk_id")
        relevance_label = row.get("relevance_label")
        if (
            not isinstance(query, str) or not query
            or not isinstance(text, str) or not text
            or not isinstance(chunk_id, str) or not chunk_id
            or relevance_label not in {"relevant", "partial", "irrelevant"}
        ):
            raise ReportInputError("A replay candidate has invalid fields")
        candidates.append({
            "query": query,
            "text": text,
            "chunk_id": chunk_id,
            "query_hash": hashlib.sha256(query.encode("utf-8", "replace")).hexdigest()[:12],
            "relevant": relevance_label != "irrelevant",
        })
    if not candidates:
        raise ReportInputError("The replay candidate set is empty")
    return candidates


def replay_candidates(
    candidates: Sequence[Mapping[str, Any]],
    judge_chunk: Callable[[str, str], float],
    thresholds: Sequence[float] = THRESHOLDS,
) -> dict[str, Any]:
    """Run a supplied judge function and score it; tests inject a local fake."""
    events: list[dict[str, Any]] = []
    for index, candidate in enumerate(candidates):
        try:
            score = _finite_unit(judge_chunk(str(candidate["query"]), str(candidate["text"])))
        except Exception as exc:
            # Never echo the query, text, endpoint, or exception message.
            raise ReportInputError(f"Replay judgment failed at candidate {index + 1} ({type(exc).__name__})") from exc
        if score is None:
            raise ReportInputError(f"Replay judgment returned an invalid score at candidate {index + 1}")
        events.append({
            "query_hash": candidate["query_hash"],
            "candidates": [{"chunk_id": candidate["chunk_id"], "score": score}],
        })
    label_map = {
        (str(candidate["query_hash"]), str(candidate["chunk_id"])): bool(candidate["relevant"])
        for candidate in candidates
    }
    return evaluate_precision(events, label_map, thresholds)


def _load_judge_chunk() -> Callable[[str, str], float]:
    try:
        module = importlib.import_module("app.services.judge_client")
    except ImportError as exc:
        raise ReportInputError("The J3-perchunk judge_client is not available yet") from exc
    judge_chunk = getattr(module, "judge_chunk", None)
    if not callable(judge_chunk):
        raise ReportInputError("The J3-perchunk judge_client contract is unavailable")
    return judge_chunk


def _fmt_percent(value: Any) -> str:
    return "N/A" if value is None else f"{float(value) * 100:.1f}%"


def _fmt_ms(value: Any) -> str:
    return "N/A" if value is None else f"{float(value):.0f} ms"


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    if not rows:
        return "_데이터 없음_"
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    lines.extend("| " + " | ".join(str(cell) for cell in row) + " |" for row in rows)
    return "\n".join(lines)


def render_report(
    *,
    snapshot_summary: Mapping[str, Any] | None = None,
    precision_summary: Mapping[str, Any] | None = None,
    replay_summary: Mapping[str, Any] | None = None,
    template: str | None = None,
) -> str:
    """Render only aggregate statistics. No input paths or identifiers are emitted."""
    if template is None:
        try:
            template = _TEMPLATE_PATH.read_text(encoding="utf-8")
        except OSError as exc:
            raise ReportInputError("The report template is unavailable") from exc
    snapshot_summary = snapshot_summary or {}
    precision_summary = precision_summary or {}
    replay_summary = replay_summary or {}
    status_rows = [
        (status, snapshot_summary.get("audit_status_counts", {}).get(status, 0))
        for status in (*STATUSES, "unknown")
    ]
    shape_rows = [
        (shape, snapshot_summary.get("request_shape_counts", {}).get(shape, 0))
        for shape in SHAPES
    ]
    llm_status_rows = [
        (status, snapshot_summary.get("llm_status_counts", {}).get(status, 0))
        for status in (*STATUSES, "unknown")
    ]
    document_rows = [
        (key, value["candidate_count"], value["would_filter_count"], _fmt_percent(value["would_filter_rate"]))
        for key, value in snapshot_summary.get("document_filter_summary", {}).items()
    ]
    precision_rows = [
        (
            f"{row['threshold']:.1f}", row["evaluated_count"],
            f"{row['tp']}/{row['fp']}/{row['fn']}/{row['tn']}",
            _fmt_percent(row["would_drop_precision"]),
            _fmt_percent(row["would_drop_recall"]),
            row["relevant_chunk_loss_count"],
        )
        for row in precision_summary.get("rows", [])
    ]
    replay_rows = [
        (
            f"{row['threshold']:.1f}", row["evaluated_count"],
            _fmt_percent(row["would_drop_precision"]),
            _fmt_percent(row["would_drop_recall"]),
            row["relevant_chunk_loss_count"],
        )
        for row in replay_summary.get("rows", [])
    ]
    replacements = {
        "{{audit_event_count}}": str(snapshot_summary.get("audit_event_count", 0)),
        "{{audit_status_table}}": _table(("상태", "감사 이벤트"), status_rows),
        "{{audit_success_rate}}": _fmt_percent(snapshot_summary.get("audit_success_rate")),
        "{{audit_timeout_rate}}": _fmt_percent(snapshot_summary.get("audit_timeout_rate")),
        "{{chunk_status_table}}": _table(("청크 상태", "건수"), [(k, v) for k, v in snapshot_summary.get("chunk_status_counts", {}).items()]),
        "{{request_shape_table}}": _table(("요청 모양", "이벤트"), shape_rows),
        "{{llm_call_count}}": str(snapshot_summary.get("llm_call_count", 0)),
        "{{llm_success_rate}}": _fmt_percent(snapshot_summary.get("llm_success_rate")),
        "{{llm_timeout_rate}}": _fmt_percent(snapshot_summary.get("llm_timeout_rate")),
        "{{llm_status_table}}": _table(("호출 상태", "건수"), llm_status_rows),
        "{{audit_latency_p50}}": _fmt_ms(snapshot_summary.get("audit_latency", {}).get("p50_ms")),
        "{{audit_latency_p95}}": _fmt_ms(snapshot_summary.get("audit_latency", {}).get("p95_ms")),
        "{{llm_latency_p50}}": _fmt_ms(snapshot_summary.get("llm_latency", {}).get("p50_ms")),
        "{{llm_latency_p95}}": _fmt_ms(snapshot_summary.get("llm_latency", {}).get("p95_ms")),
        "{{score_summary}}": (
            "N/A" if snapshot_summary.get("score_count", 0) == 0 else
            f"n={snapshot_summary['score_count']}, min={snapshot_summary['score_min']:.3f}, "
            f"median={snapshot_summary['score_median']:.3f}, mean={snapshot_summary['score_mean']:.3f}, "
            f"max={snapshot_summary['score_max']:.3f}"
        ),
        "{{would_filter_overall}}": (
            "N/A" if snapshot_summary.get("would_filter_rate") is None else
            f"{snapshot_summary['would_filter_count']}/{snapshot_summary['score_count']} "
            f"({_fmt_percent(snapshot_summary['would_filter_rate'])})"
        ),
        "{{document_filter_table}}": _table(("문서 익명 키", "후보", "would-drop", "비율"), document_rows),
        "{{label_coverage}}": (
            "라벨 미제공" if not precision_summary else
            f"평가 {precision_summary['matched_count']} / 후보 {precision_summary['candidate_count']}, "
            f"미라벨 후보 {precision_summary['unmatched_candidate_count']}, "
            f"미사용 라벨 {precision_summary['unmatched_label_count']}"
        ),
        "{{precision_table}}": _table(
            ("임계값", "평가 수", "TP/FP/FN/TN", "would-drop 정밀도", "would-drop 재현율", "관련 청크 손실"),
            precision_rows,
        ),
        "{{replay_table}}": _table(
            ("임계값", "평가 수", "would-drop 정밀도", "would-drop 재현율", "관련 청크 손실"),
            replay_rows,
        ),
    }
    rendered = template
    for key, value in replacements.items():
        rendered = rendered.replace(key, value)
    return rendered


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only J3 shadow review report")
    parser.add_argument("--db-copy", help="SQLite snapshot; opened read-only")
    parser.add_argument("--labels", help="JSONL labels keyed by query_sha256_12 and chunk_id")
    parser.add_argument("--replay-candidates", help="Optional J1 candidate JSONL for explicit offline replay")
    parser.add_argument("--output", help="Write aggregate Markdown to this path; default is stdout")
    parser.add_argument("--template", default=str(_TEMPLATE_PATH), help="Markdown report template")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.db_copy and not args.replay_candidates:
        parser.error("at least one of --db-copy or --replay-candidates is required")
    if args.labels and not args.db_copy:
        parser.error("--labels requires --db-copy")
    if args.output:
        try:
            output_path = Path(args.output).expanduser().resolve()
            input_paths = (args.db_copy, args.labels, args.replay_candidates, args.template)
            if any(
                source and output_path == Path(source).expanduser().resolve()
                for source in input_paths
            ):
                parser.error("--output must not overwrite an input file")
        except OSError:
            parser.error("invalid output path")

    try:
        snapshot_summary: dict[str, Any] | None = None
        precision_summary: dict[str, Any] | None = None
        if args.db_copy:
            snapshot = load_snapshot(args.db_copy)
            events = _parse_audit_rows(snapshot["audit_rows"])
            snapshot_summary = summarize_snapshot(snapshot)
            if args.labels:
                labels = parse_labels(load_jsonl(args.labels))
                precision_summary = evaluate_precision(events, labels)
        replay_summary: dict[str, Any] | None = None
        if args.replay_candidates:
            candidates = load_replay_candidates(load_jsonl(args.replay_candidates))
            replay_summary = replay_candidates(candidates, _load_judge_chunk())
        try:
            template = Path(args.template).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            raise ReportInputError("The report template is unavailable") from exc
        report = render_report(
            snapshot_summary=snapshot_summary,
            precision_summary=precision_summary,
            replay_summary=replay_summary,
            template=template,
        )
        if args.output:
            try:
                Path(args.output).expanduser().write_text(report, encoding="utf-8")
            except OSError as exc:
                raise ReportInputError("The report could not be written") from exc
        else:
            sys.stdout.write(report)
            if not report.endswith("\n"):
                sys.stdout.write("\n")
        return 0
    except ReportInputError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 2
    except sqlite3.Error:
        print("오류: DB snapshot could not be read read-only", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
