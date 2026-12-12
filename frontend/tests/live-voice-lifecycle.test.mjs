import assert from "node:assert/strict";
import test from "node:test";
import { startLiveVoiceConnection } from "../app/liveVoiceLifecycle.ts";

function fakeStream() {
  const calls = { stopped: 0 };
  const track = { stop: () => { calls.stopped += 1; } };
  return {
    calls,
    track,
    stream: { getAudioTracks: () => [track], getTracks: () => [track] },
  };
}

function fakeRoom({ connectError, publishError, disconnectDuringConnect } = {}) {
  const calls = { connected: null, published: null, disconnects: 0, unbound: 0 };
  let handlers;
  const room = {
    calls,
    handlers: () => handlers,
    adapter: {
      bind(value) {
        handlers = value;
        return () => { calls.unbound += 1; };
      },
      async connect(serverUrl, token) {
        calls.connected = { serverUrl, token };
        if (connectError) throw connectError;
        if (disconnectDuringConnect) handlers?.onDisconnected?.();
      },
      async publishMicrophone(track) {
        calls.published = track;
        if (publishError) throw publishError;
      },
      async disconnect() {
        calls.disconnects += 1;
        handlers?.onDisconnected?.();
      },
    },
  };
  return room;
}

const token = { server_url: "wss://voice.example.test", participant_token: "opaque-token", expires_in_seconds: 600 };

function optionsFor({ stream, room, requestToken = async () => token, getUserMedia = async () => stream.stream, signal, onDisconnected } = {}) {
  return {
    getUserMedia,
    requestToken,
    createRoom: () => room.adapter,
    signal,
    onDisconnected,
  };
}

test("explicit start connects and publishes only the microphone, then stop releases it quietly", async () => {
  const stream = fakeStream();
  const room = fakeRoom();
  let permissionRequests = 0;
  let disconnectNotices = 0;
  const connection = await startLiveVoiceConnection(optionsFor({
    stream,
    room,
    getUserMedia: async () => { permissionRequests += 1; return stream.stream; },
    onDisconnected: () => { disconnectNotices += 1; },
  }));

  assert.equal(permissionRequests, 1);
  assert.deepEqual(room.calls.connected, { serverUrl: token.server_url, token: token.participant_token });
  assert.equal(room.calls.published, stream.track);

  await connection.stop();
  assert.equal(stream.calls.stopped, 1);
  assert.equal(room.calls.disconnects, 1);
  assert.equal(room.calls.unbound, 1);
  assert.equal(disconnectNotices, 0, "intentional disconnect must not look like a network failure");
});

test("permission denial fails before requesting a token or constructing a room", async () => {
  let tokenRequests = 0;
  let roomCreations = 0;
  await assert.rejects(startLiveVoiceConnection({
    getUserMedia: async () => { throw new Error("permission denied"); },
    requestToken: async () => { tokenRequests += 1; return token; },
    createRoom: () => { roomCreations += 1; return fakeRoom().adapter; },
  }), /permission denied/);
  assert.equal(tokenRequests, 0);
  assert.equal(roomCreations, 0);
});

test("token failure immediately stops the acquired microphone", async () => {
  const stream = fakeStream();
  const room = fakeRoom();
  await assert.rejects(startLiveVoiceConnection(optionsFor({
    stream,
    room,
    requestToken: async () => { throw new Error("token unavailable"); },
  })), /token unavailable/);
  assert.equal(stream.calls.stopped, 1);
  assert.equal(room.calls.disconnects, 0);
});

test("invalid non-WSS token response releases microphone before room creation", async () => {
  const stream = fakeStream();
  let roomCreations = 0;
  await assert.rejects(startLiveVoiceConnection({
    getUserMedia: async () => stream.stream,
    requestToken: async () => ({ ...token, server_url: "ws://insecure.example.test" }),
    createRoom: () => { roomCreations += 1; return fakeRoom().adapter; },
  }), /response is invalid/);
  assert.equal(stream.calls.stopped, 1);
  assert.equal(roomCreations, 0);
});

test("connection failure unbinds listeners, disconnects the room, and stops the microphone", async () => {
  const stream = fakeStream();
  const room = fakeRoom({ connectError: new Error("connect failed") });
  await assert.rejects(startLiveVoiceConnection(optionsFor({ stream, room })), /connect failed/);
  assert.equal(stream.calls.stopped, 1);
  assert.equal(room.calls.disconnects, 1);
  assert.equal(room.calls.unbound, 1);
});

test("remote disconnect during startup stops the microphone before publishing", async () => {
  const stream = fakeStream();
  const room = fakeRoom({ disconnectDuringConnect: true });
  let disconnectNotices = 0;
  await assert.rejects(startLiveVoiceConnection(optionsFor({
    stream,
    room,
    onDisconnected: () => { disconnectNotices += 1; },
  })), /ended during startup/);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(stream.calls.stopped, 1);
  assert.equal(room.calls.published, null);
  assert.equal(room.calls.disconnects, 0, "the room already disconnected remotely");
  assert.equal(room.calls.unbound, 1);
  assert.equal(disconnectNotices, 1);
});

test("cancellation while permission is pending stops a stream that resolves later", async () => {
  const stream = fakeStream();
  const controller = new AbortController();
  let resolvePermission;
  let tokenRequests = 0;
  const pendingPermission = new Promise(resolve => { resolvePermission = resolve; });
  const starting = startLiveVoiceConnection({
    getUserMedia: () => pendingPermission,
    requestToken: async () => { tokenRequests += 1; return token; },
    createRoom: () => fakeRoom().adapter,
    signal: controller.signal,
  });

  controller.abort();
  resolvePermission(stream.stream);
  await assert.rejects(starting, error => error.name === "AbortError");
  assert.equal(stream.calls.stopped, 1);
  assert.equal(tokenRequests, 0);
});

test("remote disconnect releases the microphone and notifies the UI once", async () => {
  const stream = fakeStream();
  const room = fakeRoom();
  let disconnectNotices = 0;
  await startLiveVoiceConnection(optionsFor({
    stream,
    room,
    onDisconnected: () => { disconnectNotices += 1; },
  }));

  room.handlers().onDisconnected();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(stream.calls.stopped, 1);
  assert.equal(room.calls.disconnects, 0, "the room already disconnected remotely");
  assert.equal(room.calls.unbound, 1);
  assert.equal(disconnectNotices, 1);
});

test("microphone publish failure tears down the room and microphone", async () => {
  const stream = fakeStream();
  const room = fakeRoom({ publishError: new Error("publish failed") });
  await assert.rejects(startLiveVoiceConnection(optionsFor({ stream, room })), /publish failed/);
  assert.equal(stream.calls.stopped, 1);
  assert.equal(room.calls.disconnects, 1);
  assert.equal(room.calls.unbound, 1);
});
