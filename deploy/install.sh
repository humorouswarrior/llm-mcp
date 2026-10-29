#!/usr/bin/env bash
# install.sh — run llm-mcp as a systemd user service: one shared HTTP server with a token, started at login,
# restarted on failure, logs in the journal.
#
#   deploy/install.sh install [--port 8767] [--allow DIR]... [--register-claude] [--new-token]
#   deploy/install.sh status | logs | restart | token | token-file | uninstall [--purge]
#
# Settings live in ~/.config/llm-mcp/env (LLM_MCP_* variables, see DEPLOY.md); the token in ~/.config/llm-mcp/token.
set -euo pipefail

HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
ROOT="$(dirname "$HERE")"
CONF="${XDG_CONFIG_HOME:-$HOME/.config}/llm-mcp"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT="$UNIT_DIR/llm-mcp.service"
PYTHON="$(command -v python3 || true)"

die() { echo "install.sh: $*" >&2; exit 1; }
say() { echo "• $*"; }
port_of() { sed -n 's/^LLM_MCP_HTTP=//p' "$CONF/env" 2>/dev/null | tail -1; }

health() {  # prints the health JSON; exit status 0 if the server says ok
  "$PYTHON" - "$1" <<'PY'
import json, sys, urllib.request
try:
    with urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/health", timeout=3) as r:
        body = json.load(r); print(json.dumps(body)); sys.exit(0 if body.get("status") == "ok" else 1)
except Exception as e:
    print(f"no answer: {e}"); sys.exit(1)
PY
}

check_prereqs() {
  [ -n "$PYTHON" ] || die "python3 not found"
  "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 12))' || die "Python 3.12 or newer is needed ($("$PYTHON" -V))"
  command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1 \
    || die "no systemd user session (use the Docker deployment instead, see DEPLOY.md)"
}

cmd_install() {
  local port="" allow=() register=0 newtoken=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --port) port="${2:?--port needs a number}"; shift 2 ;;
      --allow) allow+=("$(readlink -f "${2:?--allow needs a folder}")"); shift 2 ;;
      --register-claude) register=1; shift ;;
      --new-token) newtoken=1; shift ;;
      *) die "unknown option: $1" ;;
    esac
  done
  check_prereqs
  port="${port:-$(port_of)}"; port="${port:-8767}"
  [[ "$port" =~ ^[0-9]+$ ]] && [ "$port" -ge 1024 ] && [ "$port" -le 65535 ] || die "--port must be 1024-65535"
  for d in "${allow[@]}"; do [ -d "$d" ] || die "--allow: not a folder: $d"; done

  say "checking the installation"
  "$PYTHON" "$ROOT/llm-mcp" --check | sed 's/^/    /' || die "a tool failed to load (see above); fix it before installing"

  # the port must be free, or already ours
  if systemctl --user is-active --quiet llm-mcp; then
    say "stopping the running service (it drains first)"
    systemctl --user stop llm-mcp
  fi
  if "$PYTHON" -c "import socket,sys; s=socket.socket(); sys.exit(s.connect_ex(('127.0.0.1', $port)) != 0)"; then
    die "port $port is already in use by another program (choose another with --port)"
  fi

  mkdir -p "$CONF" "$UNIT_DIR" "$HOME/.local/bin"
  chmod 700 "$CONF"
  ln -sf "$ROOT/llm-mcp" "$HOME/.local/bin/llm-mcp"
  if [ ! -s "$CONF/token" ] || [ "$newtoken" = 1 ]; then
    (umask 077; "$PYTHON" -c 'import secrets; print(secrets.token_urlsafe(32))' > "$CONF/token")
    say "new token in $CONF/token"
  fi
  chmod 600 "$CONF/token"

  # managed settings are rewritten; any other lines you added to env are kept
  local keep=""
  [ -f "$CONF/env" ] && keep="$(grep -vE '^(LLM_MCP_HTTP|LLM_MCP_HOST|LLM_MCP_TOKEN_FILE|LLM_MCP_ALLOW)=|^# managed by install.sh' "$CONF/env" || true)"
  local allow_line=""
  if [ ${#allow[@]} -gt 0 ]; then allow_line="LLM_MCP_ALLOW=$(IFS=:; echo "${allow[*]}")"
  else allow_line="$(grep '^LLM_MCP_ALLOW=' "$CONF/env" 2>/dev/null | tail -1 || true)"; fi
  {
    echo "# managed by install.sh (other lines are yours and are kept)"
    echo "LLM_MCP_HTTP=$port"
    echo "LLM_MCP_HOST=127.0.0.1"
    echo "LLM_MCP_TOKEN_FILE=$CONF/token"
    [ -n "$allow_line" ] && echo "$allow_line"
    [ -n "$keep" ] && echo "$keep"
  } > "$CONF/env.new"
  mv "$CONF/env.new" "$CONF/env"
  chmod 600 "$CONF/env"

  local root_url; root_url="$("$PYTHON" -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1]).replace("%", "%%"))' "$ROOT")"  # % is a unit-file specifier
  case "$CONF" in *" "*) die "the config folder path contains a space ($CONF): systemd's EnvironmentFile can't use it";; esac
  sed -e "s|@ROOT_URL@|$root_url|g" -e "s|@ROOT@|$ROOT|g" -e "s|@CONF@|$CONF|g" -e "s|@PORT@|$port|g" -e "s|@PYTHON@|$PYTHON|g" \
      "$HERE/llm-mcp.service" > "$UNIT"
  systemctl --user daemon-reload
  systemctl --user enable --now llm-mcp >/dev/null 2>&1 || systemctl --user enable --now llm-mcp

  say "waiting for the server"
  local ok=0
  for _ in $(seq 1 40); do
    if health "$port" >/dev/null; then ok=1; break; fi
    sleep 0.25
  done
  [ "$ok" = 1 ] || { journalctl --user -u llm-mcp -n 20 --no-pager >&2 || true; die "the service did not become healthy (log above)"; }
  say "healthy: $(health "$port")"

  local url="http://127.0.0.1:$port/mcp"
  if [ "$register" = 1 ]; then
    command -v claude >/dev/null || die "claude not found (install Claude Code, or register by hand: see below)"
    claude mcp remove --scope user llm-tools >/dev/null 2>&1 || true
    claude mcp add --scope user --transport http llm-tools "$url" --header "Authorization: Bearer $(cat "$CONF/token")" >/dev/null
    say "registered with Claude Code as 'llm-tools' (all projects)"
  fi
  cat <<MSG

llm-mcp is running as a service at $url
  status    $0 status          logs   $0 logs
  restart   $0 restart         stop   $0 uninstall
Connect a client (the token is a secret; it's in $CONF/token):
  claude mcp add --scope user --transport http llm-tools $url --header "Authorization: Bearer \$(cat $CONF/token)"
User services stop when you log out. To keep it running without a login session: loginctl enable-linger $USER
MSG
}

cmd_status() {
  systemctl --user status llm-mcp --no-pager -n 5 || true
  local port; port="$(port_of)"
  [ -n "$port" ] && echo && echo "health: $(health "$port" || true)"
}

cmd_uninstall() {
  local purge=0
  [ "${1:-}" = "--purge" ] && purge=1
  if [ -f "$UNIT" ]; then
    systemctl --user disable --now llm-mcp >/dev/null 2>&1 || true
    rm -f "$UNIT"
    systemctl --user daemon-reload
    say "service removed"
  else
    say "no service installed"
  fi
  if [ "$purge" = 1 ]; then
    rm -rf "$CONF"
    say "removed $CONF (settings and token)"
    if command -v claude >/dev/null && claude mcp get llm-tools 2>/dev/null | grep -q "127.0.0.1"; then
      claude mcp remove --scope user llm-tools >/dev/null 2>&1 && say "removed the Claude Code registration"
    fi
  else
    say "kept $CONF (settings and token); --purge removes them"
  fi
}

case "${1:-}" in
  install) shift; cmd_install "$@" ;;
  status) cmd_status ;;
  logs) journalctl --user -u llm-mcp -n "${2:-100}" --no-pager ;;
  restart) systemctl --user restart llm-mcp && say "restarted (running calls drained first)" ;;
  token) cat "$CONF/token" ;;
  token-file)  # just create the token (for the Docker deployment), without installing the service
    mkdir -p "$CONF"; chmod 700 "$CONF"
    [ -s "$CONF/token" ] || (umask 077; "${PYTHON:-python3}" -c 'import secrets; print(secrets.token_urlsafe(32))' > "$CONF/token")
    chmod 600 "$CONF/token"; say "token in $CONF/token" ;;
  uninstall) shift; cmd_uninstall "$@" ;;
  *) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
