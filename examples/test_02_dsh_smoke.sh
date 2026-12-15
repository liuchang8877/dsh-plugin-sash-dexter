#!/usr/bin/env bash
# Test 02: Verify dsh loads dsh-plugin-sash-dexter and calls native plugin tools + live browser MCP.
set -euo pipefail

DSH_RUNNER="${DSH_RUNNER:-$HOME/dexter-test/sash-dsh/run-dsh-mac.sh}"

echo "=== [1/2] Checking native plugin tools (sash_dexter_health & sash_dexter_budget) ==="
echo "请调用 sash_dexter_health 和 sash_dexter_budget(steps=50, thinkInterval=4)，用一句中文汇报插件状态与 50 步节省比例" \
  | "$DSH_RUNNER" | tail -n 5

echo ""
echo "=== [2/2] Checking live Chrome MCP tab URL ==="
echo "请调用 mcp__dexter_browser__browser_state 返回当前打开网页的 URL 和标题" \
  | "$DSH_RUNNER" | tail -n 5
