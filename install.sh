#!/bin/bash
# self-hosted-firecrawl installer for Ubuntu 24.04. Run from a clone at /opt/firecrawl:
#   sudo git clone https://github.com/mtempest99/self-hosted-firecrawl.git /opt/firecrawl
#   cd /opt/firecrawl && sudo ./install.sh
# Safe to re-run: existing .env values, secrets, keys and certificates are kept.
# Options: --no-smoke (skip the smoke test at the end), --no-host (skip packages, sysctl and systemd units)
set -euo pipefail
NO_SMOKE=0; NO_HOST=0
for a in "$@"; do case "$a" in --no-smoke) NO_SMOKE=1;; --no-host) NO_HOST=1;; *) echo "unknown option $a" >&2; exit 64;; esac; done
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
cd "$(dirname "$0")"
[ "$PWD" = /opt/firecrawl ] || { echo "clone this repository to /opt/firecrawl (the scripts expect that path)" >&2; exit 1; }
step(){ echo; echo "==> $*"; }
envv(){ grep -E "^$1=" .env | tail -1 | cut -d= -f2-; }
setenv(){ if grep -qE "^$1=" .env; then sed -i "s|^$1=.*|$1=$2|" .env; else echo "$1=$2" >> .env; fi; }
rand(){ head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c "${1:-32}"; }

# ---------------------------------------------------------------- host
if [ "$NO_HOST" = 0 ]; then
  step "Packages"
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker.io docker-compose-v2 docker-buildx jq git curl openssl python3 iptables logrotate unattended-upgrades >/dev/null
  systemctl enable --now docker >/dev/null

  step "Host tuning, Docker logging, egress firewall hook, log rotation"
  install -m 644 host/sysctl-90-firecrawl.conf /etc/sysctl.d/90-firecrawl.conf && sysctl -q --system
  [ -f /etc/docker/daemon.json ] || install -m 644 host/docker-daemon.json /etc/docker/daemon.json
  install -d /etc/systemd/system/docker.service.d
  install -m 644 host/docker.service.d/10-firecrawl-egress.conf /etc/systemd/system/docker.service.d/
  install -m 644 host/logrotate-firecrawl /etc/logrotate.d/firecrawl
  install -d -m 2775 -g adm /var/log/firecrawl
  chmod 750 bin/*.sh bin/fc-key bin/*.py
  systemctl daemon-reload && systemctl restart docker
fi

# ---------------------------------------------------------------- settings and secrets
step "Settings (.env) and secrets"
umask 077
[ -f .env ] || cp .env.example .env
chmod 600 .env
[ -n "$(envv POSTGRES_PASSWORD)" ] || setenv POSTGRES_PASSWORD "$(rand 32)"
[ -n "$(envv BULL_AUTH_KEY)" ] || setenv BULL_AUTH_KEY "$(rand 32)"
[ -n "$(envv SEARXNG_SECRET)" ] || setenv SEARXNG_SECRET "$(rand 48)"
HOST_IP=$(envv FC_HOST_IP); HOST_IP=${HOST_IP:-$(ip -4 route get 1.1.1.1 | awk '{for(i=1;i<NF;i++) if($i=="src") print $(i+1)}')}
[ -n "$(envv FC_HOST_IP)" ] || setenv FC_HOST_IP "$HOST_IP"
[ -n "$(envv FC_LAN_GATEWAY)" ] || setenv FC_LAN_GATEWAY "$(ip -4 route | awk '/^default/{print $3; exit}')"
[ -n "$(envv FC_HOST)" ] || setenv FC_HOST "$HOST_IP"
FC_HOST=$(envv FC_HOST)
install -d -m 700 secrets
if [ ! -s secrets/ollama-api-key ]; then
  echo "Ollama Cloud API key (https://ollama.com/settings/keys), used for the LLM and web search. Input is hidden."
  read -rsp "Ollama key: " k; echo; [ -n "$k" ] || { echo "an Ollama key is required" >&2; exit 1; }
  printf '%s' "$k" > secrets/ollama-api-key; unset k
fi
if [ ! -e secrets/parallel-api-key ]; then
  read -rsp "Parallel Search API key (optional; Enter to skip, add later in secrets/parallel-api-key): " k; echo
  printf '%s' "$k" > secrets/parallel-api-key; unset k
fi
chmod 600 secrets/*

# ---------------------------------------------------------------- TLS
step "TLS: local certificate authority and server certificate for $FC_HOST"
install -d -m 755 tls
if [ ! -s tls/ca.key ]; then
  openssl ecparam -genkey -name prime256v1 -noout -out tls/ca.key
  openssl req -x509 -new -key tls/ca.key -sha256 -days 3650 -subj "/CN=self-hosted-firecrawl local CA" -out tls/ca.crt
fi
if [ ! -s tls/server.key ] || ! openssl x509 -in tls/server.crt -noout -ext subjectAltName 2>/dev/null | grep -qF "$FC_HOST"; then
  SAN="DNS:localhost,IP:127.0.0.1,IP:$HOST_IP"
  [[ "$FC_HOST" =~ ^[0-9.]+$ ]] && [ "$FC_HOST" != "$HOST_IP" ] && SAN="$SAN,IP:$FC_HOST"
  [[ "$FC_HOST" =~ ^[0-9.]+$ ]] || SAN="$SAN,DNS:$FC_HOST"
  printf 'subjectAltName=%s\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n' "$SAN" > tls/server.ext
  openssl ecparam -genkey -name prime256v1 -noout -out tls/server.key
  openssl req -new -key tls/server.key -subj "/CN=$FC_HOST" -out tls/server.csr
  openssl x509 -req -in tls/server.csr -CA tls/ca.crt -CAkey tls/ca.key -CAcreateserial -days 825 -sha256 -extfile tls/server.ext -out tls/server.crt
  rm -f tls/server.csr
fi
chmod 600 tls/*.key; chmod 644 tls/ca.crt tls/server.crt

# ---------------------------------------------------------------- keys
step "API keys"
[ -n "$(bin/fc-key show smoke-test)" ] || bin/fc-key add smoke-test full >/dev/null
NEW_ADMIN=0
if [ -z "$(bin/fc-key show admin)" ]; then bin/fc-key add admin full >/dev/null; NEW_ADMIN=1; fi
bin/fc-key render >/dev/null

# ---------------------------------------------------------------- images
step "Firecrawl source $(envv FIRECRAWL_RELEASE) and local images (first run: 10-20 minutes)"
REL=$(envv FIRECRAWL_RELEASE)
[ -d src/.git ] || git clone -q https://github.com/firecrawl/firecrawl.git src
git -C src fetch -q --depth 1 origin "refs/tags/$REL:refs/tags/$REL"
git -C src -c advice.detachedHead=false checkout -q "$REL"
docker build -q -t "$(envv PLAYWRIGHT_IMAGE)" src/apps/playwright-service-ts >/dev/null
docker build -q -t "$(envv NUQ_POSTGRES_IMAGE)" src/apps/nuq-postgres >/dev/null
docker build -q -t "$(envv STEALTH_IMAGE)" stealth >/dev/null
docker build -q --build-arg MCP_VERSION="$(envv MCP_VERSION)" -t "$(envv MCP_IMAGE)" mcp >/dev/null
docker compose pull -q api gateway redis rabbitmq frontdoor ollama-bridge searxng

# ---------------------------------------------------------------- start
step "Starting"
docker compose up -d --remove-orphans
bin/egress-firewall.sh
for i in $(seq 1 72); do
  bad=$(docker compose ps -a --format '{{.State}} {{.Health}}' | awk '$1!="running" || ($2!="" && $2!="healthy")' | wc -l)
  [ "$bad" -eq 0 ] && break; sleep 5
done
[ "$bad" -eq 0 ] || { docker compose ps; echo "some services are not healthy yet; check: docker compose logs <service>" >&2; }

if [ "$NO_HOST" = 0 ]; then
  step "Timers: auto-heal (2 min), backup (daily), update (weekly, with rollback), candidate benchmark (weekly)"
  install -m 644 host/systemd/firecrawl-*.service host/systemd/firecrawl-*.timer /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable --now firecrawl-autoheal.timer firecrawl-backup.timer firecrawl-update.timer firecrawl-candidate.timer >/dev/null
fi

[ "$NO_SMOKE" = 1 ] || { step "Smoke test (about 5 minutes)"; bin/smoke-test.sh || true; }

echo
echo "Done. Server: https://$FC_HOST   status page: https://$FC_HOST/status (user: firecrawl, password: a full key)"
echo "CA fingerprint (clients check this):"
openssl x509 -in tls/ca.crt -noout -fingerprint -sha256 | cut -d= -f2
if [ "$NEW_ADMIN" = 1 ]; then echo "Your admin key (also: sudo bin/fc-key show admin):"; bin/fc-key show admin; fi
echo "Next: connect a Mac (docs/install.md), add a key per app with: sudo bin/fc-key add <name> [full|rest]"
