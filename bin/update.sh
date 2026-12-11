#!/bin/bash
# Firecrawl auto-updater with smoke test and automatic rollback.
#   sudo /opt/firecrawl/bin/update.sh            # normal run (systemd timer runs this weekly)
#   sudo /opt/firecrawl/bin/update.sh --check    # report what would change, change nothing
# Policy:
#   * Firecrawl: follows official GitHub RELEASE tags only (not main).
#     API image: source build of the tag; if that fails, the first official GHCR image built after the tag commit.
#     Playwright + NuQ Postgres: built locally from the tag.
#     A release that changes apps/nuq-postgres (queue DB schema / PG major) is NOT applied automatically.
#   * Same release: Playwright/Chromium and NuQ Postgres images are rebuilt with fresh bases (security patches).
#   * Stealth browser (Camoufox) is rebuilt weekly (fresh base + newest compatible Camoufox build); firecrawl-mcp follows npm 'latest'.
#   * nginx stable / Redis 8 / RabbitMQ 3 / Python 3.13 (ollama-bridge) / SearXNG latest images are refreshed.
#   * Any change -> BASELINE smoke test (if the stack already fails, change nothing) -> backup -> deploy -> health wait
#     -> smoke test (retried once after 60 s, to rule out a fluke) -> on failure restore previous .env + source and redeploy.
#   * Minimum age: Firecrawl releases and firecrawl-mcp versions are only taken once they are MIN_AGE_DAYS (7) old,
#     so a broken release is usually fixed or pulled before we see it. Never downgrades.
#   * Each run's result (nothing_new | updated | rolled_back | baseline_failing | error) goes to
#     /var/log/firecrawl/update-status.json, shown on /status and in /stats ("update").
set -euo pipefail
exec 9>/run/firecrawl-update.lock; flock -n 9 || { echo "another update is running"; exit 0; }
CHECK=${1:-}
cd /opt/firecrawl
log(){ echo "$(date -u +%FT%TZ) $*"; }
MIN_AGE_DAYS=${MIN_AGE_DAYS:-7}
CUTOFF=$(date -u -d "-$MIN_AGE_DAYS days" +%FT%TZ)
STATUS_FILE=/var/log/firecrawl/update-status.json
CHANGES=""
status(){ # result detail
  jq -n --arg r "$1" --arg d "${2:-}" --arg t "$(date -u +%FT%TZ)" --arg rel "$(getenv FIRECRAWL_RELEASE)" --arg c "$CHANGES" \
    '{result:$r, detail:$d, at:$t, release:$rel, changes:($c|split("\n")|map(select(length>0)))}' > "$STATUS_FILE.tmp" \
    && chmod 644 "$STATUS_FILE.tmp" && mv "$STATUS_FILE.tmp" "$STATUS_FILE" || true; }
smoke_retry(){ bin/smoke-test.sh && return 0; log "smoke test failed; retrying once in 60 s"; sleep 60; bin/smoke-test.sh; }
[ "$CHECK" = --check ] || trap 'status error "update.sh stopped at line $LINENO; see journalctl -u firecrawl-update"' ERR
getenv(){ grep -E "^$1=" .env | tail -1 | cut -d= -f2-; }
setenv(){ if grep -qE "^$1=" .env.new; then sed -i "s|^$1=.*|$1=$2|" .env.new; else echo "$1=$2" >> .env.new; fi; }
digest_of(){ docker pull -q "$1" >/dev/null && docker image inspect --format '{{index .RepoDigests 0}}' "$1"; }
wait_healthy(){ # all containers healthy within 6 min
  for i in $(seq 1 72); do
    bad=$(docker compose ps -a --format '{{.Service}} {{.State}} {{.Health}}' | awk '$2!="running" || ($3!="" && $3!="healthy")' | wc -l)
    n=$(docker compose ps --format '{{.Service}}' | wc -l)
    [ "$bad" -eq 0 ] && [ "$n" -ge 11 ] && return 0; sleep 5; done; return 1; }

CUR_REL=$(getenv FIRECRAWL_RELEASE); CUR_COMMIT=$(getenv FIRECRAWL_SRC_COMMIT)
cp .env .env.new
STAMP=$(date -u +%Y%m%d%H%M)

# ---- 1. Firecrawl release
REL_JSON=$(curl -fsS "https://api.github.com/repos/firecrawl/firecrawl/releases?per_page=30")
LATEST=$(echo "$REL_JSON" | jq -r '[.[] | select((.draft or .prerelease)|not)] | sort_by(.published_at) | last | "\(.tag_name) \(.published_at)"')
NEW_REL=$(echo "$REL_JSON" | jq -r --arg c "$CUTOFF" '[.[] | select((.draft or .prerelease)|not) | select(.published_at <= $c)] | sort_by(.published_at) | last | .tag_name // empty')
CUR_PUB=$(echo "$REL_JSON" | jq -r --arg t "$CUR_REL" '.[] | select(.tag_name == $t) | .published_at' | head -1)
NEW_PUB=$(echo "$REL_JSON" | jq -r --arg t "$NEW_REL" '.[] | select(.tag_name == $t) | .published_at' | head -1)
if [ -z "$NEW_REL" ] || { [ -n "$CUR_PUB" ] && [[ "$NEW_PUB" < "$CUR_PUB" ]]; }; then NEW_REL=$CUR_REL; fi
log "current release $CUR_REL, newest release $LATEST, newest at least $MIN_AGE_DAYS days old: $NEW_REL"
git -C src fetch -q --depth 1 origin "refs/tags/$NEW_REL:refs/tags/$NEW_REL" "refs/tags/$CUR_REL:refs/tags/$CUR_REL"
NEW_COMMIT=$(git -C src rev-list -n1 "$NEW_REL")
if [ "$NEW_REL" != "$CUR_REL" ]; then
  if ! git -C src diff --quiet "$CUR_REL" "$NEW_REL" -- apps/nuq-postgres; then
    log "SKIP: $NEW_REL changes apps/nuq-postgres (queue DB schema). Manual upgrade required; see RUNBOOK.md"; NEW_REL=$CUR_REL; NEW_COMMIT=$CUR_COMMIT
  fi
fi
[ "$CHECK" = --check ] && { log "check: target release $NEW_REL"; }
TARGET_TAG=$NEW_REL
[ "$CHECK" = --check ] || git -C src -c advice.detachedHead=false checkout -q "$TARGET_TAG"

if [ "$CHECK" != --check ]; then
  if [ "$TARGET_TAG" != "$CUR_REL" ]; then
    log "building API from source $TARGET_TAG"
    if docker build -q -t "firecrawl-local/api:$TARGET_TAG" src/apps/api >/var/log/firecrawl-build-api.log 2>&1; then
      setenv API_IMAGE "firecrawl-local/api:$TARGET_TAG"; setenv API_IMAGE_TAG "source-$TARGET_TAG"
    else
      CT=$(git -C src log -1 --format=%cI "$TARGET_TAG")
      MM=$(echo "$TARGET_TAG" | sed -E 's/^v([0-9]+)\.([0-9]+).*/\1.\2/')
      read -r GT GD < <(python3 bin/ghcr-image-for-release.py "$MM" "$CT")
      docker pull -q "ghcr.io/firecrawl/firecrawl@$GD" >/dev/null
      setenv API_IMAGE "ghcr.io/firecrawl/firecrawl@$GD"; setenv API_IMAGE_TAG "$GT"
      log "source build failed; using official image $GT $GD"
    fi
  fi
  # Playwright + NuQ Postgres: rebuild from target tag with fresh base images
  docker build -q --pull --no-cache -t "firecrawl-local/playwright-service:$TARGET_TAG-$STAMP" src/apps/playwright-service-ts >/var/log/firecrawl-build-playwright.log 2>&1
  docker build -q --pull -t "firecrawl-local/nuq-postgres:$TARGET_TAG-$STAMP" src/apps/nuq-postgres >/var/log/firecrawl-build-nuq.log 2>&1
  for pair in "PLAYWRIGHT_IMAGE playwright-service" "NUQ_POSTGRES_IMAGE nuq-postgres"; do
    set -- $pair; cur=$(getenv "$1"); new="firecrawl-local/$2:$TARGET_TAG-$STAMP"
    if [ "$(docker image inspect -f '{{.Id}}' "$cur" 2>/dev/null)" != "$(docker image inspect -f '{{.Id}}' "$new")" ]; then setenv "$1" "$new"; fi
  done
  setenv FIRECRAWL_RELEASE "$TARGET_TAG"; setenv FIRECRAWL_SRC_COMMIT "$NEW_COMMIT"
fi

# ---- 1b. Our own images: stealth browser (Camoufox) and Firecrawl MCP server
if [ "$CHECK" != --check ]; then
  PYD=$(digest_of python:3.12-slim-bookworm)
  if docker build -q --pull --no-cache --build-arg PY_IMAGE="$PYD" -t "firecrawl-local/stealth-browser:camoufox-$STAMP" stealth >/var/log/firecrawl-build-stealth.log 2>&1; then
    cur=$(getenv STEALTH_IMAGE)
    if [ "$(docker image inspect -f '{{.Id}}' "$cur" 2>/dev/null)" != "$(docker image inspect -f '{{.Id}}' "firecrawl-local/stealth-browser:camoufox-$STAMP")" ]; then
      setenv STEALTH_IMAGE "firecrawl-local/stealth-browser:camoufox-$STAMP"; fi
  else log "stealth-browser build failed; keeping current image (see /var/log/firecrawl-build-stealth.log)"; fi
  NEW_MCP=$(curl -fsS https://registry.npmjs.org/firecrawl-mcp | jq -r --arg c "$CUTOFF" '.time | to_entries | map(select(.key | test("^[0-9]+\\.[0-9]+\\.[0-9]+$")) | select(.value <= $c)) | sort_by(.value) | last | .key // empty' 2>/dev/null || true)
  CUR_MCP=$(getenv MCP_VERSION)
  if [ -n "$NEW_MCP" ] && [ "$NEW_MCP" != "$CUR_MCP" ] && [ "$(printf '%s\n' "$NEW_MCP" "$CUR_MCP" | sort -V | tail -1)" = "$NEW_MCP" ]; then
    ND=$(digest_of node:22-alpine)
    if docker build -q --build-arg NODE_IMAGE="$ND" --build-arg MCP_VERSION="$NEW_MCP" -t "firecrawl-local/mcp:$NEW_MCP" mcp >/var/log/firecrawl-build-mcp.log 2>&1; then
      setenv MCP_IMAGE "firecrawl-local/mcp:$NEW_MCP"; setenv MCP_VERSION "$NEW_MCP"; log "firecrawl-mcp $NEW_MCP built"
    else log "firecrawl-mcp $NEW_MCP build failed; keeping current"; fi
  fi
fi

# ---- 2. Support images within their major lines
for pair in "NGINX_IMAGE nginx:stable-alpine" "REDIS_IMAGE redis:8-alpine" "RABBITMQ_IMAGE rabbitmq:3-alpine" "PYTHON_IMAGE python:3.13-alpine" "SEARXNG_IMAGE searxng/searxng:latest"; do
  set -- $pair; d=$(digest_of "$2"); [ -n "$d" ] && { [ "$CHECK" = --check ] && echo "  $1: $(getenv "$1" | cut -c1-30)… -> ${d:0:30}…" || setenv "$1" "$d"; }
done

if [ "$CHECK" = --check ]; then rm -f .env.new; exit 0; fi
if cmp -s .env .env.new; then log "no changes"; rm -f .env.new; status nothing_new "Firecrawl $CUR_REL; newest release $LATEST"; exit 0; fi
CHANGES=$(diff <(grep -E '^[A-Z_]*(IMAGE|IMAGE_TAG|VERSION|RELEASE)=' .env) <(grep -E '^[A-Z_]*(IMAGE|IMAGE_TAG|VERSION|RELEASE)=' .env.new) | grep '^[<>]' | cut -c1-160 || true)
log "changes:"; echo "$CHANGES"

# ---- 2b. Baseline: if the running stack already fails the smoke test, an update can't be judged; change nothing
log "baseline smoke test (before changing anything)"
if ! bin/smoke-test.sh >/var/log/firecrawl-baseline-smoke.log 2>&1; then
  log "BASELINE FAILING: the current stack fails the smoke test; not updating (see /var/log/firecrawl-baseline-smoke.log)"
  git -C src -c advice.detachedHead=false checkout -q "$CUR_COMMIT" || true
  rm -f .env.new; status baseline_failing "$(grep '^FAIL' /var/log/firecrawl-baseline-smoke.log | head -5 | tr '\n' ';')"
  trap - ERR; exit 1
fi

# ---- 3. Deploy with rollback
bin/backup.sh
cp -p .env .env.rollback; install -m 600 .env.new .env; rm -f .env.new
if docker compose up -d --remove-orphans && wait_healthy && [ -z "${FC_TEST_FORCE_FAIL:-}" ] && smoke_retry >/var/log/firecrawl-update-smoke.log 2>&1; then
  log "UPDATE OK -> $(getenv FIRECRAWL_RELEASE) api=$(getenv API_IMAGE_TAG)"
  status updated "smoke test passed"
else
  FAILED=$(grep '^FAIL' /var/log/firecrawl-update-smoke.log 2>/dev/null | sort -u | head -5 | tr '\n' ';' || true)
  log "UPDATE FAILED -> rolling back ($FAILED)"
  trap - ERR
  install -m 600 .env.rollback .env
  git -C src -c advice.detachedHead=false checkout -q "$(getenv FIRECRAWL_SRC_COMMIT)" || git -C src checkout -q "$CUR_REL"
  if docker compose up -d --remove-orphans && wait_healthy && bin/smoke-test.sh --quick; then
    log "ROLLBACK OK"; status rolled_back "new versions failed the smoke test: ${FAILED:-health wait}; previous versions restored"
  else
    log "ROLLBACK UNHEALTHY - manual attention needed"; status error "rollback unhealthy - manual attention needed (failed: ${FAILED:-health wait})"
  fi
  exit 1
fi
# ---- 4. Prune unreferenced local images (keep current + rollback set)
keep=$(cat .env .env.rollback | grep -E '^(API|PLAYWRIGHT|NUQ_POSTGRES|STEALTH|MCP)_IMAGE=' | cut -d= -f2 | sort -u)
docker images --format '{{.Repository}}:{{.Tag}}' | grep '^firecrawl-local/' | while read -r img; do echo "$keep" | grep -qxF "$img" || docker rmi "$img" >/dev/null 2>&1 || true; done
docker image prune -f >/dev/null
docker builder prune -f --filter until=336h >/dev/null
