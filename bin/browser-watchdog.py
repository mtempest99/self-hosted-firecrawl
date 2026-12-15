#!/usr/bin/env python3
"""Stealth-browser watchdog, run by bin/autoheal.sh every 2 minutes (as root).

Docker restarts a container that crashes or fails its health check, but not one that hangs while still answering
/health. Two failure modes seen in production (Dec 2026):
  * stuck: every page slot busy and no scrape finishing (e.g. after the kernel OOM-killed Firefox mid-page);
  * memory: Firefox grows to ~9 GB and is OOM-killed at the container's 10 GB limit, because under constant load
    the service never gets an idle moment to recycle the browser.
Rules:
  * stuck: activePages >= maxConcurrentPages (or /health unreachable) and the completed-scrape counter hasn't moved
    for STUCK_SECS (600) -> restart the container.
  * memory: container memory above 85% of its limit (MEM_LIMIT_FRACTION, or MEM_LIMIT_GIB) -> restart. The browser
    recycles itself at 60% (RECYCLE_MEM_FRACTION), so this is only a backstop.
  * at most one watchdog restart per MIN_GAP_SECS (1800); every decision is logged to autoheal.log.
Testing: WATCHDOG_DRY_RUN=1 logs "would restart" instead of restarting; WATCHDOG_FAKE_HEALTH / WATCHDOG_FAKE_MEM_GIB
replace the live readings.
"""
import json, os, subprocess, time

C = "firecrawl-stealth-browser-1"
STATE = "/var/lib/firecrawl-autoheal/browser-watchdog.json"
LOG = "/var/log/firecrawl/autoheal.log"
STUCK_SECS = int(os.environ.get("STUCK_SECS", "600"))
MEM_LIMIT_GIB = float(os.environ.get("MEM_LIMIT_GIB", "0"))   # 0 = MEM_LIMIT_FRACTION of the container's memory limit
MEM_LIMIT_FRACTION = float(os.environ.get("MEM_LIMIT_FRACTION", "0.85"))
MIN_GAP_SECS = int(os.environ.get("MIN_GAP_SECS", "1800"))
DRY = os.environ.get("WATCHDOG_DRY_RUN") == "1"

def sh(*a, timeout=20):
    try: return subprocess.run(a, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except Exception: return ""

def log(msg):
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} browser-watchdog: {msg}"
    with open(LOG, "a") as f: f.write(line + "\n")
    print(line)

def health():
    if os.environ.get("WATCHDOG_FAKE_HEALTH"): return json.loads(os.environ["WATCHDOG_FAKE_HEALTH"])
    o = sh("docker", "exec", C, "python", "-c",
           "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:3000/health',timeout=10).read().decode())")
    try: return json.loads(o)
    except Exception: return None

def gib(o):
    units = {"B": 1 / 2**30, "KiB": 1 / 2**20, "MiB": 1 / 2**10, "GiB": 1, "TiB": 1024, "kB": 1e3 / 2**30, "MB": 1e6 / 2**30, "GB": 1e9 / 2**30}
    o = o.strip()
    for u in sorted(units, key=len, reverse=True):
        if o.endswith(u):
            try: return float(o[: -len(u)]) * units[u]
            except ValueError: return None
    return None

def mem_gib():
    """(used GiB, threshold GiB). The browser recycles itself well before this; the watchdog is the backstop."""
    o = sh("docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", C).split("/")
    used = gib(o[0]) if o and o[0] else None
    limit = gib(o[1]) if len(o) > 1 else None
    if os.environ.get("WATCHDOG_FAKE_MEM_GIB"): used = float(os.environ["WATCHDOG_FAKE_MEM_GIB"])
    thr = MEM_LIMIT_GIB or (MEM_LIMIT_FRACTION * limit if limit else 8.5)
    return used, thr

def main():
    if not sh("docker", "ps", "-q", "--filter", f"name=^{C}$"): return
    now = time.time()
    try: st = json.load(open(STATE))
    except Exception: st = {}
    h = health(); m, mem_thr = mem_gib()
    scrapes = ((h or {}).get("counters") or {}).get("scrapes")
    full = h is None or (h.get("activePages", 0) >= h.get("maxConcurrentPages", 5))
    progressed = scrapes is not None and scrapes != st.get("scrapes")
    if full and not progressed:
        st.setdefault("stuck_since", now)
    else:
        st.pop("stuck_since", None)
    st["scrapes"] = scrapes
    reason = None
    if "stuck_since" in st and now - st["stuck_since"] >= STUCK_SECS:
        reason = (f"stuck: {'health unreachable' if h is None else 'all %s pages busy' % h.get('maxConcurrentPages')} "
                  f"and no scrape finished for {int(now - st['stuck_since'])}s")
    elif m is not None and m >= mem_thr:
        reason = f"memory {m:.1f} GiB >= {mem_thr:.1f} GiB (the browser did not recycle itself in time)"
    if reason:
        gap = now - st.get("last_restart", 0)
        if gap < MIN_GAP_SECS:
            log(f"{reason}; NOT restarting, last watchdog restart {int(gap)}s ago (min gap {MIN_GAP_SECS}s)")
        elif DRY:
            log(f"{reason}; would restart {C} (dry run)")
        else:
            log(f"{reason}; restarting {C}")
            sh("docker", "restart", C, timeout=120)
            st["last_restart"] = now; st["restarts"] = st.get("restarts", 0) + 1
            st.pop("stuck_since", None); st["scrapes"] = None
    st["checked"] = now; st["mem_gib"] = None if m is None else round(m, 2)
    if not DRY or os.environ.get("WATCHDOG_KEEP_STATE"):
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        json.dump(st, open(STATE + ".tmp", "w")); os.replace(STATE + ".tmp", STATE)

if __name__ == "__main__":
    main()
