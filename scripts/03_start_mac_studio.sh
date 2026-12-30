#!/usr/bin/env bash
# 03_start_mac_studio.sh — One-click macOS launcher for Dexter Studio + Visible Chrome + SSH Tunnel.
# Prerequisite: Copy .env.example to .env (chmod 600 .env) and fill in your GPU server details.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

if [ ! -f "$REPO_ROOT/.env" ]; then
  echo "ERROR: Missing $REPO_ROOT/.env"
  echo "Run: cp .env.example .env && chmod 600 .env   (then edit your GPU server IP & API key)"
  exit 1
fi

set -a; source "$REPO_ROOT/.env"; set +a
LOCAL_MCP_PORT="${LOCAL_MCP_PORT:-8001}"
ENABLE_BLOOD_FASTLANE="${ENABLE_BLOOD_FASTLANE:-1}"
BLOOD_MCP_PORT="${BLOOD_MCP_PORT:-9225}"
PORT="${PORT:-8090}"
START_URL="${START_URL:-https://creator.xiaohongshu.com/publish/publish}"
CHROME_BIN="${CHROME_BIN:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"

mkdir -p "$REPO_ROOT/chrome-profile" "$REPO_ROOT/uploads" "$REPO_ROOT/local-shots"

if [ ! -x "$REPO_ROOT/.venv/bin/python" ]; then
  echo "==> Creating local Python venv with MCP dependencies..."
  if command -v uv >/dev/null 2>&1; then
    uv venv "$REPO_ROOT/.venv"
    uv pip install --python "$REPO_ROOT/.venv/bin/python" mcp websockets pillow httpx uvicorn starlette
  else
    python3 -m venv "$REPO_ROOT/.venv"
    "$REPO_ROOT/.venv/bin/pip" install -U mcp websockets pillow httpx uvicorn starlette
  fi
fi

PIDS=()
cleanup() {
  echo ""
  echo "==> Stopping Dexter Studio background processes..."
  for pid in "${PIDS[@]:-}"; do
    kill "$pid" 2>/dev/null || true
  done
}
trap cleanup EXIT INT TERM

echo "==> [1/5] Launching isolated visible Mac Chrome (CDP 127.0.0.1:9223)..."
"$CHROME_BIN" \
  --remote-debugging-port=9223 \
  --user-data-dir="$REPO_ROOT/chrome-profile" \
  --window-size=1280,888 \
  --no-first-run \
  --no-default-browser-check \
  "$START_URL" >/dev/null 2>&1 &
PIDS+=($!)
sleep 2

echo "==> [2/5] Starting local Mac Chrome MCP server (Heavy Lane: 127.0.0.1:$LOCAL_MCP_PORT)..."
"$REPO_ROOT/.venv/bin/python" "$REPO_ROOT/mcp/mac_chrome_mcp.py" &
PIDS+=($!)
sleep 1

BLOOD_TUNNEL_ARGS=()
if [ "$ENABLE_BLOOD_FASTLANE" = "1" ] && (command -v blood-browser >/dev/null 2>&1 || command -v npx >/dev/null 2>&1); then
  echo "==> [3/5] Starting Blood Browser Fast-Lane MCP (127.0.0.1:$BLOOD_MCP_PORT/mcp)..."
  BLOOD_MCP_PORT="$BLOOD_MCP_PORT" bash "$REPO_ROOT/scripts/04_start_blood_fastlane.sh" --mode mcp >/dev/null 2>&1 &
  PIDS+=($!)
  BLOOD_TUNNEL_ARGS=(-R "127.0.0.1:${BLOOD_MCP_PORT}:127.0.0.1:${BLOOD_MCP_PORT}")
  sleep 1
else
  echo "==> [3/5] Blood Browser Fast-Lane skipped (ENABLE_BLOOD_FASTLANE=$ENABLE_BLOOD_FASTLANE)."
fi

if [ -n "${DEXTER_SSH_HOST:-}" ]; then
  echo "==> [4/5] Opening SSH reverse tunnel ($DEXTER_SSH_HOST -> Mac:$LOCAL_MCP_PORT${BLOOD_TUNNEL_ARGS:+ + Blood:$BLOOD_MCP_PORT})..."
  ssh -N -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
    -R "127.0.0.1:${LOCAL_MCP_PORT}:127.0.0.1:${LOCAL_MCP_PORT}" \
    "${BLOOD_TUNNEL_ARGS[@]}" \
    "$DEXTER_SSH_HOST" &
  PIDS+=($!)
else
  echo "==> [4/5] DEXTER_SSH_HOST not set, skipping SSH reverse tunnel."
fi

echo "==> [5/5] Starting Dexter Studio on http://127.0.0.1:$PORT ..."
echo "Press Ctrl+C to stop all services cleanly."
BLOOD_MCP_URL="http://127.0.0.1:${BLOOD_MCP_PORT}/mcp" BROWSER_TARGET="${BROWSER_TARGET:-mac}" PORT="$PORT" python3 "$REPO_ROOT/studio/server.py"
