# self-hosted-firecrawl

**Self-hosted [Firecrawl](https://github.com/firecrawl/firecrawl) for AI agents, on one home or office server.** A
stealth browser that gets past far more bot walls than stock Firecrawl, an MCP endpoint for Claude Code, Claude
Desktop and Codex, answers with quotes checked against the page, budget-capped web search, weekly self-updates with
automatic rollback, and a **Cloudflare Worker gateway** so the sites you host on Cloudflare can scrape and search
through it too.

Free to run apart from optional search and LLM providers, private, and built only from Firecrawl's unmodified
images plus small containers of our own, so upstream upgrades stay clean.

```
AI agents (Claude Code, Claude Desktop, Codex)        your Cloudflare sites (Workers, Pages, cron)
   │ MCP over HTTPS (key in the macOS Keychain)          │ per-site token
   │                                                     ▼
   │                                    Cloudflare Worker gateway (caps, allow-lists)
   │                                                     │ Cloudflare Tunnel + Access service token
   ▼                                                     ▼
gateway (nginx: TLS, per-client keys) ──> frontdoor (retries, failureReason, cache, Ask, stats, MCP)
                                             ├──> Firecrawl API v2.11 ──> stealth browser (Camoufox) ──fallback──> Chromium
                                             ├──> bridge: search (Parallel → Ollama → SearXNG) and LLM (Ollama Cloud)
                                             └──> firecrawl-mcp (official MCP server, filtered to what works locally)
Egress firewall: containers reach the public internet only, never your LAN.
```

## Why

Hosted scraping APIs charge per page, and agents doing research burn through pages fast. Stock self-hosted
Firecrawl is free but its headless Chromium is easy to spot, many of its AI features are hard-wired to Google's
models, and it fails silently. This project fixes that without forking Firecrawl.

**Measured on 220 real URLs taken from agents' logs** (most had already failed a plain fetch):

| | Stock Firecrawl | This stack |
|---|---|---|
| Overall scrape success | 44% | **79%** |
| Sites that blocked bots | 18% | **85%** |
| JavaScript pages that came back empty | 60% | **85%** |
| Pages that already worked (control) | 87% | 97% |

In daily use it handles about 85% of all agent fetching; the rest gets a clear `failureReason` so the agent knows
when a proxy service is actually worth paying for.

## What you get

- **Stealth browser:** [Camoufox](https://github.com/daijro/camoufox) (anti-detect Firefox) on a virtual display,
  with a Windows fingerprint, per-site cookies, smart waits for challenge pages, and a watchdog that restarts it if it
  hangs or its memory runs away. Firecrawl uses it through its own browser-service contract: one environment variable.
- **A front door** in front of Firecrawl's API:
  - a `failureReason` on every failure (`antibot`, `js_empty`, `dns`, `not_found`, `timeout`, ...), so agents know
    whether to retry, fix the URL or escalate;
  - retries for thin pages and transient errors, per-site memory, fail-fast for sites that always block, 2 requests per
    host at most, a 12-hour scrape cache and a 150k-character output cap;
  - a map fallback for sites without a sitemap.
- **Ask: answers you can trust.** `POST /v2/ask` or the MCP tool `firecrawl_ask` returns a short answer to one
  question about 1-10 pages, with up to 3 quotes that **the server checks are really on the page**. `verified: true`
  means the answer is backed by the page; a made-up phone number doesn't survive. The `query` format gets the same
  checks. AI formats read the whole page (headers and footers included), where contact details usually live.
- **Search with a budget:** Parallel's Search API first (about $1 per 1,000 searches, with a monthly cap the server
  enforces, free credit included), then Ollama web search, then a tuned local SearXNG. Circuit breakers per provider.
- **MCP for agents:** the official `firecrawl-mcp` server runs on the server, filtered to the tools that work locally,
  plus `firecrawl_ask`. Each Mac runs only a small relay. Usage is attributed per machine and per app on `/status`.
- **Operations:** a smoke test of about 30 checks; weekly updates that follow official releases at least 7 days old,
  check the stack first, retry the smoke test once and roll back automatically; a side-by-side "candidate lane" that
  benchmarks newer Firecrawl builds without touching production; daily backups and auto-heal.
- **Security:** two private Docker networks (the browsers can't reach the front door, keys or MCP), an egress firewall
  that blocks every private address, per-client keys with a restricted scope for apps, TLS from a local CA.

## Cloudflare: give your sites a scraper

If you host sites on Cloudflare Workers or Pages, they can't reach a server on your LAN, and running a browser in a
Worker is limited and billed. The gateway in [`cloudflare/gateway`](cloudflare/gateway) solves both:

- **No open ports.** A [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/)
  connects out from your network, and [Cloudflare Access](https://developers.cloudflare.com/cloudflare-one/policies/access/)
  admits only requests carrying a service token.
- **One controller, many sites.** The Worker holds the Access token and the Firecrawl key. Each site gets its own
  token with its own allowed endpoints and daily cap, and shows up by name on `/status`. Revoke a site without
  touching the others.
- **A residential IP and a real browser.** Pages fetched from your home connection by Camoufox are blocked far less
  often than requests from data-centre IPs.
- **Free.** Workers' free tier, Tunnel and Access (up to 50 users) cost nothing; the scraping runs on your hardware.
- Honest about limits: Cloudflare cuts proxied requests at 100 s, so the gateway times out cleanly at 90 s, and crawls
  are asynchronous (start, then poll). Call it from background jobs, not page renders: a home server can go offline.

The gateway has its own test suite (`npm test`, no Cloudflare account needed). Setup: [docs/cloudflare.md](docs/cloudflare.md).

## Quick start

On a fresh Ubuntu 24.04 VM (8 vCPU / 24 GB / 160 GB suggested; 16 GB works at lower concurrency):

```sh
git clone https://github.com/mtempest99/self-hosted-firecrawl.git
cd self-hosted-firecrawl
sudo ./install.sh            # asks for your Ollama Cloud key; Parallel is optional
```

Then connect a Mac:

```sh
FC_HOST=<server address> FC_SSH=<you>@<server address> zsh client/setup-mac.sh
```

Full instructions: [docs/install.md](docs/install.md).

## Documentation

| | |
|---|---|
| [docs/install.md](docs/install.md) | Requirements, installing, keys, connecting clients |
| [docs/architecture.md](docs/architecture.md) | How the pieces fit, and the one design rule |
| [docs/api.md](docs/api.md) | What the front door adds: failure reasons, Ask, caps, cache |
| [docs/search.md](docs/search.md) | Search providers, budget, and what we learned testing them |
| [docs/cloudflare.md](docs/cloudflare.md) | Tunnel, Access and the Worker gateway |
| [docs/operations.md](docs/operations.md) | Updates, rollback, watchdog, backups, benchmark |
| [docs/agents.md](docs/agents.md) | Rules to paste into `CLAUDE.md` / `AGENTS.md` |
| [docs/lessons.md](docs/lessons.md) | Gotchas we hit, so you don't |

## Status

The services, scripts and settings here run daily on a home server (since November 2026) for AI research agents and a
content pipeline, pinned to Firecrawl v2.11. Two parts are newer and have less mileage:
- **`install.sh`** packages that setup for a fresh machine; it hasn't yet been run end to end on a clean VM. Issues
  and fixes welcome.
- **The Cloudflare gateway** passes its own test suite; it hasn't carried production traffic yet.

## Licence

MIT for this repository. Firecrawl is AGPL-3.0 and is used unmodified: its published API image, and two images built
from its source at a pinned tag. Camoufox, SearXNG and the other components keep their own licences.
