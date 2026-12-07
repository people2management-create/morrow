import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const api = await readFile(resolve(here, "../lib/api.ts"), "utf8");
const page = await readFile(resolve(here, "../app/page.tsx"), "utf8");

assert.doesNotMatch(api, /personal-agent-token/);
assert.doesNotMatch(page, /personal-agent-token/);
assert.doesNotMatch(api, /Authorization/);
assert.doesNotMatch(page, /Authorization/);
assert.match(page, /api<User>\("\/api\/me"\)/, "bootstrap must restore the session through /api/me");
assert.match(api, /credentials:\s*["']same-origin["']/g, "API requests must include same-origin credentials");
assert.match(api, /morrow_csrf/, "API helper must read the CSRF cookie");
assert.match(api, /X-CSRF-Token/, "API helper must send the CSRF header");
assert.match(api, /streamApi[\s\S]*?requestHeaders\(/, "streamApi must use the CSRF header helper");
assert.match(api, /streamApi[\s\S]*?credentials:\s*["']same-origin["']/, "streamApi must include same-origin credentials");
assert.match(api, /export async function fetchImage[\s\S]*?credentials:\s*["']same-origin["']/, "image helper must include same-origin credentials");
assert.match(page, /onAuthenticated\(result\.user\)/, "auth callback must use the returned user");
assert.match(page, /api\("\/api\/auth\/logout",\s*\{\s*method:\s*["']POST["']\s*\}\)/, "logout must call the cookie-backed API");
assert.match(page, /setUser\(null\)/, "logout must clear local UI auth state");
assert.match(page, /localStorage\.(getItem|setItem)\(IMAGE_MODEL_STORAGE_KEY/, "the separate image-model storage key must remain");

console.log("auth-cookie contract: ok");
