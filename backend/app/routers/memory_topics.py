"""HTTP surface for topic & episode memory (#5)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app.services.topic_memory import (
    add_topic_fact,
    delete_episode,
    delete_topic,
    delete_topic_fact,
    get_episode,
    get_topic,
    list_episodes,
    list_topics,
    record_episode,
    remember_in_topic,
    search_episodes,
    search_topics,
    update_episode,
    update_topic,
    upsert_topic,
)
from app.shared import current_user

def _require_enabled() -> None:
    from app import config

    if not config.memory_topics_enabled():
        raise HTTPException(status_code=404, detail="주제·에피소드 기억 기능이 꺼져 있습니다.")


router = APIRouter(dependencies=[Depends(_require_enabled)])


class TopicInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=60, description="주제 이름")
    summary: str | None = Field(default=None, max_length=4000, description="주제 요약")


class TopicPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=60)
    summary: str | None = Field(default=None, max_length=4000)
    status: str | None = Field(default=None, pattern="^(active|archived)$")


class TopicFactInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=1000, description="주제에 누적할 사실")
    source: str = Field(default="사용자 직접 추가", max_length=100)


class RememberInTopicInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=1, max_length=60)
    content: str = Field(min_length=1, max_length=1000)
    summary: str | None = Field(default=None, max_length=4000)
    source: str = Field(default="사용자 직접 추가", max_length=100)


class EpisodeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=160)
    started_at: str = Field(min_length=10, max_length=40, description="시간대 포함 ISO 8601")
    ended_at: str = Field(min_length=10, max_length=40, description="시간대 포함 ISO 8601")
    tldr: str = Field(default="", max_length=2000)
    body: str = Field(default="", max_length=100000)
    conversation_id: str | None = Field(default=None, max_length=64)
    topic_id: str | None = Field(default=None, max_length=64)
    topic: str | None = Field(default=None, max_length=60, description="주제 이름(없으면 새로 만듦)")
    message_count: int = Field(default=0, ge=0, le=100000)


class EpisodePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=160)
    tldr: str | None = Field(default=None, max_length=2000)
    body: str | None = Field(default=None, max_length=100000)
    started_at: str | None = Field(default=None, min_length=10, max_length=40)
    ended_at: str | None = Field(default=None, min_length=10, max_length=40)
    topic_id: str | None = Field(default=None, max_length=64)


@router.get("/api/memory/topics")
def get_topics(
    include_archived: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    user: dict[str, Any] = Depends(current_user),
) -> list[dict[str, Any]]:
    return list_topics(str(user["id"]), include_archived=include_archived, limit=limit)


@router.get("/api/memory/topics/search")
def search_topic_list(
    q: str = Query(min_length=1, max_length=200),
    limit: int = Query(default=5, ge=1, le=20),
    user: dict[str, Any] = Depends(current_user),
) -> list[dict[str, Any]]:
    return search_topics(str(user["id"]), q, limit)


@router.post("/api/memory/topics")
def post_topic(payload: TopicInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    topic = upsert_topic(str(user["id"]), payload.name, summary=payload.summary or "")
    return get_topic(str(user["id"]), str(topic["id"]))


@router.post("/api/memory/topics/remember")
def post_topic_fact(
    payload: RememberInTopicInput, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    return remember_in_topic(
        str(user["id"]),
        topic=payload.topic,
        content=payload.content,
        summary=payload.summary,
        source=payload.source,
    )


@router.get("/api/memory/topics/{topic_id}")
def get_topic_detail(
    topic_id: str,
    fact_limit: int = Query(default=50, ge=1, le=200),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    return get_topic(str(user["id"]), topic_id, fact_limit=fact_limit)


@router.patch("/api/memory/topics/{topic_id}")
def patch_topic(
    topic_id: str, payload: TopicPatch, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    changes = payload.model_dump(exclude_unset=True)
    return update_topic(str(user["id"]), topic_id, **changes)


@router.delete("/api/memory/topics/{topic_id}")
def remove_topic(topic_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    return delete_topic(str(user["id"]), topic_id)


@router.post("/api/memory/topics/{topic_id}/facts")
def post_fact(
    topic_id: str, payload: TopicFactInput, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    return add_topic_fact(str(user["id"]), topic_id, payload.content, source=payload.source)


@router.delete("/api/memory/topics/{topic_id}/facts/{fact_id}")
def remove_fact(
    topic_id: str, fact_id: str, user: dict[str, Any] = Depends(current_user)
) -> dict[str, str]:
    return delete_topic_fact(str(user["id"]), topic_id, fact_id)


@router.get("/api/memory/episodes")
def get_episodes(
    q: str | None = Query(default=None, max_length=200),
    start_at: str | None = Query(default=None, max_length=40),
    end_at: str | None = Query(default=None, max_length=40),
    topic_id: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=20, ge=1, le=50),
    user: dict[str, Any] = Depends(current_user),
) -> list[dict[str, Any]]:
    if q:
        return search_episodes(
            str(user["id"]), q, start_at=start_at, end_at=end_at, topic_id=topic_id, limit=limit
        )
    return list_episodes(
        str(user["id"]), start_at=start_at, end_at=end_at, topic_id=topic_id, limit=limit
    )


@router.post("/api/memory/episodes")
def post_episode(payload: EpisodeInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return record_episode(
        str(user["id"]),
        title=payload.title,
        started_at=payload.started_at,
        ended_at=payload.ended_at,
        tldr=payload.tldr,
        body=payload.body,
        conversation_id=payload.conversation_id,
        topic_id=payload.topic_id,
        topic=payload.topic,
        message_count=payload.message_count,
    )


@router.get("/api/memory/episodes/{episode_id}")
def get_episode_detail(episode_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return get_episode(str(user["id"]), episode_id)


@router.patch("/api/memory/episodes/{episode_id}")
def patch_episode(
    episode_id: str, payload: EpisodePatch, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    changes = payload.model_dump(exclude_unset=True)
    return update_episode(str(user["id"]), episode_id, changes)


@router.delete("/api/memory/episodes/{episode_id}")
def remove_episode(episode_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    return delete_episode(str(user["id"]), episode_id)
