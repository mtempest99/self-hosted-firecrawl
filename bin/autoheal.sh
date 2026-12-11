#!/bin/bash
# Runs every 2 minutes (firecrawl-autoheal.timer). Logs to /var/log/firecrawl/autoheal.log
cd /opt/firecrawl || exit 0
L=/var/log/firecrawl/autoheal.log
for c in $(docker ps --filter "label=com.docker.compose.project=firecrawl" --filter health=unhealthy --format '{{.Names}}'); do
  echo "$(date -u +%FT%TZ) restarting unhealthy $c" >> "$L"; docker restart "$c" >/dev/null
done
ra=$(docker inspect -f '{{.State.StartedAt}}' firecrawl-rabbitmq-1 2>/dev/null); aa=$(docker inspect -f '{{.State.StartedAt}}' firecrawl-api-1 2>/dev/null)
if [ -n "$ra" ] && [ -n "$aa" ] && [[ "$ra" > "$aa" ]]; then
  echo "$(date -u +%FT%TZ) rabbitmq restarted after api ($ra > $aa); restarting api" >> "$L"; docker restart firecrawl-api-1 >/dev/null
fi
# Health snapshot for the front door's /health/providers and /status (browsers aren't reachable from the front door).
python3 - <<'P' 2>/dev/null
import json, subprocess, time
def sh(*a):
    try: return subprocess.run(a, capture_output=True, text=True, timeout=15).stdout.strip()
    except Exception: return ""
cont = {}
for line in sh("docker", "ps", "-a", "--filter", "label=com.docker.compose.project=firecrawl", "--format", "{{.Label \"com.docker.compose.service\"}}\t{{.State}}\t{{.Status}}").splitlines():
    svc, state, status = (line.split("\t") + ["", ""])[:3]; cont[svc] = {"state": state, "status": status}
br = {}
for svc, code in (("stealth-browser", "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:3000/health',timeout=5).read().decode())"),):
    o = sh("docker", "exec", f"firecrawl-{svc}-1", "python", "-c", code)
    try: br[svc] = json.loads(o)
    except Exception: br[svc] = {"status": "unreachable"}
o = sh("docker", "exec", "firecrawl-playwright-service-1", "node", "-e", "fetch('http://127.0.0.1:3000/health').then(r=>r.text()).then(t=>console.log(t)).catch(()=>console.log('{}'))")
try: br["playwright-service (fallback)"] = json.loads(o) if o else {"status": "unreachable"}
except Exception: br["playwright-service (fallback)"] = {"status": "unreachable"}
json.dump({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "containers": cont, "browsers": br}, open("/var/log/firecrawl/health.json.tmp", "w"))
import os; os.replace("/var/log/firecrawl/health.json.tmp", "/var/log/firecrawl/health.json")
P
# Stealth-browser watchdog: restarts a browser that hangs while still answering /health (all pages busy, no scrape
# finishing for 10 min) or whose memory passes 8 GiB (before the kernel OOM-kills Firefox). See bin/browser-watchdog.py.
python3 /opt/firecrawl/bin/browser-watchdog.py >/dev/null 2>&1 || true
