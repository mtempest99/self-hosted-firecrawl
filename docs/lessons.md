# Lessons and gotchas

Things that cost us time, so they don't cost you any.

## Firecrawl

- The v2.11 API image doesn't build from source; use the official GHCR image for the matching build, pinned by digest.
- `query`, `question` and `highlights` are hard-wired to Google's models; `ignoreRobotsTxt` needs an enterprise flag.
  Work around them outside Firecrawl instead of patching it (see [architecture.md](architecture.md)).
- Newer MCP clients send fields v2.11 rejects with "Unrecognized key". Strip unknown top-level fields and retry.
- Search returns an empty success when every provider fails. Turn that into an explicit error.

## Browser

- Measure, don't guess: build a benchmark from your agents' real failures and re-run it after every change.
  Camoufox alone took success from 44% to 79%.
- Firefox's memory grows under constant load until the kernel kills it at the container limit, leaving pages that
  wait forever while `/health` still answers. Docker doesn't restart a hung container; the watchdog does.
- "Recycle the browser when it's idle" never happens under load. Ours went 1,253 pages past its recycle point. Start
  a fresh browser for new pages instead, and close the old one when its last page finishes. Judge memory only once
  the old browser is gone, or its memory triggers another recycle straight away.
- `camoufox fetch` fails on file permissions when run as a non-root user; chown the fingerprint package in the
  Dockerfile.
- Report the status of the *last* main document. A 403 challenge that clears into real content is a 200.
- Run it under `tini` with `init: true`, or browser processes pile up as zombies.

## Search

- Upstream SearXNG defaults change silently (Bing disabled, Wikipedia needing a contact URL). Every engine you rely
  on needs a smoke-test assertion, not just a config line.
- Hosted search has hourly and weekly limits. A one-off bulk job can burn a week's allowance in days; give bulk jobs
  their own budget.
- Blind-judge search quality. Our first impression of SearXNG was very different from its measured score.

## LLM answers

- Main-content extraction drops headers and footers, which is exactly where phone numbers and addresses live. Give the
  model the whole page.
- Small models make up plausible facts. Ask for verbatim quotes and check them against the page in code; a quote
  check is cheap and catches the made-up phone number.
- Ollama's OpenAI-compatible API ignores structured-output schemas: put the schema in the instructions, validate the
  JSON, retry.

## nginx and Docker

- Set `resolver 127.0.0.11` and use a variable in `proxy_pass`, or nginx caches a container's IP and returns 502 after
  that container restarts. Long key maps need `map_hash_bucket_size 128`.
- Test the egress firewall with hostnames that resolve to private IPs (e.g. nip.io), not raw private IPs, which URL
  validation rejects before the firewall is ever reached.

## Testing and updates

- A JavaScript-rendering test must look for text that appears only after rendering: strip `<script>` tags from the raw
  HTML first, or the test passes falsely.
- In `set -e` shell scripts, `grep -c` returning 0 exits the script.
- Same-day image tags collide in an updater; include minutes in the build stamp.
- Don't install a release the day it ships. Wait 7 days, check the stack is healthy *before* changing it, and retry a
  failed smoke test once before rolling back.
- An unattended job that hides its errors can fail for weeks unnoticed: on failure, print which service and its last log
  lines. Ours was only a moved health check (`/v0/health/liveness` became `/health/liveness` in newer builds).
- Compare two versions at the same time. Sites change, so last month's benchmark is not a baseline.

## Browser service

- Put a hard limit around the whole page load, including closing it. Per-call timeouts miss the calls that have none.
- Drop work whose caller has given up. Otherwise a backlog feeds itself: every page finishes minutes late, for nobody.
- Write shared cookie files to a temporary file and rename. Two pages saving at once corrupt them.
