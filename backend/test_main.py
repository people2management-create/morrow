import json
from fastapi.testclient import TestClient

import main as api
from app import config
from app.routers import calendar as calendar_routes
from app.routers import chat as chat_routes
from app.routers import system as system_routes


def make_client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def signup(client, email="test@example.com"):
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    token = response.json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_auth_required_and_conversations_are_user_scoped(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    assert client.get("/api/conversations").status_code == 401
    owner_headers = signup(client)
    other_headers = signup(client, "other@example.com")
    conversation = client.post("/api/conversations", headers=owner_headers).json()
    assert client.get("/api/conversations", headers=owner_headers).json()[0]["id"] == conversation["id"]
    assert client.get(f"/api/conversations/{conversation['id']}/messages", headers=other_headers).status_code == 404


def test_calendar_requires_connection_and_explicit_approval_is_idempotent(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    event = {
        "title": "치과",
        "starts_at": "2026-12-08T15:00:00+09:00",
        "ends_at": "2026-12-08T16:00:00+09:00",
        "notes": "정기 검진",
        "idempotency_key": "fixture-calendar-1",
    }
    assert client.post("/api/calendar/proposals", headers=headers, json=event).status_code == 403
    assert client.post("/api/integrations/demo-calendar/connect", headers=headers).status_code == 200
    proposal = client.post("/api/calendar/proposals", headers=headers, json=event)
    assert proposal.status_code == 200
    approval_id = proposal.json()["id"]
    assert proposal.json()["status"] == "pending"
    assert client.get("/api/calendar/events", headers=headers).json() == []
    approved = client.post(f"/api/approvals/{approval_id}/approve", headers=headers)
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"
    replay = client.post(f"/api/approvals/{approval_id}/approve", headers=headers)
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True
    events = client.get("/api/calendar/events", headers=headers).json()
    assert len(events) == 1
    assert events[0]["title"] == "치과"


def test_memories_can_be_reviewed_edited_deleted_and_disabled(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    created = client.post("/api/memories", headers=headers, json={"content": "답변은 한국어로"}).json()
    assert client.get("/api/memories", headers=headers).json()[0]["content"] == "답변은 한국어로"
    changed = client.put(f"/api/memories/{created['id']}", headers=headers, json={"content": "짧은 한국어 답변 선호"})
    assert changed.json()["content"] == "짧은 한국어 답변 선호"
    prefs = client.patch("/api/me/preferences", headers=headers, json={"memory_enabled": False})
    assert prefs.json()["memory_enabled"] is False
    assert client.delete(f"/api/memories/{created['id']}", headers=headers).json()["status"] == "deleted"
    assert client.get("/api/memories", headers=headers).json() == []


def test_text_document_upload_and_delete(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    uploaded = client.post(
        "/api/documents/upload",
        headers=headers,
        files={"file": ("brief.txt", b"MVP document content", "text/plain")},
    )
    assert uploaded.status_code == 200
    doc_id = uploaded.json()["id"]
    assert uploaded.json()["extracted_chars"] > 0
    assert client.get("/api/documents", headers=headers).json()[0]["file_name"] == "brief.txt"
    assert client.delete(f"/api/documents/{doc_id}", headers=headers).json()["status"] == "deleted"
    assert client.get("/api/documents", headers=headers).json() == []


def test_chat_persists_turn_and_carries_web_sources(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(
        chat_routes,
        "search_web",
        lambda query: [{"title": "검증용 출처", "url": "https://example.org/source", "snippet": "검색 결과 요약"}],
    )
    response = client.post(
        "/api/chat/send",
        headers=headers,
        json={"content": "최신 자료를 출처와 함께 검색해줘"},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["message"]["sources"][0]["url"] == "https://example.org/source"
    messages = client.get(f"/api/conversations/{result['conversation_id']}/messages", headers=headers).json()
    assert [item["role"] for item in messages] == ["user", "assistant"]
    assert messages[1]["sources"][0]["title"] == "검증용 출처"


def test_google_oauth_setup_is_required_and_start_only_builds_consent_url(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from urllib.parse import parse_qs, urlparse

    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REDIRECT_URI", "GOOGLE_TOKEN_ENCRYPTION_KEY"):
        monkeypatch.delenv(name, raising=False)
    missing = client.post("/api/integrations/google-calendar/connect", headers=headers)
    assert missing.status_code == 503
    assert "GOOGLE_CLIENT_ID" in missing.json()["detail"]

    monkeypatch.setenv("GOOGLE_CLIENT_ID", "client-id-for-test")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "client-secret-for-test")
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", "https://example.test/api/integrations/google-calendar/callback")
    monkeypatch.setenv("GOOGLE_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    started = client.post("/api/integrations/google-calendar/connect", headers=headers)
    assert started.status_code == 200
    parsed = urlparse(started.json()["authorization_url"])
    params = parse_qs(parsed.query)
    assert parsed.netloc == "accounts.google.com"
    assert params["scope"] == ["https://www.googleapis.com/auth/calendar.events.owned"]
    assert params["code_challenge_method"] == ["S256"]
    assert params["prompt"] == ["consent"]
    assert params["client_id"] == ["client-id-for-test"]
    assert "client-secret-for-test" not in started.json()["authorization_url"]
    with api.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM google_oauth_states").fetchone()[0] == 1


def test_code_generation_uses_model_and_never_executes_code(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    received = {}

    def fake_model(messages, image_paths=None):
        received["messages"] = messages
        return '```python\nprint("hello")\n```'

    monkeypatch.setattr(system_routes, "call_model", fake_model)
    response = client.post("/api/code/generate", headers=headers, json={"language": "python", "prompt": "간단한 인사 출력"})
    assert response.status_code == 200
    assert "숙련된 Python 개발 도우미" in received["messages"][0]["content"]
    assert response.json()["execution_enabled"] is False
    assert "print(\"hello\")" in response.json()["answer"]


def test_image_generation_without_key_does_not_call_provider(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.delenv("IMAGE_API_KEY", raising=False)

    def unexpected_call(*args, **kwargs):
        raise AssertionError("provider must not be called without an image API key")

    monkeypatch.setattr(api.httpx, "post", unexpected_call)
    response = client.post("/api/images/generate", headers=headers, json={"prompt": "a small blue bird"})
    assert response.status_code == 503
    assert "IMAGE_API_KEY" in response.json()["detail"]


def test_google_event_creation_requires_explicit_approval_and_is_idempotent(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    token = headers["Authorization"].split(" ", 1)[1]
    token_hash = api.hashlib.sha256(token.encode()).hexdigest()
    with api.get_db() as conn:
        user_id = conn.execute("SELECT user_id FROM sessions WHERE token_hash=?", (token_hash,)).fetchone()[0]
        conn.execute("INSERT INTO google_tokens(user_id,token_blob,expires_at,updated_at) VALUES(?,?,?,?)", (user_id, "encrypted-test-fixture", "2035-01-01T00:00:00+00:00", api.iso_now()))

    created_requests = []

    def fake_google_request(user_id, method, path, *, params=None, body=None):
        created_requests.append((method, path, body))
        return api.httpx.Response(201, json={"id": body["id"]})

    monkeypatch.setattr(calendar_routes, "google_calendar_request", fake_google_request)
    proposal = client.post("/api/calendar/proposals", headers=headers, json={
        "provider": "google-calendar", "title": "테스트 일정", "starts_at": "2035-01-02T10:00:00+09:00",
        "ends_at": "2035-01-02T11:00:00+09:00", "notes": "테스트", "idempotency_key": "google-test-1",
    })
    assert proposal.status_code == 200
    approval_id = proposal.json()["id"]
    assert proposal.json()["payload"]["destination"] == "Google Calendar 기본 캘린더"
    assert created_requests == []
    approved = client.post(f"/api/approvals/{approval_id}/approve", headers=headers)
    assert approved.status_code == 200
    assert len(created_requests) == 1
    assert created_requests[0][0:2] == ("POST", "calendars/primary/events")
    replay = client.post(f"/api/approvals/{approval_id}/approve", headers=headers)
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True
    assert len(created_requests) == 1


def test_google_oauth_callback_encrypts_tokens_without_real_google_access(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from urllib.parse import parse_qs, urlparse

    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "client-id-for-test")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "client-secret-for-test")
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", "https://example.test/api/integrations/google-calendar/callback")
    monkeypatch.setenv("GOOGLE_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("FRONTEND_URL", "https://app.example.test/")
    authorization = client.post("/api/integrations/google-calendar/connect", headers=headers).json()["authorization_url"]
    state = parse_qs(urlparse(authorization).query)["state"][0]

    def fake_token_exchange(url, *, data, timeout):
        assert url == "https://oauth2.googleapis.com/token"
        assert data["code"] == "stub-code"
        assert data["code_verifier"]
        return api.httpx.Response(200, json={"access_token": "fake-access", "refresh_token": "fake-refresh", "expires_in": 3600}, request=api.httpx.Request("POST", url))

    monkeypatch.setattr(api.httpx, "post", fake_token_exchange)
    callback = client.get("/api/integrations/google-calendar/callback", params={"code": "stub-code", "state": state}, follow_redirects=False)
    assert callback.status_code == 303
    assert "google_calendar=connected" in callback.headers["location"]
    integration = client.get("/api/integrations", headers=headers).json()[0]
    assert integration["provider"] == "google-calendar"
    assert integration["connected"] is True
    with api.get_db() as conn:
        row = conn.execute("SELECT token_blob FROM google_tokens").fetchone()
    assert "fake-access" not in row["token_blob"]
    decrypted = api.decrypt_google_tokens(row["token_blob"])
    assert decrypted == {"access_token": "fake-access", "refresh_token": "fake-refresh", "expires_in": 3600}


def test_image_generation_saves_mocked_result_and_scopes_file_access(tmp_path, monkeypatch):
    import base64

    client = make_client(tmp_path, monkeypatch)
    owner_headers = signup(client)
    other_headers = signup(client, "second@example.com")
    monkeypatch.setenv("IMAGE_API_KEY", "mock-image-key")
    mock_png = b"\x89PNG\r\n\x1a\nmock-png-payload"

    def fake_image_provider(url, *, headers, json, timeout):
        assert url.endswith("/images/generations")
        assert json["n"] == 1
        return api.httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(mock_png).decode()}]}, request=api.httpx.Request("POST", url))

    monkeypatch.setattr(api.httpx, "post", fake_image_provider)
    generated = client.post("/api/images/generate", headers=owner_headers, json={"prompt": "tiny sample"})
    assert generated.status_code == 200
    image_id = generated.json()["id"]
    assert client.get(f"/api/images/{image_id}/file", headers=owner_headers).content == mock_png
    assert client.get(f"/api/images/{image_id}/file", headers=other_headers).status_code == 404
    assert client.get("/api/images", headers=owner_headers).json()[0]["id"] == image_id


def test_generated_image_deletion_requires_confirmation_and_is_user_scoped(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    owner_headers = signup(client)
    other_headers = signup(client, "other-image-owner@example.com")
    image_id = "owned-image"
    image_path = config.GENERATED_DIR / f"{image_id}.png"
    image_path.write_bytes(b"temporary-test-image")
    with api.get_db() as conn:
        owner_token = owner_headers["Authorization"].split(" ", 1)[1]
        owner_id = conn.execute("SELECT user_id FROM sessions WHERE token_hash=?", (api.hashlib.sha256(owner_token.encode()).hexdigest(),)).fetchone()[0]
        conn.execute("INSERT INTO generated_images(id,user_id,prompt,stored_path,created_at) VALUES(?,?,?,?,?)", (image_id, owner_id, "temporary test image", str(image_path), api.iso_now()))

    unconfirmed = client.delete(f"/api/images/{image_id}", headers=owner_headers)
    assert unconfirmed.status_code == 400
    assert image_path.is_file()
    forbidden = client.delete(f"/api/images/{image_id}?confirm=true", headers=other_headers)
    assert forbidden.status_code == 404
    assert image_path.is_file()

    deleted = client.delete(f"/api/images/{image_id}?confirm=true", headers=owner_headers)
    assert deleted.status_code == 200 and deleted.json() == {"status": "deleted"}
    assert not image_path.exists()
    with api.get_db() as conn:
        assert conn.execute("SELECT 1 FROM generated_images WHERE id=?", (image_id,)).fetchone() is None
    assert any(item["action"] == "image.deleted" for item in client.get("/api/audit", headers=owner_headers).json())


def test_generated_image_deletion_rejects_paths_outside_generated_directory(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    image_id = "outside-image"
    outside_path = tmp_path / "outside.png"
    outside_path.write_bytes(b"temporary-outside-test-image")
    token = headers["Authorization"].split(" ", 1)[1]
    with api.get_db() as conn:
        user_id = conn.execute("SELECT user_id FROM sessions WHERE token_hash=?", (api.hashlib.sha256(token.encode()).hexdigest(),)).fetchone()[0]
        conn.execute("INSERT INTO generated_images(id,user_id,prompt,stored_path,created_at) VALUES(?,?,?,?,?)", (image_id, user_id, "temporary test image", str(outside_path), api.iso_now()))

    response = client.delete(f"/api/images/{image_id}?confirm=true", headers=headers)
    assert response.status_code == 409
    assert outside_path.is_file()
    with api.get_db() as conn:
        assert conn.execute("SELECT 1 FROM generated_images WHERE id=?", (image_id,)).fetchone() is not None


def test_orchestrator_delegates_to_specialist_mocks_without_external_calls(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)

    def forbidden_call(*args, **kwargs):
        raise AssertionError("orchestration must not call external providers")

    monkeypatch.setattr(api.httpx, "post", forbidden_call)
    monkeypatch.setattr(calendar_routes, "google_calendar_request", forbidden_call)
    response = client.post("/api/orchestrator/run", headers=headers, json={
        "prompt": "다음 주 회의 일정을 잡고, Python 스크립트 코드와 홍보 이미지 컨셉도 준비해줘.",
    })

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["mode"] == "mock"
    assert result["delegation"] == "parallel"
    assert result["side_effects"] is False
    assert [agent["id"] for agent in result["agents"]] == ["calendar", "code", "image"]
    assert result["agents"][0]["requires_approval"] is True
    assert result["agents"][1]["execution_enabled"] is False
    assert result["agents"][2]["generation_requested"] is False

    audit_items = client.get("/api/audit", headers=headers).json()
    orchestration_audit = next(item for item in audit_items if item["action"] == "orchestrator.completed")
    assert orchestration_audit["details"]["side_effects"] is False


def test_orchestrator_requires_auth_and_rejects_unknown_agents(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    assert client.post("/api/orchestrator/run", json={"prompt": "코드 작업"}).status_code == 401
    headers = signup(client)
    invalid = client.post("/api/orchestrator/run", headers=headers, json={
        "prompt": "코드 작업", "agent_ids": ["calendar", "unknown"],
    })
    assert invalid.status_code == 422
    assert "unknown" in invalid.json()["detail"]


def test_model_call_supports_keyless_local_openai_compatible_server(monkeypatch):
    captured = {}

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update(url=url, headers=headers, model=json["model"], timeout=timeout)
        return FakeResponse()

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_BASE", "http://127.0.0.1:8181/v1")
    monkeypatch.setenv("OPENAI_MODEL", "local-model")
    monkeypatch.setenv("OPENAI_TIMEOUT", "180")
    monkeypatch.setattr(api.httpx, "post", fake_post)
    assert api.model_configured()
    assert api.call_model([{"role": "user", "content": "hi"}]) == "ok"
    assert captured["url"] == "http://127.0.0.1:8181/v1/chat/completions"
    assert "Authorization" not in captured["headers"]
    assert captured["model"] == "local-model"
    assert captured["timeout"] == 180.0


def test_model_call_without_any_configuration_is_disabled(monkeypatch):
    for name in ("OPENAI_API_KEY", "OPENAI_API_BASE", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    assert not api.model_configured()
    assert api.call_model([{"role": "user", "content": "hi"}]) is None


def test_extract_query_strips_korean_web_search_prefix():
    assert api.extract_query("웹에서 검색해줘: 서울 인구") == "서울 인구"
    assert api.extract_query("검색해줘: python") == "python"


# ---- pluggable search ----
import search_providers as sp


def test_merge_results_interleaves_and_dedupes_by_url():
    a = [{"title": "a1", "url": "https://www.example.com/x/", "snippet": ""}, {"title": "a2", "url": "https://a.test/2", "snippet": ""}]
    b = [{"title": "b1", "url": "https://example.com/x", "snippet": ""}, {"title": "b2", "url": "https://b.test/2", "snippet": ""}]
    merged = sp.merge_results([a, b], 10)
    assert [r["title"] for r in merged] == ["a1", "a2", "b2"]
    assert len(sp.merge_results([a, b], 2)) == 2
    encoded = [{"title": "e", "url": "https://namu.wiki/w/%EC%84%9C%EC%9A%B8", "snippet": ""}]
    decoded = [{"title": "d", "url": "https://namu.wiki/w/서울", "snippet": ""}]
    assert len(sp.merge_results([encoded, decoded], 10)) == 1


def test_search_combines_providers_and_survives_one_failing(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "searxng,duckduckgo")
    monkeypatch.setitem(sp.PROVIDERS, "searxng", lambda q, n, t: [{"title": "S", "url": "https://s.test/1", "snippet": q}])

    def broken(q, n, t):
        raise RuntimeError("boom")

    monkeypatch.setitem(sp.PROVIDERS, "duckduckgo", broken)
    assert [r["title"] for r in sp.search("서울 인구")] == ["S"]
    monkeypatch.setitem(sp.PROVIDERS, "duckduckgo", lambda q, n, t: [{"title": "D", "url": "https://d.test/1", "snippet": ""}])
    assert [r["title"] for r in sp.search("서울 인구")] == ["S", "D"]


def test_search_falls_back_to_instant_answer_when_everything_is_empty(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "searxng,duckduckgo")
    monkeypatch.setitem(sp.PROVIDERS, "searxng", lambda q, n, t: [])
    monkeypatch.setitem(sp.PROVIDERS, "duckduckgo", lambda q, n, t: [])
    monkeypatch.setattr(sp, "_instant", lambda q, n, t: [{"title": "I", "url": "https://i.test/1", "snippet": ""}])
    assert [r["title"] for r in sp.search("x")] == ["I"]


def test_searxng_provider_uses_json_api(monkeypatch):
    seen = {}

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"results": [{"title": " 서울  인구 ", "url": "https://kosis.kr/a", "content": "9,579,177명"}, {"title": "bad", "url": "javascript:alert(1)"}]}

    def fake_get(url, params=None, timeout=None, headers=None):
        seen.update(url=url, params=params)
        return FakeResponse()

    monkeypatch.setenv("SEARXNG_URL", "http://127.0.0.1:10020/")
    monkeypatch.setattr(sp.httpx, "get", fake_get)
    results = sp._searxng("서울 인구", 6, 5)
    assert seen["url"] == "http://127.0.0.1:10020/search" and seen["params"]["format"] == "json"
    assert results == [{"title": "서울 인구", "url": "https://kosis.kr/a", "snippet": "9,579,177명"}]


def test_selected_providers_default_and_aliases(monkeypatch):
    monkeypatch.delenv("SEARCH_PROVIDER", raising=False)
    assert sp.selected_providers() == ["searxng", "duckduckgo"]
    monkeypatch.setenv("SEARCH_PROVIDER", "ddgs, brave,nope,duckduckgo")
    assert sp.selected_providers() == ["duckduckgo", "brave"]


# ---- streaming ----
def parse_sse(text):
    events = []
    for block in text.strip().split("\n\n"):
        lines = block.split("\n")
        events.append((lines[0].removeprefix("event: "), json.loads(lines[1].removeprefix("data: "))))
    return events


def test_stream_model_parses_openai_sse_chunks(monkeypatch):
    class FakeStream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            pass

        def iter_lines(self):
            yield 'data: {"choices":[{"delta":{"role":"assistant"}}]}'
            yield 'data: {"choices":[{"delta":{"reasoning_content":"hmm"}}]}'
            yield 'data: {"choices":[{"delta":{"content":"안녕"}}]}'
            yield ""
            yield 'data: {"choices":[{"delta":{"content":"하세요"}}]}'
            yield "data: [DONE]"
            yield 'data: {"choices":[{"delta":{"content":"ignored"}}]}'

    captured = {}

    def fake_stream(method, url, headers=None, json=None, timeout=None):
        captured.update(json=json, headers=headers)
        return FakeStream()

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_BASE", "http://127.0.0.1:8181/v1")
    monkeypatch.setattr(api.httpx, "stream", fake_stream)
    assert "".join(api.stream_model([{"role": "user", "content": "hi"}])) == "안녕하세요"
    assert captured["json"]["stream"] is True and "Authorization" not in captured["headers"]


def test_chat_stream_emits_events_and_persists_message(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("OPENAI_API_BASE", "http://127.0.0.1:8181/v1")
    monkeypatch.setattr(api, "stream_model", lambda messages, image_paths=None: iter(["안녕", "하세요"]))
    response = client.post("/api/chat/stream", headers=headers, json={"content": "인사해줘"})
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(response.text)
    assert [name for name, _ in events] == ["meta", "delta", "delta", "done"]
    done = events[-1][1]
    assert done["message"]["content"] == "안녕하세요" and done["conversation_id"] == events[0][1]["conversation_id"]
    history = client.get(f"/api/conversations/{done['conversation_id']}/messages", headers=headers).json()
    assert [m["role"] for m in history] == ["user", "assistant"] and history[-1]["content"] == "안녕하세요"


def test_chat_stream_keeps_partial_answer_and_falls_back_when_model_is_down(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("OPENAI_API_BASE", "http://127.0.0.1:8181/v1")

    def partial(messages, image_paths=None):
        yield "앞부분"
        raise RuntimeError("connection lost")

    monkeypatch.setattr(api, "stream_model", partial)
    events = parse_sse(client.post("/api/chat/stream", headers=headers, json={"content": "hi"}).text)
    assert events[-1][0] == "done" and events[-1][1]["message"]["content"].startswith("앞부분")

    def dead(messages, image_paths=None):
        raise RuntimeError("down")
        yield  # pragma: no cover

    monkeypatch.setattr(api, "stream_model", dead)
    events = parse_sse(client.post("/api/chat/stream", headers=headers, json={"content": "hi"}).text)
    assert events[-1][0] == "done" and "모델 제공자에 연결하지 못했습니다" in events[-1][1]["message"]["content"]


def test_chat_stream_requires_auth_and_ownership(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    assert client.post("/api/chat/stream", json={"content": "hi"}).status_code == 401
    owner, other = signup(client), signup(client, "other@example.com")
    conversation = client.post("/api/conversations", headers=owner).json()
    response = client.post("/api/chat/stream", headers=other, json={"content": "hi", "conversation_id": conversation["id"]})
    assert response.status_code == 404


def test_code_stream_events_and_error(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setattr(api, "stream_model", lambda messages, image_paths=None: iter(["```python\n", "print(1)\n```"]))
    events = parse_sse(client.post("/api/code/generate/stream", headers=headers, json={"prompt": "출력", "language": "python"}).text)
    assert [n for n, _ in events] == ["delta", "delta", "done"] and events[-1][1]["answer"].endswith("```")

    def dead(messages, image_paths=None):
        raise RuntimeError("down")
        yield  # pragma: no cover

    monkeypatch.setattr(api, "stream_model", dead)
    events = parse_sse(client.post("/api/code/generate/stream", headers=headers, json={"prompt": "출력", "language": "python"}).text)
    assert [n for n, _ in events] == ["error"]


def _fake_models_response(ids):
    def fake_get(url, *, headers=None, timeout=None):
        assert url.endswith("/models")
        return api.httpx.Response(200, json={"data": [{"id": i} for i in ids]}, request=api.httpx.Request("GET", url))
    return fake_get


def test_image_models_default_to_single_configured_model(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    for name in ("IMAGE_API_BASE", "IMAGE_MODELS", "IMAGE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("IMAGE_MODEL", "gpt-image-test")
    monkeypatch.setattr(api.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("provider must not be listed for the default OpenAI base")))
    client.cookies.clear()
    assert client.get("/api/images/models").status_code == 401
    data = client.get("/api/images/models", headers=headers).json()
    assert data["default"] == "gpt-image-test"
    assert [m["id"] for m in data["models"]] == ["gpt-image-test"] and data["models"][0]["default"] is True


def test_image_models_come_from_provider_with_labels_and_hidden_variants(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("IMAGE_API_BASE", "http://127.0.0.1:18720/v1")
    monkeypatch.setenv("IMAGE_API_KEY", "dummy")
    monkeypatch.setenv("IMAGE_MODEL", "flux2-klein")
    monkeypatch.setattr(api.httpx, "get", _fake_models_response(["sdxl-turbo", "flux2-klein", "flux2-klein-q4", "z-image-turbo", "mystery-model"]))
    data = client.get("/api/images/models", headers=headers).json()
    ids = [m["id"] for m in data["models"]]
    assert ids == ["flux2-klein", "sdxl-turbo", "z-image-turbo", "mystery-model"]  # default first, q4 variant hidden
    by_id = {m["id"]: m for m in data["models"]}
    assert by_id["flux2-klein"]["default"] and not by_id["z-image-turbo"]["default"]
    assert by_id["z-image-turbo"]["name"] == "Z-Image Turbo" and by_id["z-image-turbo"]["eta_seconds"] == 90
    assert by_id["mystery-model"]["name"] == "mystery-model" and by_id["mystery-model"]["hint"] is None


def test_image_models_allowlist_env_overrides_provider_and_adds_default(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("IMAGE_API_BASE", "http://127.0.0.1:18720/v1")
    monkeypatch.setenv("IMAGE_API_KEY", "dummy")
    monkeypatch.setenv("IMAGE_MODEL", "flux2-klein")
    monkeypatch.setenv("IMAGE_MODELS", "z-image-turbo, flux2-klein-q4=경량 모델")
    monkeypatch.setattr(api.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("allowlist must not call the provider")))
    data = client.get("/api/images/models", headers=headers).json()
    assert [m["id"] for m in data["models"]] == ["flux2-klein", "z-image-turbo", "flux2-klein-q4"]
    assert data["models"][2]["name"] == "경량 모델"


def test_image_generation_uses_selected_model_and_rejects_unknown(tmp_path, monkeypatch):
    import base64

    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("IMAGE_API_BASE", "http://127.0.0.1:18720/v1")
    monkeypatch.setenv("IMAGE_API_KEY", "dummy")
    monkeypatch.setenv("IMAGE_MODEL", "flux2-klein")
    monkeypatch.setenv("IMAGE_MODELS", "flux2-klein,z-image-turbo")
    sent = []
    png = b"\x89PNG\r\n\x1a\nmodel-select"

    def fake_provider(url, *, headers, json, timeout):
        sent.append((json["model"], timeout))
        return api.httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png).decode()}]}, request=api.httpx.Request("POST", url))

    monkeypatch.setattr(api.httpx, "post", fake_provider)
    default = client.post("/api/images/generate", headers=headers, json={"prompt": "default model"})
    chosen = client.post("/api/images/generate", headers=headers, json={"prompt": "chosen model", "model": "z-image-turbo"})
    rejected = client.post("/api/images/generate", headers=headers, json={"prompt": "bad model", "model": "../../evil"})
    assert default.status_code == chosen.status_code == 200
    assert default.json()["model"] == "flux2-klein" and chosen.json()["model"] == "z-image-turbo"
    assert rejected.status_code == 400
    assert [m for m, _ in sent] == ["flux2-klein", "z-image-turbo"]  # rejected request never reached the provider
    assert all(timeout >= 150 for _, timeout in sent)


def test_image_timeout_is_configurable(monkeypatch):
    monkeypatch.setenv("IMAGE_TIMEOUT", "240")
    assert api.image_timeout() == 240
    monkeypatch.setenv("IMAGE_TIMEOUT", "nonsense")
    assert api.image_timeout() == 180
