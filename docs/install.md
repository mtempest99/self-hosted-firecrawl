# Installing

## Requirements

- **A VM or machine with Ubuntu 24.04**: 8 vCPU, 24 GB RAM and 160 GB disk suggested. For 16 GB RAM, set
  `NUQ_WORKER_COUNT=4` and `STEALTH_MAX_PAGES=3` in `.env`.
- A fixed LAN address for it (a DHCP reservation).
- An **Ollama Cloud** API key (ollama.com) for the LLM and web search.
- Optional: a **Parallel** Search API key (parallel.ai), for the first-choice search provider.

## Install

```sh
sudo git clone https://github.com/mtempest99/self-hosted-firecrawl.git /opt/firecrawl
cd /opt/firecrawl
sudo ./install.sh
```

The installer:
1. installs Docker and a few tools, tunes the kernel, and hooks the egress firewall into Docker's startup;
2. creates `.env` from `.env.example`, generates the database secrets, detects the LAN address and router, and asks
   for the Ollama key (and optionally the Parallel key), stored in `secrets/` (root only);
3. creates a local certificate authority and a server certificate for `FC_HOST`;
4. creates two keys: `admin` (yours, printed at the end) and `smoke-test` (used by the smoke test and benchmark);
5. builds the browser, MCP, Playwright and queue-database images, pulls the rest, and starts everything;
6. enables the timers (auto-heal, daily backup, weekly update, weekly candidate benchmark) and runs the smoke test.

It prints the CA fingerprint and your admin key. Re-running it is safe: it keeps existing settings, secrets, keys and
certificates.

To serve under a hostname instead of the IP, set `FC_HOST` in `.env` and re-run `sudo ./install.sh --no-smoke`: the
server certificate is re-issued for the new name.

## Keys

```sh
sudo bin/fc-key add laptop            # full access: MCP, every endpoint, /status
sudo bin/fc-key add my-app rest       # scrape, search, map and ask only
sudo bin/fc-key list
sudo bin/fc-key revoke my-app         # takes effect in seconds
```

One key per machine or app means you can revoke one without touching the others, and `/status` shows usage by key.

## Connect a Mac (Claude Code and Claude Desktop)

Needs Node.js 18+ on the Mac, and SSH access to the server with sudo.

```sh
FC_HOST=<server address> FC_SSH=<you>@<server address> FC_CA_SHA256=<fingerprint from install.sh> \
  zsh client/setup-mac.sh
```

It fetches the server's CA, creates or fetches this Mac's key and stores it in the Keychain, writes a launcher that
relays MCP over HTTPS with `mcp-remote`, and registers it with Claude Code and Claude Desktop. Restart Claude Desktop
afterwards. Then add the rules in [agents.md](agents.md) to `~/.claude/CLAUDE.md`.

**Other MCP clients** (Codex, Cursor): point them at `~/.firecrawl-local/run-mcp.sh` as a stdio server. Clients that
speak Streamable HTTP and can send headers can use `https://<server>/mcp` directly with `Authorization: Bearer <key>`.

**REST and SDKs:** base URL `https://<server>`, a key, and trust the CA (`NODE_EXTRA_CA_CERTS`,
`REQUESTS_CA_BUNDLE` or `curl --cacert`).

## Check it

```sh
sudo bin/smoke-test.sh            # about 30 checks, a few minutes
sudo bin/smoke-test.sh --quick    # auth, a scrape and a JavaScript page
```

Open `https://<server>/status` in a browser (user `firecrawl`, password: a full key) for usage, failures and the
state of every provider.

## Reaching it from Cloudflare

See [cloudflare.md](cloudflare.md).
