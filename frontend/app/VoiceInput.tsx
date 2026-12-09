"use client";

import { useEffect, useRef, useState } from "react";
import { Mic, Volume2 } from "lucide-react";
import { API_BASE, api } from "@/lib/api";

export type VoiceStatus = {
  enabled: boolean;
  stt_configured: boolean;
  tts_configured: boolean;
  max_audio_seconds: number;
};

type VoiceInputProps = {
  onTranscription: (text: string) => void;
  textToRead: string;
};

type VoiceInputViewProps = {
  status: VoiceStatus | null;
  recording: boolean;
  reading: boolean;
  message: string;
  textToRead: string;
  onRecordStart: () => void;
  onRecordStop: () => void;
  onRead: () => void;
};

let voiceStatusPromise: Promise<VoiceStatus | null> | null = null;

export function loadVoiceStatus(
  request: (path: string) => Promise<unknown> = api,
): Promise<VoiceStatus | null> {
  if (!voiceStatusPromise) voiceStatusPromise = loadVoiceStatusOnce(request);
  return voiceStatusPromise;
}

async function loadVoiceStatusOnce(
  request: (path: string) => Promise<unknown>,
): Promise<VoiceStatus | null> {
  try {
    const value = await request("/api/voice/status") as Partial<VoiceStatus>;
    if (value.enabled !== true) return null;
    return {
      enabled: true,
      stt_configured: value.stt_configured === true,
      tts_configured: value.tts_configured === true,
      max_audio_seconds: Number.isFinite(value.max_audio_seconds) && Number(value.max_audio_seconds) > 0
        ? Number(value.max_audio_seconds)
        : 120,
    };
  } catch {
    // A 404 or other status failure is expected when voice is off; fail closed silently.
    return null;
  }
}

export function VoiceInputView({
  status,
  recording,
  reading,
  message,
  textToRead,
  onRecordStart,
  onRecordStop,
  onRead,
}: VoiceInputViewProps) {
  if (!status?.enabled) return null;

  return <div className="voice-controls" aria-label="음성 입력과 읽어 주기">
    {status.stt_configured
      ? <button
          type="button"
          className="secondary-btn"
          aria-label={recording ? "녹음 중, 버튼을 놓으면 전사합니다" : "눌러서 말하기"}
          aria-pressed={recording}
          onPointerDown={onRecordStart}
          onPointerUp={onRecordStop}
          onPointerCancel={onRecordStop}
          onPointerLeave={onRecordStop}
          onKeyDown={event => {
            if ((event.code === "Space" || event.code === "Enter") && !event.repeat) {
              event.preventDefault();
              onRecordStart();
            }
          }}
          onKeyUp={event => {
            if (event.code === "Space" || event.code === "Enter") {
              event.preventDefault();
              onRecordStop();
            }
          }}
        >
          <Mic className="icon" aria-hidden="true" />
          {recording ? "녹음 중 · 놓으면 전사" : "눌러서 말하기"}
        </button>
      : <span className="muted" role="status">음성 인식 서버가 설정되지 않았습니다.</span>}
    {status.tts_configured && textToRead.trim() && <button
      type="button"
      className="secondary-btn"
      aria-label={reading ? "답변을 읽어 주는 중" : "마지막 답변 읽어 주기"}
      onClick={onRead}
      disabled={reading}
    >
      <Volume2 className="icon" aria-hidden="true" />
      {reading ? "읽어 주는 중…" : "답변 읽어 주기"}
    </button>}
    {message && <span className="muted" role="status" aria-live="polite">{message}</span>}
  </div>;
}

function recordedAudioType(recorder: MediaRecorder, chunks: Blob[]): string | null {
  const value = (recorder.mimeType || chunks.find(chunk => chunk.type)?.type || "").split(";", 1)[0].toLowerCase();
  return ["audio/webm", "audio/mp4", "audio/m4a", "audio/x-m4a", "audio/wav", "audio/x-wav", "audio/wave"].includes(value)
    ? value
    : null;
}

function audioFilename(mediaType: string): string {
  const extension = mediaType === "audio/webm" ? "webm"
    : mediaType.includes("wav") || mediaType === "audio/wave" ? "wav"
      : "m4a";
  return `recording.${extension}`;
}

function csrfToken(): string {
  if (typeof document === "undefined") return "";
  const match = document.cookie.match(/(?:^|;\s*)morrow_csrf=([^;]*)/);
  return match ? decodeURIComponent(match[1]) : "";
}

export default function VoiceInput({ onTranscription, textToRead }: VoiceInputProps) {
  const [status, setStatus] = useState<VoiceStatus | null>(null);
  const [recording, setRecording] = useState(false);
  const [reading, setReading] = useState(false);
  const [message, setMessage] = useState("");
  const recorderRef = useRef<MediaRecorder | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const startingRef = useRef(false);
  const stopRequestedRef = useRef(false);
  const maxDurationTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const audioUrlRef = useRef<string | null>(null);

  useEffect(() => {
    let active = true;
    void loadVoiceStatus().then(result => { if (active) setStatus(result); });
    return () => {
      active = false;
      if (maxDurationTimerRef.current) clearTimeout(maxDurationTimerRef.current);
      if (recorderRef.current?.state === "recording") recorderRef.current.stop();
      streamRef.current?.getTracks().forEach(track => track.stop());
      audioRef.current?.pause();
      if (audioUrlRef.current) URL.revokeObjectURL(audioUrlRef.current);
    };
  }, []);

  function stopRecording() {
    stopRequestedRef.current = true;
    if (maxDurationTimerRef.current) {
      clearTimeout(maxDurationTimerRef.current);
      maxDurationTimerRef.current = null;
    }
    const recorder = recorderRef.current;
    if (recorder && recorder.state !== "inactive") recorder.stop();
  }

  async function startRecording() {
    if (!status?.enabled || !status.stt_configured || startingRef.current || recorderRef.current) return;
    startingRef.current = true;
    stopRequestedRef.current = false;
    setMessage("");
    try {
      if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") {
        throw new Error("이 브라우저에서는 음성 녹음을 사용할 수 없습니다.");
      }
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      streamRef.current = stream;
      const supportedType = ["audio/webm;codecs=opus", "audio/mp4", "audio/webm"]
        .find(type => typeof MediaRecorder.isTypeSupported === "function" && MediaRecorder.isTypeSupported(type));
      const recorder = new MediaRecorder(stream, supportedType ? { mimeType: supportedType } : undefined);
      const chunks: Blob[] = [];
      recorder.ondataavailable = event => { if (event.data.size > 0) chunks.push(event.data); };
      recorder.onstop = () => {
        if (maxDurationTimerRef.current) {
          clearTimeout(maxDurationTimerRef.current);
          maxDurationTimerRef.current = null;
        }
        recorderRef.current = null;
        stream.getTracks().forEach(track => track.stop());
        streamRef.current = null;
        setRecording(false);
        const mediaType = recordedAudioType(recorder, chunks);
        const blob = new Blob(chunks, mediaType ? { type: mediaType } : undefined);
        if (!mediaType || blob.size === 0) {
          setMessage("녹음된 오디오 형식을 확인할 수 없습니다.");
          return;
        }
        const form = new FormData();
        form.append("audio", blob, audioFilename(mediaType));
        void api<{ text: string }>("/api/voice/transcribe", { method: "POST", body: form })
          .then(result => {
            if (result.text?.trim()) {
              onTranscription(result.text.trim());
              setMessage("전사 내용을 입력창에 채웠습니다. 확인한 뒤 직접 보내 주세요.");
            } else {
              setMessage("전사 결과가 비어 있습니다.");
            }
          })
          .catch(error => { setMessage(error instanceof Error ? error.message : "음성을 전사하지 못했습니다."); });
      };
      recorder.onerror = () => {
        if (maxDurationTimerRef.current) {
          clearTimeout(maxDurationTimerRef.current);
          maxDurationTimerRef.current = null;
        }
        setMessage("음성을 녹음하지 못했습니다.");
        stream.getTracks().forEach(track => track.stop());
        streamRef.current = null;
        recorderRef.current = null;
        setRecording(false);
      };
      recorder.start();
      recorderRef.current = recorder;
      setRecording(true);
      maxDurationTimerRef.current = setTimeout(stopRecording, status.max_audio_seconds * 1000);
      if (stopRequestedRef.current) stopRecording();
    } catch (error) {
      streamRef.current?.getTracks().forEach(track => track.stop());
      streamRef.current = null;
      setMessage(error instanceof Error ? error.message : "마이크를 사용할 수 없습니다.");
    } finally {
      startingRef.current = false;
    }
  }

  async function readAnswer() {
    if (!status?.tts_configured || !textToRead.trim() || reading) return;
    setMessage("");
    setReading(true);
    try {
      audioRef.current?.pause();
      if (audioUrlRef.current) URL.revokeObjectURL(audioUrlRef.current);
      const csrf = csrfToken();
      const response = await fetch(`${API_BASE}/api/voice/speak`, {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: {
          "Content-Type": "application/json",
          ...(csrf ? { "X-CSRF-Token": csrf } : {}),
        },
        body: JSON.stringify({ text: textToRead }),
      });
      if (!response.ok) {
        let detail = `음성 합성 요청에 실패했습니다 (${response.status}).`;
        try {
          const payload = await response.json() as { detail?: string };
          if (payload.detail) detail = payload.detail;
        } catch {}
        throw new Error(detail);
      }
      const url = URL.createObjectURL(await response.blob());
      audioUrlRef.current = url;
      const player = new Audio(url);
      audioRef.current = player;
      player.onended = () => {
        if (audioUrlRef.current) URL.revokeObjectURL(audioUrlRef.current);
        audioUrlRef.current = null;
        audioRef.current = null;
        setReading(false);
      };
      player.onerror = () => {
        if (audioUrlRef.current) URL.revokeObjectURL(audioUrlRef.current);
        audioUrlRef.current = null;
        audioRef.current = null;
        setReading(false);
        setMessage("받은 음성을 재생하지 못했습니다.");
      };
      await player.play();
    } catch (error) {
      if (audioUrlRef.current) URL.revokeObjectURL(audioUrlRef.current);
      audioUrlRef.current = null;
      audioRef.current = null;
      setReading(false);
      setMessage(error instanceof Error ? error.message : "답변을 읽어 주지 못했습니다.");
    }
  }

  return <VoiceInputView
    status={status}
    recording={recording}
    reading={reading}
    message={message}
    textToRead={textToRead}
    onRecordStart={() => { void startRecording(); }}
    onRecordStop={stopRecording}
    onRead={() => { void readAnswer(); }}
  />;
}
