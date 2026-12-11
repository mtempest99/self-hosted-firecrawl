"""stealth-browser: Firecrawl-compatible browser service using Camoufox (anti-detect Firefox), headful on Xvfb.

API (same contract as Firecrawl's playwright-service, so Firecrawl uses it via PLAYWRIGHT_MICROSERVICE_URL):
  POST /scrape  {url, wait_after_load?, timeout?, headers?, check_selector?, skip_tls_verification?}
             -> {content, pageStatusCode, contentType?, pageError?}
  GET  /health  -> {status, engine, version, activePages, maxConcurrentPages, browserAgeContexts}
Extras for the front door:
  POST /render  {url, waitFor?, timeout?, actions?, screenshot?, fullPage?} -> {html, markdown, screenshot?, pageStatusCode, url, title, actions}

Behaviour:
* One browser with a fixed Camoufox fingerprint (FP_OS) and locale/timezone matching this IP (geoip); recycled every
  RECYCLE_AFTER contexts. A User-Agent passed by the caller is ignored by default: it would contradict the fingerprint.
* Cookies + localStorage persist per registrable domain in /data/profiles (like a returning visitor).
* Waits smartly for JS pages: DOM ready -> network idle (bounded) -> text-length stable -> optional caller wait.
* Bot interstitials ("Just a moment", "Checking your browser") get extra time to clear on their own.
* Fallback to the stock Chromium service (FALLBACK_URL) if Camoufox itself errors.
"""
import asyncio, base64, json, os, re, time, urllib.parse
from aiohttp import web, ClientSession, ClientTimeout
import tldextract
from markdownify import markdownify
from playwright.async_api import async_playwright
from camoufox.async_api import AsyncNewBrowser

MAX_PAGES = int(os.environ.get("MAX_CONCURRENT_PAGES", "5"))
FP_OS = os.environ.get("FP_OS", "windows")
RECYCLE_AFTER = int(os.environ.get("RECYCLE_AFTER", "300"))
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

state = {"pw": None, "browser": None, "contexts": 0, "lock": asyncio.Lock(), "active": 0, "started": time.time()}
COUNTERS = {}   # since start; exposed in /health for the front door's stats
def count(k, n=1): COUNTERS[k] = COUNTERS.get(k, 0) + n
sem = asyncio.Semaphore(MAX_PAGES)

def log(**kw):
    print(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "svc": "stealth-browser", **kw}), flush=True)

async def get_browser():
    async with state["lock"]:
        b = state["browser"]
        if b and b.is_connected() and (state["contexts"] < RECYCLE_AFTER or state["active"] > 0):
            return b
        if b:
            try: await b.close()
            except Exception: pass
        if not state["pw"]: state["pw"] = await async_playwright().start()
        state["browser"] = await AsyncNewBrowser(state["pw"], headless="virtual", os=FP_OS, geoip=True, humanize=True,
                                                 block_webrtc=True, i_know_what_im_doing=True)
        state["contexts"] = 0
        log(event="browser_launched", os=FP_OS, version=VERSION); count("browser_launches")
        return state["browser"]

def site_key(url):
    e = EXTRACT(url); return (e.top_domain_under_public_suffix if hasattr(e, "top_domain_under_public_suffix") else e.registered_domain) or (urllib.parse.urlsplit(url).hostname or "unknown")

def profile_path(url):
    return os.path.join(PROFILE_DIR, re.sub(r"[^a-z0-9.-]", "_", site_key(url).lower()) + ".json")

async def new_context(url, skip_tls, headers, block_media):
    b = await get_browser()
    kw = {"ignore_https_errors": bool(skip_tls)}
    pp = profile_path(url)
    if PERSIST and os.path.exists(pp): kw["storage_state"] = pp
    ctx = await b.new_context(**kw)
    state["contexts"] += 1
    extra = {k: v for k, v in (headers or {}).items() if k.lower() != "user-agent" or ALLOW_UA}
    if extra: await ctx.set_extra_http_headers(extra)
    if block_media:
        async def route(r):
            if r.request.resource_type in ("media", "font"): await r.abort()
            else: await r.continue_()
        await ctx.route("**/*", route)
    return ctx, pp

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

async def load(url, timeout_ms, wait_after_load=0, headers=None, check_selector=None, skip_tls=False, actions=None, screenshot=False, full_page=False, block_media=BLOCK_MEDIA):
    deadline = time.time() + (timeout_ms or 60000) / 1000 - 1
    async with sem:
        state["active"] += 1
        ctx = None
        try:
            ctx, pp = await new_context(url, skip_tls, headers, block_media and not screenshot)
            page = await ctx.new_page()
            last_doc = []
            page.on("response", lambda r: last_doc.append(r) if r.request.is_navigation_request() and r.frame == page.main_frame else None)
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=max(5000, int((deadline - time.time()) * 1000)))
            status = resp.status if resp else 0
            ctype = (resp.headers.get("content-type", "") if resp else "") or ""
            if ctype and not re.search(r"html|xml", ctype) and resp:
                raw = await resp.body()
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
                try: await ctx.storage_state(path=pp)
                except Exception: pass
            return out
        finally:
            state["active"] -= 1
            if ctx:
                try: await ctx.close()
                except Exception: pass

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
                              "browserAgeContexts": state["contexts"], "uptimeS": int(time.time() - state["started"]), "counters": COUNTERS})

async def on_start(app):
    try: await get_browser()
    except Exception as e: log(event="launch_error", error=str(e)[:300])

app = web.Application(client_max_size=20 * 1024 * 1024)
app.add_routes([web.post("/scrape", h_scrape), web.post("/render", h_render), web.get("/health", h_health)])
app.on_startup.append(on_start)
if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=3000, access_log=None)
