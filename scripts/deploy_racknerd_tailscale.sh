#!/usr/bin/env bash
set -euo pipefail

REPO_URL="${SHOWTIME_REPO_URL:-https://github.com/Lekool/Showtime.git}"
INSTALL_DIR="${SHOWTIME_DIR:-/opt/showtime}"

if [[ ${EUID:-$(id -u)} -eq 0 ]]; then
  SUDO=""
else
  SUDO="sudo"
fi

log() {
  printf "\n==> %s\n" "$*"
}

need_pkgs=()
for cmd_pkg in "git:git" "curl:curl" "python3:python3"; do
  cmd="${cmd_pkg%%:*}"
  pkg="${cmd_pkg##*:}"
  if ! command -v "$cmd" >/dev/null 2>&1; then
    need_pkgs+=("$pkg")
  fi
done

if [[ ${#need_pkgs[@]} -gt 0 ]]; then
  log "Installing missing packages: ${need_pkgs[*]}"
  $SUDO apt-get update -qq
  DEBIAN_FRONTEND=noninteractive $SUDO apt-get install -y -qq ca-certificates "${need_pkgs[@]}"
fi

if ! command -v docker >/dev/null 2>&1; then
  log "Installing Docker Engine + Compose plugin"
  curl -fsSL https://get.docker.com | $SUDO sh
fi
$SUDO systemctl enable --now docker >/dev/null 2>&1 || true

if ! command -v tailscale >/dev/null 2>&1; then
  log "Installing Tailscale"
  curl -fsSL https://tailscale.com/install.sh | $SUDO sh
fi
$SUDO systemctl enable --now tailscaled >/dev/null 2>&1 || true

ts_state() {
  $SUDO tailscale status --json 2>/dev/null | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
    print(d.get("BackendState", ""))
    print((d.get("Self") or {}).get("DNSName", "").rstrip("."))
except Exception:
    print("")
    print("")
'
}

mapfile -t TS_INFO < <(ts_state)
TS_BACKEND="${TS_INFO[0]:-}"
TS_FQDN="${TS_INFO[1]:-}"

if [[ "$TS_BACKEND" != "Running" ]]; then
  log "Authenticating Tailscale (open the URL below to join your tailnet)"
  $SUDO tailscale up
  mapfile -t TS_INFO < <(ts_state)
  TS_BACKEND="${TS_INFO[0]:-}"
  TS_FQDN="${TS_INFO[1]:-}"
fi

if [[ -z "$TS_FQDN" || "$TS_FQDN" != *.ts.net ]]; then
  echo "ERROR: Could not determine a *.ts.net MagicDNS hostname (got: '${TS_FQDN:-empty}')."
  echo "Enable MagicDNS and HTTPS Certificates at https://login.tailscale.com/admin/dns, then re-run this script."
  exit 1
fi

log "Cloning/updating Showtime into ${INSTALL_DIR}"
if [[ -d "${INSTALL_DIR}/.git" ]]; then
  git -C "$INSTALL_DIR" pull --ff-only
else
  $SUDO mkdir -p "$INSTALL_DIR"
  $SUDO chown "$(id -u):$(id -g)" "$INSTALL_DIR"
  git clone "$REPO_URL" "$INSTALL_DIR"
fi

cd "$INSTALL_DIR"
ENV_FILE="${INSTALL_DIR}/.env"
PUBLIC_URL="https://${TS_FQDN}"

if [[ ! -f "$ENV_FILE" ]]; then
  log "Generating ${ENV_FILE} with random secrets"
  read -r APP_TOKEN HOOK_TOKEN NTFY_CHAN < <(
    python3 -c 'import secrets; print(secrets.token_urlsafe(24), secrets.token_urlsafe(24), "showtime-" + secrets.token_hex(6))'
  )
  cat > "$ENV_FILE" <<EOF
APP_SECRET_TOKEN=${APP_TOKEN}
WEBHOOK_SECRET=${HOOK_TOKEN}
PUBLIC_BASE_URL=${PUBLIC_URL}
BIND_ADDR=127.0.0.1

NTFY_URL=https://ntfy.sh
NTFY_TOPIC=${NTFY_CHAN}
NTFY_TOKEN=

ENABLE_SCHEDULER=true
ENABLE_LIVE_ENRICHERS=false
DB_PATH=/app/data/curtaincall.db
EOF
  chmod 600 "$ENV_FILE"
else
  log "Preserving existing ${ENV_FILE}"
  python3 - "$ENV_FILE" "$PUBLIC_URL" <<'PY'
import sys
from pathlib import Path

env_path, pub_url = Path(sys.argv[1]), sys.argv[2]
lines = env_path.read_text().splitlines()
out = []
has_bind = False
for line in lines:
    if line.startswith("PUBLIC_BASE_URL=http://localhost"):
        out.append(f"PUBLIC_BASE_URL={pub_url}")
    elif line.startswith("BIND_ADDR="):
        has_bind = True
        out.append(line)
    else:
        out.append(line)
if not has_bind:
    out.append("BIND_ADDR=127.0.0.1")
env_path.write_text("\n".join(out) + "\n")
PY
fi

eval "$(
  python3 - "$ENV_FILE" <<'PY'
import shlex, sys
from pathlib import Path

for raw in Path(sys.argv[1]).read_text().splitlines():
    if "=" in raw and not raw.strip().startswith("#"):
        k, v = raw.split("=", 1)
        k = k.strip()
        if k in ("APP_SECRET_TOKEN", "WEBHOOK_SECRET", "PUBLIC_BASE_URL", "NTFY_TOPIC"):
            print(f"{k}={shlex.quote(v.strip())}")
PY
)"

log "Building and starting Showtime container"
$SUDO docker compose up -d --build

log "Waiting for local healthcheck on 127.0.0.1:8000"
healthy=false
for _ in $(seq 1 30); do
  if curl -sf http://127.0.0.1:8000/api/v1/health >/dev/null 2>&1; then
    healthy=true
    break
  fi
  sleep 1
done

if [[ "$healthy" != "true" ]]; then
  echo "ERROR: Container did not pass healthcheck within 30s. Check: $SUDO docker compose logs"
  exit 1
fi

log "Seeding live Broadway catalog"
curl -sf -X POST http://127.0.0.1:8000/api/v1/catalog/refresh \
  -H "Authorization: Bearer ${APP_SECRET_TOKEN}" >/dev/null || \
  echo "Note: initial catalog refresh returned a warning; scheduler will retry automatically."

log "Enabling Tailscale Funnel (HTTPS -> 127.0.0.1:8000)"
set +e
FUNNEL_OUT="$($SUDO tailscale funnel --bg 8000 2>&1)"
FUNNEL_RC=$?
set -e
if [[ $FUNNEL_RC -ne 0 ]]; then
  echo "$FUNNEL_OUT"
  echo ""
  echo "If Tailscale asked you to enable Funnel on your tailnet (or printed an approval URL),"
  echo "open that link in your browser, then run: $SUDO tailscale funnel --bg 8000"
else
  echo "$FUNNEL_OUT"
fi

cat <<EOF

====================================================================
Showtime is running on ${PUBLIC_BASE_URL}
====================================================================
1) Phone ntfy subscription topic:
   ${NTFY_TOPIC}

2) /go Mobile Action Sheet:
   ${PUBLIC_BASE_URL}/go?token=${APP_SECRET_TOKEN}

3) Google Apps Script (scripts/gmail_watchdog.gs) values:
   CURTAINCALL_WEBHOOK_URL = "${PUBLIC_BASE_URL}/api/v1/webhooks/email"
   WEBHOOK_SECRET          = "${WEBHOOK_SECRET}"
   NTFY_TOPIC              = "${NTFY_TOPIC}"

4) Gemini / Antigravity MCP env config:
   CURTAINCALL_SERVER_URL  = "${PUBLIC_BASE_URL}"
   CURTAINCALL_API_TOKEN   = "${APP_SECRET_TOKEN}"
====================================================================
EOF
