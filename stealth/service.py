"""stealth-browser: Firecrawl-compatible browser service using Camoufox (anti-detect Firefox), headful on Xvfb.

API (same contract as Firecrawl's playwright-service, so Firecrawl uses it via PLAYWRIGHT_MICROSERVICE_URL):
  POST /scrape  {url, wait_after_load?, timeout?, headers?, check_selector?, skip_tls_verification?}
             -> {content, pageStatusCode, contentType?, pageError?}
  GET  /health  -> {status, engine, version, activePages, maxConcurrentPages, browserAgeContexts}
Extras for the front door:
  POST /render  {url, waitFor?, timeout?, actions?, screenshot?, fullPage?} -> {html, markdown, screenshot?, pageStatusCode, url, title, actions}

Behaviour:
* One browser with a fixed Camoufox fingerprint (FP_OS) and locale/timezone matching this IP (geoip); recycled every
  RECYCLE_AFTER contexts or when memory passes RECYCLE_MEM_FRACTION of the limit, without interrupting pages in progress. A User-Agent passed by the caller is ignored by default: it would contradict the fingerprint.
* Cookies + localStorage persist per registrable domain in /data/profiles (like a returning visitor).
* Waits smartly for JS pages: DOM ready -> network idle (bounded) -> text-length stable -> optional caller wait.
* Bot interstitials ("Just a moment", "Checking your browser") get extra time to clear on their own.
* Fallback to the stock Chromium service (FALLBACK_URL) if Camoufox itself errors.
"""
import asyncio, base64, json, os, re, time, urllib.parse
from aiohttp import web, ClientSession, ClientTimeout
import uuid
import tldextract
from markdownify import markdownify
from playwright.async_api import async_playwright
from camoufox.async_api import AsyncNewBrowser

MAX_PAGES = int(os.environ.get("MAX_CONCURRENT_PAGES", "5"))
FP_OS = os.environ.get("FP_OS", "windows")
RECYCLE_AFTER = int(os.environ.get("RECYCLE_AFTER", "300"))
# Also recycle when the container's memory passes this share of its limit (0 = off). Firefox grows under constant load.
RECYCLE_MEM_FRACTION = float(os.environ.get("RECYCLE_MEM_FRACTION", "0.6"))
PAGE_GRACE_S = int(os.environ.get("PAGE_GRACE_S", "15"))   # hard stop this long after a request's own timeout
CLOSE_TIMEOUT_S = int(os.environ.get("CLOSE_TIMEOUT_S", "15"))   # closing a page or browser can hang too
HARD_TIMEOUTS_TO_RECYCLE = int(os.environ.get("HARD_TIMEOUTS_TO_RECYCLE", "3"))
DOCUMENT_RE = re.compile(r"application/(pdf|msword|rtf|vnd\.openxmlformats|vnd\.ms-excel|vnd\.oasis\.opendocument)|text/rtf", re.I)
class DocumentResponse(Exception): """A PDF or Office file: left to Firecrawl's own parsers."""
RETIRE_GRACE_S = int(os.environ.get("RETIRE_GRACE_S", "240"))   # an old browser is closed after this even if pages hang
BLOCK_MEDIA = os.environ.get("BLOCK_MEDIA", "true").lower() == "true"
ALLOW_UA = os.environ.get("ALLOW_UA_OVERRIDE", "false").lower() == "true"
PERSIST = os.environ.get("PERSIST_PROFILES", "true").lower() == "true"
FALLBACK_URL = os.environ.get("FALLBACK_URL", "")
PROFILE_DIR = "/data/profiles"
NETIDLE_MS = int(os.environ.get("NETIDLE_MAX_MS", "5000"))
STABLE_MAX_MS = int(os.environ.get("STABLE_MAX_MS", "6000"))
CHALLENGE_MAX_MS = int(os.environ.get("CHALLENGE_MAX_MS", "15000"))
SOFT_BLOCK_OVERRIDE = os.environ.get("SOFT_BLOCK_OVERRIDE", "true").lower() == "true"   # real content behind a 403 -> report 200
EXTRACT = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None)
CHALLENGE_RE = re.compile(r"just a moment|checking your browser|verifying you are human|please wait while we|ddos protection|one more step", re.I)
try: VERSION = open("/app/camoufox-version.txt").read().strip().replace("\n", " ")[:200]
except Exception: VERSION = "unknown"

state = {"pw": None, "browser": None, "gen": 0, "contexts": 0, "lock": asyncio.Lock(), "active": 0, "started": time.time(),
         "by_gen": {}, "retired": {}, "mem_checked": 0.0, "mem_over": False, "hard_timeouts": 0}
# Recycling never waits for the browser to go idle (under load it never does): a new browser takes new pages and
# the old one is "retired", closed as soon as its last page finishes (or after RETIRE_GRACE_S).
COUNTERS = {}   # since start; exposed in /health for the front door's stats
def count(k, n=1): COUNTERS[k] = COUNTERS.get(k, 0) + n
sem = asyncio.Semaphore(MAX_PAGES)

def log(**kw):
    print(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "svc": "stealth-browser", **kw}), flush=True)

def mem_over():
    """Container memory (cgroup v2, minus reclaimable file cache, as docker stats counts it) above the threshold."""
    if RECYCLE_MEM_FRACTION <= 0: return False
    now = time.time()
    if now - state["mem_checked"] < 10: return state["mem_over"]
    state["mem_checked"] = now
    try:
        lim = open("/sys/fs/cgroup/memory.max").read().strip()
        if lim == "max": return False
        cur = int(open("/sys/fs/cgroup/memory.current").read())
        stat = dict(l.split() for l in open("/sys/fs/cgroup/memory.stat"))
        used = cur - int(stat.get("inactive_file", 0))
        state["mem_over"] = used > RECYCLE_MEM_FRACTION * int(lim)
        state["mem_gib"] = round(used / 2**30, 2)
    except Exception: state["mem_over"] = False
    return state["mem_over"]

async def close_browser(gen, b, why):
    state["retired"].pop(gen, None); state["by_gen"].pop(gen, None)
    try: await asyncio.wait_for(b.close(), CLOSE_TIMEOUT_S)
    except Exception as e:
        log(event="browser_close_failed", gen=gen, error=type(e).__name__); count("browser_close_failed")
    log(event="browser_closed", gen=gen, reason=why)

async def get_browser():
    # Shielded: a page that hits its time limit during a launch must not abandon a half-started browser.
    return await asyncio.shield(asyncio.ensure_future(_get_browser()))

async def _get_browser():
    """Return (browser, generation) for a new page; retire and replace the browser when it is due."""
    async with state["lock"]:
        b, gen = state["browser"], state["gen"]
        if b and b.is_connected():
            # Memory counts browsers still draining, so only judge it once they are gone (else: a cascade of launches).
            due = "contexts" if state["contexts"] >= RECYCLE_AFTER else ("memory" if not state["retired"] and mem_over() else None)
            if not due: return b, gen
            if state["by_gen"].get(gen, 0) > 0:
                state["retired"][gen] = (b, time.time())
                log(event="browser_retired", gen=gen, reason=due, active=state["by_gen"].get(gen, 0), mem_gib=state.get("mem_gib"))
            else:
                await close_browser(gen, b, due)
            count("browser_recycles_" + due)
        elif b:
            await close_browser(gen, b, "disconnected")
        if not state["pw"]: state["pw"] = await async_playwright().start()
        state["browser"] = await asyncio.wait_for(AsyncNewBrowser(state["pw"], headless="virtual", os=FP_OS, geoip=True, humanize=True,
                                                                  block_webrtc=True, i_know_what_im_doing=True), 90)
        state["hard_timeouts"] = 0
        state["gen"] += 1; state["contexts"] = 0; state["mem_over"] = False; state["mem_checked"] = time.time()
        log(event="browser_launched", gen=state["gen"], os=FP_OS, version=VERSION); count("browser_launches")
        return state["browser"], state["gen"]

async def page_done(gen):
    if gen not in state["by_gen"]: return   # its browser was already force-closed
    state["by_gen"][gen] -= 1
    if gen in state["retired"] and state["by_gen"][gen] <= 0:
        await close_browser(gen, state["retired"][gen][0], "drained")

async def reaper():
    """Close retired browsers whose pages hang past RETIRE_GRACE_S."""
    while True:
        await asyncio.sleep(30)
        for gen, (b, t) in list(state["retired"].items()):
            if time.time() - t > RETIRE_GRACE_S:
                await close_browser(gen, b, "grace_expired"); count("browser_force_closed")

def site_key(url):
    e = EXTRACT(url); return (e.top_domain_under_public_suffix if hasattr(e, "top_domain_under_public_suffix") else e.registered_domain) or (urllib.parse.urlsplit(url).hostname or "unknown")

def profile_path(url):
    return os.path.join(PROFILE_DIR, re.sub(r"[^a-z0-9.-]", "_", site_key(url).lower()) + ".json")

def load_profile(pp):
    """Saved cookies for a site, or None. A damaged file is removed rather than failing every later visit."""
    try:
        with open(pp) as f: return json.load(f)
    except FileNotFoundError: return None
    except Exception:
        count("profile_damaged")
        try: os.unlink(pp)
        except OSError: pass
        return None

def save_profile(pp, data):
    """Write to a temporary file, then rename: another page may be reading this site's cookies."""
    tmp = f"{pp}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "w") as f: json.dump(data, f)
        os.replace(tmp, pp)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

async def new_context(url, skip_tls, headers, block_media):
    b, gen = await get_browser()
    state["by_gen"][gen] = state["by_gen"].get(gen, 0) + 1
    try: return await _new_context(b, gen, url, skip_tls, headers, block_media)
    except BaseException:
        await page_done(gen); raise

async def _new_context(b, gen, url, skip_tls, headers, block_media):
    kw = {"ignore_https_errors": bool(skip_tls)}
    pp = profile_path(url)
    saved = load_profile(pp) if PERSIST else None
    if saved: kw["storage_state"] = saved
    ctx = await b.new_context(**kw)
    state["contexts"] += 1
    extra = {k: v for k, v in (headers or {}).items() if k.lower() != "user-agent" or ALLOW_UA}
    if extra: await ctx.set_extra_http_headers(extra)
    if block_media:
        async def route(r):
            if r.request.resource_type in ("media", "font"): await r.abort()
            else: await r.continue_()
        await ctx.route("**/*", route)
    return ctx, pp, gen

async def smart_wait(page, wait_after_load, deadline):
    rem = lambda: max(0, int((deadline - time.time()) * 1000))
    try: await page.wait_for_load_state("networkidle", timeout=min(NETIDLE_MS, rem()))
    except Exception: pass
    # bot interstitial: give it time to clear itself
    try:
        t = (await page.title()) or ""
        if CHALLENGE_RE.search(t):
            count("challenge_waits")
            end = time.time() + min(CHALLENGE_MAX_MS, rem()) / 1000
            while time.time() < end and CHALLENGE_RE.search((await page.title()) or ""):
                await page.wait_for_timeout(1000)
    except Exception: pass
    # text-length stability (JS-rendered content)
    last, stable, end = -1, 0, time.time() + min(STABLE_MAX_MS, rem()) / 1000
    while time.time() < end:
        try: n = await page.evaluate("() => (document.body && document.body.innerText || '').length")
        except Exception: break
        stable = stable + 1 if n == last and n > 0 else 0
        if stable >= 2: break
        last = n; await page.wait_for_timeout(500)
    if wait_after_load: await page.wait_for_timeout(min(int(wait_after_load), rem()))

async def run_actions(page, actions, deadline):
    out = []
    for a in actions or []:
        t = a.get("type")
        try:
            if t == "wait":
                if a.get("selector"): await page.wait_for_selector(a["selector"], timeout=max(1000, int((deadline - time.time()) * 1000)))
                else: await page.wait_for_timeout(int(a.get("milliseconds", 1000)))
            elif t == "click": await page.click(a["selector"], timeout=10000)
            elif t == "write": await page.keyboard.type(a.get("text", ""), delay=40)
            elif t == "press": await page.keyboard.press(a.get("key", "Enter"))
            elif t == "scroll":
                dy = -900 if a.get("direction") == "up" else 900
                if a.get("selector"): await page.locator(a["selector"]).scroll_into_view_if_needed()
                else: await page.mouse.wheel(0, dy)
                await page.wait_for_timeout(600)
            elif t == "executeJavascript": out.append({"type": t, "result": await page.evaluate(a.get("script", "null"))}); continue
            elif t == "screenshot":
                out.append({"type": t, "screenshot": "data:image/png;base64," + base64.b64encode(await page.screenshot(full_page=bool(a.get("fullPage")))).decode()}); continue
            out.append({"type": t, "ok": True})
        except Exception as e:
            out.append({"type": t, "ok": False, "error": str(e)[:200]})
    return out

async def load(url, timeout_ms, *args, **kw):
    """One page with a hard time limit. Several browser calls have no timeout of their own, so a frozen page could
    otherwise hold its slot forever (2026-12-22: all 8 slots, for 11 minutes)."""
    deadline = time.time() + (timeout_ms or 60000) / 1000 - 1
    # Queued too long: the caller has given up, so loading the page would only lengthen the queue for everyone else.
    wait = max(3, deadline - 5 - time.time()); t0 = time.time()
    try: await asyncio.wait_for(sem.acquire(), wait)
    except asyncio.TimeoutError:
        count("queue_expired"); log(event="queue_expired", host=urllib.parse.urlsplit(url).hostname, waited=round(time.time() - t0), active=state["active"])
        raise TimeoutError(f"Timeout {int(wait * 1000)}ms exceeded (all {MAX_PAGES} browser pages busy)") from None
    try:
        limit = max(10, deadline - time.time()) + PAGE_GRACE_S
        try: return await asyncio.wait_for(_load(url, deadline, *args, **kw), limit)
        except asyncio.TimeoutError:
            state["hard_timeouts"] += 1; count("page_hard_timeouts")
            log(event="page_hard_timeout", host=urllib.parse.urlsplit(url).hostname, secs=round(limit), gen=state["gen"])
            if state["hard_timeouts"] >= HARD_TIMEOUTS_TO_RECYCLE: state["contexts"] = RECYCLE_AFTER   # suspect browser: replace it
            raise TimeoutError(f"Timeout {int(limit * 1000)}ms exceeded (hard page limit)") from None
    finally: sem.release()

async def _load(url, deadline, wait_after_load=0, headers=None, check_selector=None, skip_tls=False, actions=None, screenshot=False, full_page=False, block_media=BLOCK_MEDIA):
    state["active"] += 1
    ctx = None; gen = None
    try:
        ctx, pp, gen = await new_context(url, skip_tls, headers, block_media and not screenshot)
        page = await ctx.new_page()
        last_doc = []
        page.on("response", lambda r: last_doc.append(r) if r.request.is_navigation_request() and r.frame == page.main_frame else None)
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=max(5000, int((deadline - time.time()) * 1000)))
        status = resp.status if resp else 0
        ctype = (resp.headers.get("content-type", "") if resp else "") or ""
        if DOCUMENT_RE.search(ctype): raise DocumentResponse(ctype)
        if ctype and not re.search(r"html|xml", ctype) and resp:
            raw = await resp.body()
            if raw[:5] == b"%PDF-": raise DocumentResponse("application/pdf")
            m = re.search(r"charset=([\w-]+)", ctype)
            try: body = raw.decode(m.group(1) if m else "utf-8", errors="replace")
            except LookupError: body = raw.decode("utf-8", errors="replace")
            return {"content": body, "pageStatusCode": status, "contentType": ctype}
        await smart_wait(page, wait_after_load, deadline)
        if check_selector:
            try: await page.wait_for_selector(check_selector, timeout=max(1000, int((deadline - time.time()) * 1000)))
            except Exception: pass
        # A bot challenge often answers 403/503 first, then reloads the real page: report the final document's status.
        if last_doc and last_doc[-1] is not resp:
            try: status = last_doc[-1].status
            except Exception: pass
        if status in (403, 429, 503) and SOFT_BLOCK_OVERRIDE:
            try:
                title = (await page.title()) or ""
                text_n = await page.evaluate("() => (document.body && document.body.innerText || '').length")
                if text_n > 1500 and not CHALLENGE_RE.search(title) and not re.search(r"access denied|forbidden|blocked|captcha|not authorized|unusual traffic", title, re.I):
                    log(event="soft_block_override", host=urllib.parse.urlsplit(url).hostname, original_status=status, text=text_n); count("soft_block_overrides")
                    status = 200
            except Exception: pass
        act = await run_actions(page, actions, deadline) if actions else None
        if actions: await page.wait_for_timeout(500)
        html = await page.content()
        out = {"content": html, "pageStatusCode": status, "contentType": ctype or "text/html", "url": page.url, "title": await page.title()}
        if screenshot:
            out["screenshot"] = "data:image/png;base64," + base64.b64encode(await page.screenshot(full_page=full_page)).decode()
        if act is not None: out["actions"] = act
        if PERSIST and status and status < 400:
            try: save_profile(pp, await ctx.storage_state())
            except Exception: pass
        return out
    finally:
        state["active"] -= 1
        if ctx:
            try: await asyncio.wait_for(ctx.close(), CLOSE_TIMEOUT_S)
            except Exception: pass
        if gen is not None: await page_done(gen)

async def fallback(body):
    async with ClientSession(timeout=ClientTimeout(total=(body.get("timeout") or 60000) / 1000 + 5)) as s:
        async with s.post(FALLBACK_URL, json=body) as r:
            return await r.json(), r.status

async def h_scrape(req):
    body = await req.json(); url = body.get("url"); t0 = time.time()
    try:
        r = await load(url, body.get("timeout") or 60000, body.get("wait_after_load") or 0, body.get("headers"),
                       body.get("check_selector"), body.get("skip_tls_verification"))
        log(event="scrape", host=urllib.parse.urlsplit(url).hostname, status=r["pageStatusCode"], chars=len(r["content"]), secs=round(time.time() - t0, 2))
        count("scrapes"); count(f"status_{r['pageStatusCode'] // 100}xx" if r["pageStatusCode"] else "status_0")
        return web.json_response({k: r[k] for k in ("content", "pageStatusCode", "contentType") if k in r})
    except DocumentResponse as e:
        # HTTP 500 sends Firecrawl to its plain-fetch engine, which recognises the file type and runs the right parser.
        log(event="document", host=urllib.parse.urlsplit(url).hostname, type=str(e)[:80]); count("documents_passed_on")
        return web.json_response({"error": f"document: {e}"}, status=500)
    except Exception as e:
        log(event="scrape_error", host=urllib.parse.urlsplit(url or "").hostname, error=f"{type(e).__name__}: {e}"[:300], secs=round(time.time() - t0, 2))
        m = re.search(r"NS_[A-Z_]+|Timeout", str(e)); count("error_" + (m.group(0) if m else type(e).__name__))
        if "Target" in str(e) or "closed" in str(e).lower() or "Browser" in type(e).__name__:
            state["contexts"] = RECYCLE_AFTER  # force relaunch next time
        network_err = re.search(r"NS_ERROR_(UNKNOWN_HOST|CONNECTION_REFUSED|NET_TIMEOUT|NET_RESET|NET_EMPTY_RESPONSE)|NS_BINDING_ABORTED|Timeout \d+ms exceeded", str(e))
        if FALLBACK_URL and not network_err:   # a site-side network failure would just fail again in Chromium
            try:
                fb, st = await fallback(body); fb["pageError"] = (fb.get("pageError") or "") + " [camoufox failed; chromium fallback]"
                log(event="fallback", host=urllib.parse.urlsplit(url).hostname, status=fb.get("pageStatusCode")); count("chromium_fallbacks")
                return web.json_response(fb, status=st)
            except Exception as e2:
                pass
        # Same as Firecrawl's stock service: HTTP 500 so Firecrawl tries its next engine and reports the real cause (DNS, refused, ...)
        return web.json_response({"error": f"{type(e).__name__}: {e}"[:500]}, status=500)

async def h_render(req):
    body = await req.json(); url = body.get("url"); t0 = time.time()
    try:
        r = await load(url, body.get("timeout") or 90000, body.get("waitFor") or 0, body.get("headers"), None, body.get("skipTlsVerification"),
                       body.get("actions"), bool(body.get("screenshot")), bool(body.get("fullPage")))
        r["html"] = r.pop("content")
        r["markdown"] = markdownify(re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", "", r["html"]), heading_style="ATX") if "html" in (r.get("contentType") or "html") else r["html"]
        count("renders"); log(event="render", host=urllib.parse.urlsplit(url).hostname, status=r["pageStatusCode"], secs=round(time.time() - t0, 2), screenshot=bool(body.get("screenshot")), actions=len(body.get("actions") or []))
        return web.json_response(r)
    except Exception as e:
        return web.json_response({"error": f"{type(e).__name__}: {e}"[:500], "pageStatusCode": 0}, status=502)

async def h_health(req):
    ok = state["browser"] is not None and state["browser"].is_connected()
    return web.json_response({"status": "healthy" if ok or state["contexts"] == 0 else "degraded", "engine": "camoufox", "version": VERSION,
                              "fingerprintOs": FP_OS, "activePages": state["active"], "maxConcurrentPages": MAX_PAGES,
                              "browserAgeContexts": state["contexts"], "browserGeneration": state["gen"],
                              "retiredBrowsers": len(state["retired"]), "memGiB": state.get("mem_gib"), "uptimeS": int(time.time() - state["started"]), "counters": COUNTERS})

async def on_start(app):
    app["reaper"] = asyncio.create_task(reaper())
    try: await get_browser()
    except Exception as e: log(event="launch_error", error=str(e)[:300])

app = web.Application(client_max_size=20 * 1024 * 1024)
app.add_routes([web.post("/scrape", h_scrape), web.post("/render", h_render), web.get("/health", h_health)])
app.on_startup.append(on_start)
if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=3000, access_log=None)
