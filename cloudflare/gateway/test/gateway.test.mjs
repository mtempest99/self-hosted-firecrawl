// Runs the gateway Worker in Node against a fake upstream. No Cloudflare account needed:  node --test test/*.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import worker from "../src/index.js";

const sha = async (s) => [...new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s)))]
  .map((b) => b.toString(16).padStart(2, "0")).join("");

function kv(init = {}) {
  const m = new Map(Object.entries(init));
  return { get: async (k, t) => (m.has(k) ? (t === "json" ? JSON.parse(m.get(k)) : m.get(k)) : null),
           put: async (k, v) => void m.set(k, v), _m: m };
}

async function setup(records = {}) {
  const sites = {};
  for (const [tok, rec] of Object.entries(records)) sites[`token:${await sha(tok)}`] = JSON.stringify(rec);
  return { UPSTREAM: "https://fc.example.test", FIRECRAWL_KEY: "fc-key", CF_ACCESS_CLIENT_ID: "id",
           CF_ACCESS_CLIENT_SECRET: "secret", UPSTREAM_TIMEOUT_MS: "300", SITES: kv(sites), USAGE: kv() };
}

let seen = [];
function mockUpstream(handler) {
  seen = [];
  globalThis.fetch = async (url, init) => { seen.push({ url, init }); return handler(url, init); };
}
const ok = () => new Response(JSON.stringify({ success: true, data: {} }), { headers: { "content-type": "application/json" } });
const req = (path, token, method = "POST", body = '{"url":"https://example.com"}') =>
  new Request("https://gw.example.test" + path, { method, headers: token ? { authorization: `Bearer ${token}` } : {}, body: method === "POST" ? body : undefined });

const SITE = { site: "rinks", allow: ["scrape", "search", "crawl"], dailyCap: 2 };

test("valid token is forwarded with the gateway's own credentials and site label", async () => {
  const env = await setup({ t1: SITE }); mockUpstream(ok);
  const r = await worker.fetch(req("/v2/scrape", "t1"), env, {});
  assert.equal(r.status, 200);
  assert.equal(seen[0].url, "https://fc.example.test/v2/scrape");
  const h = seen[0].init.headers;
  assert.equal(h.get("authorization"), "Bearer fc-key");
  assert.equal(h.get("cf-access-client-id"), "id");
  assert.equal(h.get("cf-access-client-secret"), "secret");
  assert.equal(h.get("x-agent"), "cf-rinks");
  assert.equal(r.headers.get("x-gateway-site"), "rinks");
});

test("missing, unknown and disabled tokens are refused without calling upstream", async () => {
  const env = await setup({ t1: SITE, t2: { ...SITE, disabled: true } }); mockUpstream(ok);
  for (const t of [null, "nope", "t2"]) assert.equal((await worker.fetch(req("/v2/scrape", t), env, {})).status, 401);
  assert.equal(seen.length, 0);
});

test("endpoints outside the token's allow-list are refused", async () => {
  const env = await setup({ t1: SITE }); mockUpstream(ok);
  const r = await worker.fetch(req("/v2/ask", "t1"), env, {});
  assert.equal(r.status, 403);
  assert.equal((await r.json()).failureReason, "forbidden");
  assert.equal(seen.length, 0);
});

test("unknown paths are not proxied", async () => {
  const env = await setup({ t1: SITE }); mockUpstream(ok);
  assert.equal((await worker.fetch(req("/admin/queues", "t1", "GET"), env, {})).status, 404);
  assert.equal((await worker.fetch(req("/mcp", "t1"), env, {})).status, 404);
  assert.equal(seen.length, 0);
});

test("daily cap: counts requests, refuses past the cap, crawl polling is free", async () => {
  const env = await setup({ t1: SITE }); mockUpstream(ok);
  assert.equal((await worker.fetch(req("/v2/scrape", "t1"), env, {})).status, 200);
  assert.equal((await worker.fetch(req("/v2/crawl", "t1"), env, {})).status, 200);
  const over = await worker.fetch(req("/v2/search", "t1"), env, {});
  assert.equal(over.status, 429);
  assert.equal((await over.json()).failureReason, "daily_cap");
  const poll = await worker.fetch(req("/v2/crawl/0123456789abcdef0123456789abcdef", "t1", "GET"), env, {});
  assert.equal(poll.status, 200);
  assert.equal(seen.length, 3);
});

test("slow upstream returns a clean 504 timeout", async () => {
  const env = await setup({ t1: SITE });
  mockUpstream((url, init) => new Promise((_, rej) => init.signal.addEventListener("abort", () => rej(Object.assign(new Error("aborted"), { name: "AbortError" })))));
  const r = await worker.fetch(req("/v2/scrape", "t1"), env, {});
  assert.equal(r.status, 504);
  assert.equal((await r.json()).failureReason, "timeout");
});

test("unreachable upstream returns 502 upstream_unreachable", async () => {
  const env = await setup({ t1: SITE }); mockUpstream(async () => { throw new TypeError("fetch failed"); });
  const r = await worker.fetch(req("/v2/scrape", "t1"), env, {});
  assert.equal(r.status, 502);
  assert.equal((await r.json()).failureReason, "upstream_unreachable");
});

test("Access login redirect or HTML page is reported as an auth problem, not passed through", async () => {
  const env = await setup({ t1: SITE });
  mockUpstream(async () => new Response(null, { status: 302, headers: { location: "https://team.cloudflareaccess.com/login" } }));
  assert.equal((await (await worker.fetch(req("/v2/scrape", "t1"), env, {})).json()).failureReason, "upstream_auth");
  mockUpstream(async () => new Response("<html>login</html>", { status: 200, headers: { "content-type": "text/html" } }));
  assert.equal((await (await worker.fetch(req("/v2/scrape", "t1"), env, {})).json()).failureReason, "upstream_auth");
});

test("upstream failures (e.g. failureReason antibot) pass through unchanged", async () => {
  const env = await setup({ t1: SITE });
  mockUpstream(async () => new Response(JSON.stringify({ success: false, failureReason: "antibot" }), { status: 422, headers: { "content-type": "application/json" } }));
  const r = await worker.fetch(req("/v2/scrape", "t1"), env, {});
  assert.equal(r.status, 422);
  assert.equal((await r.json()).failureReason, "antibot");
});
