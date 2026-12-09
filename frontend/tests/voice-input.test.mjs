import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

const componentUrl = new URL("../app/VoiceInput.tsx", import.meta.url);
const componentSource = await readFile(componentUrl, "utf8");

function loadVoice(api) {
  const { outputText } = ts.transpileModule(componentSource, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.ReactJSX,
      target: ts.ScriptTarget.ES2020,
      esModuleInterop: true,
    },
  });
  const module = { exports: {} };
  const localRequire = createRequire(componentUrl);
  const mockedRequire = specifier => specifier === "@/lib/api"
    ? { api, API_BASE: "" }
    : localRequire(specifier);
  new Function("require", "module", "exports", outputText)(mockedRequire, module, module.exports);
  return module.exports;
}

function renderVoiceView(voice, status, textToRead = "") {
  return renderToStaticMarkup(createElement(voice.VoiceInputView, {
    status,
    recording: false,
    reading: false,
    message: "",
    textToRead,
    onRecordStart() {},
    onRecordStop() {},
    onRead() {},
  }));
}

function renderVoiceInput(voice) {
  return renderToStaticMarkup(createElement(voice.default, {
    onTranscription() {},
    textToRead: "",
  }));
}

test("a disabled 404 status is requested once, fails closed silently, and leaves no controls", async () => {
  const calls = [];
  const voice = loadVoice(async path => {
    calls.push(path);
    throw Object.assign(new Error("not found"), { status: 404 });
  });
  const consoleErrors = [];
  const originalConsoleError = console.error;
  console.error = (...args) => consoleErrors.push(args);

  try {
    const status = await voice.loadVoiceStatus();
    assert.equal(status, null);
    assert.equal(await voice.loadVoiceStatus(), null);
    assert.deepEqual(calls, ["/api/voice/status"]);
    assert.equal(renderVoiceView(voice, status), "");
    assert.equal(renderVoiceInput(voice), "");
    assert.deepEqual(consoleErrors, []);
  } finally {
    console.error = originalConsoleError;
  }
});

test("a status network error is cached and does not trigger a second voice request", async () => {
  const calls = [];
  const voice = loadVoice(async path => {
    calls.push(path);
    throw new Error("network unavailable");
  });

  assert.equal(await voice.loadVoiceStatus(), null);
  assert.equal(await voice.loadVoiceStatus(), null);
  assert.deepEqual(calls, ["/api/voice/status"]);
  assert.equal(renderVoiceView(voice, null), "");
});

test("an enabled status exposes push-to-talk and answer read-aloud controls", async () => {
  const calls = [];
  const voice = loadVoice(async path => {
    calls.push(path);
    return { enabled: true, stt_configured: true, tts_configured: true, max_audio_seconds: 120 };
  });
  const status = await voice.loadVoiceStatus();
  const html = renderVoiceView(voice, status, "답변 내용");

  assert.match(html, /눌러서 말하기/);
  assert.match(html, /답변 읽어 주기/);
  assert.deepEqual(calls, ["/api/voice/status"]);
});

test("status loader honors configured flags and bounds the positive duration", async () => {
  const voice = loadVoice(async () => ({
    enabled: true,
    stt_configured: true,
    tts_configured: false,
    max_audio_seconds: 37,
  }));
  const result = await voice.loadVoiceStatus();

  assert.deepEqual(result, {
    enabled: true,
    stt_configured: true,
    tts_configured: false,
    max_audio_seconds: 37,
  });
});
