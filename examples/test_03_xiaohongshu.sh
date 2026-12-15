#!/usr/bin/env bash
# Test 03: Real Xiaohongshu Creator Studio draft workflow via Dexter Studio API.
# Prerequisite: You have already logged into https://creator.xiaohongshu.com/publish/publish
# in your visible Mac Chrome window and staged a cover image in uploads/xhs-demo-cover.png.
set -euo pipefail

STUDIO_URL="${STUDIO_URL:-http://127.0.0.1:8090}"

echo "=== Triggering safe Xiaohongshu draft preparation (stops before Publish) ==="
curl -s -X POST "$STUDIO_URL/api/command" \
  -H "Content-Type: application/json" \
  -d '{
    "text": "当前已在小红书发布页，请完成图文草稿准备：1）用 browser_vclick 点击「上传图文」；2）用 browser_upload 上传 xhs-demo-cover.png；3）点击标题框输入「实测：双窗记忆+0.8B小脑真能控真实浏览器」；4）点击正文框输入 80 字左右的 SASH 双窗与 Dexter-1 实测总结；5）截屏确认并安全停在「发布」按钮前，绝不点击发布。"
  }'
echo ""
echo "Open $STUDIO_URL in your browser to watch live execution, SASH savings, or interrupt mid-run."
