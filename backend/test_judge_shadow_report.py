from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from scripts import judge_shadow_report as report

BACKEND = Path(__file__).resolve().parent
LABELS = BACKEND / "evals" / "judge_bench" / "data" / "shadow_labels.sample.jsonl"


def _audit_row(audit_id: str, details: dict) -> dict:
    return {
        "id": audit_id,
        "action": "rag.judge.shadow",
        "details_json": json.dumps(details),
    }


def _create_synthetic_snapshot(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE audit_log (
            id TEXT PRIMARY KEY,
            user_id TEXT,
            action TEXT NOT NULL,
            details_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE llm_calls (
            id TEXT PRIMARY KEY,
            user_id TEXT,
            conversation_id TEXT,
            model TEXT NOT NULL,
            purpose TEXT NOT NULL,
            prompt_tokens INTEGER,
            completion_tokens INTEGER,
            ttft_ms INTEGER,
            total_ms INTEGER,
            status TEXT NOT NULL,
            error TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE document_chunks (
            id TEXT PRIMARY KEY,
            document_id TEXT NOT NULL,
            text TEXT NOT NULL
        );
        """
    )
    rows = [
        (
            "syn-audit-1",
            "synthetic-user",
            "rag.judge.shadow",
            json.dumps(
                {
                    "mode": "shadow",
                    "threshold": 0.5,
                    "candidate_count": 3,
                    "would_keep": 1,
                    "would_filter": 2,
                    "status": "ok",
                    "latency_ms": 100,
                    "query_sha256_12": "111111111111",
                    "request_shape": "per_chunk",
                    "scores": [
                        {"chunk_id": "syn-q1-c1", "score": 0.10},
                        {"chunk_id": "syn-q1-c2", "score": 0.25},
                        {"chunk_id": "syn-q1-c3", "score": 0.75},
                    ],
                    "chunk_results": [
                        {"chunk_id": "syn-q1-c1", "status": "ok", "latency_ms": 20},
                        {"chunk_id": "syn-q1-c2", "status": "ok", "latency_ms": 25},
                        {"chunk_id": "syn-q1-c3", "status": "ok", "latency_ms": 30},
                    ],
                }
            ),
            "synthetic-1",
        ),
        (
            "syn-audit-2",
            "synthetic-user",
            "rag.judge.shadow",
            json.dumps(
                {
                    "mode": "shadow",
                    "threshold": 0.5,
                    "candidate_count": 2,
                    "would_keep": 1,
                    "would_filter": 1,
                    "status": "timeout",
                    "latency_ms": 5000,
                    "query_sha256_12": "222222222222",
                    "request_shape": "per_chunk",
                    "scores": [
                        {"chunk_id": "syn-q2-c1", "score": 0.35},
                        {"chunk_id": "syn-q2-c3", "score": 0.80},
                    ],
                    "chunk_results": [
                        {"chunk_id": "syn-q2-c1", "status": "ok", "latency_ms": 35},
                        {"chunk_id": "syn-q2-c2", "status": "timeout", "latency_ms": 5000},
                    ],
                }
            ),
            "synthetic-2",
        ),
        (
            "syn-audit-3",
            "synthetic-user",
            "rag.judge.shadow",
            json.dumps(
                {
                    "mode": "shadow",
                    "status": "circuit_open",
                    "latency_ms": 0,
                    "query_sha256_12": "333333333333",
                    "request_shape": "per_chunk",
                    "scores": [],
                    "chunk_results": [
                        {"chunk_id": "syn-q3-c1", "status": "circuit_open", "latency_ms": 0},
                    ],
                }
            ),
            "synthetic-3",
        ),
        (
            "syn-audit-old",
            "synthetic-user",
            "rag.judge.shadow",
            json.dumps(
                {
                    "mode": "shadow",
                    "threshold": 0.5,
                    "scores": [{"chunk_id": "syn-old-c1", "score": 0.45}],
                }
            ),
            "synthetic-4",
        ),
        (
            "syn-other-action",
            "synthetic-user",
            "chat.completed",
            "{}",
            "synthetic-5",
        ),
    ]
    conn.executemany(
        "INSERT INTO audit_log(id,user_id,action,details_json,created_at) VALUES(?,?,?,?,?)",
        rows,
    )
    conn.executemany(
        "INSERT INTO llm_calls(id,user_id,conversation_id,model,purpose,total_ms,status,error,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        [
            ("syn-llm-1", "synthetic-user", None, "fake", "rag_judge", 200, "ok", None, "synthetic-1"),
            ("syn-llm-2", "synthetic-user", None, "fake", "rag_judge", 5000, "timeout", None, "synthetic-2"),
            ("syn-llm-3", "synthetic-user", None, "fake", "rag_judge", 50, "error", "synthetic error", "synthetic-3"),
            ("syn-llm-chat", "synthetic-user", None, "fake", "chat", 999, "ok", None, "synthetic-4"),
        ],
    )
    conn.executemany(
        "INSERT INTO document_chunks(id,document_id,text) VALUES(?,?,?)",
        [
            ("syn-q1-c1", "synthetic-document-a", "synthetic chunk text"),
            ("syn-q1-c2", "synthetic-document-a", "synthetic chunk text"),
            ("syn-q1-c3", "synthetic-document-b", "synthetic chunk text"),
            ("syn-q2-c1", "synthetic-document-b", "synthetic chunk text"),
            ("syn-q2-c3", "synthetic-document-b", "synthetic chunk text"),
            ("syn-old-c1", "synthetic-document-a", "synthetic chunk text"),
        ],
    )
    conn.commit()
    conn.close()


def _three_by_three_events() -> list[dict]:
    scores = {
        "111111111111": [0.10, 0.25, 0.75],
        "222222222222": [0.35, 0.50, 0.80],
        "333333333333": [0.20, 0.49, 0.60],
    }
    events = []
    for query_hash, values in scores.items():
        q_number = {"111111111111": 1, "222222222222": 2, "333333333333": 3}[query_hash]
        events.append(
            {
                "query_hash": query_hash,
                "candidates": [
                    {"chunk_id": f"syn-q{q_number}-c{index}", "score": score}
                    for index, score in enumerate(values, 1)
                ],
            }
        )
    return events


def test_readonly_snapshot_aggregates_status_latency_shape_scores_and_document_rates(tmp_path):
    snapshot_path = tmp_path / "synthetic-shadow.sqlite3"
    _create_synthetic_snapshot(snapshot_path)

    snapshot = report.load_snapshot(snapshot_path)
    summary = report.summarize_snapshot(snapshot)

    assert summary["audit_event_count"] == 4
    assert summary["audit_status_counts"] == {
        "circuit_open": 1,
        "ok": 1,
        "timeout": 1,
        "unknown": 1,
    }
    assert summary["audit_success_rate"] == pytest.approx(1 / 4)
    assert summary["audit_timeout_rate"] == pytest.approx(1 / 4)
    assert summary["chunk_status_counts"]["timeout"] == 1
    assert summary["chunk_status_counts"]["circuit_open"] == 1
    assert summary["request_shape_counts"] == {"legacy": 1, "per_chunk": 3}
    assert summary["audit_latency"] == {
        "count": 3,
        "p50_ms": 100.0,
        "p95_ms": 5000.0,
        "mean_ms": pytest.approx(1700.0),
    }
    assert summary["llm_call_count"] == 3
    assert summary["llm_status_counts"] == {"error": 1, "ok": 1, "timeout": 1}
    assert summary["llm_success_rate"] == pytest.approx(1 / 3)
    assert summary["llm_timeout_rate"] == pytest.approx(1 / 3)
    assert summary["llm_latency"]["p50_ms"] == 200.0
    assert summary["score_count"] == 6
    assert summary["would_filter_count"] == 4
    assert summary["would_filter_rate"] == pytest.approx(4 / 6)
    assert summary["document_mapping_available"] is True
    assert all(key.startswith("doc-") for key in summary["document_filter_summary"])
    assert "synthetic-document-a" not in str(summary)
    rendered = report.render_report(snapshot_summary=summary)
    for private_token in ("synthetic-user", "syn-audit-1", "syn-q1-c1", "111111111111", "synthetic-document-a"):
        assert private_token not in rendered
    output_path = tmp_path / "synthetic-report.md"
    assert report.main(["--db-copy", str(snapshot_path), "--labels", str(LABELS), "--output", str(output_path)]) == 0
    cli_report = output_path.read_text(encoding="utf-8")
    assert "{{" not in cli_report
    for private_token in ("synthetic-user", "syn-audit-1", "syn-q1-c1", "111111111111", "synthetic-document-a"):
        assert private_token not in cli_report

    conn = report.open_snapshot_readonly(snapshot_path)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        conn.execute("CREATE TABLE should_not_exist(id TEXT)")
    conn.close()


def test_label_grid_matches_hand_calculated_three_by_three_case():
    labels = report.parse_labels(report.load_jsonl(LABELS))
    events = _three_by_three_events()

    result = report.evaluate_precision(events, labels)
    at_point_five = next(row for row in result["rows"] if row["threshold"] == 0.5)

    assert result["matched_count"] == 9
    assert result["unmatched_candidate_count"] == 0
    assert result["unmatched_label_count"] == 0
    assert at_point_five == {
        "threshold": 0.5,
        "evaluated_count": 9,
        "tp": 3,
        "fp": 2,
        "fn": 2,
        "tn": 2,
        "would_drop_precision": pytest.approx(0.6),
        "would_drop_recall": pytest.approx(0.6),
        "relevant_chunk_loss_count": 2,
    }
    assert [row["threshold"] for row in result["rows"]] == [0.3, 0.4, 0.5, 0.6, 0.7]


def test_legacy_rows_and_missing_label_matches_are_reported_not_fatal():
    labels = report.parse_labels(report.load_jsonl(LABELS))
    events = report._parse_audit_rows(
        [
            _audit_row(
                "synthetic-old-event",
                {"mode": "shadow", "scores": [{"chunk_id": "old-id", "score": 0.2}]},
            )
        ]
    )

    result = report.evaluate_precision(events, labels)

    assert result["candidate_count"] == 1
    assert result["matched_count"] == 0
    assert result["unmatched_candidate_count"] == 1
    assert result["unmatched_label_count"] == 9
    summary = report.summarize_snapshot({"audit_rows": [_audit_row("synthetic-old-event", {"scores": []})]})
    assert summary["audit_status_counts"] == {"unknown": 1}
    assert summary["request_shape_counts"] == {"legacy": 1}


def test_label_format_errors_duplicates_and_raw_text_are_rejected():
    with pytest.raises(report.ReportInputError, match="invalid fields"):
        report.parse_labels([{"query_sha256_12": "not-a-hash", "chunk_id": "syn-c", "relevant": True}])
    with pytest.raises(report.ReportInputError, match="duplicate"):
        report.parse_labels(
            [
                {"query_sha256_12": "111111111111", "chunk_id": "syn-c", "relevant": True},
                {"query_sha256_12": "111111111111", "chunk_id": "syn-c", "relevant": False},
            ]
        )
    with pytest.raises(report.ReportInputError, match="Raw query or chunk text"):
        report.parse_labels(
            [{"query_sha256_12": "111111111111", "chunk_id": "syn-c", "relevant": True, "query": "private text"}]
        )
    with pytest.raises(report.ReportInputError, match="Raw query or chunk text"):
        report._parse_audit_rows(
            [_audit_row("synthetic-raw", {"mode": "shadow", "query": "private text", "scores": []})]
        )
    with pytest.raises(report.ReportInputError, match="Only shadow-mode"):
        report._parse_audit_rows(
            [_audit_row("synthetic-enforce", {"mode": "enforce", "scores": []})]
        )


def test_optional_replay_uses_injected_fake_and_report_never_echoes_text():
    candidates = report.load_replay_candidates(
        [
            {
                "query": "합성 질문 하나",
                "text": "합성 청크 하나",
                "chunk_id": "syn-replay-1",
                "relevance_label": "irrelevant",
            },
            {
                "query": "합성 질문 둘",
                "text": "합성 청크 둘",
                "chunk_id": "syn-replay-2",
                "relevance_label": "relevant",
            },
        ]
    )
    calls: list[tuple[str, str]] = []

    def fake_judge(query: str, text: str) -> float:
        calls.append((query, text))
        return 0.1 if "하나" in text else 0.9

    result = report.replay_candidates(candidates, fake_judge, thresholds=(0.5,))
    at_point_five = result["rows"][0]
    rendered = report.render_report(
        replay_summary=result,
        template=(BACKEND / "evals/judge_bench/data/shadow_report_template.md").read_text(encoding="utf-8"),
    )

    assert len(calls) == 2
    assert at_point_five["tp"] == 1
    assert at_point_five["tn"] == 1
    assert at_point_five["would_drop_precision"] == 1.0
    assert "합성 질문" not in rendered
    assert "합성 청크" not in rendered
    assert "syn-replay-1" not in rendered
    assert "{{" not in rendered


def test_cli_refuses_to_overwrite_replay_input(tmp_path):
    candidate_path = tmp_path / "synthetic-candidates.jsonl"
    original = '{"query":"합성 질문","text":"합성 청크","chunk_id":"syn-c1","relevance_label":"irrelevant"}\n'
    candidate_path.write_text(original, encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        report.main(["--replay-candidates", str(candidate_path), "--output", str(candidate_path)])

    assert exc_info.value.code == 2
    assert candidate_path.read_text(encoding="utf-8") == original
