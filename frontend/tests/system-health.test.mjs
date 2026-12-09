import assert from "node:assert/strict";
import test from "node:test";
import { isApiConnected, systemStatusText } from "../lib/system-health.ts";

const healthResponse = {
  model_reachable: true,
  search_reachable: false,
  embeddings_reachable: false,
  vector_store_available: true,
};

test("a successful health response without a status field shows the API as connected", () => {
  assert.equal("status" in healthResponse, false);
  assert.equal(isApiConnected(healthResponse), true);
  assert.equal(systemStatusText(healthResponse), "AI 연결됨");
});

test("a reachable API without a configured model is not shown as disconnected", () => {
  assert.equal(isApiConnected({ ...healthResponse, model_reachable: false }), true);
  assert.equal(systemStatusText({ ...healthResponse, model_reachable: false }), "데모 모드");
});

test("a failed health request keeps the connection warning", () => {
  assert.equal(isApiConnected(null), false);
  assert.equal(systemStatusText(null), "API 연결 확인");
});
