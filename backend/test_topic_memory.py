"""Topic & episode memory (#5): accumulation, merge, time axis, API, tools, integration."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.database import get_db
from app.routers import chat as chat_routes
from app.services import conversation_summary, memory_propose, topic_memory
from app.services.memory_propose import ProposalTask
from app.services.topic_memory import (
    add_topic_fact,
    delete_episode,
    delete_topic,
    episode_from_summary,
    get_episode,
    get_topic,
    link_accepted_memory,
    list_episodes,
    list_topics,
    memory_graph_context,
    record_episode,
    remember_in_topic,
    search_episodes,
    search_topics,
    update_episode,
    update_topic,
    upsert_topic,
)
from app.shared import ChatInput, iso_now
from app.tools import builtin
from app.tools.base import ToolContext


def make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "topics.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.delenv("EMBEDDINGS_API_BASE", raising=False)
    monkeypatch.setenv("MEMORY_TOPICS_ENABLED", "1")
    monkeypatch.setenv("MEMORY_EPISODE_AUTO_RECORD", "1")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def signup(client: TestClient, email: str = "topics@example.com") -> tuple[dict[str, str], str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['token']}"}
    user = client.get("/api/me", headers=headers)
    assert user.status_code == 200, user.text
    return headers, str(user.json()["id"])


def create_conversation(user_id: str, conversation_id: str, messages: list[tuple[str, str, str]]) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO conversations(id,user_id,title,created_at,updated_at) VALUES(?,?,?,?,?)",
            (conversation_id, user_id, "싱가포르 여행 준비", "2026-12-08T09:00:00+00:00", "2026-12-08T09:00:00+00:00"),
        )
        for message_id, role, content in messages:
            conn.execute(
                "INSERT INTO messages(id,conversation_id,role,content,created_at) VALUES(?,?,?,?,?)",
                (message_id, conversation_id, role, content, "2026-12-08T09:00:00+00:00"),
            )


# --- topics ------------------------------------------------------------------

def test_topic_merges_name_variants_and_dedupes_facts(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client)

    first = upsert_topic(user_id, "싱가포르 여행", summary="가족 여행")
    second = upsert_topic(user_id, "싱가포르여행", summary="12월 14일 출발")
    assert first["id"] == second["id"]
    merged = get_topic(user_id, first["id"])
    assert "가족 여행" in merged["summary"] and "12월 14일 출발" in merged["summary"]

    fact = add_topic_fact(user_id, first["id"], "호텔은 마리나 베이 샌즈")
    # A restatement with different spacing/punctuation replaces the same fact...
    refreshed = add_topic_fact(user_id, first["id"], "호텔은 마리나 베이 샌즈.")
    detail = get_topic(user_id, first["id"])
    assert refreshed["id"] == fact["id"]
    assert detail["fact_count"] == 1
    assert detail["facts"][0]["content"] == "호텔은 마리나 베이 샌즈."

    # ...while a genuinely different statement accumulates as a new fact.
    add_topic_fact(user_id, first["id"], "12월 15일 귀국")
    assert get_topic(user_id, first["id"])["fact_count"] == 2

    assert [topic["name"] for topic in search_topics(user_id, "싱가포르")] == ["싱가포르 여행"]
    assert [topic["name"] for topic in search_topics(user_id, "마리나")] == ["싱가포르 여행"]
    assert search_topics(user_id, "마리나")[0]["match"] == "facts"


def test_topic_update_delete_and_user_isolation(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "topics-owner@example.com")
    _, other_id = signup(client, "topics-other@example.com")
    topic = upsert_topic(user_id, "프로젝트 알파", summary="1차")

    renamed = update_topic(user_id, topic["id"], name="프로젝트 베타", status="archived")
    assert renamed["name"] == "프로젝트 베타" and renamed["status"] == "archived"
    assert list_topics(user_id) == []
    assert [item["name"] for item in list_topics(user_id, include_archived=True)] == ["프로젝트 베타"]

    sibling = upsert_topic(user_id, "프로젝트 감마")
    with pytest.raises(Exception):
        update_topic(user_id, sibling["id"], name="프로젝트 베타")

    assert other_id and list_topics(other_id) == []
    with pytest.raises(Exception):
        get_topic(other_id, topic["id"])
    with pytest.raises(Exception):
        add_topic_fact(other_id, topic["id"], "남의 주제에 쓰기")
    assert delete_topic(user_id, topic["id"]) == {"status": "deleted"}
    with pytest.raises(Exception):
        get_topic(user_id, topic["id"])


def test_remember_in_topic_creates_the_topic_once(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "topics-remember@example.com")
    stored = remember_in_topic(
        user_id, topic="코칭 수련", content="PCC 자격 요건을 확인했다", summary="2026년 목표"
    )
    assert stored["name"] == "코칭 수련"
    assert stored["stored_fact"]["content"] == "PCC 자격 요건을 확인했다"
    again = remember_in_topic(user_id, topic="코칭수련", content="슈퍼비전 3회 남음")
    assert len(list_topics(user_id)) == 1
    assert again["fact_count"] == 2


# --- episodes ----------------------------------------------------------------

def test_episode_time_axis_and_keyword_search(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "episodes@example.com")
    topic = upsert_topic(user_id, "싱가포르 여행")
    episode = record_episode(
        user_id,
        title="숙소 확정 대화",
        started_at="2026-12-08T10:00:00+09:00",
        ended_at="2026-12-08T11:30:00+09:00",
        tldr="마리나 베이 숙소를 확정했다",
        body="user: 숙소 예약\nassistant: 확정했습니다",
        topic_id=topic["id"],
        message_count=2,
    )
    assert episode["started_at"] == "2026-12-08T01:00:00+00:00"
    assert episode["ended_at"] == "2026-12-08T02:30:00+00:00"
    assert episode["topic_id"] == topic["id"]

    # An overlapping window matches; a disjoint one does not.
    assert [item["id"] for item in list_episodes(user_id, start_at="2026-12-08T09:00:00+09:00", end_at="2026-12-08T12:00:00+09:00")] == [episode["id"]]
    assert list_episodes(user_id, start_at="2026-12-10T00:00:00+09:00") == []
    assert list_episodes(user_id, end_at="2026-12-01T00:00:00+09:00") == []
    assert [item["id"] for item in search_episodes(user_id, "마리나")] == [episode["id"]]
    assert search_episodes(user_id, "제주도") == []
    assert [item["id"] for item in list_episodes(user_id, topic_id=topic["id"])] == [episode["id"]]

    updated = update_episode(user_id, episode["id"], {"tldr": "숙소 변경", "ended_at": "2026-12-08T12:00:00+09:00"})
    assert updated["tldr"] == "숙소 변경" and updated["ended_at"] == "2026-12-08T03:00:00+00:00"
    with pytest.raises(Exception):
        update_episode(user_id, episode["id"], {"ended_at": "2026-12-08T00:00:00+09:00"})
    with pytest.raises(Exception):
        record_episode(user_id, title="시간대 없음", started_at="2026-12-08T10:00:00", ended_at="2026-12-08T11:00:00")
    assert delete_episode(user_id, episode["id"]) == {"status": "deleted"}
    with pytest.raises(Exception):
        get_episode(user_id, episode["id"])


def test_episode_from_summary_is_upserted_per_cutoff(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "episodes-summary@example.com")
    create_conversation(
        user_id,
        "conversation-1",
        [("m1", "user", "숙소를 예약하고 싶어요"), ("m2", "assistant", "마리나 베이로 잡았습니다")],
    )
    first = episode_from_summary(
        user_id, "conversation-1", title="", summary="숙소 확정", message_ids=["m1", "m2"]
    )
    assert first is not None
    assert first["title"] == "싱가포르 여행 준비 · 2026-12-08"
    assert first["message_count"] == 2
    second = episode_from_summary(
        user_id, "conversation-1", title="", summary="숙소와 항공 확정", message_ids=["m1", "m2"]
    )
    assert second["id"] == first["id"]
    assert second["tldr"] == "숙소와 항공 확정"
    assert len(list_episodes(user_id)) == 1


def test_compaction_records_an_episode(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "episodes-compact@example.com")
    messages = [(f"m{index}", "user" if index % 2 else "assistant", f"대화 {index}") for index in range(8)]
    create_conversation(user_id, "conversation-compact", messages)
    monkeypatch.setattr(conversation_summary, "summarize_messages", lambda *_args, **_kwargs: "앞부분 요약")
    result = conversation_summary.compact_conversation("conversation-compact", user_id, keep_recent=2)
    assert result["status"] == "compacted"
    episodes = list_episodes(user_id)
    assert len(episodes) == 1
    assert episodes[0]["tldr"] == "앞부분 요약"
    assert episodes[0]["message_count"] == 6
    assert episodes[0]["conversation_id"] == "conversation-compact"


# --- chat injection ----------------------------------------------------------

def test_chat_prompt_includes_matching_topics_and_episodes(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "topics-chat@example.com")
    topic = upsert_topic(user_id, "싱가포르 여행", summary="12월 가족 여행")
    add_topic_fact(user_id, topic["id"], "숙소는 마리나 베이")
    record_episode(
        user_id,
        title="숙소 확정",
        started_at="2026-12-08T10:00:00+09:00",
        ended_at="2026-12-08T11:00:00+09:00",
        tldr="마리나 베이 숙소 확정",
        topic_id=topic["id"],
    )
    context = chat_routes.prepare_chat(
        ChatInput(content="싱가포르 여행 숙소 어디였지?"),
        {"id": user_id, "memory_enabled": True},
        legacy_search=False,
    )
    prompt = context["messages"][-1]["content"]
    assert "주제별 누적 기억" in prompt
    assert "싱가포르 여행" in prompt and "마리나 베이" in prompt
    assert "관련 시간축 에피소드" in prompt

    unrelated = chat_routes.prepare_chat(
        ChatInput(content="오늘 점심 메뉴 추천해줘"),
        {"id": user_id, "memory_enabled": True},
        legacy_search=False,
    )
    assert "주제별 누적 기억" not in unrelated["messages"][-1]["content"]

    monkeypatch.setenv("MEMORY_TOPICS_ENABLED", "off")
    disabled = chat_routes.prepare_chat(
        ChatInput(content="싱가포르 여행 숙소 어디였지?"),
        {"id": user_id, "memory_enabled": True},
        legacy_search=False,
    )
    assert "주제별 누적 기억" not in disabled["messages"][-1]["content"]


def test_memory_graph_context_is_empty_without_matches(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "topics-empty@example.com")
    upsert_topic(user_id, "프로젝트 알파", summary="내부 정리")
    assert memory_graph_context(user_id, "전혀 무관한 낱말") == ""


# --- proposal → topic linkage ------------------------------------------------

def test_proposal_topic_hint_creates_the_topic_only_on_accept(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client, "topics-propose@example.com")
    create_conversation(user_id, "conversation-propose", [("source-1", "user", "싱가포르 숙소는 마리나 베이로 정했어요")])
    monkeypatch.setenv("MEMORY_AUTO_PROPOSE", "on")
    monkeypatch.setattr(
        memory_propose,
        "_extract_candidates",
        lambda _text: [
            {"content": "싱가포르 숙소는 마리나 베이로 정했다", "kind": "fact", "topic": "싱가포르 여행"}
        ],
    )
    memory_propose._process_task(
        ProposalTask(user_id, "conversation-propose", "source-1", "싱가포르 숙소는 마리나 베이로 정했어요")
    )
    with get_db() as conn:
        proposal = conn.execute(
            "SELECT id,status,topic_hint FROM memories WHERE user_id=? AND source='AI 자동 제안'",
            (user_id,),
        ).fetchone()
    assert proposal is not None and proposal["status"] == "proposed"
    assert proposal["topic_hint"] == "싱가포르 여행"
    assert list_topics(user_id) == []

    accepted = client.post(f"/api/memories/{proposal['id']}/accept", headers=headers)
    assert accepted.status_code == 200, accepted.text
    topics = list_topics(user_id)
    assert [topic["name"] for topic in topics] == ["싱가포르 여행"]
    detail = get_topic(user_id, topics[0]["id"])
    assert [fact["content"] for fact in detail["facts"]] == ["싱가포르 숙소는 마리나 베이로 정했다"]
    with get_db() as conn:
        linked = conn.execute(
            "SELECT topic_id FROM memories WHERE id=?", (proposal["id"],)
        ).fetchone()
    assert linked["topic_id"] == topics[0]["id"]


def test_link_accepted_memory_without_hint_is_a_noop(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "topics-nohint@example.com")
    with get_db() as conn:
        conn.execute(
            "INSERT INTO memories(id,user_id,content,source,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            ("plain-memory", user_id, "평범한 기억", "사용자 직접 추가", iso_now(), iso_now()),
        )
    assert link_accepted_memory("plain-memory", user_id) is None
    assert list_topics(user_id) == []


# --- API ---------------------------------------------------------------------

def test_topic_and_episode_api(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client, "topics-api@example.com")

    created = client.post("/api/memory/topics", headers=headers, json={"name": "싱가포르 여행", "summary": "가족 여행"})
    assert created.status_code == 200, created.text
    topic_id = created.json()["id"]

    fact = client.post(
        f"/api/memory/topics/{topic_id}/facts",
        headers=headers,
        json={"content": "12월 14일 출발", "source": "사용자 직접 추가"},
    )
    assert fact.status_code == 200, fact.text
    remember = client.post(
        "/api/memory/topics/remember",
        headers=headers,
        json={"topic": "싱가포르 여행", "content": "12월 15일 귀국"},
    )
    assert remember.status_code == 200
    assert remember.json()["fact_count"] == 2

    detail = client.get(f"/api/memory/topics/{topic_id}", headers=headers)
    assert [item["content"] for item in detail.json()["facts"]][0] in {"12월 14일 출발", "12월 15일 귀국"}
    listed = client.get("/api/memory/topics", headers=headers)
    assert [item["name"] for item in listed.json()] == ["싱가포르 여행"]
    searched = client.get("/api/memory/topics/search", headers=headers, params={"q": "싱가포르"})
    assert searched.json()[0]["id"] == topic_id
    patched = client.patch(f"/api/memory/topics/{topic_id}", headers=headers, json={"summary": "수정된 요약"})
    assert patched.json()["summary"] == "수정된 요약"

    episode = client.post(
        "/api/memory/episodes",
        headers=headers,
        json={
            "title": "숙소 확정",
            "started_at": "2026-12-08T10:00:00+09:00",
            "ended_at": "2026-12-08T11:00:00+09:00",
            "tldr": "마리나 베이 숙소 확정",
            "topic_id": topic_id,
        },
    )
    assert episode.status_code == 200, episode.text
    episode_id = episode.json()["id"]
    assert episode.json()["started_at"] == "2026-12-08T01:00:00+00:00"
    window = client.get(
        "/api/memory/episodes",
        headers=headers,
        params={"start_at": "2026-12-08T09:00:00+09:00", "end_at": "2026-12-08T12:00:00+09:00"},
    )
    assert [item["id"] for item in window.json()] == [episode_id]
    keyword = client.get("/api/memory/episodes", headers=headers, params={"q": "마리나"})
    assert [item["id"] for item in keyword.json()] == [episode_id]
    assert client.get("/api/memory/episodes", headers=headers, params={"start_at": "2026-12-08T10:00:00"}).status_code == 422
    patched_episode = client.patch(
        f"/api/memory/episodes/{episode_id}", headers=headers, json={"tldr": "숙소 변경"}
    )
    assert patched_episode.json()["tldr"] == "숙소 변경"

    fact_id = detail.json()["facts"][0]["id"]
    assert client.delete(f"/api/memory/topics/{topic_id}/facts/{fact_id}", headers=headers).status_code == 200
    assert client.delete(f"/api/memory/episodes/{episode_id}", headers=headers).status_code == 200
    assert client.delete(f"/api/memory/topics/{topic_id}", headers=headers).status_code == 200


def test_topic_api_rejects_missing_auth_and_other_users(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "topics-scope@example.com")
    headers, _ = signup(client, "topics-scope2@example.com")
    anonymous = TestClient(api.app)
    assert anonymous.get("/api/memory/topics").status_code == 401
    own = client.post("/api/memory/topics", headers=headers, json={"name": "내 주제"})
    assert own.status_code == 200
    topic_id = own.json()["id"]
    # A second user cannot read or write the first user's topic.
    other_headers, _ = signup(client, "topics-scope3@example.com")
    assert client.get(f"/api/memory/topics/{topic_id}", headers=other_headers).status_code == 404
    assert client.post(
        f"/api/memory/topics/{topic_id}/facts", headers=other_headers, json={"content": "침입"}
    ).status_code == 404
    assert user_id


# --- tools -------------------------------------------------------------------

def test_memory_graph_tools_search_and_propose_approval(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client, "topics-tools@example.com")
    ctx = ToolContext(user_id=user_id, conversation_id="conversation-tools")
    topic = upsert_topic(user_id, "싱가포르 여행", summary="가족 여행")
    add_topic_fact(user_id, topic["id"], "숙소는 마리나 베이")
    record_episode(
        user_id,
        title="숙소 확정",
        started_at="2026-12-08T10:00:00+09:00",
        ended_at="2026-12-08T11:00:00+09:00",
        tldr="마리나 베이 숙소 확정",
    )

    found_topics = builtin._run_search_memory_topics(ctx, {"query": "싱가포르", "limit": 5})
    assert found_topics.ok and found_topics.content[0]["name"] == "싱가포르 여행"
    assert "숙소는 마리나 베이" in found_topics.content[0]["facts"]
    found_episodes = builtin._run_search_memory_episodes(ctx, {"query": "마리나"})
    assert found_episodes.ok and found_episodes.content[0]["title"] == "숙소 확정"
    assert builtin._run_search_memory_episodes(
        ctx, {"start_at": "2026-12-08T10:00:00"}  # naive timestamp is rejected with a clear error
    ).ok is False

    disabled = ToolContext(user_id=user_id, memory_enabled=False)
    assert builtin._run_search_memory_topics(disabled, {"query": "싱가포르"}) .ok

    context = ToolContext(user_id=user_id, conversation_id="conversation-tools", instruction="주제 기억 저장")
    proposed = builtin._request_topic_memory(context, {"topic": "싱가포르 여행", "content": "12월 15일 귀국"})
    assert proposed.ok and proposed.approval_kind == "memory.topic"
    approved = client.post(f"/api/approvals/{proposed.approval_id}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    assert approved.json()["result"]["topic"] == "싱가포르 여행"

    episode_request = builtin._request_memory_episode(
        context,
        {
            "title": "항공 확정",
            "tldr": "왕복 항공 확정",
            "started_at": __import__("datetime").datetime.fromisoformat("2026-12-08T12:00:00+09:00"),
            "ended_at": __import__("datetime").datetime.fromisoformat("2026-12-08T13:00:00+09:00"),
            "topic": "싱가포르 여행",
            "body": "",
        },
    )
    assert episode_request.ok and episode_request.approval_kind == "memory.episode"
    approved_episode = client.post(
        f"/api/approvals/{episode_request.approval_id}/approve", headers=headers
    )
    assert approved_episode.status_code == 200, approved_episode.text
    assert any(item["title"] == "항공 확정" for item in list_episodes(user_id))


def test_registry_exposes_memory_graph_tools(monkeypatch):
    monkeypatch.setenv("MEMORY_TOPICS_ENABLED", "1")
    registry = builtin.build_registry()
    assert registry.get("search_memory_topics").risk == "read"
    assert registry.get("search_memory_episodes").risk == "read"
    assert registry.get("save_topic_memory").risk == "write"
    assert registry.get("record_memory_episode").risk == "write"
    assert set(registry.get("record_memory_episode").parameters["properties"]) == {
        "title", "started_at", "ended_at", "tldr", "topic", "body"
    }


def test_memory_list_shows_the_topic_name(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client, "topics-list@example.com")
    topic = upsert_topic(user_id, "싱가포르 여행")
    with get_db() as conn:
        conn.execute(
            "INSERT INTO memories(id,user_id,content,source,created_at,updated_at,topic_id) VALUES(?,?,?,?,?,?,?)",
            ("linked-memory", user_id, "숙소는 마리나 베이", "사용자 직접 추가", iso_now(), iso_now(), topic["id"]),
        )
    listed = client.get("/api/memories", headers=headers)
    assert listed.status_code == 200
    assert listed.json()[0]["topic_name"] == "싱가포르 여행"

    exported = client.get("/api/export", headers=headers)
    assert exported.status_code == 200
    payload = exported.json()
    assert payload["memory_topics"][0]["name"] == "싱가포르 여행"
    assert "memory_episodes" in payload and "background_tasks" in payload


def test_topic_memory_and_auto_episodes_are_off_by_default(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    monkeypatch.delenv("MEMORY_TOPICS_ENABLED", raising=False)
    monkeypatch.delenv("MEMORY_EPISODE_AUTO_RECORD", raising=False)
    assert config.memory_topics_enabled() is False
    assert config.memory_episode_auto_record() is False
    monkeypatch.setenv("MEMORY_TOPICS_ENABLED", "1")
    assert config.memory_episode_auto_record() is False
    monkeypatch.delenv("MEMORY_TOPICS_ENABLED", raising=False)
    signup = client.post("/api/auth/signup", json={"email": "topics-off@example.com", "password": "correct horse 42!"})
    if signup.status_code == 200:
        headers = {"Authorization": "Bearer " + signup.json()["token"]}
        assert client.get("/api/memory/topics", headers=headers).status_code == 404
        assert client.get("/api/memory/episodes", headers=headers).status_code == 404
    names = set(builtin.build_registry()._tools)
    assert not names & {"search_memory_topics", "search_memory_episodes", "save_topic_memory", "record_memory_episode"}
