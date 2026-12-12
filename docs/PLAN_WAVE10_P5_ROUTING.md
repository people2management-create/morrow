# Wave 10 — W10-2: P5(P2-3) 규칙 기반 다중 라우팅 설계안

기준 `main`: `3136656` (2026-12-12)

## 1. 현재 상태 (코드 기준)
- `backend/app/services/llm_fallback.py`: 단일 폴백 모델 서킷 브레이커(PR #91)만 존재.
- `backend/app/config.py`: `JUDGE_*`, `VERIFIER_*` 등 역할별 정적 오버라이드(PR #114)만 존재.
- `backend/app/services/llm.py` 및 호출부(`routers/chat.py`, `services/agent_loop.py`, `services/vision.py`, `services/doc_vision.py`, `services/conversation_summary.py`, `routers/system.py`, `routers/documents.py`): `LLM_PROFILES` 기반 동적 규칙 분기 없음.

## 2. 목표 및 제약
- **기본 off 보장**: `ROUTING_RULES_ENABLED=0`(또는 `LLM_PROFILES` 미설정) 시 기존 동작과 100% 동일해야 함.
- **기존 메커니즘 보존**: `llm_fallback.py` 서킷 브레이커 및 `D6` 역할별 오버라이드(`JUDGE_*`, `VERIFIER_*`)와 충돌 없이 계층 결합(규칙 매칭 → 역할/프로필 선택 → 폴백 체인 적용).
- **관측 가능성**: 응답 메타데이터 및 로그에 선택된 프로필/모델·분기 사유 기록(비밀값·내부 키 제외).

## 3. 제안 스키마 및 분기 규칙
1. `LLM_PROFILES` (JSON 또는 환경 설정): 프로필별 `base_url`, `model`, `api_key_env`, `supports_vision`, `supports_tools`, `timeout_s`.
2. `ROUTING_RULES` (우선순위 순 매칭):
   - 조건: `role`(chat/agent/judge/verifier/summary), `has_image`(비전 여부), `has_tools`(도구 루프 여부), `max_context_tokens` 또는 `intent_hint`.
   - 대상: `profile` + 선택적 `fallback_profile` (예: 로컬 Gemma `:8090` → oMLX Qwen4, W10-3 연동 기반).
3. **안전장치**:
   - `has_image=True` 요청이 비전 미지원 프로필로 라우팅되지 않도록 스키마 검증 시 차단/폴백.
   - `agent_loop.py` 도구 호출 루프 중 동일 턴 내 모델 전환으로 인한 포맷 불일치 방지(턴 단위 프로필 고정).

## 4. 구현 및 검증 범위
- 신규: `backend/app/services/llm_router.py` (규칙 해석 + 프로필 검증), `backend/test_llm_router.py`.
- 수정: `config.py`, `llm.py`, `chat.py`, `agent_loop.py`, `vision.py`, `.env.example`.
- 검증: `REQUIRE_SQLITE_VEC=1` strict pytest + `ruff check` + `test_env_docs.py` + `test_llm_fallback.py`/`test_model_roles.py` 회귀 통과.
