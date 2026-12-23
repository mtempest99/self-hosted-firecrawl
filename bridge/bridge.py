"""ollama-bridge: private adapter between Firecrawl and Ollama Cloud (+ local SearXNG).

Endpoints (private Docker network "llm" only; no host port):
* /v1/*            OpenAI-compatible proxy to https://ollama.com/v1 with the Ollama key added (Firecrawl never sees it).
                   Ollama Cloud ignores structured-output schemas, so json_schema requests (Responses `text.format`
                   or Chat `response_format`) get the schema in the instructions, are validated as JSON, retried
                   up to 3 times, and returned as clean JSON text.
* /search          SearXNG-compatible JSON endpoint (Firecrawl's SEARXNG_ENDPOINT). Providers in SEARCH_ORDER
                   (e.g. "parallel,ollama,searxng"); first with results wins. Parallel (paid API) is metered here:
                   every billed request is counted in SQLite and Parallel is skipped once this month's budget
                   (free monthly credit + remaining signup credit + PARALLEL_PAID_CAP_USD) is used up. Each provider has a circuit breaker:
                   HTTP 429/quota opens it for OLLAMA_QUOTA_COOLDOWN seconds, other failures back off briefly.
                   Results are cached for SEARCH_CACHE_TTL seconds.
* /health/providers  JSON status of each provider (state, last ok, last error, breaker).
* /fc/v2/search    (legacy; the front door now does this) compatibility filter for Firecrawl /v2/search.
* /healthz         liveness.
Logs: JSON lines to stderr and to $LOG_FILE (default /var/log/firecrawl/bridge.jsonl). Keys are never logged.
"""
import calendar
import json, os, re, sys, threading, time, urllib.error, urllib.parse, urllib.request
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OLLAMA = os.environ.get("OLLAMA_BASE", "https://ollama.com").rstrip("/")
SEARXNG = os.environ.get("SEARXNG_URL", "http://searxng:8080").rstrip("/")
ORDER = [s.strip() for s in os.environ.get("SEARCH_ORDER", "ollama,searxng").split(",") if s.strip()]
KEY_FILE = os.environ.get("OLLAMA_KEY_FILE", "/run/secrets/ollama-api-key")
DEFAULT_MODEL = os.environ.get("DEFAULT_MODEL", "deepseek-v4.1-flash")
TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "180"))
CACHE_TTL = int(os.environ.get("SEARCH_CACHE_TTL", "86400"))
QUOTA_COOLDOWN = int(os.environ.get("OLLAMA_QUOTA_COOLDOWN", "1800"))
LOG_FILE = os.environ.get("LOG_FILE", "/var/log/firecrawl/bridge.jsonl")
FC_API = os.environ.get("FIRECRAWL_API_INTERNAL", "http://api:3002").rstrip("/")
# Parallel Search API (paid; https://parallel.ai). Budget is enforced locally, independent of Parallel's own spend limit.
PARALLEL = os.environ.get("PARALLEL_BASE", "https://api.parallel.ai").rstrip("/")
PARALLEL_KEY_FILE = os.environ.get("PARALLEL_KEY_FILE", "/run/secrets/parallel-api-key")
PARALLEL_MODE = os.environ.get("PARALLEL_MODE", "fast")
PARALLEL_USD_PER_REQ = float(os.environ.get("PARALLEL_USD_PER_REQUEST", "0.001"))       # fast/turbo: $1 per 1k
PARALLEL_FREE_MONTHLY = float(os.environ.get("PARALLEL_FREE_MONTHLY_USD", "5"))          # $5/month with a card on file
PARALLEL_PAID_CAP = float(os.environ.get("PARALLEL_PAID_CAP_USD", "10"))                 # max paid spend per month
PARALLEL_SIGNUP = float(os.environ.get("PARALLEL_SIGNUP_USD", "0"))                      # one-time signup credit
PARALLEL_SIGNUP_START = os.environ.get("PARALLEL_SIGNUP_START", "")                      # YYYY-MM-DD it was granted
PARALLEL_SIGNUP_EXPIRES = os.environ.get("PARALLEL_SIGNUP_EXPIRES", "")                  # YYYY-MM-DD (exclusive)
PARALLEL_MARGIN = 0.02                                                                   # stop 2 cents early
_log_lock = threading.Lock()

def key():
    with open(KEY_FILE) as f:
        return f.read().strip()

def log(event, **kw):
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "svc": "bridge", "event": event, **kw}
    line = json.dumps(rec, ensure_ascii=False)
    print(line, file=sys.stderr, flush=True)
    try:
        with _log_lock, open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass

def ollama(method, path, body=None, timeout=None):
    req = urllib.request.Request(OLLAMA + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + key(), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout or TIMEOUT) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        return 599, json.dumps({"error": f"{type(e).__name__}: {e}"}).encode()

# ---- provider health / circuit breakers ----------------------------------
class Provider:
    def __init__(self, name):
        self.name, self.open_until, self.fails = name, 0.0, 0
        self.last_ok = self.last_err = None; self.last_err_msg = ""; self.ok_count = self.err_count = self.empty_count = 0
        self.lock = threading.Lock()
    def available(self):
        return time.time() >= self.open_until
    def ok(self, empty=False):
        with self.lock:
            self.fails = 0; self.last_ok = time.time()
            if empty: self.empty_count += 1
            else: self.ok_count += 1
    def fail(self, msg, cooldown=None):
        with self.lock:
            self.fails += 1; self.err_count += 1; self.last_err = time.time(); self.last_err_msg = msg[:300]
            cd = cooldown if cooldown is not None else min(15 * 2 ** (self.fails - 1), 300)   # 15s,30s,...,5min
            self.open_until = time.time() + cd
    def status(self):
        now = time.time()
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) if t else None
        st = "ok" if self.available() and (self.last_ok or 0) >= (self.last_err or 0) else ("cooldown" if not self.available() else "degraded")
        return {"state": st, "breaker_open_for_s": max(0, int(self.open_until - now)), "last_ok": iso(self.last_ok),
                "last_error": iso(self.last_err), "last_error_msg": self.last_err_msg,
                "counts": {"ok": self.ok_count, "empty": self.empty_count, "error": self.err_count}}

PROV = {"parallel": Provider("parallel"), "ollama": Provider("ollama"), "searxng": Provider("searxng"), "llm": Provider("llm")}

# ---- search cache ----------------------------------------------------------
class TTLCache:
    def __init__(self, ttl, maxn=5000):
        self.ttl, self.maxn, self.d, self.lock = ttl, maxn, OrderedDict(), threading.Lock()
    def get(self, k):
        with self.lock:
            v = self.d.get(k)
            if not v or v[0] < time.time(): self.d.pop(k, None); return None
            self.d.move_to_end(k); return v[1]
    def put(self, k, val):
        with self.lock:
            self.d[k] = (time.time() + self.ttl, val); self.d.move_to_end(k)
            while len(self.d) > self.maxn: self.d.popitem(last=False)
SCACHE = TTLCache(CACHE_TTL)

# ---- JSON enforcement for LLM calls ----------------------------------------
def extract_json(text):
    if text is None: return None
    t = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if m: t = m.group(1).strip()
    for cand in (t, t[t.find("{"):t.rfind("}") + 1] if "{" in t else "", t[t.find("["):t.rfind("]") + 1] if "[" in t else ""):
        if not cand: continue
        try: return json.dumps(json.loads(cand), ensure_ascii=False)
        except Exception: pass
    return None

def schema_instruction(schema):
    return ("You must respond with ONLY a single JSON value that is valid against this JSON Schema. "
            "No prose, no markdown, no code fences. Use null for unknown optional values.\nJSON Schema:\n"
            + json.dumps(schema, ensure_ascii=False))

def llm_call(path, body):
    """POST to Ollama /v1 with one retry on 429/5xx; records llm provider health."""
    for attempt in range(2):
        st, raw = ollama("POST", path, body)
        if st == 200:
            PROV["llm"].ok(); return st, raw
        msg = raw[:200].decode(errors="replace")
        if st in (429, 500, 502, 503, 504, 599) and attempt == 0:
            log("llm_retry", status=st, msg=msg); time.sleep(3); continue
        PROV["llm"].fail(f"HTTP {st}: {msg}", cooldown=0)
        return st, raw
    return st, raw

def responses_text(resp):
    return "".join(c.get("text", "") for item in resp.get("output", []) or [] for c in item.get("content", []) or []
                   if c.get("type") == "output_text")

def handle_responses(body):
    fmt = (body.get("text") or {}).get("format") or {}
    if fmt.get("type") != "json_schema" or body.get("stream"):
        return llm_call("/v1/responses", body)
    b = dict(body)
    b["text"] = {k: v for k, v in (body.get("text") or {}).items() if k != "format"}
    b["instructions"] = ((body.get("instructions") or "") + "\n\n" + schema_instruction(fmt.get("schema", {}))).strip()
    for attempt in range(3):
        st, raw = llm_call("/v1/responses", b)
        if st != 200: return st, raw
        resp = json.loads(raw); js = extract_json(responses_text(resp))
        if js is not None:
            for item in resp.get("output", []) or []:
                if item.get("type") == "message":
                    item["content"] = [{"type": "output_text", "text": js, "annotations": []}]
            resp["output"] = [i for i in resp.get("output", []) if i.get("type") in ("message", "reasoning")] or resp.get("output", [])
            resp["text"] = body.get("text", resp.get("text"))
            return 200, json.dumps(resp).encode()
        log("llm_nonjson", api="responses", attempt=attempt + 1)
        b["instructions"] += "\n\nYour previous answer was not valid JSON. Output ONLY the JSON value."
    return 502, json.dumps({"error": {"message": "model did not return valid JSON for the requested schema", "type": "bridge_error"}}).encode()

def handle_chat(body):
    rf = body.get("response_format") or {}
    if rf.get("type") != "json_schema" or body.get("stream"):
        return llm_call("/v1/chat/completions", body)
    b = dict(body); b.pop("response_format", None)
    b["messages"] = [{"role": "system", "content": schema_instruction((rf.get("json_schema") or {}).get("schema", {}))}] + list(body.get("messages", []))
    for attempt in range(3):
        st, raw = llm_call("/v1/chat/completions", b)
        if st != 200: return st, raw
        resp = json.loads(raw)
        js = extract_json(((resp.get("choices") or [{}])[0].get("message") or {}).get("content"))
        if js is not None:
            resp["choices"][0]["message"]["content"] = js; return 200, json.dumps(resp).encode()
        log("llm_nonjson", api="chat", attempt=attempt + 1)
        b["messages"] = b["messages"] + [{"role": "user", "content": "Output ONLY the JSON value, nothing else."}]
    return 502, json.dumps({"error": {"message": "model did not return valid JSON for the requested schema", "type": "bridge_error"}}).encode()

# ---- search providers -------------------------------------------------------
def search_ollama(q, page):
    if page > 1: return []          # no paging; [] ends Firecrawl's page loop
    for attempt in range(2):
        st, raw = ollama("POST", "/api/web_search", {"query": q, "max_results": 10}, timeout=30)
        if st == 200:
            return [{"url": r.get("url"), "title": r.get("title"), "content": (r.get("content") or "")[:500]}
                    for r in json.loads(raw).get("results", []) if r.get("url")]
        msg = raw[:200].decode(errors="replace")
        if st == 429:
            cd = QUOTA_COOLDOWN if "limit" in msg.lower() else 60
            raise ProviderError(f"HTTP 429 quota/rate limit: {msg}", cooldown=cd)
        if st >= 500 and attempt == 0:
            time.sleep(2); continue
        raise ProviderError(f"HTTP {st}: {msg}")

def search_searxng(q, page, qs, after=None):
    params = {"q": q, "format": "json", "pageno": page}
    if after:   # SearXNG only knows whole ranges: use the smallest one that covers the date
        age = (time.time() - calendar.timegm(time.strptime(after, "%Y-%m-%d"))) / 86400
        params["time_range"] = "day" if age <= 1 else "week" if age <= 8 else "month" if age <= 32 else "year"
    for k in ("language", "categories"):
        if qs.get(k, [""])[0]: params[k] = qs[k][0]
    with urllib.request.urlopen(SEARXNG + "/search?" + urllib.parse.urlencode(params), timeout=20) as r:
        d = json.loads(r.read())
    res = [{"url": x.get("url"), "title": x.get("title"), "content": x.get("content", "")} for x in d.get("results", []) if x.get("url")]
    if not res and d.get("unresponsive_engines"):
        raise ProviderError("no results; unresponsive engines: " + json.dumps(d.get("unresponsive_engines"))[:250], cooldown=30)
    return res

def parallel_key():
    try:
        with open(PARALLEL_KEY_FILE) as f: return f.read().strip()
    except OSError: return ""

def search_parallel(q, page, after=None):
    if page > 1: return []
    body = {"objective": q, "search_queries": [q[:200]], "mode": PARALLEL_MODE, "advanced_settings": {"max_results": 10}}
    if after: body["advanced_settings"]["source_policy"] = {"after_date": after}
    for attempt in range(2):
        req = urllib.request.Request(PARALLEL + "/v1/search", data=json.dumps(body).encode(), method="POST",
                                     headers={"x-api-key": parallel_key(), "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r: d = json.loads(r.read())
        except urllib.error.HTTPError as e:
            msg = e.read()[:200].decode(errors="replace")
            if e.code >= 500 and attempt == 0: time.sleep(2); continue
            if e.code == 429: raise ProviderError(f"HTTP 429 rate limit: {msg}", cooldown=60)
            if e.code in (401, 402, 403): raise ProviderError(f"HTTP {e.code} (key, credit or spend limit): {msg}", cooldown=3600)
            raise ProviderError(f"HTTP {e.code}: {msg}")
        bill("parallel", sum(int(u.get("count") or 0) for u in (d.get("usage") or []) if u.get("name") == "sku_search") or 1)
        return [{"url": x.get("url"), "title": x.get("title"), "content": " ".join(x.get("excerpts") or [])[:500]}
                for x in d.get("results", []) if x.get("url")]

class ProviderError(Exception):
    def __init__(self, msg, cooldown=None):
        super().__init__(msg); self.cooldown = cooldown

def handle_search(qs):
    q = qs.get("q", [""])[0]; page = int(qs.get("pageno", ["1"])[0] or 1)
    m = re.search(r"\s*\bfcafter:(\d{4}-\d{2}-\d{2})\b", q)   # date filter added by the front door (from tbs)
    after = m.group(1) if m else None
    if m: q = (q[:m.start()] + q[m.end():]).strip()
    ck = json.dumps([q.strip().lower(), after, page, qs.get("language", [""])[0], qs.get("categories", [""])[0]])
    hit = SCACHE.get(ck)
    if hit is not None:
        log("search", provider=hit["provider"], page=page, results=len(hit["results"]), cache=True)
        stat_search("cache", "ok", len(hit["results"]))
        return 200, json.dumps(hit).encode()
    attempts = []
    for name in ORDER:
        p = PROV.get(name)
        if not p: continue
        if not p.available():
            attempts.append({"provider": name, "skipped": f"cooldown {int(p.open_until - time.time())}s"}); continue
        if name == "ollama" and after:   # it can't filter by date, and unfiltered results would look filtered
            attempts.append({"provider": name, "skipped": "no date filter"}); continue
        if name == "parallel":
            if page > 1: continue
            if not parallel_key():
                attempts.append({"provider": name, "skipped": "no key"}); continue
            b = parallel_budget()
            if b["exhausted"]:
                attempts.append({"provider": name, "skipped": "monthly budget used"}); stat_search(name, "budget"); continue
        t = time.time()
        try:
            res = (search_parallel(q, page, after) if name == "parallel" else search_ollama(q, page) if name == "ollama"
                   else search_searxng(q, page, qs, after))
            p.ok(empty=not res)
            if page == 1: stat_search(name, "ok" if res else "empty", len(res))
            attempts.append({"provider": name, "results": len(res), "secs": round(time.time() - t, 2)})
            if res:
                out = {"query": q, "results": res, "provider": name, "attempts": attempts}
                SCACHE.put(ck, out)
                log("search", provider=name, page=page, results=len(res), attempts=attempts)
                return 200, json.dumps(out).encode()
            if name == "ollama" and page > 1:
                break
        except ProviderError as e:
            stat_search(name, "quota" if "429" in str(e) else "error")
            p.fail(str(e), e.cooldown); attempts.append({"provider": name, "error": str(e)[:200]})
        except Exception as e:
            p.fail(f"{type(e).__name__}: {e}"); attempts.append({"provider": name, "error": f"{type(e).__name__}: {e}"[:200]})
    log("search_empty", page=page, attempts=attempts)
    if page == 1: stat_search("all", "empty")
    return 200, json.dumps({"query": q, "results": [], "attempts": attempts}).encode()


# ---- daily counters (SQLite; tiny) -------------------------------------------
import sqlite3
STATS_DB = os.environ.get("STATS_DB", "/data/bridge.sqlite")
def _db():
    c = sqlite3.connect(STATS_DB, timeout=10, isolation_level=None); c.execute("PRAGMA journal_mode=WAL"); return c
def init_stats():
    try:
        os.makedirs(os.path.dirname(STATS_DB), exist_ok=True); c = _db()
        c.execute("CREATE TABLE IF NOT EXISTS llm(day TEXT, model TEXT, path TEXT, outcome TEXT, n INT, in_tok INT, out_tok INT, secs REAL, PRIMARY KEY(day,model,path,outcome))")
        c.execute("CREATE TABLE IF NOT EXISTS search(day TEXT, provider TEXT, outcome TEXT, n INT, results INT, PRIMARY KEY(day,provider,outcome))")
        c.execute("CREATE TABLE IF NOT EXISTS billing(day TEXT, provider TEXT, n INT, PRIMARY KEY(day,provider))")
        c.close()
    except Exception as e: log("stats_init_error", error=str(e)[:200])
def _today(): return time.strftime("%Y-%m-%d", time.gmtime())
def stat_llm(model, path, outcome, in_tok=0, out_tok=0, secs=0.0):
    try:
        c = _db(); c.execute("INSERT INTO llm VALUES(?,?,?,?,1,?,?,?) ON CONFLICT(day,model,path,outcome) DO UPDATE SET n=n+1, in_tok=in_tok+excluded.in_tok, out_tok=out_tok+excluded.out_tok, secs=secs+excluded.secs",
                             (_today(), model, path, outcome, in_tok, out_tok, secs)); c.close()
    except Exception: pass
def stat_search(provider, outcome, results=0):
    try:
        c = _db(); c.execute("INSERT INTO search VALUES(?,?,?,1,?) ON CONFLICT(day,provider,outcome) DO UPDATE SET n=n+1, results=results+excluded.results",
                             (_today(), provider, outcome, results)); c.close()
    except Exception: pass
def bill(provider, n=1):
    try:
        c = _db(); c.execute("INSERT INTO billing VALUES(?,?,?) ON CONFLICT(day,provider) DO UPDATE SET n=n+excluded.n", (_today(), provider, n)); c.close()
    except Exception as e: log("billing_error", error=str(e)[:200])

def parallel_budget():
    """Conservative monthly budget. Assumes the one-time signup credit is consumed first (from PARALLEL_SIGNUP_START),
    then the free monthly credit, then the card, which is capped at PARALLEL_PAID_CAP_USD per calendar month (UTC)."""
    today = _today(); m0 = today[:8] + "01"
    c = _db()
    n_month = c.execute("SELECT COALESCE(SUM(n),0) FROM billing WHERE provider='parallel' AND day>=?", (m0,)).fetchone()[0]
    n_before = c.execute("SELECT COALESCE(SUM(n),0) FROM billing WHERE provider='parallel' AND day>=? AND day<?",
                         (PARALLEL_SIGNUP_START or "0000-00-00", m0)).fetchone()[0]
    c.close()
    spent = n_month * PARALLEL_USD_PER_REQ
    signup_active = PARALLEL_SIGNUP > 0 and (not PARALLEL_SIGNUP_EXPIRES or today < PARALLEL_SIGNUP_EXPIRES)
    signup_left_at_month_start = max(0.0, PARALLEL_SIGNUP - n_before * PARALLEL_USD_PER_REQ) if signup_active else 0.0
    free = PARALLEL_FREE_MONTHLY + signup_left_at_month_start
    limit = free + PARALLEL_PAID_CAP
    return {"month": today[:7], "mode": PARALLEL_MODE, "requests_this_month": n_month, "spent_usd": round(spent, 3),
            "free_credit_usd": round(free, 2), "signup_credit_left_usd": round(max(0.0, signup_left_at_month_start - spent), 2) if signup_active else 0,
            "signup_expires": PARALLEL_SIGNUP_EXPIRES or None, "est_paid_usd": round(max(0.0, spent - free), 3),
            "paid_cap_usd": PARALLEL_PAID_CAP, "limit_usd": round(limit, 2), "remaining_usd": round(max(0.0, limit - spent), 3),
            "exhausted": spent >= limit - PARALLEL_MARGIN}

def usage_tokens(raw):
    try:
        u = json.loads(raw).get("usage") or {}
        return int(u.get("prompt_tokens") or u.get("input_tokens") or 0), int(u.get("completion_tokens") or u.get("output_tokens") or 0)
    except Exception: return 0, 0
def stats_json():
    since = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 29 * 86400)); c = _db()
    llm = [{"model": m, "path": p, "outcome": o, "calls": n, "input_tokens": i, "output_tokens": t, "avg_secs": round(sec / n, 2) if n else None}
           for m, p, o, n, i, t, sec in c.execute("SELECT model,path,outcome,SUM(n),SUM(in_tok),SUM(out_tok),SUM(secs) FROM llm WHERE day>=? GROUP BY model,path,outcome", (since,))]
    srch = [{"provider": p, "outcome": o, "queries": n, "results": r} for p, o, n, r in
            c.execute("SELECT provider,outcome,SUM(n),SUM(results) FROM search WHERE day>=? GROUP BY provider,outcome", (since,))]
    allt = c.execute("SELECT SUM(n), SUM(in_tok), SUM(out_tok) FROM llm").fetchone(); alls = c.execute("SELECT SUM(n) FROM search").fetchone(); c.close()
    try: pb = parallel_budget() if parallel_key() else None
    except Exception as e: pb = {"error": str(e)[:200]}
    return {"llm_30d": llm, "search_30d": srch, "parallel_budget": pb, "all_time": {"llm_calls": allt[0] or 0, "input_tokens": allt[1] or 0, "output_tokens": allt[2] or 0, "search_queries": alls[0] or 0},
            "providers": {k: v.status() for k, v in PROV.items()}}

# ---- legacy Firecrawl /v2/search compatibility (front door supersedes) --------
SEARCH_KEYS = {"query", "limit", "tbs", "filter", "sources", "categories", "includeDomains", "excludeDomains", "lang",
               "enterprise", "country", "location", "origin", "integration", "timeout", "ignoreInvalidURLs",
               "asyncScraping", "highlights", "scrapeOptions"}
def handle_fc_search(body):
    clean = {k: v for k, v in body.items() if k in SEARCH_KEYS}
    if isinstance(clean.get("sources"), list):
        clean["sources"] = [s for s in clean["sources"] if (s if isinstance(s, str) else (s or {}).get("type")) in ("web", "images", "news")] or ["web"]
    clean.pop("highlights", None)
    req = urllib.request.Request(FC_API + "/v2/search", method="POST", data=json.dumps(clean).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r: return r.status, r.read()
    except urllib.error.HTTPError as e: return e.code, e.read()

class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def _send(self, st, raw, ctype="application/json"):
        self.send_response(st); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(raw)))
        self.end_headers(); self.wfile.write(raw)
    def log_message(self, fmt, *a):
        pass
    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        if u.path == "/healthz": return self._send(200, b'{"ok":true}')
        if u.path == "/stats": return self._send(200, json.dumps(stats_json()).encode())
        if u.path == "/health/providers":
            pb = parallel_budget() if parallel_key() else None
            return self._send(200, json.dumps({k: v.status() for k, v in PROV.items()} | {"search_order": ORDER, "model": DEFAULT_MODEL, "parallel_budget": pb}).encode())
        if u.path == "/search": return self._send(*handle_search(urllib.parse.parse_qs(u.query)))
        if u.path.startswith("/v1/"): return self._send(*ollama("GET", u.path))
        self._send(404, b'{"error":"not found"}')
    def do_POST(self):
        u = urllib.parse.urlsplit(self.path)
        try: body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except Exception: return self._send(400, b'{"error":"invalid json"}')
        if u.path == "/fc/v2/search": return self._send(*handle_fc_search(body))
        if u.path.startswith("/v1/"):
            m = body.get("model") or ""
            if not m or m.startswith(("gpt-", "o1", "o3", "o4", "text-embedding", "claude", "gemini")):   # non-Ollama names -> default
                body["model"] = DEFAULT_MODEL
            t = time.time()
            st, raw = handle_responses(body) if u.path == "/v1/responses" else handle_chat(body) if u.path == "/v1/chat/completions" else llm_call(u.path, body)
            log("llm", path=u.path, status=st, secs=round(time.time() - t, 2), model=body["model"])
            it, ot = usage_tokens(raw) if st == 200 else (0, 0)
            stat_llm(body["model"], u.path, "ok" if st == 200 else f"http_{st}", it, ot, time.time() - t)
            return self._send(st, raw)
        self._send(404, b'{"error":"not found"}')

if __name__ == "__main__":
    init_stats()
    log("start", search_order=ORDER, model=DEFAULT_MODEL, cache_ttl=CACHE_TTL)
    ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
