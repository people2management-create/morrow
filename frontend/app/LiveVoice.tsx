"use client";

import { useEffect, useRef, useState } from "react";
import { Mic, PhoneOff } from "lucide-react";
import { Room, RoomEvent, Track } from "livekit-client";
import { api } from "@/lib/api";
import {
  LiveVoiceConnection,
  LiveVoiceRoomAdapter,
  LiveVoiceToken,
  startLiveVoiceConnection,
} from "./liveVoiceLifecycle";

const UPDATE_TOPIC = "morrow.live_voice.updated";

type LiveVoiceProps = {
  conversationId: string | null;
  onConversationUpdated?: () => void;
};

type VoiceAvailability = { enabled?: boolean; live_voice_enabled?: boolean };

type VoiceState = "hidden" | "idle" | "starting" | "connected" | "stopping";

function roomAdapter(): LiveVoiceRoomAdapter {
  const room = new Room({ adaptiveStream: true, dynacast: true });
  return {
    bind: handlers => {
      const subscribed = (track: { kind?: Track.Kind; attach?: () => HTMLElement }) => {
        if (track.kind === Track.Kind.Audio) handlers.onTrackSubscribed?.(track);
      };
      const unsubscribed = (track: { kind?: Track.Kind; detach?: () => HTMLElement[] }) => {
        if (track.kind === Track.Kind.Audio) handlers.onTrackUnsubscribed?.(track);
      };
      const disconnected = () => handlers.onDisconnected?.();
      const dataReceived = (_payload: Uint8Array, _participant?: unknown, _kind?: unknown, topic?: string) => {
        if (topic === UPDATE_TOPIC) handlers.onSessionUpdated?.();
      };
      room.on(RoomEvent.TrackSubscribed, subscribed);
      room.on(RoomEvent.TrackUnsubscribed, unsubscribed);
      room.on(RoomEvent.Disconnected, disconnected);
      room.on(RoomEvent.DataReceived, dataReceived);
      return () => {
        room.off(RoomEvent.TrackSubscribed, subscribed);
        room.off(RoomEvent.TrackUnsubscribed, unsubscribed);
        room.off(RoomEvent.Disconnected, disconnected);
        room.off(RoomEvent.DataReceived, dataReceived);
      };
    },
    connect: async (serverUrl, participantToken) => {
      await room.connect(serverUrl, participantToken);
    },
    publishMicrophone: async track => {
      await room.localParticipant.publishTrack(track as MediaStreamTrack, {
        source: Track.Source.Microphone,
      });
    },
    disconnect: async () => {
      await room.disconnect();
    },
  };
}

export default function LiveVoice({ conversationId, onConversationUpdated }: LiveVoiceProps) {
  const [enabled, setEnabled] = useState(false);
  const [state, setState] = useState<VoiceState>("hidden");
  const [message, setMessage] = useState("");
  const mountedRef = useRef(false);
  const startingRef = useRef(false);
  const controllerRef = useRef<AbortController | null>(null);
  const connectionRef = useRef<LiveVoiceConnection | null>(null);
  const audioContainerRef = useRef<HTMLDivElement | null>(null);
  const audioElementsRef = useRef(new Map<unknown, HTMLMediaElement>());

  function clearRemoteAudio() {
    for (const [track, element] of audioElementsRef.current) {
      const remoteTrack = track as { detach?: () => HTMLElement[] };
      remoteTrack.detach?.().forEach(item => item.remove());
      element.remove();
    }
    audioElementsRef.current.clear();
  }

  function attachRemoteAudio(track: unknown) {
    const remoteTrack = track as { attach?: () => HTMLElement; kind?: Track.Kind };
    const container = audioContainerRef.current;
    if (!container || remoteTrack.kind !== Track.Kind.Audio || !remoteTrack.attach) return;
    const element = remoteTrack.attach() as HTMLMediaElement;
    element.autoplay = true;
    element.setAttribute("playsinline", "true");
    container.appendChild(element);
    audioElementsRef.current.set(track, element);
  }

  function detachRemoteAudio(track: unknown) {
    const remoteTrack = track as { detach?: () => HTMLElement[] };
    remoteTrack.detach?.().forEach(element => element.remove());
    audioElementsRef.current.get(track)?.remove();
    audioElementsRef.current.delete(track);
  }

  useEffect(() => {
    mountedRef.current = true;
    let active = true;
    setEnabled(false);
    setState(conversationId ? "idle" : "hidden");
    setMessage("");
    if (conversationId) {
      void api<VoiceAvailability>("/api/voice/status")
        .then(status => {
          if (active && status.enabled === true && status.live_voice_enabled === true) {
            setEnabled(true);
            setState("idle");
          }
        })
        .catch(() => {
          if (active) {
            setEnabled(false);
            setState("hidden");
          }
        });
    }
    return () => {
      active = false;
      controllerRef.current?.abort();
      const connection = connectionRef.current;
      connectionRef.current = null;
      if (connection) void connection.stop();
      clearRemoteAudio();
    };
  }, [conversationId]);

  useEffect(() => () => {
    mountedRef.current = false;
    controllerRef.current?.abort();
    const connection = connectionRef.current;
    connectionRef.current = null;
    if (connection) void connection.stop();
    clearRemoteAudio();
  }, []);

  async function start() {
    if (!enabled || !conversationId || startingRef.current || connectionRef.current) return;
    startingRef.current = true;
    const controller = new AbortController();
    controllerRef.current = controller;
    setMessage("");
    setState("starting");
    try {
      if (!navigator.mediaDevices?.getUserMedia) throw new Error("Microphone access is unavailable");
      const connection = await startLiveVoiceConnection({
        getUserMedia: () => navigator.mediaDevices.getUserMedia({ audio: true }),
        requestToken: () => api<LiveVoiceToken>("/api/voice/token", {
          method: "POST",
          body: JSON.stringify({ conversation_id: conversationId }),
        }),
        createRoom: roomAdapter,
        signal: controller.signal,
        onTrackSubscribed: attachRemoteAudio,
        onTrackUnsubscribed: detachRemoteAudio,
        onDisconnected: () => {
          connectionRef.current = null;
          clearRemoteAudio();
          if (mountedRef.current) {
            setState("idle");
            setMessage("실시간 음성 연결이 끊겼습니다.");
          }
        },
        onSessionUpdated: () => onConversationUpdated?.(),
      });
      if (!mountedRef.current || controller.signal.aborted) {
        await connection.stop();
        return;
      }
      connectionRef.current = connection;
      setState("connected");
    } catch {
      clearRemoteAudio();
      if (mountedRef.current) {
        setState("idle");
        setMessage(controller.signal.aborted
          ? ""
          : "실시간 음성 연결에 실패했습니다. 마이크 권한과 네트워크를 확인해 주세요.");
      }
    } finally {
      startingRef.current = false;
      if (controllerRef.current === controller) controllerRef.current = null;
    }
  }

  async function stop() {
    if (state === "starting") {
      controllerRef.current?.abort();
      setState("idle");
      return;
    }
    const connection = connectionRef.current;
    if (!connection) return;
    setState("stopping");
    connectionRef.current = null;
    await connection.stop();
    clearRemoteAudio();
    if (mountedRef.current) setState("idle");
  }

  if (!enabled || !conversationId || state === "hidden") return null;
  const connecting = state === "starting" || state === "stopping";
  return <div className="voice-controls" aria-label="실시간 음성 대화">
    {state === "connected"
      ? <button type="button" className="secondary-btn" aria-label="실시간 음성 종료" onClick={() => { void stop(); }}>
          <PhoneOff className="icon" aria-hidden="true" />
          실시간 음성 종료
        </button>
      : <button
          type="button"
          className="secondary-btn"
          aria-label={state === "starting" ? "실시간 음성 연결 중" : "실시간 음성 시작"}
          onClick={() => { void start(); }}
          disabled={connecting}
        >
          <Mic className="icon" aria-hidden="true" />
          {state === "starting" ? "연결 중…" : state === "stopping" ? "종료 중…" : "실시간 음성 시작"}
        </button>}
    {message && <span className="muted" role="status" aria-live="polite">{message}</span>}
    <div ref={audioContainerRef} aria-hidden="true" />
  </div>;
}
