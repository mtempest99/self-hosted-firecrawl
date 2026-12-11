# Cloudflare: Tunnel, Access and the Worker gateway

Sites hosted on Cloudflare Workers or Pages can't reach a server on your LAN, and running a full browser inside a
Worker is limited and billed. This setup lets them use your self-hosted Firecrawl safely:

```
site Worker / Pages Function / cron  ──Bearer fcg_...──>  gateway Worker  ──Tunnel hostname──>  Access  ──>  cloudflared  ──>  server :443
                                                          (per-site token,      (+ Access service token,      (service-token      (on the server or
                                                           allow-list, cap)      restricted Firecrawl key)      policy only)        any LAN host)
```

## Why it helps

- **No inbound ports.** `cloudflared` connects outward; nothing listens on your public IP.
- **Two locks.** Access refuses anything without the service token, and the server still requires a Firecrawl key.
- **Per-site control.** Each site has its own token, endpoints and daily cap. A leaked site token can't reach crawl,
  MCP or `/status`, and costs you at most its cap. Revoke one site without touching the others.
- **Per-site stats.** Requests arrive labelled `cf-<site>`, so `/status` shows each site's usage and failures.
- **Cheap.** Workers' free tier, Tunnel and Access (free up to 50 users) cost nothing. Scraping runs on your hardware,
  from a residential IP, which bot walls block far less often than data-centre IPs.

## 1. Tunnel

If you don't already run `cloudflared`, create a tunnel in Zero Trust → Networks → Tunnels and install the connector
on the server (or any machine on the same LAN). Add a **public hostname**, e.g. `firecrawl.example.com`:

- Service: `https://<server LAN address>:443`
- TLS: the server uses its own local CA. Either upload that CA to the tunnel's origin settings (`caPool`), with
  **Origin Server Name** set to a name in the server certificate, or enable **No TLS Verify** for this LAN-only hop.

## 2. Access

Zero Trust → Access → Applications → Add a self-hosted application for `firecrawl.example.com`:

1. Access → Service Auth → create a **service token**. Copy its Client ID and Secret.
2. Add a policy with action **Service Auth**, including that service token. Add no other policies.
3. Check from any machine: `curl -s -o /dev/null -w '%{http_code}' https://firecrawl.example.com/healthz` should
   **not** return 200 (Access stops it); with `-H "CF-Access-Client-Id: ..." -H "CF-Access-Client-Secret: ..."` it
   should.

## 3. A restricted Firecrawl key for the gateway

On the server:

```sh
sudo bin/fc-key add cf-gateway rest
```

A `rest` key can only call `/v2/scrape`, `/v2/search`, `/v2/map` and `/v2/ask`. Use `full` only if your sites need
crawl or extract.

## 4. Deploy the gateway Worker

```sh
cd cloudflare/gateway
npm test                                     # the gateway's own tests, run locally
cp wrangler.toml.example wrangler.toml       # set UPSTREAM to your Tunnel hostname
npx wrangler kv namespace create SITES       # put both ids in wrangler.toml
npx wrangler kv namespace create USAGE
npx wrangler secret put FIRECRAWL_KEY        # the cf-gateway key
npx wrangler secret put CF_ACCESS_CLIENT_ID
npx wrangler secret put CF_ACCESS_CLIENT_SECRET
npx wrangler deploy
```

## 5. Add a site

```sh
node scripts/add-site.mjs my-site scrape,search,ask 500
```

It prints the site's token once, and the `wrangler kv key put` command that stores its record (only a SHA-256 of the
token is stored). Give the token to that site as a secret (`wrangler secret put FIRECRAWL_GATEWAY_TOKEN` in the
site's own project), then call the gateway like Firecrawl's API:

```js
const r = await fetch("https://firecrawl-gw.example.com/v2/ask", {
  method: "POST",
  headers: { authorization: `Bearer ${env.FIRECRAWL_GATEWAY_TOKEN}`, "content-type": "application/json" },
  body: JSON.stringify({ url: "https://example.org/contact", question: "What is their phone number?" }),
});
const { success, data, failureReason } = await r.json();   // check data.verified
```

**Revoke:** `npx wrangler kv key delete --binding SITES --remote "token:<hash>"`, or set `"disabled": true` in the
record.

## Gateway errors

| HTTP | failureReason | Meaning |
|---|---|---|
| 401 | `unauthorized` | Missing, unknown or revoked site token |
| 403 | `forbidden` | The token may not use that endpoint |
| 404 | `unsupported` | Path not offered by the gateway |
| 429 | `daily_cap` | The site's daily cap is used (counters are approximate: KV is eventually consistent) |
| 502 | `upstream_unreachable` | The server or tunnel is down |
| 502 | `upstream_auth` | Access answered with a login page: check the service token |
| 504 | `timeout` | No answer within 90 s |

Anything else, including Firecrawl's own `failureReason` values (`antibot`, `dns`, ...), passes through unchanged.

## Limits to design around

- **100 seconds.** Cloudflare ends proxied requests at 100 s (error 524). Scrapes (10-30 s) and searches fit; the
  gateway stops waiting at 90 s (`UPSTREAM_TIMEOUT_MS`). Crawls are asynchronous: start one, then poll
  `GET /v2/crawl/<id>` (polling doesn't count against the cap).
- **Availability.** A home server goes offline sometimes. Call the gateway from cron triggers, queues and background
  jobs, cache what you get, and never block a page render on it.
- **Caps are soft.** Workers KV is eventually consistent, so a burst can go slightly over a site's cap. Use Durable
  Objects if you need exact counting.
