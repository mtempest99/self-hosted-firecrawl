# Telling your agents to use it

Agents use a tool more reliably when their standing instructions mention it. Paste this into `~/.claude/CLAUDE.md`,
`AGENTS.md` or your client's custom instructions, and adjust the cloud fallback to whatever you use:

```markdown
# Web research: local Firecrawl first

- **firecrawl-local** (MCP): my self-hosted Firecrawl. Free and private, no proxies. Stealth browser, local search,
  local LLM for `query`, json and summary.
- A cloud scraper with proxies is the fallback, and costs money.

1. For scrape, crawl, map, search and extraction, use the `firecrawl-local` tools first.
   - For one specific fact (phone, address, price, hours, yes/no), use `firecrawl_ask` (1-10 URLs) instead of reading
     the whole page. Check `verified`: false means the answer isn't backed by a quote on the page; scrape the page or
     try another source.
2. Local failures carry a `failureReason`:
   - `antibot`: use the cloud scraper for that URL, with a proxy.
   - `search_providers_empty`: local search is rate-limited; use cloud search or retry later.
   - `js_empty`: retry once locally with `waitFor: 5000`, then cloud.
   - `not_found` or `dns`: the URL is wrong. Fix it; don't escalate.
   - `timeout` or `engine_failed`: retry once locally, then cloud.
   Say when you switch to cloud, and why.
3. Keep crawls bounded: set `limit` (20-50 by default). Output is capped at about 150k characters (`data.truncated`).
4. Don't guess domains: search first, then scrape the URLs the search returns.
```

## Per-project labels

`/status` shows usage per agent. The Mac relay sends `X-Agent` (the Mac's name by default), and the server adds the
MCP client's name, so you see e.g. `laptop-via-claude-code`. To label one project separately:

```sh
claude mcp add firecrawl-myproject -s project -e FC_AGENT=myproject -- ~/.firecrawl-local/run-mcp.sh
```

REST callers send `X-Agent: <name>` themselves, or get a key of their own (`sudo bin/fc-key add myapp rest`), which
labels their usage by the key's name.
