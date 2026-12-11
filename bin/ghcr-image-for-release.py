#!/usr/bin/env python3
"""Print 'TAG DIGEST' of the first official ghcr.io/firecrawl/firecrawl image built at/after a commit time.
Usage: ghcr-image-for-release.py <major.minor> <commit-ISO8601-time>"""
import json, re, sys, urllib.request
from datetime import datetime
REPO = "firecrawl/firecrawl"
ACC = ",".join(["application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
                "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"])
mm, since = sys.argv[1], datetime.fromisoformat(sys.argv[2].replace("Z", "+00:00"))
tok = json.load(urllib.request.urlopen(f"https://ghcr.io/token?scope=repository:{REPO}:pull"))["token"]
def get(u):
    r = urllib.request.urlopen(urllib.request.Request(u, headers={"Authorization": "Bearer " + tok, "Accept": ACC}), timeout=30)
    return r, r.read()
tags, u = [], f"https://ghcr.io/v2/{REPO}/tags/list?n=1000"
while u:
    r, b = get(u); tags += json.loads(b)["tags"]; l = r.headers.get("Link")
    u = ("https://ghcr.io" + re.search(r"<([^>]+)>", l).group(1)) if l else None
pat = re.compile(re.escape(mm) + r"\.(\d+)")
for n in sorted(int(m.group(1)) for t in tags for m in [pat.fullmatch(t)] if m)[:60]:
    tag = f"{mm}.{n}"
    r, b = get(f"https://ghcr.io/v2/{REPO}/manifests/{tag}"); dig = r.headers["Docker-Content-Digest"]; m = json.loads(b)
    if "manifests" in m:
        md = [x for x in m["manifests"] if x.get("platform", {}).get("architecture") == "amd64"][0]["digest"]
        _, b = get(f"https://ghcr.io/v2/{REPO}/manifests/{md}"); m = json.loads(b)
    _, cb = get(f"https://ghcr.io/v2/{REPO}/blobs/" + m["config"]["digest"])
    created = datetime.fromisoformat(json.loads(cb)["created"][:26].rstrip("Z") + "+00:00")
    if created >= since:
        print(tag, dig); sys.exit(0)
sys.exit("no matching image found")
