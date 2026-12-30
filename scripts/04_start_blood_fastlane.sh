#!/usr/bin/env bash
# 04_start_blood_fastlane.sh — Start Blood Browser Fast-Lane server (Streamable HTTP MCP or CDP).
#
# Usage:
#   bash scripts/04_start_blood_fastlane.sh                # Streamable HTTP MCP on 127.0.0.1:9225
#   bash scripts/04_start_blood_fastlane.sh --mode cdp     # Drop-in CDP server on 127.0.0.1:9224
set -euo pipefail

MODE="${BLOOD_MODE:-mcp}"
while [ $# -gt 0 ]; do
  case "$1" in
    --mode) MODE="${2:-mcp}"; shift 2 ;;
    --port) PORT_OVERRIDE="${2:-}"; shift 2 ;;
    *) shift ;;
  esac
done

export BLOOD_BROWSER_NO_UPDATE_NOTIFIER=1

resolve_blood_cmd() {
  if command -v blood-browser >/dev/null 2>&1; then
    echo "blood-browser"
    return 0
  fi
  if command -v npx >/dev/null 2>&1; then
    echo "npx -y @context-dot-dev/blood-browser"
    return 0
  fi
  echo "ERROR: Neither 'blood-browser' nor 'npx' is installed." >&2
  echo "Install with: curl -fsSL https://raw.githubusercontent.com/context-dot-dev/blood-browser/main/install.sh | sh" >&2
  exit 1
}

EXTRA_FLAGS=()
if [ "${BLOOD_ALLOW_PRIVATE_NETWORKS:-0}" = "1" ]; then
  EXTRA_FLAGS+=(--allow-private-networks)
fi

BLOOD_CMD="$(resolve_blood_cmd)"

if [ "$MODE" = "cdp" ]; then
  PORT="${PORT_OVERRIDE:-${BLOOD_CDP_PORT:-9224}}"
  echo "==> Starting Blood Browser Fast-Lane CDP on http://127.0.0.1:${PORT} ..."
  # shellcheck disable=SC2086
  exec $BLOOD_CMD serve --cdp --port "$PORT" "${EXTRA_FLAGS[@]}"
else
  PORT="${PORT_OVERRIDE:-${BLOOD_MCP_PORT:-9225}}"
  echo "==> Starting Blood Browser Fast-Lane MCP on http://127.0.0.1:${PORT}/mcp ..."
  # shellcheck disable=SC2086
  exec $BLOOD_CMD serve --mcp --port "$PORT" "${EXTRA_FLAGS[@]}"
fi
