import assert from "node:assert/strict";
import fs from "node:fs";
import Module from "node:module";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import ts from "typescript";

const frontendDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const componentPath = path.join(frontendDir, "app", "TasksPanel.tsx");
const apiPath = path.join(frontendDir, "lib", "api.ts");

function compileAndLoad(filename) {
  const source = fs.readFileSync(filename, "utf8");
  const output = ts.transpileModule(source, {
    compilerOptions: {
      target: ts.ScriptTarget.ES2022,
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.ReactJSX,
      esModuleInterop: true,
    },
    fileName: filename,
  }).outputText;
  const loaded = new Module(filename);
  loaded.filename = filename;
  loaded.paths = Module._nodeModulePaths(path.dirname(filename));
  loaded._compile(output, filename);
  return loaded.exports;
}

function treeText(node) {
  if (node === null || node === undefined || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(treeText).join("");
  return treeText(node.props?.children);
}

function findNodes(tree, predicate, matches = []) {
  if (tree === null || tree === undefined || typeof tree !== "object") return matches;
  if (Array.isArray(tree)) {
    for (const child of tree) findNodes(child, predicate, matches);
    return matches;
  }
  if (predicate(tree)) matches.push(tree);
  findNodes(tree.props?.children, predicate, matches);
  return matches;
}

function setup({ fetchHandler, confirm = () => true } = {}) {
  const previous = {
    fetch: globalThis.fetch,
    window: globalThis.window,
    document: globalThis.document,
  };
  const calls = [];
  const timers = new Map();
  const clearedTimers = [];
  const listeners = new Map();
  const confirmMessages = [];
  let nextTimerId = 1;
  const document = {
    cookie: "",
    visibilityState: "visible",
    addEventListener(name, callback) { listeners.set(name, callback); },
    removeEventListener(name, callback) {
      if (listeners.get(name) === callback) listeners.delete(name);
    },
  };
  const window = {
    confirm(message) { confirmMessages.push(message); return confirm(message); },
    setInterval(callback, delay) {
      const id = nextTimerId++;
      timers.set(id, { callback, delay });
      return id;
    },
    clearInterval(id) { clearedTimers.push(id); timers.delete(id); },
  };
  const jsonResponse = (value, status = 200) => new Response(JSON.stringify(value), {
    status,
    headers: { "content-type": "application/json" },
  });
  globalThis.document = document;
  globalThis.window = window;
  globalThis.fetch = async (url, options = {}) => {
    const parsed = new URL(String(url), "http://localhost");
    const call = {
      url: `${parsed.pathname}${parsed.search}`,
      method: options.method || "GET",
      options,
      body: options.body ? JSON.parse(String(options.body)) : undefined,
    };
    calls.push(call);
    const response = fetchHandler
      ? await fetchHandler(call, jsonResponse)
      : jsonResponse([]);
    return response;
  };

  const stateSlots = [];
  const effectSlots = [];
  const pendingEffects = [];
  let hookIndex = 0;
  const sameDeps = (left, right) => left && right && left.length === right.length
    && left.every((value, index) => Object.is(value, right[index]));
  const react = {
    useState(initial) {
      const index = hookIndex++;
      if (!stateSlots[index]) stateSlots[index] = { value: typeof initial === "function" ? initial() : initial };
      const slot = stateSlots[index];
      return [slot.value, (next) => { slot.value = typeof next === "function" ? next(slot.value) : next; }];
    },
    useRef(initial) {
      const index = hookIndex++;
      if (!stateSlots[index]) stateSlots[index] = { current: initial };
      return stateSlots[index];
    },
    useCallback(callback, deps) {
      const index = hookIndex++;
      const previousCallback = stateSlots[index];
      if (!previousCallback || !sameDeps(previousCallback.deps, deps)) {
        stateSlots[index] = { callback, deps };
      }
      return stateSlots[index].callback;
    },
    useEffect(callback, deps) {
      const index = hookIndex++;
      const previousEffect = effectSlots[index];
      if (!previousEffect || !sameDeps(previousEffect.deps, deps)) {
        previousEffect?.cleanup?.();
        effectSlots[index] = { callback, deps, cleanup: null };
        pendingEffects.push(index);
      }
    },
  };
  const jsxRuntime = {
    Fragment: Symbol.for("react.fragment"),
    jsx(type, props, key) { return { type, props: props || {}, key: key ?? null }; },
    jsxs(type, props, key) { return { type, props: props || {}, key: key ?? null }; },
  };
  const apiExports = compileAndLoad(apiPath);
  const originalLoad = Module._load;
  Module._load = function (request, parent, isMain) {
    if (request === "react") return react;
    if (request === "react/jsx-runtime") return jsxRuntime;
    if (request === "@/lib/api") return apiExports;
    if (request === "./tasks.css") return {};
    return originalLoad.call(this, request, parent, isMain);
  };
  let componentExports;
  try {
    componentExports = compileAndLoad(componentPath);
  } finally {
    Module._load = originalLoad;
  }

  function render() {
    hookIndex = 0;
    return componentExports.default();
  }
  function flushEffects() {
    while (pendingEffects.length) {
      const index = pendingEffects.shift();
      const effect = effectSlots[index];
      effect.cleanup = effect.callback() || null;
    }
  }
  function unmount() {
    for (const effect of effectSlots) effect?.cleanup?.();
  }
  function restore() {
    unmount();
    globalThis.fetch = previous.fetch;
    if (previous.window === undefined) delete globalThis.window;
    else globalThis.window = previous.window;
    if (previous.document === undefined) delete globalThis.document;
    else globalThis.document = previous.document;
  }
  return { calls, timers, clearedTimers, listeners, confirmMessages, document, render, flushEffects, unmount, restore };
}

const task = (overrides = {}) => ({
  id: "task-1",
  conversation_id: null,
  title: "분기별 보고서 조사",
  prompt: "최근 시장 자료를 찾아 요약해 주세요.",
  status: "running",
  waiting_reason: null,
  result_text: null,
  error: null,
  attempt: 1,
  steered_count: 0,
  cancel_requested: false,
  created_at: "2026-12-09T00:00:00Z",
  updated_at: "2026-12-09T00:01:00Z",
  started_at: "2026-12-09T00:00:10Z",
  finished_at: null,
  ...overrides,
});

const tick = () => new Promise((resolve) => setImmediate(resolve));


test("목록·이벤트 상세 조회와 steer·cancel 요청이 실제 API 계약을 따른다", async (t) => {
  let currentTask = task();
  const harness = setup({
    fetchHandler: async (call, json) => {
      if (call.url === "/api/tasks?limit=100" && call.method === "GET") return json([currentTask]);
      if (call.url === "/api/tasks/task-1/events?after_seq=0" && call.method === "GET") {
        return json([{ seq: 1, kind: "started", message: "조사를 시작했습니다.", data: {}, created_at: "2026-12-09T00:00:10Z" }]);
      }
      if (call.url === "/api/tasks/task-1/steer" && call.method === "POST") {
        currentTask = task({ steered_count: 1 });
        return json(currentTask);
      }
      if (call.url === "/api/tasks/task-1/cancel" && call.method === "POST") {
        currentTask = task({ status: "canceled", cancel_requested: true, finished_at: "2026-12-09T00:02:00Z" });
        return json(currentTask);
      }
      return json({ detail: `예상하지 못한 요청: ${call.method} ${call.url}` }, 404);
    },
  });
  t.after(harness.restore);

  let tree = harness.render();
  harness.flushEffects();
  await tick();
  tree = harness.render();
  const taskButton = findNodes(tree, (node) => node.type === "button" && treeText(node).includes("분기별 보고서 조사"))[0];
  assert.ok(taskButton, "작업 목록의 항목을 렌더링해야 한다");
  taskButton.props.onClick();
  tree = harness.render();
  harness.flushEffects();
  await tick();
  tree = harness.render();

  assert.ok(treeText(tree).includes("조사를 시작했습니다."), "선택한 작업의 이벤트를 보여야 한다");
  const listCall = harness.calls.find((call) => call.url === "/api/tasks?limit=100");
  const eventCall = harness.calls.find((call) => call.url === "/api/tasks/task-1/events?after_seq=0");
  assert.equal(listCall.method, "GET");
  assert.equal(listCall.options.credentials, "same-origin");
  assert.equal(listCall.options.cache, "no-store");
  assert.equal(eventCall.method, "GET");

  const textarea = findNodes(tree, (node) => node.type === "textarea")[0];
  textarea.props.onChange({ target: { value: "표에 최근 3년 추세도 추가해 주세요." } });
  tree = harness.render();
  const form = findNodes(tree, (node) => node.type === "form")[0];
  form.props.onSubmit({ preventDefault() {} });
  await tick();
  tree = harness.render();
  const steerCall = harness.calls.find((call) => call.url === "/api/tasks/task-1/steer");
  assert.equal(steerCall.method, "POST");
  assert.deepEqual(steerCall.body, { message: "표에 최근 3년 추세도 추가해 주세요." });

  const cancelButton = findNodes(tree, (node) => node.type === "button" && treeText(node).includes("작업 취소"))[0];
  assert.ok(cancelButton);
  cancelButton.props.onClick();
  await tick();
  const cancelCall = harness.calls.find((call) => call.url === "/api/tasks/task-1/cancel");
  assert.equal(harness.confirmMessages.length, 1, "취소 전에 확인을 받아야 한다");
  assert.equal(cancelCall.method, "POST");
  assert.equal(cancelCall.body, undefined);
});


test("패널 언마운트 시 5초 폴링과 가시성 리스너를 정리한다", async (t) => {
  const harness = setup({ fetchHandler: async (_call, json) => json([]) });
  t.after(harness.restore);
  harness.render();
  harness.flushEffects();
  await tick();

  assert.equal(harness.timers.size, 1);
  const [timerId, timer] = [...harness.timers.entries()][0];
  assert.equal(timer.delay, 5_000);
  assert.ok(harness.listeners.has("visibilitychange"));
  const callsBeforeUnmount = harness.calls.length;
  harness.unmount();
  assert.equal(harness.clearedTimers[0], timerId);
  assert.equal(harness.listeners.size, 0);
  timer.callback();
  await tick();
  assert.equal(harness.calls.length, callsBeforeUnmount, "정리된 화면에서 추가 요청을 보내지 않아야 한다");
});


test("API 오류를 화면에 한국어 오류 상태로 표시한다", async (t) => {
  const harness = setup({
    fetchHandler: async (_call, json) => json({ detail: "작업 목록을 불러오지 못했습니다." }, 503),
  });
  t.after(harness.restore);
  harness.render();
  harness.flushEffects();
  await tick();
  const tree = harness.render();
  const alert = findNodes(tree, (node) => node.props?.role === "alert")[0];
  assert.ok(alert);
  assert.equal(treeText(alert), "작업 목록을 불러오지 못했습니다.");
});
