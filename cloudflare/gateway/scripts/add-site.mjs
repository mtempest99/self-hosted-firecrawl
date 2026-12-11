#!/usr/bin/env node
// Make a token for one site and print the wrangler command that stores its record.
//   node scripts/add-site.mjs <site-name> [endpoints, default scrape,search,map,ask] [daily cap, default 500]
// The token is shown once: put it in that site's own secrets (wrangler secret put FIRECRAWL_GATEWAY_TOKEN).
// The gateway stores only its SHA-256, so the KV namespace never holds a usable token.
// Revoke: wrangler kv key delete --binding SITES "token:<hash>"   (or set "disabled": true)
import { randomBytes, createHash } from "node:crypto";

const [site, allowArg = "scrape,search,map,ask", capArg = "500"] = process.argv.slice(2);
if (!site || !/^[a-z0-9][a-z0-9-]{0,40}$/.test(site)) {
  console.error("usage: node scripts/add-site.mjs <site-name: a-z 0-9 -> [endpoints] [daily cap]");
  process.exit(64);
}
const allowed = new Set(["scrape", "search", "map", "ask", "extract", "crawl"]);
const allow = allowArg.split(",").map((s) => s.trim()).filter(Boolean);
for (const a of allow) if (!allowed.has(a)) { console.error(`unknown endpoint ${a}; choose from ${[...allowed]}`); process.exit(64); }
const dailyCap = parseInt(capArg, 10);

const token = "fcg_" + randomBytes(24).toString("base64url");
const hash = createHash("sha256").update(token).digest("hex");
const record = JSON.stringify({ site, allow, dailyCap });

console.log(`Token for ${site} (shown once):\n  ${token}\n`);
console.log("Store the record:");
console.log(`  npx wrangler kv key put --binding SITES --remote "token:${hash}" '${record}'`);
