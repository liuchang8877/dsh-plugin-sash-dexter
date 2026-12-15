#!/usr/bin/env bash
# 02_install_dsh_plugin.sh — Install isolated @deepseek-ai/dsh@0.3.0-rc.2 + dsh-plugin-sash-dexter.
# Never touches or reuses ~/.dsh so existing user environments stay 100% untouched.
#
# Usage:
#   DEEPSEEK_API_KEY="sk-..." bash scripts/02_install_dsh_plugin.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

DSH_ROOT="${DSH_ROOT:-$HOME/dexter-test/sash-dsh}"
DSH_VERSION="${DSH_VERSION:-0.3.0-rc.2}"
RUNTIME_DIR="$DSH_ROOT/runtime"
HOME_MAC="$DSH_ROOT/dsh-home-mac"
HOME_HEADLESS="$DSH_ROOT/dsh-home-headless"

echo "==> [1/4] Installing isolated @deepseek-ai/dsh@$DSH_VERSION into $RUNTIME_DIR"
mkdir -p "$RUNTIME_DIR" "$HOME_MAC" "$HOME_HEADLESS"
chmod 700 "$HOME_MAC" "$HOME_HEADLESS"

if [ ! -x "$RUNTIME_DIR/node_modules/.bin/dsh" ]; then
  (cd "$RUNTIME_DIR" && [ -f package.json ] || npm init -y >/dev/null && npm install "@deepseek-ai/dsh@$DSH_VERSION")
fi
DSH_BIN="$RUNTIME_DIR/node_modules/.bin/dsh"

if [ ! -f "$DSH_ROOT/.env" ]; then
  if [ -z "${DEEPSEEK_API_KEY:-}" ]; then
    echo "ERROR: Please set DEEPSEEK_API_KEY env var on first install (saved with chmod 600)." >&2
    exit 1
  fi
  printf 'DEEPSEEK_API_KEY=%s\n' "$DEEPSEEK_API_KEY" > "$DSH_ROOT/.env"
  chmod 600 "$DSH_ROOT/.env"
  echo "Saved DEEPSEEK_API_KEY to $DSH_ROOT/.env (chmod 600)."
fi

echo "==> [2/4] Installing dsh-plugin-sash-dexter into isolated profiles..."
install_profile() {
  local target_home="$1"
  local mcp_port="$2"
  export DSH_HOME="$target_home"
  "$DSH_BIN" plugin --profile headless add "file:$REPO_ROOT"
  mkdir -p "$target_home/profiles/headless"
  sed "s|http://127.0.0.1:8001/mcp|http://127.0.0.1:${mcp_port}/mcp|g" \
    "$REPO_ROOT/deploy/dsh-profile/cordis.patch.yml" \
    > "$target_home/profiles/headless/cordis.patch.yml"
}

install_profile "$HOME_MAC" 8001
install_profile "$HOME_HEADLESS" 8000

echo "==> [3/4] Writing isolated launcher scripts..."
cat > "$DSH_ROOT/run-dsh-mac.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
set -a; source "$DSH_ROOT/.env"; set +a
export DSH_HOME="$HOME_MAC"
exec "$DSH_BIN" --profile headless --json -
EOF

cat > "$DSH_ROOT/run-dsh.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
set -a; source "$DSH_ROOT/.env"; set +a
export DSH_HOME="$HOME_HEADLESS"
exec "$DSH_BIN" --profile headless --json -
EOF

chmod 700 "$DSH_ROOT/run-dsh-mac.sh" "$DSH_ROOT/run-dsh.sh"

echo "==> [4/4] Done!"
echo "  Mac Visible Chrome mode runner : $DSH_ROOT/run-dsh-mac.sh"
echo "  Linux Headless mode runner     : $DSH_ROOT/run-dsh.sh"
echo "Test with:"
echo "  bash $REPO_ROOT/examples/test_02_dsh_smoke.sh"
