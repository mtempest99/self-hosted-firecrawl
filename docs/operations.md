# Operations

## Weekly updates with rollback

`bin/update.sh` runs every Sunday (`firecrawl-update.timer`). Dry run: `sudo bin/update.sh --check`.

**What it follows:**
- Firecrawl: official GitHub **releases** only, and only once a release is **7 days old** (`MIN_AGE_DAYS`). It never
  downgrades, and it skips a release that changes the queue database (`apps/nuq-postgres`) for a manual upgrade.
- `firecrawl-mcp`: the newest version at least 7 days old.
- Rebuilt every week: the stealth browser (fresh base, newest compatible Camoufox build), Playwright and the queue
  database image. Refreshed: nginx, Redis, RabbitMQ, Python and SearXNG digests.

**How it applies them:**
1. If nothing changed, it records `nothing_new` and stops.
2. **Baseline:** it runs the full smoke test *before* changing anything. If the running stack already fails, an update
   can't be judged, so it changes nothing (`baseline_failing`).
3. Backup, deploy, wait for every container to be healthy.
4. Full smoke test, **retried once after 60 s** to rule out a fluke.
5. On failure it **rolls back** to the previous versions (still on disk) and checks again (`rolled_back`).

Each run's result, with the version changes, goes to `/var/log/firecrawl/update-status.json` and shows on `/status`
("Last automatic update").

## Candidate lane

`bin/candidate-test.sh` (Wednesdays) starts the newest official Firecrawl build that is at least 3 days old in an
isolated side stack, with its own networks and CPU cores, benchmarks it and the current stack at the same time (in
opposite page order), writes the comparison to `bench/candidate-latest.txt`, and tears it down. If the side stack won't
start, the report says which service failed and shows its last log lines. It **never switches production**. Adopt a candidate only when it
benchmarks better on your own URLs.

`--stealth-image <image>` tests a different browser image instead, for example a newer Camoufox.

## Logs

`/var/log/firecrawl` rotates daily and keeps 14 days (`/etc/logrotate.d/firecrawl`).

## Auto-heal and the browser watchdog

`bin/autoheal.sh` runs every 2 minutes. It:
- restarts containers Docker reports as unhealthy;
- restarts the API if RabbitMQ restarted underneath it;
- writes a health snapshot for `/status`;
- runs `bin/browser-watchdog.py`.

Docker restarts crashed containers, but not a browser that hangs while still answering its health check. Under
constant load Firefox's memory grows until the kernel kills it at the container limit, and pages in progress then wait
forever. The watchdog restarts the stealth browser when:
- all page slots are busy (or `/health` is unreachable) and no scrape has finished for 10 minutes, or
- its memory passes 85% of its limit. The browser normally replaces itself at 60% without interrupting anything,
  so this is only a backstop.

It restarts at most once per 30 minutes, logs to `/var/log/firecrawl/autoheal.log`, and the smoke test checks it is
running. Test it without restarting anything:

```sh
sudo WATCHDOG_DRY_RUN=1 WATCHDOG_FAKE_MEM_GIB=13 python3 bin/browser-watchdog.py
```

## Backups

`bin/backup.sh` runs daily and keeps the newest 8 in `backups/` (root only). Each holds the configuration, `.env`,
secrets, TLS, our code and a dump of the queue database. **It contains every secret**: copy it only somewhere private.

Restore on a fresh install: unpack `config.tar.gz` into `/opt/firecrawl`, run `sudo ./install.sh --no-smoke`, then
`sudo bin/smoke-test.sh`.

## Benchmark

```sh
sudo cp bench/bench.example.json bench/bench.json    # then replace with your own URLs
sudo bin/bench.py before
# ...make a change...
sudo bin/bench.py after
```

Build the list from your agents' real requests, especially ones a plain fetch fails on, grouped by how they failed
(`ok`, `js_empty`, `antibot`, `engine_fail`, `error`, `transient`). The benchmark is only as good as its list.

## Logs and stats

| Where | What |
|---|---|
| `/status`, `/stats` | Usage and estimated savings, per agent, failure reasons, hosts, providers, Parallel budget, last update |
| `/var/log/firecrawl/frontdoor.jsonl` | One line per request: host, outcome, timings (never keys or page content) |
| `/var/log/firecrawl/bridge.jsonl` | Search and LLM calls per provider |
| `/var/log/firecrawl/autoheal.log` | Restarts by auto-heal and the watchdog |
| `docker compose logs <service>` | Container logs |
