from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.database import get_db
from app.routers import chat as chat_routes
from app.services import embeddings, rag
from app.shared import ChatInput
from app.tools.base import ToolContext
from app.tools.builtin import build_registry


def make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "rag.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.delenv("EMBEDDINGS_API_BASE", raising=False)
    monkeypatch.delenv("EMBEDDINGS_API_KEY", raising=False)
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


@pytest.fixture(autouse=True)
def reset_embedding_circuit_breaker(monkeypatch):
    monkeypatch.setattr(embeddings, "_breaker", embeddings._CircuitBreaker())


def signup(client: TestClient, email: str) -> tuple[dict[str, str], str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['token']}"}
    user = client.get("/api/me", headers=headers)
    assert user.status_code == 200, user.text
    return headers, str(user.json()["id"])


def insert_document(user_id: str, document_id: str, text: str, pages: list[dict] | None = None) -> Path:
    path = config.UPLOAD_DIR / f"{document_id}.txt"
    path.write_text(text, encoding="utf-8")
    with get_db() as conn:
        conn.execute(
            "INSERT INTO documents(id,user_id,file_name,mime_type,size_bytes,stored_path,extracted_text,pages_json,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (document_id, user_id, f"{document_id}.txt", "text/plain", len(text.encode()), str(path), text,
             json.dumps(pages or [], ensure_ascii=False), "2026-12-07T00:00:00+00:00"),
        )
    return path


def test_answer_after_14000_characters_is_searchable_in_chat_and_document_tools(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client, "long-doc@example.com")
    phrase = "초장문고유정답"
    body = ("일반자료내용 ") * 2200 + f"\n\n최종 결론: {phrase}"
    assert len(body) > 14_000

    uploaded = client.post(
        "/api/documents/upload", headers=headers,
        files={"file": ("long.txt", body.encode(), "text/plain")},
    )
    assert uploaded.status_code == 200, uploaded.text
    document_id = uploaded.json()["id"]
    indexed = client.get("/api/documents", headers=headers).json()[0]
    assert indexed["index_status"] == "ready"
    assert indexed["extracted_chars"] > 14_000

    context = chat_routes.prepare_chat(
        ChatInput(content=f"결론은 무엇인가요? {phrase}", document_ids=[document_id]),
        {"id": user_id, "memory_enabled": False},
        legacy_search=True,
    )
    assert any(phrase in item["content"] for item in context["document_items"])
    assert any(source.get("document_id") == document_id and phrase in source.get("snippet", "") for source in context["sources"])

    tool_ctx = ToolContext(user_id=user_id)
    found = build_registry().get("search_documents").run(tool_ctx, {"query": phrase})
    assert found.ok and phrase in json.dumps(found.content, ensure_ascii=False)
    assert found.content[0]["index"] == 1 and found.sources[0]["page"] == 1
    matches = build_registry().get("read_document").run(tool_ctx, {"document_id": document_id, "query": phrase})
    assert matches.ok and phrase in json.dumps(matches.content, ensure_ascii=False)
    assert matches.content["matches"][0]["index"] == 1
    preview = build_registry().get("read_document").run(tool_ctx, {"document_id": document_id})
    assert preview.ok and "preview" in preview.content and phrase not in preview.content["preview"]


def test_search_api_and_document_tools_are_isolated_by_user(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    owner_headers, owner_id = signup(client, "rag-owner@example.com")
    private_headers, private_id = signup(client, "rag-private@example.com")
    secret = "다른계정비공개고유어"
    document_id = "private-document"
    insert_document(private_id, document_id, f"비공개 본문 {secret}")
    assert rag.index_document(document_id, private_id)["index_status"] == "ready"

    own_search = client.post("/api/search/documents", headers=owner_headers, json={"query": secret})
    assert own_search.status_code == 200 and own_search.json()["results"] == []
    restricted_search = client.post(
        "/api/search/documents", headers=owner_headers,
        json={"query": secret, "document_ids": [document_id]},
    )
    assert restricted_search.status_code == 404
    chunks = client.get(f"/api/documents/{document_id}/chunks", headers=owner_headers)
    assert chunks.status_code == 404
    result = build_registry().get("search_documents").run(ToolContext(owner_id), {"query": secret})
    assert result.ok and secret not in json.dumps(result.content, ensure_ascii=False)
    private_result = build_registry().get("read_document").run(ToolContext(owner_id), {"document_id": document_id})
    assert not private_result.ok and secret not in json.dumps(private_result.content, ensure_ascii=False)


def test_pdf_page_is_preserved_in_search_api_and_chat_source(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client, "pdf-rag@example.com")
    page_one = "첫 페이지 내용 " * 700
    phrase = "7페이지고유결론"
    page_seven = ("일곱 번째 페이지 본문 " * 650) + f"\n결론 {phrase}"
    document_id = "paged-pdf"
    insert_document(
        user_id, document_id, page_one + "\n" + page_seven,
        [{"page": 1, "text": page_one}, {"page": 7, "text": page_seven}],
    )
    assert rag.index_document(document_id, user_id)["index_status"] == "ready"

    response = client.post("/api/search/documents", headers=headers, json={"query": phrase})
    assert response.status_code == 200, response.text
    assert response.json()["results"][0]["page"] == 7
    assert response.json()["sources"][0]["page"] == 7

    context = chat_routes.prepare_chat(
        ChatInput(content=phrase, document_ids=[document_id]),
        {"id": user_id, "memory_enabled": False},
        legacy_search=True,
    )
    cited = next(source for source in context["sources"] if source.get("document_id") == document_id)
    assert cited["page"] == 7 and phrase in cited["snippet"]


def test_upload_succeeds_when_indexing_fails_and_reindex_recovers(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, _ = signup(client, "retry-rag@example.com")
    original_chunk_document = rag.chunk_document

    def fail_chunking(*args, **kwargs):
        raise RuntimeError("simulated indexing failure")

    monkeypatch.setattr(rag, "chunk_document", fail_chunking)
    phrase = "재색인으로복구"
    uploaded = client.post(
        "/api/documents/upload", headers=headers,
        files={"file": ("retry.txt", f"재시도할 문서 {phrase}".encode(), "text/plain")},
    )
    assert uploaded.status_code == 200, uploaded.text
    document_id = uploaded.json()["id"]
    assert client.get("/api/documents", headers=headers).json()[0]["index_status"] == "failed"

    monkeypatch.setattr(rag, "chunk_document", original_chunk_document)
    reindexed = client.post(f"/api/documents/{document_id}/reindex", headers=headers)
    assert reindexed.status_code == 200, reindexed.text
    assert reindexed.json()["index_status"] == "ready"
    assert client.post("/api/search/documents", headers=headers, json={"query": phrase}).json()["results"]
    chunks = client.get(f"/api/documents/{document_id}/chunks", headers=headers).json()["chunks"]
    assert len(chunks) == 1


def test_document_delete_cleans_chunks_and_fts_rows(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client, "delete-rag@example.com")
    phrase = "삭제후잔존하면안됨"
    document_id = "deletable"
    path = insert_document(user_id, document_id, f"삭제 테스트 문서 {phrase}")
    assert rag.index_document(document_id, user_id)["index_status"] == "ready"
    assert client.post("/api/search/documents", headers=headers, json={"query": phrase}).json()["results"]

    deleted = client.delete(f"/api/documents/{document_id}", headers=headers)
    assert deleted.status_code == 200, deleted.text
    assert not path.exists()
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM document_chunks WHERE document_id=?", (document_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH ?", (phrase,)).fetchone()[0] == 0
    assert client.post("/api/search/documents", headers=headers, json={"query": phrase}).json()["results"] == []


def test_fts_indexing_and_search_survive_embedding_provider_errors(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, _ = signup(client, "fts-fallback@example.com")
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "http://unavailable-embeddings.test/v1")

    def provider_error(url, *, headers, json, timeout):
        return httpx.Response(503, request=httpx.Request("POST", url))

    monkeypatch.setattr(embeddings.httpx, "post", provider_error)
    phrase = "임베딩서버오류폴백"
    uploaded = client.post(
        "/api/documents/upload", headers=headers,
        files={"file": ("fallback.txt", f"FTS 폴백 문서 {phrase}".encode(), "text/plain")},
    )
    assert uploaded.status_code == 200, uploaded.text
    document_id = uploaded.json()["id"]
    row = client.get("/api/documents", headers=headers).json()[0]
    assert row["index_status"] == "ready"
    result = client.post("/api/search/documents", headers=headers, json={"query": phrase})
    assert result.status_code == 200 and phrase in result.text
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM document_chunks WHERE document_id=?", (document_id,)).fetchone()[0] == 1


def test_chunking_keeps_pdf_pages_and_uses_configured_overlap():
    pages = [{"page": 2, "text": "앞쪽 " * 30}, {"page": 9, "text": "뒤쪽 " * 30}]
    chunks = rag.chunk_document("", pages, chunk_tokens=10, overlap=3)
    assert chunks and {item["page"] for item in chunks} == {2, 9}
    assert all(0 < item["token_count"] <= 10 for item in chunks)
    first_page = [item for item in chunks if item["page"] == 2]
    assert len(first_page) > 1
    assert set(first_page[0]["text"].split()) & set(first_page[1]["text"].split())


def test_openai_compatible_embedding_client_validates_response(monkeypatch):
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "http://fake-embeddings.test/v1/")
    monkeypatch.setenv("EMBEDDINGS_API_KEY", "test-only-key")
    monkeypatch.setattr(config, "embeddings_dim", lambda: 3)
    requests = []

    def fake_post(url, *, headers, json, timeout):
        requests.append((url, headers, json, timeout))
        request = httpx.Request("POST", url)
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}]}, request=request)

    monkeypatch.setattr(embeddings.httpx, "post", fake_post)
    assert embeddings.embed_texts(["한국어 문서"]) == [[0.1, 0.2, 0.3]]
    assert requests[0][0] == "http://fake-embeddings.test/v1/embeddings"
    assert requests[0][1]["Authorization"] == "Bearer test-only-key"
    assert requests[0][2]["model"] == "bge-m3"

    monkeypatch.setattr(
        embeddings.httpx, "post",
        lambda *args, **kwargs: httpx.Response(
            200, json={"data": [{"index": 0, "embedding": [1.0, 2.0]}]},
            request=httpx.Request("POST", args[0]),
        ),
    )
    assert embeddings.embed_texts(["잘못된 차원"]) is None


def test_optional_sqlite_vec_hybrid_search_and_delete(tmp_path, monkeypatch):
    try:
        import sqlite_vec  # noqa: F401
    except ImportError:
        if os.getenv("REQUIRE_SQLITE_VEC") == "1":
            pytest.fail("REQUIRE_SQLITE_VEC=1 but sqlite-vec could not be imported")
        pytest.skip("sqlite-vec is optional outside strict CI")
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client, "vector-rag@example.com")
    monkeypatch.setattr(config, "embeddings_dim", lambda: 3)
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "http://fixed-vector-embeddings.test/v1")
    requests = []

    def fake_embedding_server(url, *, headers, json, timeout):
        requests.append(json)
        data = [{"index": index, "embedding": [1.0, 0.0, 0.0]} for index, _ in enumerate(json["input"])]
        return httpx.Response(200, json={"data": data}, request=httpx.Request("POST", url))

    monkeypatch.setattr(embeddings.httpx, "post", fake_embedding_server)
    phrase = "벡터검색회귀"
    document_id = "vector-document"
    path = insert_document(user_id, document_id, f"벡터 검색 테스트 {phrase}")

    indexed = rag.index_document(document_id, user_id)
    assert indexed["index_status"] == "ready" and indexed["vector_indexed"] is True
    hits = rag.search_documents(phrase, user_id)
    assert hits and hits[0]["document_id"] == document_id
    assert phrase in hits[0]["snippet"]
    assert len(requests) >= 2

    with get_db() as conn:
        assert rag._load_vector_store(conn)
        assert conn.execute("SELECT COUNT(*) FROM document_chunk_vectors").fetchone()[0] > 0
    deleted = client.delete(f"/api/documents/{document_id}", headers=headers)
    assert deleted.status_code == 200, deleted.text
    with get_db() as conn:
        assert rag._load_vector_store(conn)
        assert conn.execute("SELECT COUNT(*) FROM document_chunks").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM document_chunk_vectors").fetchone()[0] == 0
    assert not path.exists()

    account_doc = "account-vector-document"
    account_path = insert_document(user_id, account_doc, "계정 삭제 벡터 정리")
    assert rag.index_document(account_doc, user_id)["vector_indexed"] is True
    deleted_account = client.delete("/api/account", headers=headers)
    assert deleted_account.status_code == 200, deleted_account.text
    assert not account_path.exists()
    with get_db() as conn:
        assert rag._load_vector_store(conn)
        assert conn.execute("SELECT COUNT(*) FROM document_chunk_vectors").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM document_chunks").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0] == 0
