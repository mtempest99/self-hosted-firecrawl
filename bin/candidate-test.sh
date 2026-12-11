#!/bin/bash
# Weekly "candidate lane": test the newest official Firecrawl API build (>= MIN_AGE_DAYS old) in an isolated side stack
# against the benchmark, compare with the current stack, write a report, tear down. Never touches production.
#   sudo /opt/firecrawl/bin/candidate-test.sh [--image ghcr.io/firecrawl/firecrawl@sha256:...] [--keep]
# Report: /opt/firecrawl/bench/candidate-<UTC>.txt (and the latest one at /opt/firecrawl/bench/candidate-latest.txt)
set -euo pipefail
exec 9>/run/firecrawl-candidate.lock; flock -n 9 || { echo "candidate test already running"; exit 0; }
cd /opt/firecrawl
MIN_AGE_DAYS=${MIN_AGE_DAYS:-3}; CONC=${CONC:-3}; IMG=""; KEEP=""
while [ $# -gt 0 ]; do case "$1" in --image) IMG=$2; shift 2;; --keep) KEEP=1; shift;; *) shift;; esac; done
TS=$(date -u +%Y%m%dT%H%M%SZ); R=/opt/firecrawl/bench/candidate-$TS.txt; P=firecrawl-candidate; C=/opt/firecrawl/candidate
log(){ echo "$(date -u +%FT%TZ) $*" | tee -a "$R"; }
mkdir -p "$C"
if [ -z "$IMG" ]; then
  read -r TAG DIG CREATED < <(python3 - "$MIN_AGE_DAYS" <<'P'
import json, re, sys, urllib.request
from datetime import datetime, timezone, timedelta
REPO="firecrawl/firecrawl"; min_age=timedelta(days=float(sys.argv[1]))
ACC="application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json,application/vnd.oci.image.manifest.v1+json,application/vnd.docker.distribution.manifest.v2+json"
tok=json.load(urllib.request.urlopen(f"https://ghcr.io/token?scope=repository:{REPO}:pull"))["token"]
def get(u):
    r=urllib.request.urlopen(urllib.request.Request(u,headers={"Authorization":"Bearer "+tok,"Accept":ACC}),timeout=30); return r,r.read()
tags,u=[],f"https://ghcr.io/v2/{REPO}/tags/list?n=1000"
while u:
    r,b=get(u); tags+=json.loads(b)["tags"]; l=r.headers.get("Link"); u=("https://ghcr.io"+re.search(r"<([^>]+)>",l).group(1)) if l else None
vers=sorted({tuple(map(int,m.groups())) for t in tags for m in [re.fullmatch(r"(\d+)\.(\d+)\.(\d+)",t)] if m}, reverse=True)
for v in vers[:80]:
    tag=".".join(map(str,v)); r,b=get(f"https://ghcr.io/v2/{REPO}/manifests/{tag}"); dig=r.headers["Docker-Content-Digest"]; m=json.loads(b)
    if "manifests" in m:
        md=[x for x in m["manifests"] if x.get("platform",{}).get("architecture")=="amd64"][0]["digest"]; _,b=get(f"https://ghcr.io/v2/{REPO}/manifests/{md}"); m=json.loads(b)
    _,cb=get(f"https://ghcr.io/v2/{REPO}/blobs/"+m["config"]["digest"]); created=json.loads(cb)["created"]
    ct=datetime.fromisoformat(created[:19]).replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc)-ct >= min_age: print(tag, dig, created[:19]); break
P
)
  IMG="ghcr.io/firecrawl/firecrawl@$DIG"
else TAG=custom; CREATED=?; fi
CUR=$(grep -E '^API_IMAGE=' .env | cut -d= -f2)
log "candidate API image: $TAG $IMG (built $CREATED); current: $(grep -E '^API_IMAGE_TAG=' .env | cut -d= -f2) $CUR"
if [ "$IMG" = "$CUR" ]; then log "candidate equals current image; nothing to test"; cp "$R" /opt/firecrawl/bench/candidate-latest.txt; exit 0; fi
docker pull -q "$IMG" >/dev/null
# Build the side stack from the production compose: no gateway/MCP, own networks/volumes/log files, candidate API image.
python3 - "$C/docker-compose.yml" "$IMG" <<'P'
import re, sys
src=open("/opt/firecrawl/docker-compose.yml").read(); out, img = sys.argv[1], sys.argv[2]
src=src.replace("name: firecrawl\n","name: firecrawl-candidate\n").replace("image: ${API_IMAGE}", "image: "+img)
src=src.replace("./", "/opt/firecrawl/").replace("br-firecrawl","br-fcc-back").replace("br-fc-llm","br-fcc-llm")
src=src.replace("172.31.250.0/24","172.31.252.0/24").replace("172.31.251.0/24","172.31.253.0/24")
src=src.replace("/var/log/firecrawl/frontdoor.jsonl","/var/log/firecrawl/candidate-frontdoor.jsonl").replace("/var/log/firecrawl/bridge.jsonl","/var/log/firecrawl/candidate-bridge.jsonl")
src=src.replace('cpuset: "${STEALTH_CPUSET:-0-3}"','cpuset: "4-7"')
# drop gateway and firecrawl-mcp services
def drop(s, name):
    return re.sub(rf"\n  {name}:\n(?:    .*\n|\n)*?(?=\n  [a-z]|\nnetworks:)", "\n", s)
src=drop(src,"gateway"); src=drop(src,"firecrawl-mcp")
src=re.sub(r"\n    ports:\n      - \"0.0.0.0:443:443\"\n","\n",src)
open(out,"w").write(src)
P
cp .env "$C/.env"; chmod 600 "$C/.env"
cleanup(){ [ -n "$KEEP" ] || docker compose -p "$P" -f "$C/docker-compose.yml" --env-file "$C/.env" down -v --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT
/opt/firecrawl/bin/egress-firewall.sh >/dev/null
docker compose -p "$P" -f "$C/docker-compose.yml" --env-file "$C/.env" up -d >/dev/null 2>&1
for i in $(seq 1 72); do bad=$(docker compose -p "$P" -f "$C/docker-compose.yml" --env-file "$C/.env" ps -a --format '{{.State}} {{.Health}}' | grep -vc 'running healthy' || true); [ "$bad" = 0 ] && break; sleep 5; done
if [ "$bad" != 0 ]; then log "candidate stack did not become healthy:"; docker compose -p "$P" -f "$C/docker-compose.yml" --env-file "$C/.env" ps -a --format '{{.Service}} {{.State}} {{.Health}}' | tee -a "$R"; cp "$R" /opt/firecrawl/bench/candidate-latest.txt; exit 1; fi
log "candidate healthy; running benchmark (concurrency $CONC, no search to spare Ollama quota)"
PY=$(grep -E '^PYTHON_IMAGE=' .env | cut -d= -f2)
docker run --rm --network ${P}_llm -v /opt/firecrawl/bench:/opt/firecrawl/bench -v /opt/firecrawl/bin/bench.py:/bench.py:ro "$PY" \
  python /bench.py "candidate-$TAG" --base http://frontdoor:8090 --concurrency "$CONC" --search 0 --out /opt/firecrawl/bench/results 2>&1 | tee -a "$R"
LAST=$(ls -1t /opt/firecrawl/bench/results/*.jsonl | grep -v candidate | head -1)
log "comparison baseline: $LAST"
python3 - "$LAST" "$(ls -1t /opt/firecrawl/bench/results/*candidate-*.jsonl | head -1)" <<'P' | tee -a "$R"
import json, sys, collections
def load(p):
    t=collections.defaultdict(collections.Counter)
    for l in open(p):
        r=json.loads(l)
        if r["kind"]=="scrape": t[r["class"]][r["result"]]+=1; t["ALL"][r["result"]]+=1
    return t
a,b=load(sys.argv[1]),load(sys.argv[2])
print(f"{'class':14} {'current ok%':>12} {'candidate ok%':>14}")
for k in sorted(set(a)|set(b)):
    pa=100*a[k]['ok']//max(sum(a[k].values()),1); pb=100*b[k]['ok']//max(sum(b[k].values()),1)
    print(f"{k:14} {pa:>11}% {pb:>13}%  {'better' if pb>pa+2 else 'worse' if pb<pa-2 else 'same'}")
P
cp "$R" /opt/firecrawl/bench/candidate-latest.txt
log "done (to adopt: set API_IMAGE in /opt/firecrawl/.env to the candidate image, then docker compose up -d and run smoke-test.sh)"
