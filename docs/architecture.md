# Architecture

## The one design rule

**Everything must survive updates.** No upstream image is patched. All our logic lives in our own small containers
that talk to Firecrawl only through its public REST API and its browser-service contract. Every feature gets a smoke
test, and the weekly updater rolls back if any test fails.

```
clients ──443──> gateway (nginx: TLS + per-client keys)
                   └─> frontdoor (Python, standard library only)
                        ├─> Firecrawl api + workers ──> stealth-browser (Camoufox) ──fallback──> playwright-service (Chromium)
                        │                          └──> bridge ──> Parallel / Ollama Cloud / SearXNG  (search, LLM)
                        └─> firecrawl-mcp (official MCP server, Streamable HTTP, served at /mcp)
```

| Container | Role |
|---|---|
| `gateway` | nginx: TLS from a local CA, per-client keys (`full` or `rest` scope), hides the queue admin UI |
| `frontdoor` | Retries, `failureReason`, cache, caps, map fallback, Ask, answers for AI formats, stats, MCP proxy |
| `api` | Firecrawl v2.11, official published image, pinned by digest |
| `stealth-browser` | Camoufox implementing Firecrawl's playwright-service API (`POST /scrape`) |
| `playwright-service` | Stock Chromium service, built from Firecrawl's source; fallback only |
| `bridge` | Holds the search and LLM keys. A SearXNG-compatible `/search` (Firecrawl's `SEARXNG_ENDPOINT`) and an OpenAI-compatible `/v1` (Firecrawl's `OPENAI_BASE_URL`). Firecrawl never sees the real keys. |
| `searxng` | Local metasearch, the last-resort search provider |
| `firecrawl-mcp` | Official `firecrawl-mcp` npm package in HTTP mode, served from the server so every client shares it |
| `redis`, `rabbitmq`, `nuq-postgres` | Firecrawl's queue and state |

## Which Firecrawl

- The `apps/api` Docker Compose stack of [firecrawl/firecrawl](https://github.com/firecrawl/firecrawl), release
  **v2.11.0**, not the lighter `apps/local`.
- Building the API image from source fails at this version (Rust git dependencies), so the **official GHCR image** for
  the matching build (2.11.1) is used, pinned by digest. Playwright-service and NuQ Postgres are built from the tag.

## What v2.11 hard-wires, and the workaround (no patching)

| Limitation | Workaround |
|---|---|
| `query`, `question` and `highlights` formats call Google/Vertex models only | The front door removes them, scrapes markdown and answers with our LLM, with checked quotes |
| `ignoreRobotsTxt` needs an enterprise flag, so **crawl** obeys robots.txt | Scrape and batch scrape don't check it; use map + batch scrape for pages a crawl skips |
| Strict request validation rejects fields newer clients send | The front door drops unknown top-level fields and retries once |
| Search returns an empty success when providers fail | The front door returns HTTP 503 `search_providers_empty` with per-provider status |
| Search ignores `tbs` (date filter) with a SearXNG backend | The front door passes the start date to the bridge, which applies it (see `search.md`) |
| PDFs without `.pdf` in the URL come back as raw bytes from the browser service | The browser spots them by content type and hands them to Firecrawl's own parsers |
| The stock browser leaks "HeadlessChrome" | Camoufox replaces it as the browser service |

## The stealth browser

Camoufox is an anti-detect Firefox build with a Playwright wrapper. A small aiohttp service implements Firecrawl's
browser-service contract, so Firecrawl uses it via `PLAYWRIGHT_MICROSERVICE_URL`:

- headful on a virtual display (Xvfb), Windows fingerprint, locale and timezone from the IP, human-like input,
  WebRTC blocked; caller-supplied user agents are ignored because they'd contradict the fingerprint;
- cookies kept per registrable domain, so repeat visits look like a returning visitor;
- smart waits: DOM ready, network idle (up to 5 s), text stable (up to 6 s), up to 15 s for challenge pages;
- the status reported is the last main document's, so a challenge that clears reports the real page;
- media and fonts blocked; 5 pages at once, 4 cores, 10 GB memory limit by default (8 pages, 6 cores, 14 GB on
  12 vCPU / 32 GB);
- **recycled without interruption**: every 200 pages, or when memory passes 60% of its limit, a fresh browser takes
  new pages and the old one closes as soon as its last page finishes;
- **hard time limits**: many browser calls have no timeout, so a frozen page could hold its slot forever. Each page is
  stopped 15 s after its own timeout, three such stops replace the browser, and a request that couldn't get a page
  before its timeout is dropped instead of loaded for a caller who has gone;
- falls back to Chromium only when Camoufox itself errors, not on a site's own network errors.

## Networks

- **backend:** api, browsers, database, queue. **llm:** gateway, frontdoor, api, bridge, SearXNG, MCP.
- The browsers are **not** on `llm`, so JavaScript on a hostile page can't reach the bridge (which holds keys), the
  front door or the MCP server. The API is the only container on both.
- An **egress firewall** (`bin/egress-firewall.sh`, in Docker's `DOCKER-USER` chain, re-applied whenever Docker
  starts) lets containers reach the public internet only: private, CGNAT, link-local and reserved ranges are refused,
  so a crawled page can't make the browser probe your LAN.

## Sizing

8 vCPU, 24 GB RAM, 160 GB disk to start; about 46 GB of disk is used. Settings for 12 vCPU / 32 GB and for 16 GB
are in `.env.example`.

Measured with the benchmark at 12 requests at once: going from 8 vCPU / 5 pages to 12 vCPU / 8 pages cut the run
time by 17% (median page 25 s → 21 s). Below about 9 requests at once the extra capacity changes little: pages
spend their time waiting on websites, not on the server.
