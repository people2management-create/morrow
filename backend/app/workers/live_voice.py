"""Separate LiveKit Agents worker for opt-in, ephemeral real-time voice sessions."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any

from livekit.agents import Agent, AgentSession, AgentServer, AutoSubscribe, JobContext, StopResponse, cli
from livekit.agents.voice.room_io import RoomOptions
from livekit.plugins import cartesia, deepgram, silero

from app import config
from app.routers import chat as chat_routes
from app.services import live_voice as live_voice_service
from app.shared import ChatInput, utc_now

AGENT_NAME = live_voice_service.AGENT_NAME
UPDATE_TOPIC = "morrow.live_voice.updated"
_OPAQUE_SESSION_ID = re.compile(r"^[0-9a-f]{32}$")
logger = logging.getLogger("morrow.live_voice.worker")
server = AgentServer()


def _event_payload(block: str) -> tuple[str, dict[str, Any] | None]:
    name = "message"
    data_lines: list[str] = []
    for line in block.splitlines():
        if line.startswith("event:"):
            name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if not data_lines:
        return name, None
    try:
        value = json.loads("\n".join(data_lines))
    except json.JSONDecodeError:
        return name, None
    return name, value if isinstance(value, dict) else None


async def _final_chat_answer(
    conversation_id: str,
    user: dict[str, Any],
    transcript: str,
) -> tuple[str, bool]:
    """Consume the existing chat stream and retain only its final persisted answer."""
    response = chat_routes.stream_chat_for_live_voice(
        ChatInput(content=transcript, conversation_id=conversation_id), user
    )
    buffer = ""
    answer = ""
    approval_required = False

    async def inspect(block: str) -> None:
        nonlocal answer, approval_required
        event_name, payload = _event_payload(block)
        if event_name == "approval_required":
            approval_required = True
        elif event_name == "done" and payload:
            message = payload.get("message")
            if isinstance(message, dict):
                answer = str(message.get("content") or "")

    async for chunk in response.body_iterator:
        if isinstance(chunk, bytes):
            buffer += chunk.decode("utf-8", errors="replace")
        else:
            buffer += str(chunk)
        while "\n\n" in buffer:
            block, buffer = buffer.split("\n\n", 1)
            if block.strip():
                await inspect(block)
    if buffer.strip():
        await inspect(buffer)
    return answer.strip(), approval_required


class MorrowVoiceAgent(Agent):
    def __init__(
        self,
        *,
        conversation_id: str,
        user: dict[str, Any],
        publish_update,
    ) -> None:
        super().__init__(
            instructions="Use the existing Morrow chat service for every final user turn. Do not generate a separate answer.",
            llm=None,
        )
        self._conversation_id = conversation_id
        self._user = user
        self._publish_update = publish_update
        self._active_task: asyncio.Task[None] | None = None

    def cancel_active_turn(self) -> None:
        if self._active_task and not self._active_task.done():
            self._active_task.cancel()

    async def _respond(self, transcript: str) -> None:
        answer, _approval_required = await _final_chat_answer(
            self._conversation_id, self._user, transcript
        )
        if answer:
            speech = self.session.say(
                answer,
                allow_interruptions=True,
                add_to_chat_ctx=False,
            )
            await speech.wait_for_playout()
        await self._publish_update()

    async def on_user_turn_completed(self, turn_ctx, new_message) -> None:
        del turn_ctx
        transcript = (new_message.text_content or "").strip()
        if not transcript:
            raise StopResponse
        self.cancel_active_turn()
        self._active_task = asyncio.create_task(self._respond(transcript))
        try:
            await self._active_task
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Do not log the transcript or provider exception body.
            logger.warning("live voice turn failed (%s)", type(exc).__name__)
            try:
                speech = self.session.say(
                    "실시간 음성 응답을 처리하지 못했습니다. 다시 시도해 주세요.",
                    allow_interruptions=True,
                    add_to_chat_ctx=False,
                )
                await speech.wait_for_playout()
            except Exception as speech_exc:
                logger.warning("live voice error prompt failed (%s)", type(speech_exc).__name__)
        finally:
            self._active_task = None
        raise StopResponse


async def _publish_refresh(ctx: JobContext) -> None:
    """Send an opaque refresh signal only; never publish transcript or response text."""
    try:
        await ctx.room.local_participant.publish_data(
            b"refresh",
            reliable=True,
            topic=UPDATE_TOPIC,
        )
    except Exception as exc:
        logger.info("live voice refresh signal unavailable (%s)", type(exc).__name__)


@server.rtc_session(agent_name=AGENT_NAME)
async def live_voice_entrypoint(ctx: JobContext) -> None:
    if not live_voice_service.live_voice_ready():
        return
    try:
        metadata = json.loads(ctx.job.metadata or "{}")
    except (TypeError, json.JSONDecodeError):
        logger.warning("live voice dispatch metadata is invalid")
        return
    session_id = metadata.get("session_id") if isinstance(metadata, dict) else None
    if not isinstance(session_id, str) or not _OPAQUE_SESSION_ID.fullmatch(session_id):
        logger.warning("live voice dispatch lacks an opaque session handle")
        return

    session_info = await live_voice_service.activate_worker_session(session_id, ctx.room.name)
    if not session_info:
        return

    user = {
        "id": str(session_info["user_id"]),
        "memory_enabled": bool(session_info["memory_enabled"]),
        "role": str(session_info["role"] or "user"),
    }
    agent: MorrowVoiceAgent | None = None
    agent_session: AgentSession | None = None
    session_started = False
    session_closed = asyncio.Event()
    expiry_task: asyncio.Task[None] | None = None
    cleanup_lock = asyncio.Lock()
    cleanup_started = False

    async def wait_for_session_close() -> None:
        if not session_started or session_closed.is_set() or not agent_session:
            return
        agent_session.shutdown(drain=False)
        try:
            await asyncio.wait_for(session_closed.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            logger.warning("live voice agent session close timed out")

    async def cleanup() -> None:
        nonlocal cleanup_started
        async with cleanup_lock:
            if cleanup_started:
                return
            cleanup_started = True
            if expiry_task and expiry_task is not asyncio.current_task():
                expiry_task.cancel()
            if agent:
                agent.cancel_active_turn()
            await wait_for_session_close()
            await live_voice_service.close_worker_session(session_id)

    async def enforce_expiry() -> None:
        try:
            expiry = datetime.fromisoformat(str(session_info["expires_at"]))
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            await asyncio.sleep(max(0.0, (expiry - utc_now()).total_seconds()))
        except (TypeError, ValueError):
            await asyncio.sleep(0)
        await cleanup()
        ctx.shutdown("live voice session expired")

    ctx.add_shutdown_callback(cleanup)
    try:
        await ctx.connect(auto_subscribe=AutoSubscribe.AUDIO_ONLY)
        agent = MorrowVoiceAgent(
            conversation_id=str(session_info["conversation_id"]),
            user=user,
            publish_update=lambda: _publish_refresh(ctx),
        )
        agent_session = AgentSession(
            stt=deepgram.STT(
                api_key=config.deepgram_api_key(),
                model="nova-3",
                language="ko-KR",
                interim_results=True,
                endpointing_ms=300,
                utterance_end_ms=1000,
            ),
            vad=silero.VAD.load(),
            tts=cartesia.TTS(
                api_key=config.cartesia_api_key(),
                model="sonic-3",
                voice=config.cartesia_voice_id(),
                language="ko",
            ),
            turn_handling={"turn_detection": "stt"},
        )
        agent_session.on("close", lambda _event: session_closed.set())
        session_started = True
        await agent_session.start(
            agent=agent,
            room=ctx.room,
            room_options=RoomOptions(
                audio_input=True,
                video_input=False,
                audio_output=True,
                text_input=False,
                text_output=False,
                close_on_disconnect=True,
                delete_room_on_close=True,
            ),
            record=False,
            session_host=False,
        )
        expiry_task = asyncio.create_task(enforce_expiry(), name="live-voice-session-expiry")
    except Exception as exc:
        await cleanup()
        logger.warning("live voice worker session failed (%s)", type(exc).__name__)
        raise


def main() -> None:
    # AgentSession's transcript-bearing DEBUG logs must remain disabled.
    logging.getLogger("livekit.agents").setLevel(logging.INFO)
    logging.getLogger("livekit.plugins.deepgram").setLevel(logging.INFO)
    logging.getLogger("livekit.plugins.cartesia").setLevel(logging.INFO)
    cli.run_app(server)


if __name__ == "__main__":
    main()
