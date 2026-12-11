# The API: what the front door adds

The server speaks Firecrawl's v2 API at `https://<server>`, so Firecrawl's SDKs and the MCP server work with it. Every
request needs `Authorization: Bearer <key>` (keys: `sudo bin/fc-key add <client> [full|rest]`). Send
`X-Agent: <name>` to label usage on `/status`; without it, usage is labelled with the key's client name.

## Failure reasons

Every failure carries a `failureReason`, so the caller knows what to do next:

| failureReason | Meaning | What to do |
|---|---|---|
| `antibot` | A bot wall, challenge page or refusal; or a site that blocked 3+ times recently (fail-fast for 6 h) | Use a cloud scraper with a proxy; don't retry here |
| `js_empty` | The page came back nearly empty | Retry once with `waitFor: 5000` |
| `dns` | The host doesn't exist (checked by the front door) | Fix the URL |
| `not_found` | 404 or 410 | Fix the URL |
| `timeout`, `engine_failed`, `http_5xx` | Transient | Retry once later |
| `llm_error` | Only the AI part failed; the page content is still there | Read the page instead |
| `search_providers_empty` | Every search provider failed or is rate-limited (HTTP 503) | Retry later or use cloud search |
| `bad_request`, `unsupported` | The request or file type can't be handled | Fix the request |

## Scrape

- **Retries:** a thin page is retried with `waitFor: 3000`, then with `onlyMainContent: false`; the better result wins
  (`data.frontdoorNote` says so). Transient errors are retried once.
- **Per-site memory:** sites that needed a wait get one straight away next time; sites that block repeatedly fail
  fast.
- **Politeness:** at most 2 concurrent requests per host.
- **Cache:** identical scrapes are served from cache for 12 hours; `maxAge` (ms) asks for fresher, `maxAge: 0` always
  fetches.
- **Caps:** markdown, HTML and raw HTML are cut at `maxChars` (default 150,000; `0` = no cap), with
  `data.truncated: true`. Image and link lists are de-duplicated.

## Ask: a short answer with checked quotes

```sh
curl -s https://<server>/v2/ask -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/contact", "question": "What is their phone number?"}'
```

```json
{"success": true,
 "data": {"answer": "01234 567890", "found": true, "verified": true,
          "quotes": [{"text": "Call us on 01234 567890", "url": "https://example.com/contact"}]},
 "frontdoor": {"sources": [{"url": "https://example.com/contact", "ok": true}], "secs": 6.2}}
```

- `url` or `urls` (1-10 pages), `question`, optional `scrapeOptions`. Pages are scraped through the normal path
  (cache, retries) and read whole, headers and footers included.
- **Every quote is checked against the page text**, ignoring markdown, spacing, case, curly quotes and dash styles
  (`...` gaps are allowed). Quotes that aren't there are removed and listed in `frontdoor.warnings`.
- `found`: the pages answer the question at all. `verified`: found, and at least one quote checked out. An answer
  that is found but not verified isn't backed by the page: treat it with care.
- Pages that can't be read are listed in `frontdoor.sources`. If none can be read, it fails with that page's
  `failureReason`.
- MCP: the `firecrawl_ask` tool takes the same arguments.

## AI formats on a scrape

`query`/`question`, `highlights`, `summary` and `json` work locally:

- `query`/`question` → `data.answer`, plus `data.answerFound`, `data.answerVerified` and `data.answerQuotes`, checked as
  for Ask. `highlights` that aren't really on the page are dropped.
- **The whole page is read** unless you set `onlyMainContent` yourself (`data.llmWholePage: true`): contact details,
  prices and hours usually sit in headers and footers that main-content extraction removes. Pages longer than the
  model budget keep their start and end (`data.llmTruncated: true`).
- `json`, `summary` and `/v2/extract` go through Firecrawl to the bridge's LLM, which enforces JSON output.

## Search

Answered by Firecrawl through the bridge (see [search.md](search.md)). Fields this Firecrawl version rejects are
removed; when every provider is empty you get HTTP 503 `search_providers_empty` instead of an empty success.

## Map

When a site has no sitemap and map finds fewer than 10 links, links are collected from the start page and up to 5
linked pages (`fallback: links-crawl`).

## Status and stats

| Path | What |
|---|---|
| `/healthz` | Liveness, no key needed |
| `/status` | HTML dashboard: usage and estimated savings, by agent, failure reasons, hosts, providers, last update. In a browser, log in as `firecrawl` with a `full` key as the password. |
| `/stats` | The same as JSON |
| `/health/providers` | API, browsers, containers and search/LLM providers |
