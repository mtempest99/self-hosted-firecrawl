#!/usr/bin/env python3
"""Benchmark the local Firecrawl against /opt/firecrawl/bench/bench.json (copy bench/bench.example.json and add your own URLs).
Usage: sudo /opt/firecrawl/bin/bench.py <label> [--concurrency N] [--search N] [--limit N]
Writes /opt/firecrawl/bench/results/<UTC>-<label>.jsonl and prints a summary table."""
import json, ssl, sys, time, urllib.request, urllib.error, concurrent.futures as cf, collections, argparse, os, re
ap = argparse.ArgumentParser(); ap.add_argument("label"); ap.add_argument("--concurrency", type=int, default=2)
ap.add_argument("--search", type=int, default=20); ap.add_argument("--limit", type=int, default=0)
ap.add_argument("--reverse", action="store_true", help="go through the pages in reverse order")
ap.add_argument("--base", default="https://" + os.environ.get("FC_HOST", "127.0.0.1")); ap.add_argument("--out", default="/opt/firecrawl/bench/results"); a = ap.parse_args()
import subprocess
KEY = subprocess.run(["/opt/firecrawl/bin/fc-key", "show", "smoke-test"], capture_output=True, text=True).stdout.strip() or "none"
CTX = ssl.create_default_context(cafile="/opt/firecrawl/tls/ca.crt") if a.base.startswith("https") else None
B = json.load(open("/opt/firecrawl/bench/bench.json"))
ANTIBOT = re.compile(r"antibot|access denied|captcha|403|forbidden|blocked|attention required|just a moment|are you a robot", re.I)

def post(path, body, timeout=150):
    req = urllib.request.Request(a.base + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json", "X-Agent": "bench"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, **({'context': CTX} if CTX else {})) as r: return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        try: return e.code, json.loads(e.read())
        except Exception: return e.code, {}
    except Exception as e: return 0, {"error": f"{type(e).__name__}: {e}"}

def classify_scrape(st, d):
    if st != 200 or not d.get("success"):
        err = json.dumps(d.get("error") or d.get("code") or d)[:300]
        return ("blocked" if ANTIBOT.search(err) else "error"), err
    md = (d.get("data") or {}).get("markdown") or ""
    code = ((d.get("data") or {}).get("metadata") or {}).get("statusCode")
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", md); text = re.sub(r"[#*_>`\-|!\s]+", " ", text).strip()
    if code in (401, 403, 429) or (len(text) < 2000 and ANTIBOT.search(md[:3000])): return "blocked", f"status {code}"
    if len(text) < 300: return "empty", f"{len(text)} chars text"
    return "ok", f"{len(text)} chars"

def run_scrape(item):
    t = time.time(); st, d = post("/v2/scrape", {"url": item["url"], "formats": ["markdown"], "onlyMainContent": True, "timeout": 90000, "maxAge": 0})
    res, note = classify_scrape(st, d)
    return {"kind": "scrape", "class": item["class"], "url": item["url"], "result": res, "note": note, "secs": round(time.time() - t, 1),
            "chars": len(((d.get("data") or {}).get("markdown") or "")), "reason": (d.get("failureReason") or (d.get("data") or {}).get("failureReason"))}

def run_search(item):
    t = time.time(); st, d = post("/v2/search", {"query": item["query"], "limit": 5})
    n = len(((d.get("data") or {}).get("web")) or []) if isinstance(d.get("data"), dict) else len(d.get("data") or [])
    return {"kind": "search", "class": item["class"], "query": item["query"], "result": "ok" if n else ("error" if st != 200 else "empty"),
            "n": n, "secs": round(time.time() - t, 1), "status": st}

items = B["scrape"][: a.limit or None]
if a.reverse: items = items[::-1]
srch = [s for s in B["search"]][: a.search]
os.makedirs(a.out, exist_ok=True)
out = f"{a.out}/{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{a.label}.jsonl"
t0 = time.time(); rows = []
with cf.ThreadPoolExecutor(a.concurrency) as ex:
    for r in ex.map(run_scrape, items): rows.append(r)
for s in srch: rows.append(run_search(s))
with open(out, "w") as f:
    for r in rows: f.write(json.dumps(r) + "\n")
tab = collections.defaultdict(collections.Counter)
for r in rows: tab[(r["kind"], r["class"])][r["result"]] += 1
print(f"label={a.label} items={len(rows)} wall={time.time()-t0:.0f}s concurrency={a.concurrency} -> {out}")
print(f"{'kind/class':28} {'n':>4} {'ok':>4} {'empty':>5} {'blocked':>7} {'error':>5}  ok%")
tot = collections.Counter()
for k in sorted(tab):
    c = tab[k]; n = sum(c.values()); tot.update(c)
    print(f"{k[0]+'/'+k[1]:28} {n:>4} {c['ok']:>4} {c['empty']:>5} {c['blocked']:>7} {c['error']:>5}  {100*c['ok']//max(n,1):>3}%")
n = sum(tot.values()); print(f"{'TOTAL':28} {n:>4} {tot['ok']:>4} {tot['empty']:>5} {tot['blocked']:>7} {tot['error']:>5}  {100*tot['ok']//max(n,1):>3}%")
sc = [r["secs"] for r in rows if r["kind"] == "scrape"]; sc.sort()
if sc: print(f"scrape latency p50={sc[len(sc)//2]}s p90={sc[int(len(sc)*.9)]}s")
