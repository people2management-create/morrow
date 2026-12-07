from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
from pathlib import Path
from typing import Any, Iterable

import httpx

LABELS = {"relevant", "partial", "irrelevant"}
QUERY_TYPES = {"exact", "paraphrase", "irrelevant"}
DEFAULT_TOP_K = 6
DEFAULT_CORPUS_DIR = Path(__file__).parent / "data" / "corpus"
DEFAULT_QUERIES = Path(__file__).parent / "data" / "queries.jsonl"
DEFAULT_SAMPLE_CANDIDATES = Path(__file__).parent / "candidates.sample.jsonl"
DEFAULT_OUTPUT = Path("evals/judge_bench/out/candidates.jsonl")
_TOKEN_RE = re.compile(r"[가-힣]+|[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*", re.UNICODE)

# The fake embedder is deliberately small and transparent. These aliases only
# help the synthetic Korean fixture exercise paraphrase cases; they are not a
# substitute for a production embedding model.
_FAKE_ALIASES = {
    "연차": "휴가", "연가": "휴가", "휴식": "휴가", "쉬다": "휴가", "쉬고": "휴가",
    "원격": "재택", "집에서": "재택", "재택근무": "재택", "원격근무": "재택",
    "시차출퇴근": "유연근무", "출근시간": "유연근무", "탄력근무": "유연근무",
    "월급": "급여", "임금": "급여", "급여일": "급여", "지급일": "급여",
    "연장근무": "초과근무", "야근": "초과근무", "대체휴가": "보상휴가",
    "교통비": "통근지원", "통근비": "통근지원", "버스비": "통근지원",
    "건강검진": "건강검사", "검진비": "건강검사", "의료검진": "건강검사",
    "교육비": "학습지원", "강좌": "학습지원", "수강료": "학습지원",
    "복지포인트": "복지포인트", "포인트": "복지포인트",
}


def candidate_key(row: dict[str, Any]) -> str:
    return f"{row['query_id']}\u001f{row['chunk_id']}"


def load_candidates(path: str | Path) -> list[dict[str, Any]]:
    source = Path(path)
    rows: list[dict[str, Any]] = []
    with source.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{source}:{line_number}: JSONL 파싱 오류") from exc
            required = {
                "query_id", "query", "query_type", "chunk_id", "text",
                "distance", "bm25_hit", "relevance_label",
            }
            if not isinstance(row, dict) or not required.issubset(row):
                raise ValueError(f"{source}:{line_number}: 필수 후보 필드가 없습니다")
            if not isinstance(row["query_type"], str) or row["query_type"] not in QUERY_TYPES:
                raise ValueError(f"{source}:{line_number}: 알 수 없는 query_type")
            if not isinstance(row["relevance_label"], str) or row["relevance_label"] not in LABELS:
                raise ValueError(f"{source}:{line_number}: 알 수 없는 relevance_label")
            try:
                distance = float(row["distance"])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{source}:{line_number}: distance가 숫자가 아닙니다") from exc
            if not math.isfinite(distance):
                raise ValueError(f"{source}:{line_number}: distance가 유한수가 아닙니다")
            if not isinstance(row["bm25_hit"], bool):
                raise ValueError(f"{source}:{line_number}: bm25_hit는 boolean이어야 합니다")
            gold_fields = ("gold_relevant_chunk_ids", "gold_partial_chunk_ids")
            if any(field in row for field in gold_fields) and not all(field in row for field in gold_fields):
                raise ValueError(f"{source}:{line_number}: gold metadata 필드를 모두 제공해야 합니다")
            for field in gold_fields:
                if field in row:
                    values = row[field]
                    if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
                        raise ValueError(f"{source}:{line_number}: {field}는 비어 있지 않은 문자열 배열이어야 합니다")
                    if len(values) != len(set(values)):
                        raise ValueError(f"{source}:{line_number}: {field}에 중복 ID가 있습니다")
            if set(row.get("gold_relevant_chunk_ids", [])) & set(row.get("gold_partial_chunk_ids", [])):
                raise ValueError(f"{source}:{line_number}: 관련·부분 관련 gold ID가 겹칩니다")
            if all(field in row for field in gold_fields):
                if row["chunk_id"] in row["gold_relevant_chunk_ids"]:
                    expected_label = "relevant"
                elif row["chunk_id"] in row["gold_partial_chunk_ids"]:
                    expected_label = "partial"
                else:
                    expected_label = "irrelevant"
                if row["relevance_label"] != expected_label:
                    raise ValueError(f"{source}:{line_number}: 후보 relevance_label이 gold metadata와 다릅니다")
            row["distance"] = distance
            rows.append(row)
    if not rows:
        raise ValueError(f"후보가 없습니다: {source}")
    keys = [candidate_key(row) for row in rows]
    if len(keys) != len(set(keys)):
        raise ValueError("후보 파일에 query_id/chunk_id 중복이 있습니다")
    gold_by_query: dict[str, tuple[tuple[str, ...] | None, tuple[str, ...] | None]] = {}
    for row in rows:
        query_id = str(row["query_id"])
        signature = (
            tuple(row["gold_relevant_chunk_ids"]) if "gold_relevant_chunk_ids" in row else None,
            tuple(row["gold_partial_chunk_ids"]) if "gold_partial_chunk_ids" in row else None,
        )
        if query_id in gold_by_query and gold_by_query[query_id] != signature:
            raise ValueError(f"질의 {query_id}의 gold 라벨 메타데이터가 후보 간 일치하지 않습니다")
        gold_by_query[query_id] = signature
    return rows


def _read_queries(path: str | Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    with Path(path).open("r", encoding="utf-8-sig") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"질의 JSONL {line_number}행 파싱 오류") from exc
            if not isinstance(row, dict) or not all(key in row for key in ("id", "query", "query_type")):
                raise ValueError(f"질의 JSONL {line_number}행에 id/query/query_type이 필요합니다")
            query_id = str(row["id"])
            if not query_id or query_id in seen:
                raise ValueError(f"질의 ID가 비어 있거나 중복입니다: {query_id!r}")
            if not isinstance(row["query_type"], str) or row["query_type"] not in QUERY_TYPES:
                raise ValueError(f"지원하지 않는 query_type: {row['query_type']!r}")
            if not isinstance(row["query"], str) or not row["query"].strip():
                raise ValueError(f"질의가 비어 있습니다: {query_id}")
            for field in ("relevant_chunk_ids", "partial_chunk_ids"):
                values = row.get(field, [])
                if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
                    raise ValueError(f"{query_id}: {field}는 비어 있지 않은 문자열 배열이어야 합니다")
                if len(values) != len(set(values)):
                    raise ValueError(f"{query_id}: {field}에 중복 ID가 있습니다")
                row[field] = values
            relevant_ids = set(row["relevant_chunk_ids"])
            partial_ids = set(row["partial_chunk_ids"])
            if relevant_ids & partial_ids:
                raise ValueError(f"{query_id}: relevant/partial 라벨이 겹칩니다")
            if row["query_type"] in {"exact", "paraphrase"} and not relevant_ids:
                raise ValueError(f"{query_id}: {row['query_type']} 질의에는 relevant_chunk_ids가 필요합니다")
            if row["query_type"] == "irrelevant" and relevant_ids:
                raise ValueError(f"{query_id}: irrelevant 질의에 relevant_chunk_ids를 지정할 수 없습니다")
            row["id"] = query_id
            rows.append(row)
            seen.add(query_id)
    if not rows:
        raise ValueError("질의가 없습니다")
    return rows


def _split_long_text(text: str, limit: int = 1500) -> list[str]:
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    output: list[str] = []
    for paragraph in paragraphs:
        if len(paragraph) <= limit:
            output.append(paragraph)
            continue
        sentences = re.split(r"(?<=[.!?。！？])\s+|\n+", paragraph)
        current = ""
        for sentence in sentences:
            sentence = sentence.strip()
            if not sentence:
                continue
            if current and len(current) + len(sentence) + 1 > limit:
                output.append(current)
                current = ""
            if len(sentence) > limit:
                for start in range(0, len(sentence), limit):
                    piece = sentence[start:start + limit].strip()
                    if piece:
                        if current:
                            output.append(current)
                            current = ""
                        output.append(piece)
            else:
                current = f"{current} {sentence}".strip()
        if current:
            output.append(current)
    return output


def _load_corpus(corpus_dir: str | Path) -> list[dict[str, Any]]:
    root = Path(corpus_dir)
    if not root.is_dir():
        raise ValueError(f"코퍼스 디렉터리가 없습니다: {root}")
    chunks: list[dict[str, Any]] = []
    sources = sorted([*root.glob("*.txt"), *root.glob("*.pdf")], key=lambda item: item.name.casefold())
    if not sources:
        raise ValueError(f"코퍼스 디렉터리에 .txt 또는 .pdf가 없습니다: {root}")
    for source in sources:
        pages: list[tuple[int, str]] = []
        if source.suffix.casefold() == ".txt":
            pages.append((1, source.read_text(encoding="utf-8-sig")))
        else:
            try:
                from pypdf import PdfReader
            except ImportError as exc:
                raise RuntimeError("PDF 입력에는 backend 의존성 pypdf가 필요합니다") from exc
            reader = PdfReader(str(source))
            pages.extend((index + 1, page.extract_text() or "") for index, page in enumerate(reader.pages))
        ordinal = 0
        for page_number, page_text in pages:
            for text in _split_long_text(page_text):
                ordinal += 1
                chunks.append({
                    "chunk_id": f"{source.name}#chunk-{ordinal:04d}",
                    "source": source.name,
                    "page": page_number,
                    "ordinal": ordinal,
                    "text": text,
                })
    if not chunks:
        raise ValueError("코퍼스에서 텍스트를 추출하지 못했습니다")
    return chunks


def _validate_query_labels(queries: list[dict[str, Any]], chunks: list[dict[str, Any]]) -> None:
    available = {str(chunk["chunk_id"]) for chunk in chunks}
    for query in queries:
        for field in ("relevant_chunk_ids", "partial_chunk_ids"):
            missing = sorted(set(query[field]) - available)
            if missing:
                raise ValueError(f"{query['id']}: {field}에 코퍼스에 없는 chunk ID가 있습니다: {', '.join(missing)}")


def _fake_vector(text: str, dimensions: int = 256) -> list[float]:
    features: dict[int, float] = {}
    tokens = [token.casefold() for token in _TOKEN_RE.findall(text)]
    expanded = list(tokens)
    expanded.extend(_FAKE_ALIASES[token] for token in tokens if token in _FAKE_ALIASES)
    for token in expanded:
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        index = int.from_bytes(digest, "big") % dimensions
        features[index] = features.get(index, 0.0) + (1.0 if token in tokens else 0.7)
    for token in tokens:
        compact = token.replace(" ", "")
        for size in (2, 3):
            for start in range(max(0, len(compact) - size + 1)):
                gram = compact[start:start + size]
                digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest()
                index = int.from_bytes(digest, "big") % dimensions
                features[index] = features.get(index, 0.0) + 0.12
    norm = math.sqrt(sum(value * value for value in features.values())) or 1.0
    vector = [0.0] * dimensions
    for index, value in features.items():
        vector[index] = value / norm
    return vector


def _fake_vectors(texts: list[str]) -> list[list[float]]:
    return [_fake_vector(text) for text in texts]


def _remote_vectors(texts: list[str], base: str, *, transport: httpx.BaseTransport | None = None) -> list[list[float]]:
    if not base.strip():
        return _fake_vectors(texts)
    endpoint = base.rstrip("/")
    if not endpoint.endswith("/embeddings"):
        endpoint += "/embeddings"
    headers = {"Content-Type": "application/json"}
    api_key = os.getenv("EMBEDDINGS_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    model = os.getenv("EMBEDDINGS_MODEL", "bge-m3").strip() or "bge-m3"
    timeout_seconds = _bounded_timeout(os.getenv("EMBEDDINGS_QUERY_TIMEOUT", "5"), 5.0)
    vectors: list[list[float]] = []
    with httpx.Client(timeout=httpx.Timeout(timeout_seconds), transport=transport) as client:
        for start in range(0, len(texts), 64):
            batch = texts[start:start + 64]
            response = client.post(endpoint, headers=headers, json={"model": model, "input": batch})
            response.raise_for_status()
            payload = response.json()
            rows = sorted(payload.get("data", []), key=lambda row: int(row.get("index", 0)))
            if len(rows) != len(batch):
                raise ValueError("임베딩 응답 개수가 요청과 다릅니다")
            for row in rows:
                vector = [float(value) for value in row["embedding"]]
                if not vector or any(not math.isfinite(value) for value in vector):
                    raise ValueError("임베딩 벡터가 비어 있거나 유효하지 않습니다")
                vectors.append(vector)
    if len({len(vector) for vector in vectors}) != 1:
        raise ValueError("임베딩 벡터 차원이 서로 다릅니다")
    return vectors


def _bounded_timeout(value: str, fallback: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = fallback
    return min(60.0, max(0.1, parsed))


def _euclidean(left: list[float], right: list[float]) -> float:
    if len(left) != len(right):
        raise ValueError("질의와 청크 임베딩 차원이 다릅니다")
    return math.sqrt(sum((a - b) ** 2 for a, b in zip(left, right)))


def _fts_query(query: str) -> str:
    tokens = list(dict.fromkeys(_TOKEN_RE.findall(query)))[:64]
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def _bm25_ranks(conn: sqlite3.Connection, query: str) -> dict[str, int]:
    match = _fts_query(query)
    if not match:
        return {}
    try:
        rows = conn.execute(
            "SELECT chunk_id FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY bm25(chunks_fts)",
            (match,),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {str(row[0]): rank for rank, row in enumerate(rows, 1)}


def build_candidates(
    *, corpus_dir: str | Path, queries_path: str | Path, output_path: str | Path,
    top_k: int = DEFAULT_TOP_K, transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    chunks = _load_corpus(corpus_dir)
    queries = _read_queries(queries_path)
    _validate_query_labels(queries, chunks)
    if top_k < 1 or top_k > 100:
        raise ValueError("top-k는 1~100 범위여야 합니다")
    embedding_base = os.getenv("EMBEDDINGS_API_BASE", "").strip()
    distance_kind = "embedding_server" if embedding_base else "synthetic"
    texts = [item["text"] for item in chunks] + [str(row["query"]) for row in queries]
    vectors = _remote_vectors(texts, embedding_base, transport=transport)
    chunk_vectors = vectors[:len(chunks)]
    query_vectors = vectors[len(chunks):]

    with tempfile.TemporaryDirectory(prefix="judge-bench-") as temporary:
        db_path = Path(temporary) / "candidates.sqlite"
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("CREATE TABLE chunks (chunk_id TEXT PRIMARY KEY, text TEXT NOT NULL)")
            conn.execute("CREATE VIRTUAL TABLE chunks_fts USING fts5(chunk_id UNINDEXED, text, tokenize='unicode61')")
            conn.executemany(
                "INSERT INTO chunks(chunk_id, text) VALUES(?, ?)",
                [(item["chunk_id"], item["text"]) for item in chunks],
            )
            conn.executemany(
                "INSERT INTO chunks_fts(chunk_id, text) VALUES(?, ?)",
                [(item["chunk_id"], item["text"]) for item in chunks],
            )
            conn.commit()
            chunk_by_id = {item["chunk_id"]: item for item in chunks}
            output_rows: list[dict[str, Any]] = []
            for query_index, query in enumerate(queries):
                query_id = str(query["id"])
                query_text = str(query["query"]).strip()
                distances = {
                    item["chunk_id"]: _euclidean(query_vectors[query_index], chunk_vectors[index])
                    for index, item in enumerate(chunks)
                }
                distance_order = sorted(distances, key=lambda key: (distances[key], key))
                distance_ranks = {chunk_id: rank for rank, chunk_id in enumerate(distance_order, 1)}
                bm25_ranks = _bm25_ranks(conn, query_text)
                fused = {
                    item["chunk_id"]: (1.0 / (60 + distance_ranks[item["chunk_id"]]))
                    + (1.0 / (60 + bm25_ranks[item["chunk_id"]]) if item["chunk_id"] in bm25_ranks else 0.0)
                    for item in chunks
                }
                ranked = sorted(
                    fused,
                    key=lambda chunk_id: (
                        -fused[chunk_id], distances[chunk_id],
                        bm25_ranks.get(chunk_id, 10**9), chunk_id,
                    ),
                )[:top_k]
                relevant_ids = set(map(str, query.get("relevant_chunk_ids", [])))
                partial_ids = set(map(str, query.get("partial_chunk_ids", [])))
                for rank, chunk_id in enumerate(ranked, 1):
                    chunk = chunk_by_id[chunk_id]
                    label = "relevant" if chunk_id in relevant_ids else (
                        "partial" if chunk_id in partial_ids else "irrelevant"
                    )
                    output_rows.append({
                        "query_id": query_id,
                        "query": query_text,
                        "query_type": str(query["query_type"]),
                        "chunk_id": chunk_id,
                        "source": chunk["source"],
                        "page": chunk["page"],
                        "candidate_order": rank,
                        "text": chunk["text"],
                        "distance": round(float(distances[chunk_id]), 6),
                        "distance_kind": distance_kind,
                        "bm25_hit": chunk_id in bm25_ranks,
                        "bm25_rank": bm25_ranks.get(chunk_id),
                        "gold_relevant_chunk_ids": sorted(relevant_ids),
                        "gold_partial_chunk_ids": sorted(partial_ids),
                        "relevance_label": label,
                    })
        finally:
            conn.close()

    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", encoding="utf-8", newline="\n") as handle:
        for row in output_rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    return {
        "output": str(destination),
        "query_count": len(queries),
        "chunk_count": len(chunks),
        "candidate_count": len(output_rows),
        "top_k": top_k,
        "distance_kind": distance_kind,
        "temporary_database": True,
    }


def write_json(path: str | Path, payload: dict[str, Any]) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_json(path: str | Path) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("JSON 최상위 값은 객체여야 합니다")
    return payload
