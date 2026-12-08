import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const read = (relativePath) => readFile(resolve(here, relativePath), "utf8");
const manifest = JSON.parse(await read("../public/manifest.webmanifest"));
const worker = await read("../public/sw.js");
const register = await read("../app/PwaRegister.tsx");
const pushSettings = await read("../app/PushSettings.tsx");
const layout = await read("../app/layout.tsx");
const page = await read("../app/page.tsx");

// Node's built-in type stripping lets this test exercise the same cookie-aware API helper as the UI.
const { api } = await import("../lib/api.ts");

test("manifest declares a standalone app, root start URL, and correctly sized icons", async () => {
  assert.equal(manifest.name, "morrow — 개인 AI 비서");
  assert.equal(manifest.short_name, "morrow");
  assert.equal(manifest.start_url, "/");
  assert.equal(manifest.display, "standalone");
  assert.ok(manifest.icons.some((icon) => icon.sizes === "192x192" && icon.type === "image/png"));
  assert.ok(manifest.icons.some((icon) => icon.sizes === "512x512" && icon.type === "image/png"));
  for (const size of [192, 512]) {
    const png = await readFile(resolve(here, `../public/icons/icon-${size}.png`));
    assert.equal(png.subarray(0, 8).toString("hex"), "89504e470d0a1a0a");
    assert.equal(png.readUInt32BE(16), size);
    assert.equal(png.readUInt32BE(20), size);
  }
});

test("PWA registration is guarded by the explicit feature flag", () => {
  const effectBody = register.match(/useEffect\(\(\) => \{([\s\S]*?)\n\s*\}, \[\]\);/)?.[1];
  assert.ok(effectBody, "registration effect must be present");
  const runEffect = new Function("process", "navigator", effectBody);
  let registrations = 0;
  const fakeNavigator = {
    serviceWorker: {
      register() {
        registrations += 1;
        return Promise.resolve({});
      },
    },
  };

  runEffect({ env: {} }, fakeNavigator);
  assert.equal(registrations, 0, "registration must stay disabled unless NEXT_PUBLIC_PWA_ENABLED is 1");
  runEffect({ env: { NEXT_PUBLIC_PWA_ENABLED: "1" } }, fakeNavigator);
  assert.equal(registrations, 1);
  assert.match(page, /<PwaRegister\s*\/>/);
});

test("service worker handles only push receipt and notification clicks, without caching", () => {
  assert.match(worker, /addEventListener\("push"/);
  assert.match(worker, /addEventListener\("notificationclick"/);
  assert.doesNotMatch(worker, /addEventListener\("fetch"/);
  assert.doesNotMatch(worker, /caches\s*\.|CacheStorage|fetch\s*\(/i);
  assert.match(worker, /새 알림이 도착했습니다/);
  assert.match(worker, /body:\s*"새 알림이 도착했습니다\. 앱에서 확인해 주세요\."/);
});

test("layout links the manifest and sets the PWA theme color", () => {
  assert.match(layout, /manifest:\s*"\/manifest\.webmanifest"/);
  assert.match(layout, /themeColor:\s*"#f6f6f8"/);
});

test("subscription UI calls only the documented push config and subscribe endpoints", () => {
  assert.match(pushSettings, /api<PushConfig>\("\/api\/push\/config"\)/);
  assert.match(pushSettings, /api\("\/api\/push\/subscribe",\s*\{\s*method: "POST"/);
  assert.match(pushSettings, /api\("\/api\/push\/subscribe",\s*\{\s*method: "DELETE"/);
  assert.match(pushSettings, /keys: \{ p256dh: keys\.p256dh, auth: keys\.auth \}/);
  assert.doesNotMatch(pushSettings, /user_agent/);
  assert.match(pushSettings, /Notification\.requestPermission\(\)/);
  assert.match(pushSettings, /iPhone·iPad/);
});

test("push API helper sends mocked config, subscribe, and unsubscribe requests with cookie auth", async () => {
  const requests = [];
  const originalFetch = globalThis.fetch;
  const originalDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
  Object.defineProperty(globalThis, "document", {
    configurable: true,
    writable: true,
    value: { cookie: "morrow_csrf=csrf-test-token" },
  });
  globalThis.fetch = async (input, init = {}) => {
    requests.push({ url: String(input), init });
    return new Response(JSON.stringify({ ok: true }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  };

  try {
    await api("/api/push/config");
    await api("/api/push/subscribe", {
      method: "POST",
      body: JSON.stringify({ endpoint: "https://push.example.test/subscription", keys: { p256dh: "p256dh", auth: "auth" } }),
    });
    await api("/api/push/subscribe", {
      method: "DELETE",
      body: JSON.stringify({ endpoint: "https://push.example.test/subscription" }),
    });

    assert.equal(requests.length, 3);
    assert.deepEqual(requests.map(({ init }) => init.method || "GET"), ["GET", "POST", "DELETE"]);
    assert.deepEqual(requests.map(({ url }) => new URL(url, "http://localhost").pathname), [
      "/api/push/config",
      "/api/push/subscribe",
      "/api/push/subscribe",
    ]);
    for (const { init } of requests) {
      const headers = new Headers(init.headers);
      assert.equal(init.credentials, "same-origin");
      assert.equal(init.cache, "no-store");
      assert.equal(headers.get("X-CSRF-Token"), "csrf-test-token");
    }
    assert.deepEqual(JSON.parse(requests[1].init.body), {
      endpoint: "https://push.example.test/subscription",
      keys: { p256dh: "p256dh", auth: "auth" },
    });
    assert.deepEqual(JSON.parse(requests[2].init.body), { endpoint: "https://push.example.test/subscription" });
  } finally {
    globalThis.fetch = originalFetch;
    if (originalDocument) Object.defineProperty(globalThis, "document", originalDocument);
    else delete globalThis.document;
  }
});
