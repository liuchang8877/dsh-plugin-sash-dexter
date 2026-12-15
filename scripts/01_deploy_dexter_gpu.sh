#!/usr/bin/env bash
# 01_deploy_dexter_gpu.sh — One-click deployment for Dexter-1 0.8B OpenAI Gateway on a Linux GPU server.
# Supports single GPU (cuda:0) or dual-GPU round-robin concurrency (cuda:0,cuda:1) with systemd user service.
#
# Usage:
#   DEXTER_DEVICES="cuda:0,cuda:1" bash scripts/01_deploy_dexter_gpu.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

INSTALL_ROOT="${INSTALL_ROOT:-$HOME/dexter-test}"
DEXTER_DEVICES="${DEXTER_DEVICES:-cuda:0}"
DEXTER_PORT="${DEXTER_PORT:-8787}"
DEXTER_DTYPE="${DEXTER_DTYPE:-bfloat16}"
MODEL_DIR="$INSTALL_ROOT/model"
GATEWAY_DIR="$INSTALL_ROOT/openai-gateway"

echo "==> [1/5] Preparing install directory: $INSTALL_ROOT"
mkdir -p "$INSTALL_ROOT" "$GATEWAY_DIR" "$MODEL_DIR"

if [ ! -d "$INSTALL_ROOT/.venv" ]; then
  echo "==> [2/5] Creating Python virtualenv & installing inference/gateway dependencies..."
  python3 -m venv "$INSTALL_ROOT/.venv"
fi
"$INSTALL_ROOT/.venv/bin/pip" install -U pip
"$INSTALL_ROOT/.venv/bin/pip" install -U torch torchvision fastapi uvicorn httpx pillow huggingface_hub

if [ ! -d "$INSTALL_ROOT/dexter" ]; then
  echo "==> [3/5] Cloning SteelmanLabs/dexter runtime..."
  git clone https://github.com/SteelmanLabs/dexter.git "$INSTALL_ROOT/dexter"
fi
"$INSTALL_ROOT/.venv/bin/pip" install -e "$INSTALL_ROOT/dexter"

if [ ! -f "$MODEL_DIR/config.json" ]; then
  echo "==> [4/5] Downloading SteelmanLabs/Dexter-1-0.8B weights to $MODEL_DIR..."
  "$INSTALL_ROOT/.venv/bin/huggingface-cli" download SteelmanLabs/Dexter-1-0.8B --local-dir "$MODEL_DIR"
else
  echo "==> [4/5] Model weights already exist in $MODEL_DIR, skipping download."
fi

echo "==> [5/5] Installing OpenAI-compatible gateway & systemd user service..."
cp "$REPO_ROOT/deploy/dexter-gateway/app.py" "$GATEWAY_DIR/app.py"

if [ ! -f "$GATEWAY_DIR/.env" ]; then
  RAND_KEY="sk-dexter-$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
  cat > "$GATEWAY_DIR/.env" <<EOF
DEXTER_API_KEYS=$RAND_KEY
DEXTER_MODEL_ID=dexter-1-0.8b
DEXTER_MODEL_DIR=$MODEL_DIR
DEXTER_DEVICES=$DEXTER_DEVICES
DEXTER_DTYPE=$DEXTER_DTYPE
DEXTER_HOST=0.0.0.0
DEXTER_PORT=$DEXTER_PORT
EOF
  chmod 600 "$GATEWAY_DIR/.env"
  echo "Generated new API key in $GATEWAY_DIR/.env (chmod 600)."
else
  echo "Keeping existing $GATEWAY_DIR/.env."
fi

mkdir -p "$HOME/.config/systemd/user"
sed "s|--port 8787|--port $DEXTER_PORT|g" \
  "$REPO_ROOT/deploy/dexter-gateway/dexter-openai.service" \
  > "$HOME/.config/systemd/user/dexter-openai.service"

if command -v loginctl >/dev/null 2>&1; then
  loginctl enable-linger "$USER" 2>/dev/null || true
fi
systemctl --user daemon-reload
systemctl --user enable --now dexter-openai.service

echo ""
echo "Done! Check service status with:"
echo "  systemctl --user status dexter-openai.service"
echo "  journalctl --user -u dexter-openai.service -f"
echo "To scale to dual-GPU later, edit DEXTER_DEVICES=cuda:0,cuda:1 in $GATEWAY_DIR/.env and run:"
echo "  systemctl --user restart dexter-openai.service"
