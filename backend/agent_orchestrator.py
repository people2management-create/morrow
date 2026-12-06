from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

AGENT_CATALOG: dict[str, dict[str, str]] = {
    "calendar": {"name": "캘린더 에이전트", "label": "일정 담당"},
    "code": {"name": "코딩 에이전트", "label": "코드 담당"},
    "image": {"name": "이미지 에이전트", "label": "이미지 담당"},
}

ROUTING_RULES: dict[str, tuple[str, ...]] = {
    "calendar": ("일정", "캘린더", "회의", "미팅", "약속", "calendar", "schedule", "meeting"),
    "code": ("코딩", "코드", "개발", "프로그램", "스크립트", "구현", "디버그", "code", "coding", "debug"),
    "image": ("이미지", "그림", "사진", "일러스트", "포스터", "image", "picture", "illustration"),
}


def _calendar_agent(prompt: str) -> dict[str, Any]:
    return {
        "summary": "일정 관련 하위 작업을 분리했습니다. 정확한 날짜·시간대·참석자 정보가 필요하면 먼저 확인해야 합니다.",
        "preview": "초안만 준비했습니다. Google 계정 연결, 캘린더 조회·생성은 수행하지 않았습니다. 실제 일정을 만들 때는 상세 내용을 검토하고 별도 승인해야 합니다.",
        "requires_approval": True,
        "external_action_performed": False,
    }


def _code_agent(prompt: str) -> dict[str, Any]:
    language = "python" if "python" in prompt.lower() else "요청에 맞는 언어"
    return {
        "summary": f"코딩 하위 작업을 분리했습니다. 언어 추정: {language}. 구현 전 입력·출력 조건과 검증 기준을 명확히 할 수 있습니다.",
        "preview": "이번 오케스트레이션은 작업 분배만 확인하는 모의 실행입니다. 코드 생성·실행은 하지 않았고, 기존 코딩 화면의 초안 흐름과도 별도로 동작합니다.",
        "execution_enabled": False,
        "external_action_performed": False,
    }


def _image_agent(prompt: str) -> dict[str, Any]:
    concise_prompt = " ".join(prompt.split())[:240]
    return {
        "summary": "이미지 하위 작업을 분리했습니다. 장면·스타일·구도·비율을 정리한 뒤 생성 요청으로 넘길 수 있습니다.",
        "prompt_preview": concise_prompt,
        "preview": "이번 오케스트레이션은 프롬프트 전달 준비만 하는 모의 실행입니다. 이미지를 생성하거나 유료 이미지 API를 호출하지 않았습니다.",
        "generation_requested": False,
        "external_action_performed": False,
    }


_AGENT_RUNNERS: dict[str, Callable[[str], dict[str, Any]]] = {
    "calendar": _calendar_agent,
    "code": _code_agent,
    "image": _image_agent,
}


def infer_agents(prompt: str) -> list[str]:
    text = prompt.casefold()
    return [
        agent_id
        for agent_id, keywords in ROUTING_RULES.items()
        if any(keyword.casefold() in text for keyword in keywords)
    ]


def run_orchestrator(prompt: str, agent_ids: list[str] | None = None) -> dict[str, Any]:
    """Run specialist mock agents concurrently; this function performs no network or DB I/O."""
    selected = list(dict.fromkeys(agent_ids if agent_ids is not None else infer_agents(prompt)))
    if not selected:
        return {
            "mode": "mock",
            "delegation": "parallel",
            "side_effects": False,
            "summary": "담당 에이전트를 찾지 못했습니다. 일정·코딩·이미지 중 맡길 작업을 적거나 담당자를 선택해 주세요.",
            "agents": [],
        }

    with ThreadPoolExecutor(max_workers=len(selected), thread_name_prefix="morrow-agent") as pool:
        futures = {
            agent_id: pool.submit(_AGENT_RUNNERS[agent_id], prompt)
            for agent_id in selected
        }
        results = {
            agent_id: future.result()
            for agent_id, future in futures.items()
        }

    agents = [
        {
            "id": agent_id,
            "name": AGENT_CATALOG[agent_id]["name"],
            "status": "completed",
            **results[agent_id],
        }
        for agent_id in selected
    ]
    return {
        "mode": "mock",
        "delegation": "parallel",
        "side_effects": False,
        "summary": f"오케스트레이터가 {len(agents)}개 담당 에이전트에 작업을 병렬 위임했습니다. 결과는 모의 실행이며 외부 서비스 변경은 없습니다.",
        "agents": agents,
    }
