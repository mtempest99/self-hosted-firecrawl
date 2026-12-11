#!/bin/zsh
# Connect a Mac's Claude Code and Claude Desktop to your self-hosted Firecrawl (MCP over HTTPS).
#
#   FC_HOST=192.0.2.10 FC_SSH=you@192.0.2.10 zsh client/setup-mac.sh
#
#   FC_HOST     the server's address or hostname, as in https://<FC_HOST>/mcp                       (required)
#   FC_SSH      ssh login for the server, used to fetch the CA and a key (default: $FC_HOST)
#   FC_CLIENT   key name for this Mac on the server (default: this Mac's name). Made with bin/fc-key if missing.
#   FC_CA_SHA256  optional: the CA fingerprint install.sh printed; the script refuses a CA that doesn't match.
# Needs: ssh access to the server with sudo (asks for your password once), Node.js 18+ (for npx).
# The key goes into the macOS Keychain; it never appears in a config file or a process list.
set -euo pipefail
: "${FC_HOST:?set FC_HOST to your server address}"
SSH_T=${FC_SSH:-$FC_HOST}
CLIENT=${FC_CLIENT:-$(scutil --get LocalHostName 2>/dev/null | tr 'A-Z' 'a-z' || hostname -s)}
D="$HOME/.firecrawl-local"; mkdir -p "$D"; chmod 700 "$D"

echo "1/5 Fetching the server's CA certificate (public)..."
scp -q "$SSH_T:/opt/firecrawl/tls/ca.crt" "$D/ca.crt"
FP=$(openssl x509 -in "$D/ca.crt" -noout -fingerprint -sha256 | cut -d= -f2)
echo "    SHA-256: $FP"
if [ -n "${FC_CA_SHA256:-}" ] && [ "${FC_CA_SHA256:u}" != "$FP" ]; then echo "CA fingerprint mismatch; stopping." >&2; rm -f "$D/ca.crt"; exit 1; fi

echo "2/5 API key for client '$CLIENT' -> macOS Keychain. Paste the key the server prints at the Keychain prompt."
ssh -t "$SSH_T" "cd /opt/firecrawl && (sudo bin/fc-key show '$CLIENT' | grep -q . || sudo bin/fc-key add '$CLIENT' full >/dev/null) && sudo bin/fc-key show '$CLIENT'"
security add-generic-password -U -a "$USER" -s firecrawl-local-api-key -w

echo "3/5 Writing launcher $D/run-mcp.sh"
cat > "$D/run-mcp.sh" <<L
#!/bin/zsh
# Relay to the Firecrawl MCP server (key from Keychain, the server's CA trusted for this process only).
export PATH="\$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
export NODE_EXTRA_CA_CERTS="\$HOME/.firecrawl-local/ca.crt"
FC_KEY="\$(security find-generic-password -a "\$USER" -s firecrawl-local-api-key -w 2>/dev/null)" || { echo "firecrawl-local: key not in Keychain" >&2; exit 1; }
export FC_AUTH_HEADER="Bearer \$FC_KEY"; unset FC_KEY
export FC_AGENT="\${FC_AGENT:-$CLIENT}"   # usage attribution on /status; override per project
exec npx -y mcp-remote@0.16.6 https://$FC_HOST/mcp --transport http-only --header 'Authorization:\${FC_AUTH_HEADER}' --header 'X-Agent:\${FC_AGENT}'
L
chmod 700 "$D/run-mcp.sh"

echo "4/5 Claude Code"
if command -v claude >/dev/null; then claude mcp add firecrawl-local -s user -- "$D/run-mcp.sh" 2>/dev/null || claude mcp get firecrawl-local; else echo "    claude CLI not found; skipped"; fi

echo "5/5 Claude Desktop"
CFG="$HOME/Library/Application Support/Claude/claude_desktop_config.json"
if [ -d "$(dirname "$CFG")" ]; then
  [ -f "$CFG" ] && cp -p "$CFG" "$CFG.bak-firecrawl-local" || echo '{}' > "$CFG"
  python3 -I -c 'import json,sys,os;p=sys.argv[1];d=json.load(open(p));d.setdefault("mcpServers",{})["firecrawl-local"]={"command":sys.argv[2],"args":[]};t=p+".tmp";json.dump(d,open(t,"w"),indent=2);os.replace(t,p)' "$CFG" "$D/run-mcp.sh"
  echo "    added; quit and reopen Claude Desktop to load it"
else echo "    Claude Desktop not installed; skipped"; fi
echo "Done. Add the agent rules from docs/agents.md to ~/.claude/CLAUDE.md so agents use it first."
