"""frontdoor: smart layer between the HTTPS gateway and the Firecrawl API. Never patches Firecrawl; everything here
talks to Firecrawl's public API, so it survives Firecrawl upgrades.

Per request type:
* scrape (/v1|v2/scrape)
  - `query` / `question` / `highlights` formats: Firecrawl v2.11 hard-wires these to Google/Vertex/Fireworks, so the
    front door strips them, scrapes markdown, and answers with the Ollama model via ollama-bridge
    (data.answer / data.highlights, same fields Firecrawl uses). query/question answers come with quotes the front door
    checks against the page (data.answerFound / answerVerified / answerQuotes); highlights not found on the page are dropped.
  - AI formats read the WHOLE page (onlyMainContent false) unless the caller set onlyMainContent: contact details,
    prices and hours often sit in headers/footers that main-content extraction drops. LLM_WHOLE_PAGE=0 turns this off.
  - thin-page retry: success but < THIN_CHARS of text -> retry once with waitFor (forces the browser) and keep the better one.
  - transient retry: engine failures / timeouts / 5xx -> one retry after 2 s.
  - domain memory (SQLite): hosts that needed a wait start with one; hosts blocked repeatedly fail fast for a while.
  - per-host concurrency limit (politeness; fewer antibot triggers).
  - output caps: maxChars (front-door option, default DEFAULT_MAX_CHARS, 0 = unlimited) truncates markdown/html/rawHtml
    and sets data.truncated; image lists are de-duplicated.
  - cache: identical scrape requests are served from cache for CACHE_TTL (honours maxAge; maxAge 0 bypasses).
  - every failure gets `failureReason` (antibot, dns, timeout, http_4xx, http_5xx, js_empty, engine_failed, unsupported, bad_request).
* search (/v1|v2/search): strips fields this Firecrawl rejects (newer clients), and when every provider is empty returns
  HTTP 503 with failureReason "search_providers_empty" plus per-provider status instead of a silent empty success.
* ask (/v2/ask, MCP firecrawl_ask): {url|urls (<=10), question, scrapeOptions?} -> a short answer with up to 3 quotes,
  each checked against the page text; verified=true only when found and at least one quote checked out.
* map (/v1|v2/map): when the sitemap yields few links, falls back to links scraped from the start page (+1 level).
* any other request: unknown top-level fields are dropped and the request retried once; otherwise passed through.
* /health/providers: status of api, browser(s), Ollama search/LLM, SearXNG.   * /status: HTML dashboard (last 24 h).
Logs: one JSON line per request to $LOG_FILE (URLs/hosts, outcome, timings; never keys or page content).
"""
import hashlib, json, os, re, sqlite3, sys, threading, time, urllib.error, urllib.parse, urllib.request
from collections import Counter, defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FC = os.environ.get("FC_API", "http://api:3002").rstrip("/")
BRIDGE = os.environ.get("BRIDGE", "http://ollama-bridge:8080").rstrip("/")
HEALTH_FILE = os.environ.get("HEALTH_FILE", "/var/log/firecrawl/health.json")
UPDATE_FILE = os.environ.get("UPDATE_FILE", "/var/log/firecrawl/update-status.json")   # written by bin/update.sh on the host   # written by bin/autoheal.sh on the host
DB = os.environ.get("STATE_DB", "/data/frontdoor.sqlite")
LOG_FILE = os.environ.get("LOG_FILE", "/var/log/firecrawl/frontdoor.jsonl")
THIN_CHARS = int(os.environ.get("THIN_CHARS", "300"))
THIN_WAIT_MS = int(os.environ.get("THIN_WAIT_MS", "3000"))
DEFAULT_MAX_CHARS = int(os.environ.get("DEFAULT_MAX_CHARS", "150000"))
CACHE_TTL = int(os.environ.get("CACHE_TTL", "43200"))
PER_HOST = int(os.environ.get("PER_HOST_CONCURRENCY", "2"))
BLOCK_FAILFAST = int(os.environ.get("BLOCK_FAILFAST_AFTER", "3"))
BLOCK_TTL = int(os.environ.get("BLOCK_MEMORY_TTL", "21600"))
LLM_MAX_PAGE_CHARS = int(os.environ.get("LLM_MAX_PAGE_CHARS", "60000"))
LLM_WHOLE_PAGE = os.environ.get("LLM_WHOLE_PAGE", "1") != "0"
ASK_MAX_URLS = 10
TIMEOUT = 330
_lock = threading.Lock()

# ---------------------------------------------------------------- utilities
def now(): return time.time()
def log(rec):
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "svc": "frontdoor", **rec}
    line = json.dumps(rec, ensure_ascii=False)
    print(line, file=sys.stderr, flush=True)
    try:
        with _lock, open(LOG_FILE, "a") as f: f.write(line + "\n")
    except Exception: pass

def http(method, url, body=None, timeout=TIMEOUT, ctype="application/json"):
    data = None if body is None else (body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode())
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": ctype} if data is not None else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r: return r.status, r.read(), r.headers.get("Content-Type", "application/json")
    except urllib.error.HTTPError as e: return e.code, e.read(), e.headers.get("Content-Type", "application/json")
    except Exception as e: return 599, json.dumps({"success": False, "error": f"{type(e).__name__}: {e}"}).encode(), "application/json"

def jload(raw):
    try: return json.loads(raw)
    except Exception: return None

def host_of(url):
    try: return (urllib.parse.urlsplit(url if "://" in url else "https://" + url).hostname or "").lower()
    except Exception: return ""

def text_len(md):
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", md or ""); t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    return len(re.sub(r"[#*_>`\-|\s]+", " ", t).strip())

# ---------------------------------------------------------------- state (SQLite)
def db():
    c = sqlite3.connect(DB, timeout=10, isolation_level=None); c.execute("PRAGMA journal_mode=WAL"); return c
def init_db():
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS cache(k TEXT PRIMARY KEY, exp REAL, status INT, body BLOB)")
    c.execute("CREATE TABLE IF NOT EXISTS hosts(host TEXT PRIMARY KEY, needs_wait INT DEFAULT 0, blocked INT DEFAULT 0, ok INT DEFAULT 0, last_block REAL DEFAULT 0, last_ok REAL DEFAULT 0, updated REAL)")
    init_stats(c)
    c.close()
def cache_get(k):
    c = db(); r = c.execute("SELECT exp,status,body FROM cache WHERE k=?", (k,)).fetchone(); c.close()
    return (r[1], r[2]) if r and r[0] > now() else None
def cache_put(k, status, body, ttl):
    c = db(); c.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?,?)", (k, now() + ttl, status, body))
    if int(now()) % 50 == 0: c.execute("DELETE FROM cache WHERE exp < ?", (now(),))
    c.close()
def host_get(h):
    c = db(); r = c.execute("SELECT needs_wait,blocked,ok,last_block,last_ok FROM hosts WHERE host=?", (h,)).fetchone(); c.close()
    return dict(zip(["needs_wait", "blocked", "ok", "last_block", "last_ok"], r)) if r else {"needs_wait": 0, "blocked": 0, "ok": 0, "last_block": 0, "last_ok": 0}
def host_note(h, outcome, needed_wait=False):
    if not h: return
    c = db(); c.execute("INSERT OR IGNORE INTO hosts(host,updated) VALUES(?,?)", (h, now()))
    if outcome == "ok":
        c.execute("UPDATE hosts SET ok=ok+1, last_ok=?, blocked=0, needs_wait=MAX(needs_wait,?), updated=? WHERE host=?", (now(), 1 if needed_wait else 0, now(), h))
    elif outcome == "antibot":
        c.execute("UPDATE hosts SET blocked=blocked+1, last_block=?, updated=? WHERE host=?", (now(), now(), h))
    c.close()


# ---------------------------------------------------------------- usage + tuning stats (daily rows; cheap)
import math
CTX = threading.local()                     # per-request: agent, client
CREDITS = {k: float(os.environ.get("CLOUD_CREDITS_" + k.upper(), v)) for k, v in
           {"scrape": 1, "crawl_page": 1, "batch_page": 1, "map": 1, "search_per_10": 2, "llm_format_extra": 4}.items()}
USD_PER_CREDIT = float(os.environ.get("CLOUD_USD_PER_CREDIT", "0") or 0)

def day(): return time.strftime("%Y-%m-%d", time.gmtime())
def cur_agent(): return getattr(CTX, "agent", None) or "unknown"

def init_stats(c):
    c.execute("CREATE TABLE IF NOT EXISTS usage(day TEXT, agent TEXT, kind TEXT, outcome TEXT, reason TEXT, n INT DEFAULT 0, chars INT DEFAULT 0, secs REAL DEFAULT 0, credits REAL DEFAULT 0, PRIMARY KEY(day,agent,kind,outcome,reason))")
    c.execute("CREATE TABLE IF NOT EXISTS host_day(day TEXT, host TEXT, ok INT DEFAULT 0, fail INT DEFAULT 0, last_reason TEXT, secs REAL DEFAULT 0, PRIMARY KEY(day,host))")
    c.execute("CREATE TABLE IF NOT EXISTS tune(day TEXT, counter TEXT, n INT DEFAULT 0, PRIMARY KEY(day,counter))")
    c.execute("CREATE TABLE IF NOT EXISTS mcp_sessions(sid TEXT PRIMARY KEY, agent TEXT, client TEXT, ip TEXT, first REAL, last REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, kind TEXT, agent TEXT, created REAL, counted INT DEFAULT 0, llm INT DEFAULT 0)")

def stat(kind, outcome="ok", reason="", n=1, chars=0, secs=0.0, credits=0.0, host=None, tune=(), agent=None):
    try:
        c = db(); d = day(); a = agent or cur_agent()
        c.execute("BEGIN")
        c.execute("INSERT INTO usage VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(day,agent,kind,outcome,reason) DO UPDATE SET "
                  "n=n+excluded.n, chars=chars+excluded.chars, secs=secs+excluded.secs, credits=credits+excluded.credits",
                  (d, a, kind, outcome or "ok", reason or "", n, chars, secs, credits))
        if host:
            ok = 1 if outcome == "ok" else 0
            c.execute("INSERT INTO host_day VALUES(?,?,?,?,?,?) ON CONFLICT(day,host) DO UPDATE SET ok=ok+excluded.ok, fail=fail+excluded.fail, "
                      "last_reason=COALESCE(excluded.last_reason,last_reason), secs=secs+excluded.secs", (d, host, ok, 1 - ok, None if ok else (reason or outcome), secs))
        for t in tune:
            c.execute("INSERT INTO tune VALUES(?,?,1) ON CONFLICT(day,counter) DO UPDATE SET n=n+1", (d, t))
        c.execute("COMMIT"); c.close()
    except Exception as e:
        log({"event": "stats_error", "error": str(e)[:200]})

def tune_only(*counters):
    stat("_tune", n=0, tune=counters)

def agent_from_origin(origin):
    # firecrawl-mcp labels downstream calls "mcp-<slug>@<version>"; the front door sets the slug to "<agent>-via-<client>"
    o = (origin or "").split("@")[0]
    if not o.startswith("mcp-"): return None
    o = o[4:]
    return o if o else None

def llm_requested(body):
    fm = body.get("formats") or []
    return bool(body.get("queryOptions") or body.get("jsonOptions") or any((f if isinstance(f, str) else (f or {}).get("type")) in ("json", "query", "question", "highlights", "summary") for f in fm))

# ---------------------------------------------------------------- per-host politeness
_host_sems, _hs_lock = {}, threading.Lock()
def host_sem(h):
    with _hs_lock:
        if h not in _host_sems: _host_sems[h] = threading.BoundedSemaphore(PER_HOST)
        return _host_sems[h]

# ---------------------------------------------------------------- failure classification
def failure_reason(status, d):
    err = json.dumps({k: (d or {}).get(k) for k in ("code", "error")}, ensure_ascii=False).lower() if isinstance(d, dict) else str(d).lower()
    if "unrecognized key" in err or status == 400: return "bad_request"
    if "dns" in err: return "dns"
    if "antibot" in err or "captcha" in err or "access denied" in err or "blocked" in err: return "antibot"
    if "timeout" in err or "timed out" in err or status in (408, 504): return "timeout"
    if "all scraping engines failed" in err or "engines failed" in err: return "engine_failed"
    if "no engine" in err or "not supported" in err or "unsupported" in err: return "unsupported"
    if status in (401, 403): return "http_4xx"
    if status >= 500: return "http_5xx"
    return "error"

import socket
def resolves(host):
    try: socket.getaddrinfo(host, 443); return True
    except Exception: return False

def page_block_reason(data):
    code = ((data or {}).get("metadata") or {}).get("statusCode")
    md = (data or {}).get("markdown") or ""
    if code in (401, 403, 429): return "antibot"
    if text_len(md) < 2000 and re.search(r"access denied|attention required|are you a robot|verify you are human|captcha|request unsuccessful|pardon our interruption|just a moment", md[:4000], re.I):
        return "antibot"
    return None

# ---------------------------------------------------------------- Firecrawl call with key-stripping retry
def fc_post(path, body):
    st, raw, ct = http("POST", FC + path, body)
    d = jload(raw)
    if st == 400 and isinstance(d, dict) and "unrecognized key" in str(d.get("error", "")).lower():
        bad = [k for det in d.get("details", []) if det.get("code") == "unrecognized_keys" and det.get("path") == [] for k in det.get("keys", [])]
        if bad:
            body = {k: v for k, v in body.items() if k not in bad}
            log({"event": "stripped_keys", "path": path, "keys": bad}); tune_only("stripped_keys")
            st, raw, ct = http("POST", FC + path, body); d = jload(raw)
    return st, raw, d

# ---------------------------------------------------------------- LLM answers (query/question/highlights)
def clip_page(md, limit):
    """Fit a page into the model's budget, keeping the start and the end (footers carry contact details)."""
    md = md or ""
    if len(md) <= limit: return md, False
    head = int(limit * 0.75)
    return md[:head] + "\n\n[... middle of page omitted ...]\n\n" + md[-(limit - head):], True

def norm_text(t):
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", t or "")
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"<[^>]{1,200}>", " ", t)
    t = t.translate({0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"', 0x00A0: " ", 0x2009: " ", 0x202F: " "})
    t = re.sub(r"[\u2010-\u2015\u2212]", "-", t)
    t = re.sub(r"\\(.)", r"\1", t)
    t = re.sub(r"[*_`#>|]+", " ", t)
    return re.sub(r"\s+", " ", t).strip().lower()

def quote_on_page(q, page_norm):
    """True when the quote (ignoring markdown, spacing, case, quote/dash styles; '...' elisions allowed) is in the page."""
    n = norm_text(q).strip(" \"'")
    parts = [p.strip(" .,;:\"'") for p in re.split(r"\s*(?:\.\.\.|\u2026)\s*", n)]
    parts = [p for p in parts if p]
    if not parts or sum(len(p) for p in parts) < 6: return False
    pos = 0
    for p in parts:
        i = page_norm.find(p, pos)
        if i < 0: return False
        pos = i + len(p)
    return True

ASK_SCHEMA = {"type": "object", "properties": {
    "found": {"type": "boolean"},
    "answer": {"type": "string"},
    "quotes": {"type": "array", "items": {"type": "object", "properties": {"text": {"type": "string"}, "url": {"type": "string"}}, "required": ["text"]}}},
    "required": ["found", "answer", "quotes"]}
ASK_SYSTEM = ("You answer one question using only the web page(s) given. Reply with JSON: \"found\" (true only if the pages "
              "actually state the answer), \"answer\" (short and specific: exact figures, names, dates, prices, addresses, "
              "phone numbers; if not found, say briefly that the pages don't say), and \"quotes\" (up to 3 passages copied "
              "character for character from the pages that support the answer, each with the \"url\" of its page; an empty "
              "list if not found). Never guess, never paraphrase a quote, keep each quote under 300 characters. Answer in the "
              "language of the question.")

def ask_pages(pages, question):
    """pages: [(url, markdown)]. Returns (result, meta): result {answer, found, verified, quotes}; meta {llmTruncated, warnings}."""
    per = max(8000, LLM_MAX_PAGE_CHARS // max(1, len(pages)))
    blocks, truncated = [], False
    for u, md in pages:
        txt, cut = clip_page(md, per); truncated |= cut
        blocks.append(f'<page url="{u}">\n{txt}\n</page>')
    body = {"messages": [{"role": "system", "content": ASK_SYSTEM},
                         {"role": "user", "content": f"<question>{question}</question>\n" + "\n".join(blocks)}],
            "temperature": 0.1, "response_format": {"type": "json_schema", "json_schema": {"name": "ask", "schema": ASK_SCHEMA}}}
    st, raw, _ = http("POST", BRIDGE + "/v1/chat/completions", body, timeout=180)
    d = jload(raw) or {}
    if st != 200: raise RuntimeError(f"LLM HTTP {st}: {str(d)[:200]}")
    txt = (((d.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    m = re.search(r"\{.*\}", txt, re.S)
    try: j = json.loads(m.group(0) if m else txt)
    except Exception: raise RuntimeError("LLM reply was not JSON")
    norms = {u: norm_text(md) for u, md in pages}
    found = bool(j.get("found"))
    kept, warnings = [], []
    for q in (j.get("quotes") or [])[:5] if found else []:
        qt = (q.get("text") if isinstance(q, dict) else str(q or "")).strip()
        qu = q.get("url") if isinstance(q, dict) else None
        where = [qu] if qu in norms and quote_on_page(qt, norms[qu]) else [u for u in norms if quote_on_page(qt, norms[u])]
        if where and len(kept) < 3: kept.append({"text": qt, "url": where[0]})
        elif not where: warnings.append(f"removed a quote not found on the page: {qt[:80]!r}")
    res = {"answer": str(j.get("answer") or "").strip(), "found": found, "verified": found and bool(kept), "quotes": kept}
    if found and not kept: warnings.append("answer not backed by any quote found on the page; treat with care")
    return res, {"llmTruncated": truncated, "warnings": warnings}

def llm_answer(markdown, prompt, mode="freeform", highlights=False):
    page, _ = clip_page(markdown, LLM_MAX_PAGE_CHARS)
    if highlights:
        sys_p = ("You extract the passages of a web page most relevant to a query. Return ONLY a JSON array of up to 5 short "
                 "verbatim excerpts from the page (strings). No commentary.")
    elif mode == "directQuote":
        sys_p = "Answer the query using only verbatim quotes from the page. If the page does not contain the answer, say so plainly."
    else:
        sys_p = ("You answer questions about a web page. Use only the page content. Be concise and specific; include exact "
                 "figures, names, dates, prices and contact details when relevant. If the page does not contain the answer, say so plainly.")
    body = {"messages": [{"role": "system", "content": sys_p},
                         {"role": "user", "content": f"<query>{prompt}</query>\n<page>\n{page}\n</page>"}], "temperature": 0.1}
    st, raw, _ = http("POST", BRIDGE + "/v1/chat/completions", body, timeout=180)
    d = jload(raw) or {}
    if st != 200: raise RuntimeError(f"LLM HTTP {st}: {str(d)[:200]}")
    txt = (((d.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    if highlights:
        m = re.search(r"\[.*\]", txt, re.S)
        try: hl = [str(x) for x in json.loads(m.group(0))][:5] if m else []
        except Exception: hl = []
        pn = norm_text(markdown)
        return [x for x in hl if quote_on_page(x, pn)]
    return txt

LLM_TYPES = ("query", "question", "highlights")

def split_formats(formats):
    keep, llm = [], []
    for f in formats or ["markdown"]:
        t = f if isinstance(f, str) else (f or {}).get("type")
        (llm if t in LLM_TYPES else keep).append(f)
    return keep, llm

def set_answer(data, url, prompt):
    res, meta = ask_pages([(url, data.get("markdown") or "")], prompt)
    data["answer"] = res["answer"]; data["answerFound"] = res["found"]
    data["answerVerified"] = res["verified"]; data["answerQuotes"] = res["quotes"]
    if meta["warnings"]: data.setdefault("warnings", []).extend(meta["warnings"])

# ---------------------------------------------------------------- scrape
def cap_and_clean(data, max_chars):
    if not isinstance(data, dict): return data
    if max_chars:
        for k in ("markdown", "html", "rawHtml"):
            v = data.get(k)
            if isinstance(v, str) and len(v) > max_chars:
                data[k] = v[:max_chars]; data["truncated"] = True
                data.setdefault("metadata", {})[f"{k}OriginalLength"] = len(v)
    if isinstance(data.get("images"), list):
        seen, out = set(), []
        for u in data["images"]:
            key = re.sub(r"[?#].*$", "", u) if isinstance(u, str) else json.dumps(u)
            if key not in seen: seen.add(key); out.append(u)
        data["images"] = out[:300]
    if isinstance(data.get("links"), list):
        data["links"] = list(dict.fromkeys(data["links"]))[:2000]
    return data

def do_scrape(path, body):
    t0 = now(); url = body.get("url", ""); h = host_of(url)
    max_chars = body.pop("maxChars", DEFAULT_MAX_CHARS)
    formats = body.get("formats")
    keep, llm = split_formats(formats)
    # v2 queryOptions (MCP style): formats ["query"] + queryOptions {prompt, mode}
    qopts = body.pop("queryOptions", None)
    if llm or qopts:
        if not any((f if isinstance(f, str) else f.get("type")) == "markdown" for f in keep): keep = keep + ["markdown"]
        body["formats"] = keep
    whole_page = LLM_WHOLE_PAGE and bool(llm or qopts or llm_requested(body)) and "onlyMainContent" not in body
    if whole_page: body["onlyMainContent"] = False
    mem = host_get(h)
    # fail fast for hosts that keep blocking us
    if mem["blocked"] >= BLOCK_FAILFAST and now() - mem["last_block"] < BLOCK_TTL and mem["last_ok"] < mem["last_block"]:
        res = {"success": False, "code": "FRONTDOOR_KNOWN_BLOCKED", "failureReason": "antibot",
               "error": f"{h} blocked the local scraper {mem['blocked']} times recently; failing fast (try a cloud/proxy scraper). Memory expires in {int(BLOCK_TTL-(now()-mem['last_block']))}s."}
        log({"event": "scrape", "host": h, "url": url, "outcome": "antibot", "failfast": True, "secs": round(now() - t0, 2)})
        stat("scrape", "antibot", "antibot_known", host=h, tune=("failfast",))
        return 422, res
    if mem["needs_wait"] and not body.get("waitFor"): body["waitFor"] = THIN_WAIT_MS
    ck = None
    max_age = body.get("maxAge")
    if max_age != 0 and not body.get("actions"):
        ck = hashlib.sha256(json.dumps([path, body, max_chars, llm, qopts], sort_keys=True).encode()).hexdigest()
        hit = cache_get(ck)
        if hit:
            log({"event": "scrape", "host": h, "url": url, "outcome": "ok", "cache": True, "secs": round(now() - t0, 2)})
            stat("scrape", "ok", "cache", chars=len(hit[1]), credits=CREDITS["scrape"], host=h, tune=("cache_hit",))
            return hit[0], json.loads(hit[1])
    retries, waited, outcome, reason = 0, bool(body.get("waitFor")), None, None
    tunes = ["mem_wait"] if mem["needs_wait"] and body.get("waitFor") == THIN_WAIT_MS else []
    with host_sem(h):
        st, raw, d = fc_post(path, body)
        # transient retry
        dns_dead = isinstance(d, dict) and not d.get("success") and failure_reason(st, d) == "engine_failed" and h and not resolves(h)
        if dns_dead:
            d = {"success": False, "code": "SCRAPE_DNS_RESOLUTION_ERROR", "error": f'DNS resolution failed for hostname "{h}" (checked by the front door). The domain may be misspelled or not exist.'}
            st = 422
        elif (st >= 500 or st == 599 or (isinstance(d, dict) and not d.get("success") and failure_reason(st, d) in ("engine_failed", "timeout", "http_5xx"))) and failure_reason(st, d) != "dns":
            retries += 1; tunes.append("retry_transient"); time.sleep(2); st, raw, d = fc_post(path, body)
        # thin-page retry with the browser
        if isinstance(d, dict) and d.get("success") and not waited:
            md = (d.get("data") or {}).get("markdown")
            if md is not None and text_len(md) < THIN_CHARS and not page_block_reason(d.get("data")):
                b2 = dict(body, waitFor=THIN_WAIT_MS); retries += 1; tunes.append("retry_wait")
                st2, raw2, d2 = fc_post(path, b2)
                if isinstance(d2, dict) and d2.get("success") and text_len((d2.get("data") or {}).get("markdown")) > text_len(md):
                    st, raw, d, waited = st2, raw2, d2, True; tunes.append("retry_wait_won")
        # still thin: Firecrawl's main-content filter may have cut the real content (common on CMS sites)
        if isinstance(d, dict) and d.get("success") and body.get("onlyMainContent", True) is not False:
            md = (d.get("data") or {}).get("markdown")
            if md is not None and text_len(md) < THIN_CHARS and not page_block_reason(d.get("data")):
                b3 = dict(body, onlyMainContent=False, waitFor=body.get("waitFor") or (THIN_WAIT_MS if waited else 0)); retries += 1; tunes.append("retry_omc")
                st3, raw3, d3 = fc_post(path, b3)
                if isinstance(d3, dict) and d3.get("success") and text_len((d3.get("data") or {}).get("markdown")) > text_len(md):
                    st, raw, d = st3, raw3, d3; tunes.append("retry_omc_won")
                    d.setdefault("data", {})["frontdoorNote"] = "onlyMainContent was disabled automatically: the main-content filter removed most of the page"
    if not isinstance(d, dict):
        return st, {"success": False, "failureReason": "http_5xx", "error": raw[:300].decode(errors="replace")}
    if d.get("success"):
        data = d.get("data") or {}
        br = page_block_reason(data)
        sc = (data.get("metadata") or {}).get("statusCode")
        if sc in (404, 410):
            outcome, reason = "not_found", "not_found"; data["failureReason"] = "not_found"
        elif br:
            outcome, reason = "antibot", br; data["failureReason"] = br
        elif data.get("markdown") is not None and text_len(data.get("markdown")) < THIN_CHARS:
            outcome, reason = "empty", "js_empty"; data["failureReason"] = "js_empty"
        else:
            outcome = "ok"
        # LLM formats
        if (llm or qopts) and outcome != "antibot":
            try:
                for f in llm:
                    t = f if isinstance(f, str) else f.get("type")
                    if t == "highlights":
                        data["highlights"] = llm_answer(data.get("markdown"), (f.get("query") if isinstance(f, dict) else None) or (qopts or {}).get("prompt", ""), highlights=True)
                    else:
                        prompt = (f.get("prompt") or f.get("question") or f.get("query")) if isinstance(f, dict) else (qopts or {}).get("prompt")
                        if prompt: set_answer(data, url, prompt)
                if qopts and not llm and qopts.get("prompt"):
                    set_answer(data, url, qopts["prompt"])
                if len(data.get("markdown") or "") > LLM_MAX_PAGE_CHARS: data["llmTruncated"] = True
                if not any((f if isinstance(f, str) else f.get("type")) == "markdown" for f in (formats or [])) and formats:
                    data["markdownOmitted"] = True; data.pop("markdown", None)
                tunes.append("llm_answer")
            except Exception as e:
                data["answerError"] = str(e)[:300]; data["failureReason"] = "llm_error"; tunes.append("llm_error")
        if whole_page: data["llmWholePage"] = True
        d["data"] = cap_and_clean(data, max_chars)
        if d["data"].get("truncated"): tunes.append("truncated")
        host_note(h, "antibot" if outcome == "antibot" else "ok" if outcome == "ok" else "other", needed_wait=waited and outcome == "ok")
        if ck and outcome == "ok": cache_put(ck, st, json.dumps(d).encode(), CACHE_TTL if max_age is None else min(CACHE_TTL, max_age / 1000))
    else:
        reason = failure_reason(st, d); outcome = reason; d["failureReason"] = reason
        if reason == "antibot": host_note(h, "antibot")
    nchars = len(((d.get("data") or {}).get("markdown") or "")) if d.get("success") else 0
    log({"event": "scrape", "host": h, "url": url, "outcome": outcome, "reason": reason, "status": st, "retries": retries, "waited": waited,
         "chars": nchars, "llm": bool(llm or qopts), "secs": round(now() - t0, 2), "agent": cur_agent()})
    cr = (CREDITS["scrape"] + (CREDITS["llm_format_extra"] if (llm or qopts or llm_requested(body)) else 0)) if outcome == "ok" else 0
    stat("scrape", outcome, reason or "", chars=nchars, secs=now() - t0, credits=cr, host=h, tune=tunes)
    return st, d

# ---------------------------------------------------------------- ask: short answer with checked quotes
def do_ask(body):
    t0 = now()
    q = str(body.get("question") or body.get("prompt") or "").strip()
    urls = body.get("urls") or ([body["url"]] if body.get("url") else [])
    if not q or not isinstance(urls, list) or not urls or len(urls) > ASK_MAX_URLS or not all(isinstance(u, str) and u for u in urls):
        return 400, {"success": False, "failureReason": "bad_request", "error": f"need 'question' and 'url' or 'urls' (1-{ASK_MAX_URLS} URLs)"}
    so = {k: v for k, v in (body.get("scrapeOptions") or {}).items() if k not in ("url", "formats")}
    so.setdefault("onlyMainContent", False)
    agent = cur_agent(); results = [None] * len(urls)
    def one(i, u):
        CTX.agent = agent
        try: results[i] = do_scrape("/v2/scrape", dict(so, url=u, formats=["markdown"]))
        except Exception as e: results[i] = (500, {"success": False, "failureReason": "frontdoor_error", "error": str(e)[:200]})
    ts = [threading.Thread(target=one, args=(i, u)) for i, u in enumerate(urls)]
    for t in ts: t.start()
    for t in ts: t.join()
    pages, sources = [], []
    for u, (st, d) in zip(urls, results):
        data = (d or {}).get("data") or {} if isinstance(d, dict) else {}
        fr = (d or {}).get("failureReason") or data.get("failureReason") if isinstance(d, dict) else "error"
        # a short page that loaded is fine for a question; only blocked / missing / empty pages are left out
        ok = isinstance(d, dict) and d.get("success") and text_len(data.get("markdown")) >= 20 and data.get("failureReason") in (None, "js_empty")
        sources.append({"url": u, "ok": bool(ok)} if ok else {"url": u, "ok": False, "failureReason": fr or "error"})
        if ok: pages.append((u, data["markdown"]))
    if not pages:
        fr = sources[0].get("failureReason", "error")
        stat("ask", fr, fr, secs=now() - t0)
        return 422, {"success": False, "failureReason": fr, "error": "none of the pages could be read", "frontdoor": {"sources": sources}}
    try:
        res, meta = ask_pages(pages, q)
    except Exception as e:
        stat("ask", "llm_failed", "llm_failed", secs=now() - t0)
        return 502, {"success": False, "failureReason": "llm_failed", "error": str(e)[:300], "frontdoor": {"sources": sources}}
    oc = "verified" if res["verified"] else "unverified" if res["found"] else "not_found"
    log({"event": "ask", "urls": urls[:10], "outcome": oc, "quotes": len(res["quotes"]), "secs": round(now() - t0, 2), "agent": agent})
    stat("ask", "ok", oc, secs=now() - t0, credits=CREDITS.get("llm_format_extra", 0))
    fd = {"sources": sources, "secs": round(now() - t0, 2)}
    if meta["warnings"]: fd["warnings"] = meta["warnings"]
    if meta["llmTruncated"]: fd["llmTruncated"] = True
    return 200, {"success": True, "data": res, "frontdoor": fd}

ASK_TOOL = {"name": "firecrawl_ask", "description": (
    "Ask one question about 1-10 web pages and get a short answer instead of the whole page (local LLM). Best for one "
    "fact or a yes/no: phone, address, price, opening hours, 'do they offer X'. Returns answer, found, verified and up "
    "to 3 quotes that the server has checked are really on the page. verified=false means the answer is not backed by "
    "the page: treat with care, or scrape the page. Reads the whole page (headers and footers included). Fails with "
    "failureReason like a scrape when no page can be read."),
    "inputSchema": {"type": "object", "properties": {
        "question": {"type": "string", "description": "The question to answer from the page(s)."},
        "url": {"type": "string", "description": "One page URL."},
        "urls": {"type": "array", "items": {"type": "string"}, "maxItems": ASK_MAX_URLS, "description": "Several page URLs (instead of url)."},
        "scrapeOptions": {"type": "object", "description": "Optional scrape options, e.g. {\"waitFor\": 3000}."}},
        "required": ["question"]}}

# ---------------------------------------------------------------- search
SEARCH_KEYS = {"query", "limit", "tbs", "filter", "sources", "categories", "includeDomains", "excludeDomains", "lang",
               "enterprise", "country", "location", "origin", "integration", "timeout", "ignoreInvalidURLs",
               "asyncScraping", "highlights", "scrapeOptions"}
CAT = {"github": "github", "developer": "github", "research": "research", "pdf": "pdf"}
def _t(x): return x if isinstance(x, str) else (x or {}).get("type") if isinstance(x, dict) else None
def sanitize_search(body):
    dropped = sorted(k for k in body if k not in SEARCH_KEYS)
    b = {k: v for k, v in body.items() if k in SEARCH_KEYS}
    if isinstance(b.get("sources"), list):
        src = [x for x in b["sources"] if _t(x) in ("web", "images", "news")]
        if len(src) != len(b["sources"]): dropped.append("sources:" + ",".join(str(_t(x)) for x in b["sources"] if _t(x) not in ("web", "images", "news")))
        b["sources"] = [_t(x) for x in src] if all(isinstance(x, str) for x in src) else src
        if not b["sources"]: b["sources"] = ["web"]
    if isinstance(b.get("categories"), list):
        cats = [CAT[_t(x)] if isinstance(x, str) else {**x, "type": CAT[_t(x)]} for x in b["categories"] if _t(x) in CAT]
        dropped += [f"categories:{_t(x)}" for x in b["categories"] if _t(x) not in CAT]
        if cats: b["categories"] = cats
        else: b.pop("categories")
    if isinstance(b.get("enterprise"), list):
        b["enterprise"] = [x for x in b["enterprise"] if x in ("default", "anon", "zdr")]
        if not b["enterprise"]: b.pop("enterprise")
    if isinstance(b.get("limit"), int): b["limit"] = max(1, min(b["limit"], 100))
    if b.get("highlights"): b["highlights"] = False; dropped.append("highlights")
    if b.get("integration") is not None and not isinstance(b.get("integration"), str): b.pop("integration"); dropped.append("integration")
    if isinstance(b.get("scrapeOptions"), dict): b["scrapeOptions"].pop("maxChars", None)
    return b, dropped

def tbs_after(tbs):
    """Google-style date filter -> earliest date (YYYY-MM-DD), or None. qdr:h|d|w|m|y with an optional count, or cdr with cd_min."""
    m = re.search(r"qdr:([hdwmy])(\d*)", str(tbs or ""))
    if m:
        days = {"h": 1 / 24, "d": 1, "w": 7, "m": 31, "y": 366}[m.group(1)] * min(int(m.group(2) or 1), 1000)
        return time.strftime("%Y-%m-%d", time.gmtime(time.time() - days * 86400))
    m = re.search(r"cd_min:(\d{1,2})/(\d{1,2})/(\d{4})", str(tbs or ""))
    if m and 1 <= int(m.group(1)) <= 12 and 1 <= int(m.group(2)) <= 31: return f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    return None

def providers_status():
    st, raw, _ = http("GET", BRIDGE + "/health/providers", timeout=5)
    return jload(raw) if st == 200 else {"bridge": f"HTTP {st}"}

def do_search(path, body):
    t0 = now()
    if path.startswith("/v2/"): body, dropped = sanitize_search(body)
    else: dropped = []
    # Firecrawl drops tbs before it calls the bridge, so the date travels inside the query; the bridge removes it again.
    after = tbs_after(body.get("tbs"))
    fc_body = {**body, "query": f"{body.get('query') or ''} fcafter:{after}"} if after else body
    st, raw, d = fc_post(path, fc_body)
    if after and isinstance(d, dict): d["frontdoor"] = {**(d.get("frontdoor") or {}), "dateFilter": {"after": after}}
    n = 0
    if isinstance(d, dict) and d.get("success"):
        data = d.get("data")
        n = len(data) if isinstance(data, list) else sum(len(v) for v in (data or {}).values() if isinstance(v, list))
        if n == 0:
            prov = providers_status()
            d = {"success": False, "code": "SEARCH_PROVIDERS_EMPTY", "failureReason": "search_providers_empty",
                 "error": "No search provider returned results (Parallel, Ollama web search, SearXNG, DuckDuckGo). "
                          "Likely quota or rate limiting; see providers. Try again later or use a cloud search.",
                 "providers": {k: v for k, v in prov.items() if k in ("parallel", "ollama", "searxng")}}
            st = 503
    elif isinstance(d, dict):
        d["failureReason"] = failure_reason(st, d)
    log({"event": "search", "query": (body.get("query") or "")[:200], "results": n, "status": st, "dropped": dropped, "after": after, "secs": round(now() - t0, 2), "agent": cur_agent()})
    so = body.get("scrapeOptions") if isinstance(body.get("scrapeOptions"), dict) else None
    cr = (math.ceil(n / 10) * CREDITS["search_per_10"] + (n * CREDITS["scrape"] if so and so.get("formats") else 0)) if n else 0
    stat("search", "ok" if n else ("empty" if st == 503 else "error"), (d or {}).get("failureReason") or "", n=1, chars=n, secs=now() - t0, credits=cr,
         tune=(("stripped_fields",) if dropped else ()))
    return st, d if d is not None else {"success": False, "error": raw[:300].decode(errors="replace")}

# ---------------------------------------------------------------- map with fallback
def do_map(path, body):
    t0 = now(); url = body.get("url", ""); h = host_of(url); limit = int(body.get("limit") or 100)
    st, raw, d = fc_post(path, body)
    if not isinstance(d, dict) or not d.get("success"):
        if isinstance(d, dict): d["failureReason"] = failure_reason(st, d)
        return st, d or {"success": False}
    links = d.get("links") or []
    as_url = lambda x: x.get("url") if isinstance(x, dict) else x
    if len(links) < min(10, limit):
        found = {as_url(x) for x in links if as_url(x)}
        def page_links(u):
            s2, r2, d2 = fc_post("/v2/scrape", {"url": u, "formats": ["links"], "onlyMainContent": False})
            return [l for l in ((d2 or {}).get("data") or {}).get("links", []) or [] if host_of(l).endswith(h.removeprefix("www."))]
        first = page_links(url)
        found.update(first)
        for u in list(dict.fromkeys(first))[:5]:
            if len(found) >= limit: break
            found.update(page_links(u))
        found = [u for u in found if u][:limit]
        fmt_dict = path.startswith("/v2/") and links and isinstance(links[0], dict) or path.startswith("/v2/")
        d["links"] = [{"url": u} for u in found] if fmt_dict else found
        d["fallback"] = "links-crawl"; d["warning"] = None
    log({"event": "map", "host": h, "links": len(d.get("links") or []), "fallback": d.get("fallback"), "secs": round(now() - t0, 2), "agent": cur_agent()})
    nl = len(d.get("links") or [])
    stat("map", "ok" if nl else "empty", d.get("fallback") or "", chars=nl, secs=now() - t0, credits=CREDITS["map"] if nl else 0, host=h,
         tune=(("map_fallback",) if d.get("fallback") else ()))
    return st, d


JOB_RE = re.compile(r"^/v[12]/(crawl|batch/scrape|extract)(?:/([0-9a-f-]{20,}))?$")
def job_created(path, body, st, d):
    m = JOB_RE.match(path)
    if not m or st >= 300 or not isinstance(d, dict) or not d.get("id"): return
    kind = {"crawl": "crawl", "batch/scrape": "batch", "extract": "extract"}[m.group(1)]
    so = body.get("scrapeOptions") if isinstance(body.get("scrapeOptions"), dict) else body
    try:
        c = db(); c.execute("INSERT OR IGNORE INTO jobs VALUES(?,?,?,?,0,?)", (d["id"], kind, cur_agent(), now(), 1 if llm_requested(so or {}) else 0)); c.close()
    except Exception: pass
    stat(kind + "_job", "ok", "started", n=1)

def job_status(path, raw):
    m = JOB_RE.match(urllib.parse.urlsplit(path).path)
    if not m or not m.group(2): return
    d = jload(raw)
    if not isinstance(d, dict) or d.get("status") not in ("completed", "failed", "cancelled"): return
    try:
        c = db(); r = c.execute("SELECT kind, agent, counted, llm FROM jobs WHERE id=?", (m.group(2),)).fetchone()
        if not r or r[2]: c.close(); return
        c.execute("UPDATE jobs SET counted=1 WHERE id=?", (m.group(2),)); c.close()
    except Exception: return
    kind, agent, _, llm = r
    pages = int(d.get("completed") or 0) if kind != "extract" else (1 if d.get("status") == "completed" else 0)
    per = CREDITS["crawl_page" if kind == "crawl" else "batch_page"] + (CREDITS["llm_format_extra"] if llm else 0)
    stat(kind + "_pages", "ok" if d.get("status") == "completed" else d.get("status"), "", n=pages, credits=pages * per if kind != "extract" else 0, agent=agent)


# ---------------------------------------------------------------- /stats
def _since(days):
    return time.strftime("%Y-%m-%d", time.gmtime(now() - (days - 1) * 86400)) if days else "0000"

def stats_json():
    c = db(); out = {"generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                     "credit_model": {"credits": CREDITS, "usd_per_credit": USD_PER_CREDIT or None,
                                      "note": "Equivalent Firecrawl Cloud credits for work done locally (estimate; set CLOUD_* in .env to match your plan)."}}
    periods = {"today": 1, "7d": 7, "30d": 30, "all": 0}
    out["totals"] = {}
    for name, dd in periods.items():
        rows = c.execute("SELECT kind, SUM(n), SUM(CASE WHEN outcome='ok' THEN n ELSE 0 END), SUM(chars), SUM(secs), SUM(credits) FROM usage WHERE day>=? AND kind!='_tune' GROUP BY kind", (_since(dd),)).fetchall()
        kinds = {k: {"n": n, "ok": ok, "ok_pct": round(100 * ok / n, 1) if n else None, "chars_or_results": ch, "avg_secs": round(sec / n, 2) if n else None, "cloud_credits": round(cr, 1)} for k, n, ok, ch, sec, cr in rows}
        cr = sum(v["cloud_credits"] for v in kinds.values())
        out["totals"][name] = {"by_kind": kinds, "cloud_credits_saved": round(cr, 1), "usd_saved": round(cr * USD_PER_CREDIT, 2) if USD_PER_CREDIT else None}
    out["by_agent_30d"] = {}
    for a, k, n, ok, cr in c.execute("SELECT agent, kind, SUM(n), SUM(CASE WHEN outcome='ok' THEN n ELSE 0 END), SUM(credits) FROM usage WHERE day>=? AND kind!='_tune' GROUP BY agent, kind", (_since(30),)):
        ag = out["by_agent_30d"].setdefault(a, {"cloud_credits": 0, "kinds": {}}); ag["kinds"][k] = {"n": n, "ok": ok}; ag["cloud_credits"] = round(ag["cloud_credits"] + cr, 1)
    out["failure_reasons_30d"] = {f"{k}:{r or o}": n for k, o, r, n in c.execute("SELECT kind, outcome, reason, SUM(n) FROM usage WHERE day>=? AND outcome!='ok' AND kind!='_tune' GROUP BY kind, outcome, reason ORDER BY SUM(n) DESC LIMIT 40", (_since(30),))}
    out["recovery_counters_30d"] = {k: n for k, n in c.execute("SELECT counter, SUM(n) FROM tune WHERE day>=? GROUP BY counter ORDER BY SUM(n) DESC", (_since(30),))}
    out["top_hosts_30d"] = [{"host": h, "ok": ok, "fail": f, "last_reason": lr, "avg_secs": round(sec / max(ok + f, 1), 1)} for h, ok, f, lr, sec in
                            c.execute("SELECT host, SUM(ok), SUM(fail), MAX(last_reason), SUM(secs) FROM host_day WHERE day>=? GROUP BY host ORDER BY SUM(ok)+SUM(fail) DESC LIMIT 25", (_since(30),))]
    out["worst_hosts_30d"] = [{"host": h, "ok": ok, "fail": f, "last_reason": lr} for h, ok, f, lr in
                              c.execute("SELECT host, SUM(ok), SUM(fail), MAX(last_reason) FROM host_day WHERE day>=? GROUP BY host HAVING SUM(fail)>0 ORDER BY SUM(fail) DESC LIMIT 25", (_since(30),))]
    out["daily_30d"] = [{"day": d, "requests": n, "cloud_credits": round(cr, 1)} for d, n, cr in
                        c.execute("SELECT day, SUM(n), SUM(credits) FROM usage WHERE day>=? AND kind!='_tune' GROUP BY day ORDER BY day", (_since(30),))]
    out["mcp_sessions_30d"] = [{"agent": a, "client": cl, "sessions": n} for a, cl, n in
                               c.execute("SELECT agent, client, COUNT(*) FROM mcp_sessions WHERE last>=? GROUP BY agent, client ORDER BY COUNT(*) DESC", (now() - 30 * 86400,))]
    c.close()
    st, raw, _ = http("GET", BRIDGE + "/stats", timeout=5); out["ollama"] = jload(raw) if st == 200 else {"error": f"HTTP {st}"}
    try: out["update"] = json.load(open(UPDATE_FILE))
    except Exception: out["update"] = None
    try: out["browser_counters"] = {k: (v.get("counters") if isinstance(v, dict) else None) for k, v in json.load(open(HEALTH_FILE)).get("browsers", {}).items()}
    except Exception: out["browser_counters"] = None
    return out

# ---------------------------------------------------------------- health + status page
def health():
    out = {"api": None, "browsers": {}, "containers": {}, "providers": providers_status()}
    st, _, _ = http("GET", FC + "/v0/health/liveness", timeout=5)
    if st == 404: st, _, _ = http("GET", FC + "/health/liveness", timeout=5)   # newer Firecrawl builds moved it
    out["api"] = "ok" if st == 200 else f"HTTP {st}"
    try:
        hf = json.load(open(HEALTH_FILE))
        out["browsers"] = hf.get("browsers", {}); out["containers"] = hf.get("containers", {}); out["checked"] = hf.get("ts")
    except Exception as e:
        out["browsers"] = {"unknown": f"no health file yet ({type(e).__name__})"}
    return out

def read_logs(hours=24):
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now() - hours * 3600)); rows = []
    try:
        with open(LOG_FILE) as f:
            for line in f:
                if line[8:28] >= cutoff or line.find(cutoff[:13]) >= 0 or True:
                    r = jload(line)
                    if r and r.get("ts", "") >= cutoff: rows.append(r)
    except FileNotFoundError: pass
    return rows


def stats_html():
    try: st = stats_json()
    except Exception as e: return f"<p>stats unavailable: {e}</p>"
    esc = lambda x: str(x).replace("&", "&amp;").replace("<", "&lt;")
    def money(t): return f" (≈ ${t['usd_saved']:,.2f})" if t.get("usd_saved") is not None else ""
    tot = "".join(f"<tr><td>{p}</td><td>{sum(v['n'] for v in t['by_kind'].values()):,}</td><td>{t['cloud_credits_saved']:,.0f}{money(t)}</td>"
                  f"<td>{esc(', '.join(f'{k} {v['n']:,} ({v['ok_pct']}% ok)' for k, v in sorted(t['by_kind'].items())))}</td></tr>"
                  for p, t in st["totals"].items())
    ag = "".join(f"<tr><td>{esc(a)}</td><td>{v['cloud_credits']:,.0f}</td><td>{esc(', '.join(f'{k} {x['n']}' for k, x in sorted(v['kinds'].items())))}</td></tr>"
                 for a, v in sorted(st["by_agent_30d"].items(), key=lambda x: -x[1]["cloud_credits"]))
    rs = "".join(f"<tr><td>{esc(k)}</td><td>{n}</td></tr>" for k, n in list(st["failure_reasons_30d"].items())[:15])
    tc = ", ".join(f"{esc(k)} {n}" for k, n in st["recovery_counters_30d"].items())
    wh = "".join(f"<tr><td>{esc(h['host'])}</td><td>{h['ok']}</td><td>{h['fail']}</td><td>{esc(h['last_reason'])}</td></tr>" for h in st["worst_hosts_30d"][:15])
    ol = st.get("ollama") or {}
    sp = defaultdict(Counter)
    for r in ol.get("search_30d") or []: sp[r["provider"]][r["outcome"]] += r["queries"]
    srows = "".join(f"<tr><td>{esc(pv)}</td><td>{c.get('ok', 0):,}</td><td>{esc(', '.join(f'{o} {n:,}' for o, n in sorted(c.items()) if o != 'ok') or '-')}</td></tr>"
                    for pv, c in sorted(sp.items(), key=lambda x: -sum(x[1].values())))
    pb = ol.get("parallel_budget") or {}
    pbt = (f"<p>Parallel {esc(pb.get('month'))} ({esc(pb.get('mode'))}): {pb.get('requests_this_month', 0):,} searches, "
           f"${pb.get('spent_usd', 0):.2f} used of ${pb.get('limit_usd', 0):.2f} budget "
           f"(free credit ${pb.get('free_credit_usd', 0):.2f}, signup credit left ${pb.get('signup_credit_left_usd', 0):.2f} until {esc(pb.get('signup_expires'))}; "
           f"est. card spend ${pb.get('est_paid_usd', 0):.2f} of ${pb.get('paid_cap_usd', 0):.2f} cap)"
           f"{' <b>- budget used, Parallel paused until next month</b>' if pb.get('exhausted') else ''}.</p>") if pb and "month" in pb else ""
    llm = ", ".join(f"{esc(r['model'])} {r['outcome']} {r['calls']:,} calls ({r['input_tokens']:,} in / {r['output_tokens']:,} out tokens)" for r in ol.get("llm_30d") or [])
    up = st.get("update") or {}
    uph = (f"<h2>Last automatic update</h2><p><b>{esc(up.get('result'))}</b> at {esc(up.get('at'))} (Firecrawl {esc(up.get('release'))}). {esc(up.get('detail') or '')}</p>"
           + ("<ul>" + "".join(f"<li><code>{esc(c)}</code></li>" for c in (up.get("changes") or [])[:20]) + "</ul>" if up.get("changes") else "")) if up else ""
    note = "" if st["credit_model"]["usd_per_credit"] else " Set CLOUD_USD_PER_CREDIT in .env to show dollars."
    return (f"<h2>Usage and estimated savings</h2><p style='color:var(--mut)'>Equivalent Firecrawl Cloud credits for work done locally (estimate).{note}</p>"
            f"<table><tr><th>period</th><th>requests</th><th>cloud credits saved</th><th>by type</th></tr>{tot}</table>"
            f"<h2>By agent (30 days)</h2><table><tr><th>agent</th><th>credits</th><th>activity</th></tr>{ag}</table>"
            f"<h2>Failure reasons (30 days)</h2><table><tr><th>reason</th><th>n</th></tr>{rs}</table>"
            f"<h2>Recovery steps used (30 days)</h2><p>{tc or '-'}</p>"
            f"<h2>Hosts with most failures (30 days)</h2><table><tr><th>host</th><th>ok</th><th>fail</th><th>last reason</th></tr>{wh}</table>"
            f"<h2>Search providers (30 days)</h2>{pbt}<table><tr><th>provider</th><th>answered</th><th>other outcomes</th></tr>{srows}</table>"
            f"<h2>Ollama LLM (30 days)</h2><p>{llm or '-'}</p>{uph}")

def status_html():
    rows = read_logs(); hp = health()
    by = defaultdict(Counter); hosts = defaultdict(Counter); lat = defaultdict(list)
    for r in rows:
        ev = r.get("event")
        if ev in ("scrape", "search", "map"):
            by[ev][r.get("outcome") or ("ok" if r.get("results") or r.get("links") else "empty") if ev != "scrape" else r.get("outcome")] += 1
            lat[ev].append(r.get("secs") or 0)
        if ev == "scrape" and r.get("outcome") != "ok": hosts[r.get("host")][r.get("outcome")] += 1
    esc = lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;")
    def pct(v, k): n = sum(v.values()); return f"{100*v.get(k,0)//max(n,1)}%"
    rowsh = "".join(f"<tr><td>{esc(k)}</td><td>{sum(v.values())}</td><td>{pct(v,'ok')}</td><td>{esc(dict(v))}</td><td>{sorted(lat[k])[len(lat[k])//2] if lat[k] else '-'}s</td></tr>" for k, v in by.items())
    hostsh = "".join(f"<tr><td>{esc(h)}</td><td>{sum(c.values())}</td><td>{esc(dict(c))}</td></tr>" for h, c in sorted(hosts.items(), key=lambda x: -sum(x[1].values()))[:25])
    prov = hp.get("providers", {})
    provh = "".join(f"<tr><td>{esc(k)}</td><td>{esc(v.get('state') if isinstance(v, dict) else v)}</td><td>{esc(v.get('last_ok') if isinstance(v, dict) else '')}</td><td>{esc((v.get('last_error_msg') or '')[:140] if isinstance(v, dict) else '')}</td></tr>" for k, v in prov.items() if isinstance(v, dict) and "state" in v)
    br = "".join(f"<tr><td>{esc(k)}</td><td>{esc(v if not isinstance(v, dict) else v.get('status', 'ok'))}</td><td>{esc(json.dumps(v)[:160])}</td></tr>" for k, v in hp["browsers"].items())
    return f"""<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>Firecrawl status</title>
<style>:root{{--bg:#fff;--fg:#1d1d1f;--mut:#6e6e73;--line:#e5e5ea}}@media(prefers-color-scheme:dark){{:root{{--bg:#111;--fg:#eee;--mut:#999;--line:#333}}}}
body{{background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,sans-serif;margin:0;padding:16px;max-width:1000px}}h1{{font-size:20px}}h2{{font-size:15px;margin-top:24px}}
table{{border-collapse:collapse;width:100%;overflow-x:auto;display:block}}td,th{{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}}th{{color:var(--mut);font-weight:500}}</style></head><body>
<h1>Firecrawl (local) status</h1><p style="color:var(--mut)">Generated {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}. Last 24 h from front-door logs. API: {esc(hp['api'])}.</p>
{stats_html()}
<h2>Last 24 h (from logs)</h2><table><tr><th>type</th><th>n</th><th>ok</th><th>outcomes</th><th>p50</th></tr>{rowsh}</table>
<h2>Providers</h2><table><tr><th>provider</th><th>state</th><th>last ok</th><th>last error</th></tr>{provh}</table>
<h2>Browsers</h2><table><tr><th>service</th><th>status</th><th>detail</th></tr>{br}</table>
<h2>Top failing hosts</h2><table><tr><th>host</th><th>failures</th><th>by reason</th></tr>{hostsh}</table></body></html>"""


# ---------------------------------------------------------------- MCP (Firecrawl's MCP server, filtered for local use)
MCP = os.environ.get("MCP_URL", "http://firecrawl-mcp:3000/mcp")
MCP_KEEP = {"firecrawl_scrape", "firecrawl_search", "firecrawl_map", "firecrawl_crawl", "firecrawl_check_crawl_status"}
MCP_INSTRUCTIONS = (
    "Local self-hosted Firecrawl (free, private; no proxies). Tools: firecrawl_scrape (one page; formats markdown, html, "
    "rawHtml, links, images, summary, query with queryOptions.prompt answered by a local LLM, screenshot via the stealth "
    "browser), firecrawl_search (web search, ~10 results max; set limit), firecrawl_map (site URLs; falls back to link "
    "discovery when there is no sitemap), firecrawl_crawl + firecrawl_check_crawl_status (bounded multi-page; always set "
    "limit, 20-50 by default). Failures include failureReason: antibot (site blocks automated access; use a cloud/proxy "
    "scraper), js_empty, timeout, dns, search_providers_empty (search quota/rate limit; retry later or use cloud search). "
    "Output is capped at ~150k characters (data.truncated=true when cut). For one specific fact (phone, address, price, "
    "hours, yes/no) use firecrawl_ask: a short answer with quotes checked against the page; check 'verified'. "
    "No Alexandria, agent, monitor or research tools here.")
MCP_NOTE = " [Local self-hosted Firecrawl: Alexandria/provider features are not available; failures include failureReason.]"

def mcp_rewrite(msg):
    r = msg.get("result") if isinstance(msg, dict) else None
    if isinstance(r, dict):
        if isinstance(r.get("tools"), list):
            r["tools"] = [dict(t, description=(t.get("description") or "") + MCP_NOTE) if t.get("name") in ("firecrawl_scrape", "firecrawl_search") else t
                          for t in r["tools"] if t.get("name") in MCP_KEEP] + [ASK_TOOL]
        if "serverInfo" in r:
            r["instructions"] = MCP_INSTRUCTIONS
    return msg

LAST_CLIENT = {}   # (agent, ip) -> last MCP clientInfo.name seen (the MCP server runs stateless, so there may be no session id)
def mcp_label(headers, raw):
    """'<agent>-via-<client>' for this MCP session: X-Agent header from the relay + clientInfo.name from initialize."""
    sid = headers.get("Mcp-Session-Id") or headers.get("mcp-session-id")
    xa = re.sub(r"[^A-Za-z0-9._-]+", "-", headers.get("X-Agent") or headers.get("x-agent") or "")[:30].strip("-") or "lan"
    client = None
    try:
        m = json.loads(raw) if raw else None
        if isinstance(m, dict) and m.get("method") == "initialize":
            client = ((m.get("params") or {}).get("clientInfo") or {}).get("name")
    except Exception: pass
    ip = headers.get("X-Forwarded-For") or headers.get("x-forwarded-for") or ""
    if client:
        client = re.sub(r"\s*\(.*$", "", client)   # "claude-code (via mcp-remote 0.16.6)" -> "claude-code"
        LAST_CLIENT[(xa.lower(), ip)] = client
        log({"event": "mcp_initialize", "agent": xa, "client": client, "ip": ip})
    if sid and not client:
        try:
            c = db(); r = c.execute("SELECT agent, client FROM mcp_sessions WHERE sid=?", (sid,)).fetchone()
            if r: c.execute("UPDATE mcp_sessions SET last=? WHERE sid=?", (now(), sid))
            c.close()
            if r: return r[0], r[1]
        except Exception: pass
    client = re.sub(r"[^A-Za-z0-9._-]+", "-", re.sub(r"\s*\(.*$", "", client or LAST_CLIENT.get((xa.lower(), ip)) or "mcp-client"))[:24].strip("-").lower()
    return f"{xa.lower()}-via-{client}", client

def mcp_proxy(method, headers, raw):
    fwd = {k: v for k, v in headers.items() if k.lower() in ("content-type", "accept", "mcp-session-id", "mcp-protocol-version", "last-event-id")}
    fwd["Host"] = "localhost"
    label, client = mcp_label(headers, raw)
    fwd["x-firecrawl-origin"] = label
    CTX.agent = label
    req = urllib.request.Request(MCP, data=raw if method == "POST" else None, method=method, headers=fwd)
    try:
        resp = urllib.request.urlopen(req, timeout=TIMEOUT); st = resp.status
    except urllib.error.HTTPError as e:
        resp = e; st = e.code
    body = resp.read(); ct = resp.headers.get("Content-Type", "application/json"); sid = resp.headers.get("Mcp-Session-Id")
    if sid and not (headers.get("Mcp-Session-Id") or headers.get("mcp-session-id")):
        try:
            c = db(); c.execute("INSERT OR REPLACE INTO mcp_sessions VALUES(?,?,?,?,?,?)", (sid, label, client, headers.get("X-Forwarded-For", ""), now(), now())); c.close()
        except Exception: pass
    try:
        if ct.startswith("application/json") and body:
            m = json.loads(body); body = json.dumps([mcp_rewrite(x) for x in m] if isinstance(m, list) else mcp_rewrite(m)).encode()
        elif ct.startswith("text/event-stream"):
            out = []
            for line in body.decode().split("\n"):
                if line.startswith("data:"):
                    try: line = "data: " + json.dumps(mcp_rewrite(json.loads(line[5:].strip())))
                    except Exception: pass
                out.append(line)
            body = "\n".join(out).encode()
    except Exception as e:
        log({"event": "mcp_rewrite_error", "error": str(e)[:200]})
    return st, body, ct, sid

# ---------------------------------------------------------------- HTTP server
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def _send(self, st, payload, ctype="application/json"):
        raw = payload if isinstance(payload, (bytes, bytearray)) else (payload.encode() if isinstance(payload, str) else json.dumps(payload).encode())
        self.send_response(st); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def _proxy(self, method, body=None):
        st, raw, ct = http(method, FC + self.path, body if body is not None else None)
        if method == "GET" and st == 200: job_status(self.path, raw)
        self._send(st, raw, ct)
    def _mcp(self, method):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)) if method == "POST" else None
        if method == "POST" and raw and b"firecrawl_ask" in raw:
            m = jload(raw)
            if isinstance(m, dict) and m.get("method") == "tools/call" and (m.get("params") or {}).get("name") == "firecrawl_ask":
                CTX.agent = mcp_label(dict(self.headers.items()), raw)[0]
                try: st, res = do_ask(dict((m.get("params") or {}).get("arguments") or {}))
                except Exception as e: st, res = 500, {"success": False, "failureReason": "frontdoor_error", "error": str(e)[:200]}
                ok = bool(res.get("success"))
                stat("mcp:firecrawl_ask", "ok" if ok else "error", "" if ok else res.get("failureReason", ""))
                log({"event": "mcp_call", "tool": "firecrawl_ask", "status": st, "agent": cur_agent(), "error": not ok})
                out = {"jsonrpc": "2.0", "id": m.get("id"), "result": {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}], "isError": not ok}}
                sid = self.headers.get("Mcp-Session-Id")
                body = json.dumps(out).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body)))
                if sid: self.send_header("Mcp-Session-Id", sid)
                self.end_headers(); self.wfile.write(body); return
        st, body, ct, sid = mcp_proxy(method, dict(self.headers.items()), raw)
        self.send_response(st); self.send_header("Content-Type", ct); self.send_header("Content-Length", str(len(body)))
        if sid: self.send_header("Mcp-Session-Id", sid)
        self.end_headers(); self.wfile.write(body)
        if method == "POST" and raw:
            try:
                m = json.loads(raw); m = m if isinstance(m, dict) else {}
                if m.get("method") == "tools/call":
                    tool = (m.get("params") or {}).get("name")
                    txt = body.decode(errors="replace")
                    err = '"isError":true' in txt.replace(" ", "")
                    fr = re.search(r'failureReason\\?"\s*:\s*\\?"([a-z_]+)', txt)
                    log({"event": "mcp_call", "tool": tool, "status": st, "agent": cur_agent(), "error": err})
                    stat("mcp:" + (tool or "?"), "error" if err else "ok", fr.group(1) if fr else "")
            except Exception: pass
    def _set_agent(self, body=None):
        xa = re.sub(r"[^A-Za-z0-9._-]+", "-", (self.headers.get("X-Agent") or ""))[:40].strip("-")
        oa = agent_from_origin(self.headers.get("X-Origin") or (body or {}).get("origin") if isinstance(body, dict) else self.headers.get("X-Origin"))
        cl = re.sub(r"[^A-Za-z0-9._-]+", "-", (self.headers.get("X-FC-Client") or ""))[:40].strip("-")   # set by the gateway from the key
        CTX.agent = oa or (xa and f"{xa}-via-rest") or (cl and f"{cl}-via-rest") or "rest"
    def do_GET(self):
        p = urllib.parse.urlsplit(self.path).path
        self._set_agent()
        if p == "/stats": return self._send(200, stats_json())
        if p == "/mcp": return self._send(405, {"error": "SSE stream not offered; use POST"})
        if p == "/frontdoor/healthz": return self._send(200, {"ok": True})
        if p == "/health/providers": return self._send(200, health())
        if p == "/status": return self._send(200, status_html(), "text/html; charset=utf-8")
        self._proxy("GET")
    def do_DELETE(self):
        if urllib.parse.urlsplit(self.path).path == "/mcp": return self._mcp("DELETE")
        self._proxy("DELETE")
    def do_POST(self):
        p = urllib.parse.urlsplit(self.path).path
        if p == "/mcp": return self._mcp("POST")
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = jload(raw) if raw else {}
        self._set_agent(body if isinstance(body, dict) else None)
        if not isinstance(body, dict): return self._send(400, {"success": False, "failureReason": "bad_request", "error": "invalid JSON body"})
        try:
            if p in ("/v2/scrape", "/v1/scrape"): return self._send(*do_scrape(p, body))
            if p in ("/v2/search", "/v1/search"): return self._send(*do_search(p, body))
            if p in ("/v2/map", "/v1/map"): return self._send(*do_map(p, body))
            if p == "/v2/ask": return self._send(*do_ask(body))
            st, rr, d = fc_post(self.path, body)
            job_created(p, body, st, d)
            return self._send(st, rr if d is None else d)
        except Exception as e:
            log({"event": "frontdoor_error", "path": p, "error": f"{type(e).__name__}: {e}"})
            return self._send(500, {"success": False, "failureReason": "frontdoor_error", "error": f"{type(e).__name__}: {e}"})

if __name__ == "__main__":
    os.makedirs(os.path.dirname(DB), exist_ok=True); init_db()
    log({"event": "start", "thin_chars": THIN_CHARS, "max_chars": DEFAULT_MAX_CHARS, "per_host": PER_HOST, "cache_ttl": CACHE_TTL})
    srv = ThreadingHTTPServer(("0.0.0.0", 8090), H); srv.daemon_threads = True; srv.serve_forever()
