import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const api = await readFile(resolve(here, "../lib/api.ts"), "utf8");
const page = await readFile(resolve(here, "../app/page.tsx"), "utf8");
const legacySession = await readFile(resolve(here, "../lib/legacy-session.ts"), "utf8");
const legacyKey = ["personal", "agent", "token"].join("-");

assert.doesNotMatch(api, new RegExp(legacyKey));
assert.doesNotMatch(page, new RegExp(legacyKey));
assert.match(legacySession, new RegExp(legacyKey));
assert.deepEqual(
  [...legacySession.matchAll(/localStorage\.(\w+)\s*\(/g)].map(match => match[1]),
  ["removeItem"],
  "the legacy-session module must only remove the old localStorage entry",
);
assert.match(page, /clearLegacySessionToken\(\)/, "startup must remove the legacy token");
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

assert.match(page, /useState<"login" \| "signup">\("login"\)/, "auth screen must start in login mode");
assert.match(page, /\/api\/auth\/config/, "auth screen must load public signup configuration");
assert.match(page, /signupMode === "closed"[\s\S]*가입은 현재 닫혀 있습니다\./, "closed mode must show the closed-signup message");
assert.match(page, /signupMode === "open" \|\| signupMode === "invite"/, "only enabled signup modes may show the signup toggle");
assert.match(page, /invite_code:\s*inviteCode/, "invite mode must submit the invitation code");

console.log("auth-cookie contract: ok");
