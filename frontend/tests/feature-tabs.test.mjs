import assert from "node:assert/strict";
import test from "node:test";
import {
  clearFeatureTabAvailabilityCache,
  probeFeatureTabs,
} from "../app/featureTabs.ts";

function fakeFetch(statuses, calls) {
  return async (url, options) => {
    calls.push({ url, options });
    const path = new URL(url, "http://localhost").pathname;
    const status = statuses[path];
    if (status instanceof Error) throw status;
    return { status };
  };
}

test("feature tabs show only on HTTP 200 and cache the result for the session", async () => {
  clearFeatureTabAvailabilityCache();
  const calls = [];
  const fetcher = fakeFetch({
    "/api/tasks": 404,
    "/api/memory/topics": 403,
    "/api/admin/metrics": 200,
    "/api/channels/status": 200,
    "/api/subagents/status": 404,
  }, calls);

  const first = probeFeatureTabs("user-session-1", fetcher);
  const second = probeFeatureTabs("user-session-1", async () => { throw new Error("cache miss"); });
  assert.strictEqual(second, first);
  assert.deepEqual(await first, { tasks: false, topics: false, metrics: true, channels: true, subagents: false });
  assert.equal(calls.length, 5);
  assert.ok(calls.every(call => call.options.method === "GET"));
  assert.ok(calls.every(call => call.options.credentials === "same-origin"));
  assert.ok(calls.every(call => call.options.cache === "no-store"));
});

test("network errors fail closed and are cached", async () => {
  clearFeatureTabAvailabilityCache();
  const calls = [];
  const fetcher = fakeFetch({
    "/api/tasks": new Error("offline"),
    "/api/memory/topics": 200,
    "/api/admin/metrics": new Error("offline"),
    "/api/channels/status": new Error("offline"),
    "/api/subagents/status": 200,
  }, calls);

  assert.deepEqual(await probeFeatureTabs("user-session-2", fetcher), {
    tasks: false,
    topics: true,
    metrics: false,
    channels: false,
    subagents: true,
  });
  assert.deepEqual(await probeFeatureTabs("user-session-2", async () => ({ status: 200 })), {
    tasks: false,
    topics: true,
    metrics: false,
    channels: false,
    subagents: true,
  });
  assert.equal(calls.length, 5);
});

test("a different session probes independently and logout can clear cached flags", async () => {
  clearFeatureTabAvailabilityCache();
  const calls = [];
  await probeFeatureTabs("user-session-a", fakeFetch({
    "/api/tasks": 200,
    "/api/memory/topics": 200,
    "/api/admin/metrics": 403,
    "/api/channels/status": 200,
    "/api/subagents/status": 200,
  }, calls));
  await probeFeatureTabs("user-session-b", fakeFetch({
    "/api/tasks": 404,
    "/api/memory/topics": 404,
    "/api/admin/metrics": 403,
    "/api/channels/status": 404,
    "/api/subagents/status": 404,
  }, calls));
  assert.equal(calls.length, 10);

  clearFeatureTabAvailabilityCache();
  const afterLogout = [];
  assert.deepEqual(await probeFeatureTabs("user-session-a", fakeFetch({
    "/api/tasks": 404,
    "/api/memory/topics": 404,
    "/api/admin/metrics": 403,
    "/api/channels/status": 404,
    "/api/subagents/status": 404,
  }, afterLogout)), { tasks: false, topics: false, metrics: false, channels: false, subagents: false });
  assert.equal(afterLogout.length, 5);
});
