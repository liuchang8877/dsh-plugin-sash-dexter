#!/usr/bin/env python3
"""
End-to-end verification suite for dsh-plugin-sash-dexter v0.3 Dual-Engine:
  1. Blood Browser CDP 11-method compatibility + headless_mcp.get_page_ws_url() auto-bootstrap
  2. Blood Browser Streamable HTTP MCP (initialize / tools/list / goto / markdown / tree)
  3. Node.js Cordis plugin (index.js): sash_engine_route matrix + live sash_dexter_health probe
"""
from __future__ import annotations

import asyncio
import base64
import http.server
import importlib.util
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import websockets

REPO_ROOT = Path(__file__).resolve().parent.parent

TEST_HTML = """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>Dual-Engine E2E Fixture</title>
<style>
  body { font-family: sans-serif; padding: 32px; background: #f8fafc; color: #0f172a; }
  #name-input { width: 280px; height: 36px; font-size: 16px; }
  #go-btn { width: 140px; height: 42px; font-size: 16px; background: #2563eb; color: #fff; border: 0; border-radius: 8px; }
</style>
</head>
<body>
  <h1>Blood Browser Dual-Engine E2E</h1>
  <div>
    <input id="name-input" type="text" placeholder="输入关键词" />
    <button id="go-btn" onclick="document.getElementById('status').textContent = 'clicked:' + document.getElementById('name-input').value">执行动作</button>
  </div>
  <div style="margin-top:16px"><input id="file-input" type="file" /></div>
  <div id="status">idle</div>
</body>
</html>
"""


def find_blood_cmd() -> list[str]:
    b = shutil.which("blood-browser")
    if b:
        return [b]
    npx_root = Path.home() / ".npm/_npx"
    if npx_root.is_dir():
        for p in npx_root.rglob("blood-browser"):
            if p.is_file() and os.access(p, os.X_OK) and "bin" in str(p):
                try:
                    head = p.read_bytes()[:4]
                    if head in (b"\xcf\xfa\xed\xfe", b"\x7fELF"):
                        return [str(p)]
                except Exception:
                    pass
    return ["npx", "-y", "@context-dot-dev/blood-browser"]


def start_fixture_server() -> tuple[socketserver.TCPServer, int]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = TEST_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass

    srv = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


def get_rss_mb(pid: int) -> float:
    try:
        out = subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)], text=True).strip()
        return round(int(out) / 1024.0, 1) if out else -1.0
    except Exception:
        return -1.0


async def cdp_call(ws, req_id: int, method: str, params: dict | None = None) -> dict:
    payload = {"id": req_id, "method": method}
    if params is not None:
        payload["params"] = params
    await ws.send(json.dumps(payload))
    while True:
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=15.0))
        if msg.get("id") == req_id:
            if "error" in msg:
                raise RuntimeError(f"CDP {method} error: {msg['error']}")
            return msg.get("result", {})


async def verify_cdp_and_headless_mcp(cmd_base: list[str], fixture_url: str, port: int = 19234) -> None:
    print("\n=== [1/3] Blood Browser CDP + headless_mcp.get_page_ws_url() ===")
    env = {**os.environ, "BLOOD_BROWSER_NO_UPDATE_NOTIFIER": "1"}
    proc = subprocess.Popen(
        cmd_base + ["serve", "--cdp", "--port", str(port), "--allow-private-networks"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
    )
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            for _ in range(80):
                try:
                    r = await client.get(f"http://127.0.0.1:{port}/json/version")
                    if r.status_code == 200:
                        break
                except Exception:
                    await asyncio.sleep(0.1)
            else:
                raise RuntimeError("Blood Browser CDP failed to start")

        # Load real mcp/headless_mcp.py pointing at Blood Browser CDP (starts with 0 targets!)
        os.environ["DEXTER_CDP_HTTP"] = f"http://127.0.0.1:{port}"
        os.environ["DEXTER_MCP_SHOT_DIR"] = tempfile.mkdtemp(prefix="dexter_blood_shots_")
        spec = importlib.util.spec_from_file_location("headless_mcp", REPO_ROOT / "mcp/headless_mcp.py")
        hm = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(hm)
            tid, ws_url = await hm.get_page_ws_url()
            assert tid and ws_url.startswith("ws://"), f"Unexpected target: {tid}, {ws_url}"
            print(f"  PASS headless_mcp.get_page_ws_url() auto-created target {tid} -> {ws_url}")
        except ModuleNotFoundError as exc:
            print(f"  INFO headless_mcp import needs project venv ({exc}); verifying raw /json/list -> PUT /json/new directly")
            async with httpx.AsyncClient(timeout=5.0) as client:
                targets = (await client.get(f"http://127.0.0.1:{port}/json/list")).json()
                assert len(targets) == 0
                created = (await client.put(f"http://127.0.0.1:{port}/json/new")).json()
                ws_url = created["webSocketDebuggerUrl"]
                print(f"  PASS raw PUT /json/new created page target -> {ws_url}")

        async with websockets.connect(ws_url, max_size=20 * 1024 * 1024) as ws:
            rid = 1
            await cdp_call(ws, rid, "Emulation.setDeviceMetricsOverride", {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False}); rid += 1
            await cdp_call(ws, rid, "Page.navigate", {"url": fixture_url}); rid += 1
            await asyncio.sleep(0.25)
            await cdp_call(ws, rid, "Page.bringToFront"); rid += 1
            ev = await cdp_call(ws, rid, "Runtime.evaluate", {
                "expression": """(() => {
                    const i = document.getElementById('name-input').getBoundingClientRect();
                    const b = document.getElementById('go-btn').getBoundingClientRect();
                    return JSON.stringify({title: document.title, inp:{x:i.x+i.width/2,y:i.y+i.height/2}, btn:{x:b.x+b.width/2,y:b.y+b.height/2}});
                })()""",
                "returnByValue": True,
            }); rid += 1
            info = json.loads(ev["result"]["value"])
            assert info["title"] == "Dual-Engine E2E Fixture"

            t_shot = time.perf_counter()
            shot = await cdp_call(ws, rid, "Page.captureScreenshot", {"format": "png"}); rid += 1
            shot_ms = round((time.perf_counter() - t_shot) * 1000, 1)
            raw = base64.b64decode(shot["data"])
            w, h = int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big")
            assert (w, h) == (1280, 800), f"Expected 1280x800, got {w}x{h}"

            for et in ("mouseMoved", "mousePressed", "mouseReleased"):
                await cdp_call(ws, rid, "Input.dispatchMouseEvent", {"type": et, "x": info["inp"]["x"], "y": info["inp"]["y"], "button": "left", "clickCount": 1}); rid += 1
            await cdp_call(ws, rid, "Input.insertText", {"text": "v0.3-ok"}); rid += 1
            await cdp_call(ws, rid, "Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter"}); rid += 1
            await cdp_call(ws, rid, "Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter"}); rid += 1
            for et in ("mouseMoved", "mousePressed", "mouseReleased"):
                await cdp_call(ws, rid, "Input.dispatchMouseEvent", {"type": et, "x": info["btn"]["x"], "y": info["btn"]["y"], "button": "left", "clickCount": 1}); rid += 1
            st = (await cdp_call(ws, rid, "Runtime.evaluate", {"expression": "document.getElementById('status').textContent", "returnByValue": True}))["result"]["value"]; rid += 1
            assert st == "clicked:v0.3-ok", f"Unexpected click status: {st!r}"

            doc = await cdp_call(ws, rid, "DOM.getDocument", {"depth": -1}); rid += 1
            q = await cdp_call(ws, rid, "DOM.querySelector", {"nodeId": doc["root"]["nodeId"], "selector": "#file-input"}); rid += 1
            tmpf = Path(tempfile.gettempdir()) / "dual_engine_upload.txt"
            tmpf.write_text("dual-engine", encoding="utf-8")
            await cdp_call(ws, rid, "DOM.setFileInputFiles", {"nodeId": q["nodeId"], "files": [str(tmpf)]}); rid += 1
            fcnt = (await cdp_call(ws, rid, "Runtime.evaluate", {"expression": "document.getElementById('file-input').files.length", "returnByValue": True}))["result"]["value"]; rid += 1
            assert fcnt == 1

            print(f"  PASS 11/11 CDP methods | screenshot={w}x{h} ({shot_ms}ms) | RSS={get_rss_mb(proc.pid)} MB")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()


async def verify_mcp_and_cordis_plugin(cmd_base: list[str], fixture_url: str, port: int = 19235) -> None:
    print("\n=== [2/3] Blood Browser Streamable HTTP MCP ===")
    env = {**os.environ, "BLOOD_BROWSER_NO_UPDATE_NOTIFIER": "1"}
    proc = subprocess.Popen(
        cmd_base + ["serve", "--mcp", "--port", str(port), "--allow-private-networks"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
    )
    try:
        endpoint = f"http://127.0.0.1:{port}/mcp"
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        async with httpx.AsyncClient(timeout=15.0) as client:
            for _ in range(80):
                try:
                    r = await client.post(endpoint, headers=headers, json={
                        "jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "e2e", "version": "0.3.0"}},
                    })
                    if r.status_code == 200:
                        sid = r.headers.get("Mcp-Session-Id") or r.headers.get("mcp-session-id")
                        if sid:
                            headers["Mcp-Session-Id"] = sid
                        break
                except Exception:
                    await asyncio.sleep(0.1)
            else:
                raise RuntimeError("Blood Browser MCP failed to start")

            await client.post(endpoint, headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
            tools = (await client.post(endpoint, headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})).json()["result"]["tools"]
            assert len(tools) >= 20, f"Expected >=20 tools, got {len(tools)}"

            t0 = time.perf_counter()
            await client.post(endpoint, headers=headers, json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "goto", "arguments": {"url": fixture_url}}})
            md = (await client.post(endpoint, headers=headers, json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "markdown", "arguments": {}}})).json()["result"]["content"][0]["text"]
            tree = (await client.post(endpoint, headers=headers, json={"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "tree", "arguments": {}}})).json()["result"]["content"][0]["text"]
            elapsed = round((time.perf_counter() - t0) * 1000, 1)
            assert "Blood Browser Dual-Engine E2E" in md
            assert "执行动作" in tree
            print(f"  PASS MCP Streamable HTTP | {len(tools)} tools | goto+markdown+tree={elapsed}ms | RSS={get_rss_mb(proc.pid)} MB")

        print("\n=== [3/3] Node.js Cordis Plugin (index.js) Routing & Live Dual-Engine Health ===")
        tmp_db = Path(tempfile.gettempdir()) / f"sash_vfs_e2e_{os.getpid()}.sqlite"
        node_code = f"""
import assert from 'node:assert/strict';
import {{ apply, routeBrowserEngine }} from {json.dumps((REPO_ROOT / 'index.js').as_uri())};

// 1. Deterministic routing matrix
const cases = [
  [{{ url: 'https://creator.xiaohongshu.com/publish/publish', intent: '发笔记草稿' }}, true, 'dexter_browser'],
  [{{ url: 'https://mp.weixin.qq.com/', intent: '看草稿箱' }}, true, 'dexter_browser'],
  [{{ url: 'https://x.com/home', intent: '刷时间线' }}, true, 'dexter_browser'],
  [{{ url: 'https://example.org/app', intent: '登录后台', requiresLogin: true }}, true, 'dexter_browser'],
  [{{ url: 'https://example.org/game', intent: '玩5v5游戏', requiresVisual: true }}, true, 'dexter_browser'],
  [{{ url: 'https://docs.python.org/3/', intent: '批量抓文档转markdown', batchCount: 20 }}, true, 'blood_browser'],
  [{{ url: 'http://127.0.0.1:3000', intent: '检查本地页面文本' }}, true, 'blood_browser'],
  [{{ url: 'https://docs.python.org/3/', intent: '抓文档' }}, false, 'dexter_browser'],
];
for (const [inp, avail, expected] of cases) {{
  const res = routeBrowserEngine(inp, avail);
  assert.equal(res.engine, expected, `Route mismatch for ${{JSON.stringify(inp)}}: got ${{res.engine}}`);
}}

// 2. Live Cordis apply() + tools registration + live Blood Browser MCP health probe
const registered = new Map();
let promptText = '';
const mockCtx = {{
  inject(_deps, fn) {{
    fn({{
      systemPrompt: {{
        getSectionOrder: () => 10,
        section: (s) => {{ promptText = s.text(); }},
      }},
    }});
  }},
  effect(fn) {{ fn(); }},
  tools: {{
    register(t) {{ registered.set(t.name, t); return () => {{}}; }},
  }},
}};

await apply(mockCtx, {{
  mcpUrl: 'http://127.0.0.1:19999/mcp',
  bloodMcpUrl: {json.dumps(endpoint)},
  bloodEnabled: true,
  dbPath: {json.dumps(str(tmp_db))},
}});

assert.equal(registered.size, 7, `Expected 7 registered tools, got ${{registered.size}}`);
assert.ok(promptText.includes('mcp__blood_browser__'), 'System prompt missing blood_browser routing guidance');
assert.ok(promptText.includes('mcp__dexter_browser__'), 'System prompt missing dexter_browser routing guidance');

const health = await registered.get('sash_dexter_health').execute();
assert.equal(health.ok, true, 'Expected ok=true when Blood Fast-Lane is live');
assert.equal(health.bloodBrowser.ok, true, 'Expected live Blood Browser MCP ok=true');
assert.equal(health.mode, 'blood-fastlane-only');

const rFast = await registered.get('sash_engine_route').execute({{ url: 'https://example.org', intent: '提取正文markdown', batchCount: 5 }});
assert.equal(rFast.engine, 'blood_browser');
const rHeavy = await registered.get('sash_engine_route').execute({{ url: 'https://creator.xiaohongshu.com/publish/publish', intent: '传图存草稿' }});
assert.equal(rHeavy.engine, 'dexter_browser');

console.log(JSON.stringify({{
  routingCasesPassed: cases.length,
  registeredTools: [...registered.keys()],
  liveBloodHealth: health.bloodBrowser,
  fastRoute: rFast.engine,
  heavyRoute: rHeavy.engine,
}}, null, 2));
"""
        res = subprocess.run(["node", "--input-type=module", "-e", node_code], capture_output=True, text=True, check=True)
        print("  PASS Node.js Cordis plugin E2E:")
        for line in res.stdout.strip().splitlines():
            print("   ", line)
        if tmp_db.exists():
            tmp_db.unlink()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()


async def main() -> int:
    cmd_base = find_blood_cmd()
    print(f"Using Blood Browser binary: {' '.join(cmd_base)}")
    srv, port = start_fixture_server()
    fixture_url = f"http://127.0.0.1:{port}/"
    try:
        await verify_cdp_and_headless_mcp(cmd_base, fixture_url)
        await verify_mcp_and_cordis_plugin(cmd_base, fixture_url)
        print("\n✅ ALL DUAL-ENGINE E2E CHECKS PASSED.")
        return 0
    finally:
        srv.shutdown()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
