#!/bin/bash
# Back up Firecrawl config, secrets, TLS and the NuQ PostgreSQL queue DB. Keeps the newest 8 backups.
# Usage: sudo /opt/firecrawl/bin/backup.sh
set -euo pipefail
umask 077
cd /opt/firecrawl
ts=$(date -u +%Y%m%dT%H%M%SZ); d=/opt/firecrawl/backups/$ts
mkdir -p "$d"
tar czf "$d/config.tar.gz" docker-compose.yml .env nginx secrets tls bin bridge searxng frontdoor stealth mcp bench
if docker compose ps --status running --services | grep -qx nuq-postgres; then
  docker compose exec -T nuq-postgres pg_dump -U postgres -Fc postgres > "$d/nuq-postgres.dump"
fi
git -C src rev-parse HEAD > "$d/src-commit" 2>/dev/null || true
ls -1dt /opt/firecrawl/backups/*/ | tail -n +9 | xargs -r rm -rf --
echo "backup written: $d ($(du -sh "$d" | cut -f1))"
