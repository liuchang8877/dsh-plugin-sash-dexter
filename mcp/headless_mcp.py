#!/usr/bin/env python3
"""Persistent Dexter-1 0.8B Visual Browser MCP Server (Streamable HTTP, LAN + Bearer Auth)."""

from __future__ import annotations

import asyncio
import base64
import hmac
import io
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn
import websockets
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from PIL import Image, ImageDraw
from starlette.requests import Request
from starlette.responses import JSONResponse

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("dexter-browser-mcp")

CDP_HTTP = os.environ.get("DEXTER_CDP_HTTP", "http://127.0.0.1:9223")
DEXTER_BASE_URL = os.environ.get("DEXTER_BASE_URL", "http://127.0.0.1:8787/v1")
DEXTER_MODEL_ID = os.environ.get("DEXTER_MODEL_ID", "dexter-1-0.8b")
ENV_FILE = Path(os.environ.get("DEXTER_ENV_FILE", str(Path.home() / "dexter-test/openai-gateway/.env")))
SHOT_DIR = Path(os.environ.get("DEXTER_MCP_SHOT_DIR", str(Path.home() / "dexter-test/browser-mcp/shots")))
MCP_HOST = os.environ.get("DEXTER_MCP_HOST", "0.0.0.0")
MCP_PORT = int(os.environ.get("DEXTER_MCP_PORT", "8000"))
TRUST_LOCALHOST = os.environ.get("DEXTER_MCP_TRUST_LOCALHOST", "true").lower() in ("1", "true", "yes")
ALLOWED_HOSTS = [
    h.strip()
    for h in os.environ.get(
        "DEXTER_MCP_ALLOWED_HOSTS", "127.0.0.1:*,localhost:*"
    ).split(",")
    if h.strip()
]
VIEW_W, VIEW_H = 1280, 800

SHOT_DIR.mkdir(parents=True, exist_ok=True)
_tab_lock = asyncio.Lock()
_active_target_id: str | None = None
_step_counter: int = 0


def load_api_keys() -> tuple[str, ...]:
    raw = os.environ.get("DEXTER_API_KEYS", "") or os.environ.get("DEXTER_API_KEY", "")
    if not raw and ENV_FILE.is_file():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            if line.startswith("DEXTER_API_KEYS="):
                raw = line.split("=", 1)[1].strip()
                break
    return tuple(k.strip() for k in raw.split(",") if k.strip())


def load_primary_api_key() -> str:
    keys = load_api_keys()
    if not keys:
        raise RuntimeError(f"Dexter API key not found in env or {ENV_FILE}")
    return keys[0]


async def get_page_ws_url() -> tuple[str, str]:
    """Select the persistent main page target from Chromium or Blood Browser CDP."""
    global _active_target_id
    async with httpx.AsyncClient(timeout=5.0) as client:
        r = await client.get(f"{CDP_HTTP}/json/list")
        r.raise_for_status()
        targets = r.json()

        pages = [
            t for t in targets
            if t.get("type") == "page"
            and t.get("webSocketDebuggerUrl")
            and not str(t.get("url", "")).startswith("chrome-extension://")
            and not str(t.get("url", "")).startswith("devtools://")
        ]
        # Fresh `blood-browser serve --cdp` starts with 0 page targets until PUT /json/new
        if not pages:
            try:
                rn = await client.put(f"{CDP_HTTP}/json/new")
                if rn.status_code == 200:
                    created = rn.json()
                    if created.get("webSocketDebuggerUrl"):
                        pages = [created]
            except Exception:
                pass

    if not pages:
        raise RuntimeError(
            f"No active browser page target found at {CDP_HTTP}. "
            "Check dexter-chromium.service or blood-browser serve --cdp."
        )

    if _active_target_id:
        for p in pages:
            if p.get("id") == _active_target_id:
                return p["id"], p["webSocketDebuggerUrl"]

    non_blank = [p for p in pages if p.get("url") not in ("", "about:blank")]
    chosen = non_blank[0] if non_blank else pages[0]
    _active_target_id = chosen["id"]
    return chosen["id"], chosen["webSocketDebuggerUrl"]


class CDPClient:
    def __init__(self, ws):
        self.ws = ws
        self.mid = 0

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.mid += 1
        cid = self.mid
        await self.ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(await self.ws.recv())
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} failed: {msg['error']}")
                return msg.get("result", {})

    async def enforce_viewport(self) -> None:
        await self.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": VIEW_W, "height": VIEW_H, "deviceScaleFactor": 1, "mobile": False},
        )

    async def screenshot(self, fmt: str = "jpeg") -> bytes:
        params = {"format": "jpeg", "quality": 92} if fmt == "jpeg" else {"format": "png"}
        res = await self.send("Page.captureScreenshot", params)
        return base64.b64decode(res["data"])

    async def read_state(self) -> dict[str, Any]:
        res = await self.send(
            "Runtime.evaluate",
            {
                "expression": """(() => ({
                    url: location.href,
                    title: document.title,
                    arena_state: window.__arenaState || null,
                    visible_text: (document.body && document.body.innerText || "").slice(0, 1500)
                }))()""",
                "returnByValue": True,
            },
        )
        return res.get("result", {}).get("value", {})


def annotate_click(raw_bytes: bytes, x: float, y: float, label: str, out_path: Path) -> None:
    im = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    draw = ImageDraw.Draw(im)
    px, py = int(round(x)), int(round(y))
    r = 18
    col = (255, 59, 48)
    draw.ellipse((px - r - 2, py - r - 2, px + r + 2, py + r + 2), outline=(255, 255, 255), width=4)
    draw.ellipse((px - r, py - r, px + r, py + r), outline=col, width=3)
    draw.line((px - r - 10, py, px + r + 10, py), fill=col, width=3)
    draw.line((px, py - r - 10, px, py + r + 10), fill=col, width=3)
    draw.ellipse((px - 4, py - 4, px + 4, py + 4), fill=col)
    lx = min(max(12, px - 140), VIEW_W - 500)
    ly = min(max(12, py + 26), VIEW_H - 40)
    bbox = draw.textbbox((lx, ly), label)
    draw.rectangle((bbox[0] - 6, bbox[1] - 4, bbox[2] + 6, bbox[3] + 4), fill=(15, 23, 42), outline=col, width=2)
    draw.text((lx, ly), label, fill=(255, 255, 255))
    im.save(out_path)


mcp = MCPServer(
    name="dexter_browser",
    title="Dexter-1 0.8B Persistent Visual Browser",
    instructions=(
        "Controls a persistent 1280x800 Chromium browser tab across turns using the local "
        "dual-GPU Dexter-1 0.8B vision-action API for clicking UI elements by visual English instruction. "
        "Always open a URL first with browser_open, then use browser_vclick with concise English "
        "descriptions of visible UI targets, browser_type for keyboard input, and browser_state to verify changes."
    ),
)


@mcp.custom_route("/health", methods=["GET"])
async def health_route(_request: Request) -> JSONResponse:
    cdp_ok = False
    page_url = None
    try:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=16 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            st = await cdp.read_state()
            page_url = st.get("url")
            cdp_ok = True
    except Exception as exc:
        page_url = f"error: {exc}"
    return JSONResponse({
        "status": "ok" if cdp_ok else "degraded",
        "cdp_connected": cdp_ok,
        "active_url": page_url,
        "dexter_api": DEXTER_BASE_URL,
        "auth_required_for_lan": True,
        "trust_localhost": TRUST_LOCALHOST,
        "steps_executed": _step_counter,
    })


@mcp.tool()
async def browser_open(url: str) -> str:
    """Open a URL in the persistent 1280x800 Chromium tab (shared across turns) and return page state."""
    global _step_counter
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            await cdp.enforce_viewport()
            await cdp.send("Page.navigate", {"url": url})
            await asyncio.sleep(0.9)
            png = await cdp.screenshot("png")
            _step_counter = 0
            for old in SHOT_DIR.glob("mcp_step*.png"):
                old.unlink()
            shot_path = SHOT_DIR / "mcp_step0_open.png"
            shot_path.write_bytes(png)
            st = await cdp.read_state()
            return json.dumps({"ok": True, "shot_path": str(shot_path), **st}, ensure_ascii=False)


@mcp.tool()
async def browser_vclick(instruction: str, double_click: bool = False) -> str:
    """Visually locate and click a UI element on the live browser tab using Dexter-1 0.8B (English instruction)."""
    global _step_counter
    api_key = load_primary_api_key()
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            await cdp.enforce_viewport()
            before_st = await cdp.read_state()
            if before_st.get("url") in ("", "about:blank", None):
                return json.dumps(
                    {"ok": False, "error": "Active tab is about:blank. Call browser_open(url) first."},
                    ensure_ascii=False,
                )

            jpg = await cdp.screenshot("jpeg")
            b64 = base64.b64encode(jpg).decode()

            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(
                    f"{DEXTER_BASE_URL}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": DEXTER_MODEL_ID,
                        "messages": [{
                            "role": "user",
                            "content": [
                                {"type": "text", "text": instruction},
                                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                            ],
                        }],
                    },
                )
                resp.raise_for_status()
                data = resp.json()

            pred = json.loads(data["choices"][0]["message"]["content"])
            x, y = float(pred["x"]), float(pred["y"])
            _step_counter += 1
            step = _step_counter

            before_path = SHOT_DIR / f"mcp_step{step}_before.png"
            annotate_click(
                jpg, x, y,
                f"MCP Step {step}: {instruction[:30]} -> ({int(round(x))},{int(round(y))}) [{pred['device']} {pred['latency_ms']}ms]",
                before_path,
            )

            clicks = 2 if (double_click or pred.get("action") == "double_click") else 1
            await cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
            await asyncio.sleep(0.05)
            for c in range(1, clicks + 1):
                await cdp.send("Input.dispatchMouseEvent", {
                    "type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": c
                })
                await asyncio.sleep(0.05)
                await cdp.send("Input.dispatchMouseEvent", {
                    "type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": c
                })
                if c < clicks:
                    await asyncio.sleep(0.06)
            await asyncio.sleep(0.45)

            after_png = await cdp.screenshot("png")
            after_path = SHOT_DIR / f"mcp_step{step}_after.png"
            after_path.write_bytes(after_png)
            after_st = await cdp.read_state()

            return json.dumps({
                "ok": True,
                "step": step,
                "instruction": instruction,
                "dexter": pred,
                "before_shot": str(before_path),
                "after_shot": str(after_path),
                "after_state": after_st,
            }, ensure_ascii=False)


@mcp.tool()
async def browser_type(text: str, press_enter: bool = False) -> str:
    """Type text into the currently focused input element in the persistent Chromium tab."""
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            await cdp.send("Input.insertText", {"text": text})
            if press_enter:
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
                await asyncio.sleep(0.4)
            st = await cdp.read_state()
            return json.dumps({"ok": True, "typed": text, "pressed_enter": press_enter, "state": st}, ensure_ascii=False)


@mcp.tool()
async def browser_scroll(direction: str = "down", pixels: int = 400) -> str:
    """Scroll the persistent Chromium page 'up' or 'down' by the specified pixels."""
    dy = abs(int(pixels)) if direction.lower() != "up" else -abs(int(pixels))
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            await cdp.send("Input.dispatchMouseEvent", {
                "type": "mouseWheel", "x": VIEW_W // 2, "y": VIEW_H // 2, "deltaX": 0, "deltaY": dy
            })
            await asyncio.sleep(0.3)
            st = await cdp.read_state()
            return json.dumps({"ok": True, "direction": direction, "deltaY": dy, "state": st}, ensure_ascii=False)


@mcp.tool()
async def browser_state() -> str:
    """Inspect the current URL, title, visible text, and DOM state of the persistent browser tab."""
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            st = await cdp.read_state()
            return json.dumps({"ok": True, **st}, ensure_ascii=False)


@mcp.tool()
async def browser_screenshot(tag: str = "snap") -> str:
    """Capture a 1280x800 PNG screenshot of the current persistent browser tab."""
    safe_tag = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in tag)[:40] or "snap"
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            await cdp.enforce_viewport()
            png = await cdp.screenshot("png")
            out_path = SHOT_DIR / f"snap_{int(time.time())}_{safe_tag}.png"
            out_path.write_bytes(png)
            st = await cdp.read_state()
            return json.dumps({"ok": True, "shot_path": str(out_path), "url": st.get("url"), "title": st.get("title")}, ensure_ascii=False)


@mcp.tool()
async def browser_click_xy(x: float, y: float, double_click: bool = False) -> str:
    """Click exact pixel coordinates (x, y) in the 1280x800 persistent Chromium tab (useful for unlabeled icons or manual takeover)."""
    global _step_counter
    px = max(0.0, min(float(VIEW_W), float(x)))
    py = max(0.0, min(float(VIEW_H), float(y)))
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            await cdp.enforce_viewport()
            before_png = await cdp.screenshot("png")
            _step_counter += 1
            step = _step_counter
            before_path = SHOT_DIR / f"mcp_step{step}_before.png"
            annotate_click(before_png, px, py, f"xy ({int(px)},{int(py)})", before_path)
            clicks = 2 if double_click else 1
            await cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": px, "y": py})
            for i in range(1, clicks + 1):
                await cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": px, "y": py, "button": "left", "clickCount": i})
                await cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": px, "y": py, "button": "left", "clickCount": i})
            await asyncio.sleep(0.8)
            after_png = await cdp.screenshot("png")
            after_path = SHOT_DIR / f"mcp_step{step}_after.png"
            after_path.write_bytes(after_png)
            after_st = await cdp.read_state()
            return json.dumps({
                "ok": True,
                "step": step,
                "coords": [px, py],
                "before_shot": str(before_path),
                "after_shot": str(after_path),
                "after_state": after_st,
            }, ensure_ascii=False)


@mcp.tool()
async def browser_upload(file_paths: list[str], selector: str = "input[type=file]") -> str:
    """Attach one or more local files under ~/dexter-test/uploads/ to a file input on the active page via CDP DOM.setFileInputFiles."""
    global _step_counter
    upload_root = (Path.home() / "dexter-test" / "uploads").resolve()
    resolved_files: list[str] = []
    for raw in file_paths:
        cand = Path(raw)
        if not cand.is_absolute():
            cand = upload_root / cand
        cand = cand.resolve()
        if not str(cand).startswith(str(upload_root) + "/") or not cand.is_file():
            return json.dumps({"ok": False, "error": f"File must exist under {upload_root}: {raw}"}, ensure_ascii=False)
        resolved_files.append(str(cand))
    if not resolved_files:
        return json.dumps({"ok": False, "error": "file_paths cannot be empty"}, ensure_ascii=False)

    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            await cdp.enforce_viewport()
            doc = await cdp.send("DOM.getDocument", {"depth": -1, "pierce": True})
            root_id = doc["root"]["nodeId"]
            q = await cdp.send("DOM.querySelector", {"nodeId": root_id, "selector": selector})
            node_id = q.get("nodeId", 0)
            if not node_id:
                return json.dumps({"ok": False, "error": f"No element matched selector: {selector}"}, ensure_ascii=False)
            await cdp.send("DOM.setFileInputFiles", {"nodeId": node_id, "files": resolved_files})
            await asyncio.sleep(1.5)
            _step_counter += 1
            after_png = await cdp.screenshot("png")
            after_path = SHOT_DIR / f"mcp_step{_step_counter}_upload.png"
            after_path.write_bytes(after_png)
            after_st = await cdp.read_state()
            return json.dumps({
                "ok": True,
                "files": resolved_files,
                "selector": selector,
                "after_shot": str(after_path),
                "after_state": after_st,
            }, ensure_ascii=False)


class BearerAuthMiddleware:
    """Require Authorization: Bearer <DEXTER_API_KEY> for all LAN clients; allow loopback for local dsh."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        path = scope.get("path", "")
        if path == "/health":
            return await self.app(scope, receive, send)

        client = scope.get("client")
        client_host = client[0] if client else ""
        if TRUST_LOCALHOST and client_host in ("127.0.0.1", "::1"):
            return await self.app(scope, receive, send)

        keys = load_api_keys()
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        auth = headers.get(b"authorization", b"").decode("latin-1").strip()
        if not auth.startswith("Bearer "):
            resp = JSONResponse(
                status_code=401,
                content={"error": {"message": "Missing Authorization: Bearer <DEXTER_API_KEY>", "code": "invalid_api_key"}},
            )
            return await resp(scope, receive, send)

        token = auth[7:].strip()
        if not keys or not any(hmac.compare_digest(token, k) for k in keys):
            resp = JSONResponse(
                status_code=401,
                content={"error": {"message": "Incorrect API key provided.", "code": "invalid_api_key"}},
            )
            return await resp(scope, receive, send)

        return await self.app(scope, receive, send)


if __name__ == "__main__":
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=ALLOWED_HOSTS,
    )
    inner_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=False,
        stateless_http=True,
        transport_security=security,
        host=MCP_HOST,
    )
    app = BearerAuthMiddleware(inner_app)
    uvicorn.run(app, host=MCP_HOST, port=MCP_PORT, log_level="info")
