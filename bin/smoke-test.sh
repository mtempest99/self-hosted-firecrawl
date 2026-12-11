#!/bin/bash
# Firecrawl smoke test. Run as root on the VM:  sudo /opt/firecrawl/bin/smoke-test.sh [--quick]
# Calls the server's own HTTPS endpoint with its local CA, using the "smoke-test" key (bin/fc-key). The key is
# passed to curl via a header file descriptor, so it never appears in argv, output or logs.
# Settings come from /opt/firecrawl/.env: FC_HOST (address clients use), FC_HOST_IP and FC_LAN_GATEWAY (addresses
# that containers must NOT reach; detected when unset).
set -u
cd /opt/firecrawl
envv(){ grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2-; }
HOST_IP=${FC_HOST_IP:-$(envv FC_HOST_IP)}; HOST_IP=${HOST_IP:-$(ip -4 route get 1.1.1.1 | awk '{for(i=1;i<NF;i++) if($i=="src") print $(i+1)}')}
LAN_GW=${FC_LAN_GATEWAY:-$(envv FC_LAN_GATEWAY)}; LAN_GW=${LAN_GW:-$(ip -4 route | awk '/^default/{print $3; exit}')}
BASE=${FC_BASE:-https://$HOST_IP}
CA=/opt/firecrawl/tls/ca.crt
KEYFILE=$(mktemp); trap 'rm -f "$KEYFILE"' EXIT
bin/fc-key show smoke-test > "$KEYFILE"
[ -s "$KEYFILE" ] || { echo "no smoke-test key: run sudo bin/fc-key add smoke-test full"; exit 1; }
dash(){ echo "$1" | tr . -; }
QUICK=${1:-}
pass=0; fail=0
ok(){ echo "PASS  $*"; pass=$((pass+1)); }
ko(){ echo "FAIL  $*"; fail=$((fail+1)); }
auth(){ printf 'Authorization: Bearer %s\n' "$(tr -d '\n' < "$KEYFILE")"; }
fc(){ curl -sS --cacert "$CA" --max-time 180 -X "$1" "$BASE$2" -H @<(auth) -H 'Content-Type: application/json' -H 'X-Agent: smoke-test' ${3:+-d "$3"}; }

# 1. auth enforcement
c=$(curl -s -o /dev/null -w '%{http_code}' --cacert "$CA" -X POST "$BASE/v2/scrape" -H 'Content-Type: application/json' -d '{"url":"https://example.com"}')
[ "$c" = 401 ] && ok "unauthenticated request rejected (401)" || ko "unauthenticated request returned $c"
c=$(curl -s -o /dev/null -w '%{http_code}' --cacert "$CA" -X POST "$BASE/v2/scrape" -H 'Authorization: Bearer wrong' -H 'Content-Type: application/json' -d '{"url":"https://example.com"}')
[ "$c" = 401 ] && ok "wrong key rejected (401)" || ko "wrong key returned $c"
c=$(curl -s -o /dev/null -w '%{http_code}' --cacert "$CA" "$BASE/admin/x/queues" -H @<(auth))
[ "$c" = 404 ] && ok "admin UI blocked (404)" || ko "admin path returned $c"

# 2. static scrape
r=$(fc POST /v2/scrape '{"url":"https://example.com","formats":["markdown"]}')
echo "$r" | jq -e '.success==true and (.data.markdown|test("documentation examples"))' >/dev/null \
  && ok "scrape example.com -> 'documentation examples' (HTTP $(echo "$r" | jq -r '.data.metadata.statusCode'))" \
  || ko "scrape example.com: $(echo "$r" | head -c 300)"

# 3. JavaScript-rendered page: quotes are injected by JS; marker absent from non-script raw HTML
raw=$(curl -s --max-time 30 https://quotes.toscrape.com/js/ | python3 -c 'import re,sys; h=re.sub(r"(?is)<script.*?</script>","",sys.stdin.read()); print(h.count("Albert Einstein"))')
r=$(fc POST /v2/scrape '{"url":"https://quotes.toscrape.com/js/","formats":["markdown"],"waitFor":1500}')
if [ "$raw" = 0 ] && echo "$r" | jq -e '.success==true and (.data.markdown|test("Albert Einstein"))' >/dev/null; then
  ok "JS-rendered scrape -> 'Albert Einstein' (absent from non-script raw HTML)"
else ko "JS scrape (raw=$raw): $(echo "$r" | head -c 300)"; fi

[ "$QUICK" = "--quick" ] && { echo "RESULT pass=$pass fail=$fail"; [ $fail -eq 0 ]; exit; }

# 4. map (self-hosted map is sitemap/link based; use a site that publishes a sitemap)
r=$(fc POST /v2/map '{"url":"https://docs.docker.com","limit":50}')
n=$(echo "$r" | jq '[.links[]?] | length' 2>/dev/null || echo 0)
[ "${n:-0}" -gt 0 ] && ok "map docs.docker.com -> $n links, e.g. $(echo "$r" | jq -r '.links[0].url')" || ko "map: $(echo "$r" | head -c 300)"

# 5. bounded crawl (limit 20)
r=$(fc POST /v2/crawl '{"url":"https://books.toscrape.com","limit":20,"maxDiscoveryDepth":2,"scrapeOptions":{"formats":["markdown"],"onlyMainContent":true}}')
id=$(echo "$r" | jq -r '.id // empty')
if [ -z "$id" ]; then ko "crawl start: $(echo "$r" | head -c 300)"; else
  for i in $(seq 1 90); do s=$(fc GET "/v2/crawl/$id"); st=$(echo "$s" | jq -r .status); { [ "$st" = completed ] || [ "$st" = failed ]; } && break; sleep 4; done
  tot=$(echo "$s" | jq -r .total); done_=$(echo "$s" | jq -r .completed)
  good=$(echo "$s" | jq '[.data[]? | select((.markdown|length)>200)] | length')
  [ "$st" = completed ] && [ "${good:-0}" -ge 10 ] && [ "${done_:-99}" -le 20 ] \
    && ok "crawl completed: total=$tot completed=$done_ usable_pages=$good" || ko "crawl $id status=$st total=$tot completed=$done_ usable=$good"
fi

# 6. egress restriction: hostnames resolving to private IPs must fail
for u in "http://$(dash "$LAN_GW").nip.io/" "http://$(dash "$HOST_IP").nip.io:22/" http://169.254.169.254/latest/meta-data/ http://10-0-0-1.nip.io/; do
  r=$(fc POST /v2/scrape "{\"url\":\"$u\",\"timeout\":20000}")
  echo "$r" | jq -e '.success==true' >/dev/null && ko "egress to $u was NOT blocked" || ok "egress to $u blocked"
done
o=$(docker exec firecrawl-api-1 node -e 'const n=require("net");const t=(h,p)=>new Promise(r=>{const s=n.connect({host:h,port:p,timeout:4000},()=>{s.destroy();r("OPEN")});s.on("error",()=>r("BLOCKED"));s.on("timeout",()=>{s.destroy();r("BLOCKED")})});(async()=>{console.log([await t("1.1.1.1",443),await t(process.argv[1],443),await t(process.argv[2],22),await t("redis",6379)].join(","))})()' "$LAN_GW" "$HOST_IP")
[ "$o" = "OPEN,BLOCKED,BLOCKED,OPEN" ] && ok "container egress: public=open LAN=blocked host=blocked internal=open" || ko "container egress check: $o"
# 7. Ollama Cloud via ollama-bridge: web search and LLM JSON extraction
r=$(fc POST /v2/search '{"query":"books to scrape sandbox","limit":3}')
n=$(echo "$r" | jq '[.data.web[]?] | length' 2>/dev/null || echo 0)
[ "${n:-0}" -gt 0 ] && ok "search -> $n results, e.g. $(echo "$r" | jq -r '.data.web[0].url')" || ko "search: $(echo "$r" | head -c 300)"
r=$(fc POST /v2/scrape '{"url":"https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html","formats":[{"type":"json","schema":{"type":"object","properties":{"title":{"type":"string"},"upc":{"type":"string"}},"required":["title","upc"]}}]}')
echo "$r" | jq -e '.data.json.upc=="a897fe39b1053632"' >/dev/null && ok "LLM JSON extraction -> $(echo "$r" | jq -c .data.json)" || ko "LLM JSON extraction: $(echo "$r" | head -c 300)"
r=$(fc POST /v2/search '{"query":"books to scrape sandbox","limit":2,"domainTools":true,"toolDetail":"compact","sources":["web","alexandria"]}')
n=$(echo "$r" | jq '[.data.web[]?] | length' 2>/dev/null || echo 0)
[ "${n:-0}" -gt 0 ] && ok "MCP-style search (extra fields filtered) -> $n results" || ko "MCP-style search: $(echo "$r" | head -c 300)"
b=$(docker exec firecrawl-playwright-service-1 node -e 'fetch("http://ollama-bridge:8080/healthz").then(()=>console.log("REACHABLE")).catch(()=>console.log("BLOCKED"))')
[ "$b" = BLOCKED ] && ok "browser container cannot reach ollama-bridge" || ko "browser container can reach ollama-bridge"
b=$(docker exec firecrawl-stealth-browser-1 python -c "
import urllib.request
r=[]
for u in ('http://ollama-bridge:8080/healthz','http://frontdoor:8090/frontdoor/healthz','http://firecrawl-mcp:3000/health','http://$LAN_GW/'):
    try: urllib.request.urlopen(u,timeout=4); r.append('REACHABLE')
    except Exception: r.append('BLOCKED')
print(','.join(r))")
[ "$b" = "BLOCKED,BLOCKED,BLOCKED,BLOCKED" ] && ok "stealth browser cannot reach bridge, front door, MCP or LAN" || ko "stealth browser isolation: $b"
# 8. Front door, stealth browser and MCP (added with the front door / Camoufox upgrade)
r=$(fc POST /v2/scrape '{"url":"https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html","formats":["query"],"queryOptions":{"prompt":"What is the price and the UPC?"}}')
echo "$r" | jq -e '.success==true and (.data.answer|test("51.77")) and (.data.answer|test("a897fe39b1053632"))' >/dev/null \
  && ok "query format answered locally -> $(echo "$r" | jq -r .data.answer | tr '\n' ' ' | head -c 90)" || ko "query format: $(echo "$r" | head -c 300)"
r=$(fc POST /v2/scrape '{"url":"https://httpbin.org/headers","formats":["markdown"],"maxAge":0}')
echo "$r" | jq -e '.success==true and ((.data.markdown|test("HeadlessChrome"))|not) and (.data.markdown|test("Firefox"))' >/dev/null \
  && ok "browser headers look like real Firefox (no HeadlessChrome)" || ko "browser headers: $(echo "$r" | jq -r .data.markdown | grep -i -E 'user-agent|sec-ch-ua' | head -3 | tr '\n' ' ')"
r=$(fc POST /v2/map '{"url":"https://books.toscrape.com","limit":30}')
n=$(echo "$r" | jq '[.links[]?] | length' 2>/dev/null || echo 0)
[ "${n:-0}" -ge 10 ] && ok "map without sitemap falls back to link discovery -> $n links" || ko "map fallback: $(echo "$r" | head -c 300)"
r=$(fc POST /v2/scrape '{"url":"https://nonexistent-domain-zz9q.com"}')
[ "$(echo "$r" | jq -r .failureReason)" = dns ] && ok "failures carry failureReason (dns)" || ko "failureReason: $(echo "$r" | head -c 200)"
r=$(fc GET /health/providers)
echo "$r" | jq -e '.api=="ok" and (.browsers["stealth-browser"].engine=="camoufox")' >/dev/null && ok "health/providers: api ok, Camoufox browser up" || ko "health/providers: $(echo "$r" | head -c 300)"
r=$(fc GET /stats)
echo "$r" | jq -e '.totals.all.by_kind.scrape.n > 0 and (.ollama.all_time.llm_calls >= 0)' >/dev/null && ok "usage stats recorded (/stats)" || ko "stats: $(echo "$r" | head -c 200)"
c=$(curl -s -o /dev/null -w '%{http_code}' --cacert "$CA" -u "firecrawl:$(tr -d '\n' < "$KEYFILE")" "$BASE/status")
[ "$c" = 200 ] && ok "status page served with browser login" || ko "status page returned $c"
mi=$(curl -sS --cacert "$CA" -X POST "$BASE/mcp" -H @<(auth) -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
     -D /tmp/.fc-mcp-h -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"1"}}}')
sid=$(grep -i '^mcp-session-id:' /tmp/.fc-mcp-h | cut -d' ' -f2 | tr -d '\r'); rm -f /tmp/.fc-mcp-h
mt=$(curl -sS --cacert "$CA" -X POST "$BASE/mcp" -H @<(auth) -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' ${sid:+-H "Mcp-Session-Id: $sid"} \
     -d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' | sed -n 's/^data: //p; /^{/p' | head -1)
nt=$(echo "$mt" | jq '.result.tools | length' 2>/dev/null || echo 0)
hasask=$(echo "$mt" | jq '[.result.tools[].name] | index("firecrawl_ask") != null' 2>/dev/null)
[ "$nt" = 6 ] && [ "$hasask" = true ] && ok "MCP endpoint /mcp: 6 local tools exposed (incl. firecrawl_ask)" || ko "MCP endpoint: tools=$nt ask=$hasask $(echo "$mi$mt" | head -c 200)"
ma=$(curl -sS --cacert "$CA" --max-time 180 -X POST "$BASE/mcp" -H @<(auth) -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' ${sid:+-H "Mcp-Session-Id: $sid"} \
     -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"firecrawl_ask","arguments":{"url":"https://example.com","question":"What is this domain for?"}}}' | sed -n 's/^data: //p; /^{/p' | head -1)
echo "$ma" | jq -e '(.result.isError|not) and (.result.content[0].text|fromjson|.data.verified==true)' >/dev/null \
  && ok "MCP firecrawl_ask answered with a verified quote" || ko "MCP firecrawl_ask: $(echo "$ma" | head -c 300)"
# SearXNG engines: upstream changes default engine lists, so check ours are actually loaded (and yandex is not)
se=$(docker exec firecrawl-ollama-bridge-1 python3 -c 'import json,urllib.request;d=json.loads(urllib.request.urlopen("http://searxng:8080/config",timeout=10).read());print(",".join(sorted(e["name"] for e in d["engines"] if e.get("enabled"))))' 2>&1)
case ",$se," in *,bing,*duckduckgo,*wikipedia,*) case ",$se," in *yandex*) ko "searxng engines include yandex: $se";; *) ok "searxng engines loaded: $se";; esac;; *) ko "searxng engines missing (need bing, duckduckgo, wikipedia): $se";; esac
# Parallel (paid search): key present, provider first, budget readable. Skipped (not failed) when no key is configured.
pp=$(docker exec firecrawl-ollama-bridge-1 python3 -c 'import json,urllib.request;d=json.loads(urllib.request.urlopen("http://127.0.0.1:8080/health/providers",timeout=10).read());b=d.get("parallel_budget") or {};print(d["search_order"][0], "budget" if "limit_usd" in b else "nobudget", "exhausted" if b.get("exhausted") else "ok")' 2>&1)
case "$pp" in "parallel budget "*) ok "parallel search configured with monthly budget ($pp)";; *) if [ -s /opt/firecrawl/secrets/parallel-api-key ]; then ko "parallel search: $pp"; else ok "parallel search not configured (skipped)"; fi;; esac
# Ask (/v2/ask): short answer with quotes checked against the page; an unanswerable question must not come back verified
r=$(fc POST /v2/ask '{"url":"https://example.com","question":"What is this domain for?"}')
echo "$r" | jq -e '.success and .data.found and .data.verified and (.data.quotes|length>0) and (.data.quotes[0].text|test("documentation";"i"))' >/dev/null \
  && ok "ask: verified answer with a quote found on the page" || ko "ask: $(echo "$r" | head -c 300)"
r=$(fc POST /v2/ask '{"url":"https://example.com","question":"What is the phone number of the company that owns this site?"}')
echo "$r" | jq -e '.success and (.data.verified==false)' >/dev/null && ok "ask: unanswerable question not verified (found=$(echo "$r" | jq -c .data.found))" || ko "ask (unanswerable): $(echo "$r" | head -c 300)"
# query format: same checked quotes, and AI formats read the whole page by default
r=$(fc POST /v2/scrape '{"url":"https://example.com","formats":[{"type":"query","prompt":"What is this domain for?"}]}')
echo "$r" | jq -e '.success and .data.answerVerified==true and .data.llmWholePage==true' >/dev/null \
  && ok "query format: verified answer, whole page read" || ko "query format: $(echo "$r" | head -c 300)"
# Browser watchdog (bin/browser-watchdog.py via autoheal): its state must have been refreshed in the last 5 minutes
wa=$(python3 -c "import json,time;d=json.load(open(\"/var/lib/firecrawl-autoheal/browser-watchdog.json\"));print(int(time.time()-d[\"checked\"]))" 2>/dev/null || echo none)
[ "$wa" != none ] && [ "$wa" -lt 300 ] && ok "browser watchdog ran ${wa}s ago" || ko "browser watchdog not running (state age: $wa)"
echo "RESULT pass=$pass fail=$fail"
[ $fail -eq 0 ]
