export type LiveVoiceTrack = { stop: () => void };
export type LiveVoiceStream = {
  getAudioTracks: () => LiveVoiceTrack[];
  getTracks: () => LiveVoiceTrack[];
};

export type LiveVoiceToken = {
  server_url: string;
  participant_token: string;
  expires_in_seconds: number;
};

export type LiveVoiceRoomHandlers = {
  onTrackSubscribed?: (track: unknown) => void;
  onTrackUnsubscribed?: (track: unknown) => void;
  onDisconnected?: () => void;
  onSessionUpdated?: () => void;
};

export type LiveVoiceRoomAdapter = {
  bind: (handlers: LiveVoiceRoomHandlers) => () => void;
  connect: (serverUrl: string, participantToken: string) => Promise<void>;
  publishMicrophone: (track: LiveVoiceTrack) => Promise<void>;
  disconnect: () => Promise<void>;
};

export type LiveVoiceConnection = {
  stop: () => Promise<void>;
};

export async function startLiveVoiceConnection(options: {
  getUserMedia: () => Promise<LiveVoiceStream>;
  requestToken: () => Promise<LiveVoiceToken>;
  createRoom: () => LiveVoiceRoomAdapter;
  signal?: AbortSignal;
  onTrackSubscribed?: (track: unknown) => void;
  onTrackUnsubscribed?: (track: unknown) => void;
  onDisconnected?: () => void;
  onSessionUpdated?: () => void;
}): Promise<LiveVoiceConnection> {
  let stream: LiveVoiceStream | null = null;
  let room: LiveVoiceRoomAdapter | null = null;
  let unbind = () => {};
  let stopped = false;
  let aborted = options.signal?.aborted ?? false;
  let intentionalStop = false;

  let cleanup: (disconnectRoom?: boolean) => Promise<void>;
  const onAbort = () => {
    aborted = true;
    if (stream) void cleanup();
  };
  const throwIfAborted = () => {
    if (aborted || options.signal?.aborted) {
      const error = new Error("Live voice start was cancelled");
      error.name = "AbortError";
      throw error;
    }
  };
  const throwIfStopped = () => {
    throwIfAborted();
    if (stopped) throw new Error("Live voice connection ended during startup");
  };

  cleanup = async (disconnectRoom = true) => {
    if (stopped) return;
    stopped = true;
    if (disconnectRoom) intentionalStop = true;
    options.signal?.removeEventListener("abort", onAbort);
    unbind();
    stream?.getTracks().forEach(track => {
      try { track.stop(); } catch {}
    });
    stream = null;
    if (disconnectRoom && room) {
      try { await room.disconnect(); } catch {}
    }
  };

  options.signal?.addEventListener("abort", onAbort, { once: true });
  try {
    throwIfAborted();
    stream = await options.getUserMedia();
    throwIfAborted();
    const microphone = stream.getAudioTracks()[0];
    if (!microphone) throw new Error("Microphone audio is unavailable");

    const token = await options.requestToken();
    throwIfAborted();
    if (!/^wss:\/\//i.test(token.server_url) || !token.participant_token) {
      throw new Error("Live voice server response is invalid");
    }

    room = options.createRoom();
    unbind = room.bind({
      onTrackSubscribed: options.onTrackSubscribed,
      onTrackUnsubscribed: options.onTrackUnsubscribed,
      onDisconnected: () => {
        if (intentionalStop) return;
        void cleanup(false).finally(() => options.onDisconnected?.());
      },
      onSessionUpdated: options.onSessionUpdated,
    });
    await room.connect(token.server_url, token.participant_token);
    throwIfStopped();
    await room.publishMicrophone(microphone);
    throwIfStopped();

    return {
      stop: async () => {
        options.signal?.removeEventListener("abort", onAbort);
        await cleanup();
      },
    };
  } catch (error) {
    options.signal?.removeEventListener("abort", onAbort);
    await cleanup();
    throw error;
  }
}
