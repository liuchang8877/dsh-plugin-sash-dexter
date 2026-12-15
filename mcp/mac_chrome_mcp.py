#!/usr/bin/env python3
"""
Local Mac Visible Chrome MCP Server (CDP 127.0.0.1:9223 -> Dexter-1 0.8B OpenAI Gateway)
Serves Streamable HTTP MCP on 127.0.0.1:8001/mcp (tunneled cleanly to isolated dsh).
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn
import websockets
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ImageContent, TextContent
from PIL import Image, ImageDraw
from starlette.responses import JSONResponse
from starlette.routing import Route

BASE_DIR = Path(__file__).resolve().parent.parent
SHOT_DIR = BASE_DIR / "local-shots"
UPLOAD_DIR = BASE_DIR / "uploads"
SHOT_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

CDP_HTTP = os.environ.get("MAC_CHROME_CDP", "http://127.0.0.1:9223")
NORM_W, NORM_H = 1280, 800
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = int(os.environ.get("LOCAL_MCP_PORT", "8001"))


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


ENV = load_env()
DEXTER_V1_URL = os.environ.get("DEXTER_V1_URL", ENV.get("DEXTER_V1_URL", "http://127.0.0.1:8787/v1")).rstrip("/")
DEXTER_API_KEY = os.environ.get("DEXTER_API_KEY", ENV.get("DEXTER_API_KEY", ""))

mcp = MCPServer("mac-chrome-dexter-mcp")
_tab_lock = asyncio.Lock()
_step_counter = 0


async def get_page_ws_url() -> tuple[str, str]:
    async with httpx.AsyncClient(timeout=5.0) as client:
        r = await client.get(f"{CDP_HTTP}/json/list")
        r.raise_for_status()
        targets = r.json()
    candidates = [
        t for t in targets
        if t.get("type") == "page"
        and t.get("webSocketDebuggerUrl")
        and not str(t.get("url", "")).startswith(("devtools://", "chrome-extension://", "chrome://"))
    ]
    if not candidates:
        candidates = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    if not candidates:
        raise RuntimeError(f"No Chrome page tab found at {CDP_HTTP}. Please start local Chrome with --remote-debugging-port=9223.")
    # Prefer creator.xiaohongshu.com or mp.weixin.qq.com if multiple tabs exist
    for pref in ("creator.xiaohongshu.com", "mp.weixin.qq.com", "xiaohongshu.com"):
        for t in candidates:
            if pref in str(t.get("url", "")):
                return str(t.get("url", "")), str(t["webSocketDebuggerUrl"])
    return str(candidates[0].get("url", "")), str(candidates[0]["webSocketDebuggerUrl"])


class CDPClient:
    def __init__(self, ws):
        self.ws = ws
        self._id = 0

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._id += 1
        req_id = self._id
        await self.ws.send(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        while True:
            raw = await self.ws.recv()
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result", {})

    async def get_viewport(self) -> tuple[float, float]:
        res = await self.send(
            "Runtime.evaluate",
            {"expression": "JSON.stringify({w: window.innerWidth || 1280, h: window.innerHeight || 800})", "returnByValue": True},
        )
        raw = res.get("result", {}).get("value") or "{}"
        data = json.loads(raw)
        return float(data.get("w") or 1280), float(data.get("h") or 800)

    async def screenshot_norm(self, fmt: str = "png", quality: int = 85) -> bytes:
        """Capture visible viewport and normalize cleanly to 1280x800 (Retina-safe)."""
        res = await self.send("Page.captureScreenshot", {"format": "png", "fromSurface": True})
        raw_png = base64.b64decode(res["data"])
        img = Image.open(io.BytesIO(raw_png)).convert("RGB")
        if img.size != (NORM_W, NORM_H):
            img = img.resize((NORM_W, NORM_H), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        if fmt == "jpeg":
            img.save(buf, format="JPEG", quality=quality)
        else:
            img.save(buf, format="PNG")
        return buf.getvalue()

    async def read_state(self) -> dict[str, Any]:
        js = r"""(() => {
            const txt = (document.body ? document.body.innerText : '').replace(/\s+\n/g, '\n').trim();
            const fileInputs = Array.from(document.querySelectorAll('input[type="file"]')).map((el, i) => ({
                idx: i,
                accept: el.getAttribute('accept') || '',
                cls: (el.className || '').toString().slice(0, 80),
                multiple: !!el.multiple
            }));
            return JSON.stringify({
                url: location.href,
                title: document.title || '',
                viewport: [window.innerWidth || 1280, window.innerHeight || 800],
                file_inputs: fileInputs.slice(0, 6),
                visible_text: txt.slice(0, 2600)
            });
        })()"""
        res = await self.send("Runtime.evaluate", {"expression": js, "returnByValue": True})
        raw = res.get("result", {}).get("value") or "{}"
        return json.loads(raw)


def annotate_click(norm_png: bytes, x: float, y: float, label: str, out_path: Path) -> None:
    img = Image.open(io.BytesIO(norm_png)).convert("RGB")
    draw = ImageDraw.Draw(img)
    r = 16
    draw.ellipse((x - r, y - r, x + r, y + r), outline=(239, 68, 68), width=3)
    draw.line((x - 24, y, x + 24, y), fill=(239, 68, 68), width=2)
    draw.line((x, y - 24, x, y + 24), fill=(239, 68, 68), width=2)
    tx, ty = min(NORM_W - 220, max(8, x + 20)), max(8, y - 20)
    draw.rectangle((tx - 4, ty - 2, tx + len(label) * 7 + 8, ty + 16), fill=(17, 24, 39))
    draw.text((tx, ty), label[:36], fill=(255, 255, 255))
    img.save(out_path, format="PNG")


async def call_dexter(jpeg_bytes: bytes, instruction: str) -> dict[str, Any]:
    if not DEXTER_API_KEY:
        raise RuntimeError("Missing DEXTER_API_KEY in local .env")
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    payload = {
        "model": "dexter-1-0.8b",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": instruction},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            }
        ],
        "temperature": 0.0,
    }
    t0 = time.perf_counter()
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.post(
            f"{DEXTER_V1_URL}/chat/completions",
            headers={"Authorization": f"Bearer {DEXTER_API_KEY}", "Content-Type": "application/json"},
            json=payload,
        )
        r.raise_for_status()
        data = r.json()
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    dex = data.get("dexter") or {}
    if "x" not in dex or "y" not in dex:
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        parsed = json.loads(content)
        dex = {**parsed, **dex}
    return {
        "x": float(dex["x"]),
        "y": float(dex["y"]),
        "device": dex.get("device", "0.81-dexter"),
        "latency_ms": float(dex.get("latency_ms") or elapsed_ms),
        "task_status_probs": dex.get("task_status_probs"),
    }


@mcp.tool()
async def browser_open(url: str) -> str:
    """Open a URL in the visible Mac Chrome window and return page state."""
    global _step_counter
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            await cdp.send("Page.bringToFront")
            await cdp.send("Page.navigate", {"url": url})
            await asyncio.sleep(2.2)
            png = await cdp.screenshot_norm("png")
            _step_counter += 1
            shot_path = SHOT_DIR / f"mac_step{_step_counter}_open.png"
            shot_path.write_bytes(png)
            st = await cdp.read_state()
            return json.dumps({"ok": True, "shot_path": str(shot_path), **st}, ensure_ascii=False)


@mcp.tool()
async def browser_vclick(instruction: str, double_click: bool = False) -> str:
    """Visually locate and click a UI element on the visible Mac Chrome tab using 0.81 dual-GPU Dexter-1 0.8B (English instruction)."""
    global _step_counter
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            await cdp.send("Page.bringToFront")
            vw, vh = await cdp.get_viewport()
            before_png = await cdp.screenshot_norm("png")
            before_jpg = await cdp.screenshot_norm("jpeg", quality=88)
            pred = await call_dexter(before_jpg, instruction)
            nx = max(0.0, min(float(NORM_W), pred["x"]))
            ny = max(0.0, min(float(NORM_H), pred["y"]))
            css_x = nx * (vw / NORM_W)
            css_y = ny * (vh / NORM_H)

            _step_counter += 1
            step = _step_counter
            before_path = SHOT_DIR / f"mac_step{step}_before.png"
            annotate_click(before_png, nx, ny, f"dexter ({int(nx)},{int(ny)})", before_path)

            clicks = 2 if double_click else 1
            await cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": css_x, "y": css_y})
            for i in range(1, clicks + 1):
                await cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": css_x, "y": css_y, "button": "left", "clickCount": i})
                await cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": css_x, "y": css_y, "button": "left", "clickCount": i})
            await asyncio.sleep(1.0)
            after_png = await cdp.screenshot_norm("png")
            after_path = SHOT_DIR / f"mac_step{step}_after.png"
            after_path.write_bytes(after_png)
            after_st = await cdp.read_state()
            return json.dumps({
                "ok": True,
                "step": step,
                "instruction": instruction,
                "dexter": pred,
                "css_coords": [round(css_x, 1), round(css_y, 1)],
                "before_shot": str(before_path),
                "after_shot": str(after_path),
                "after_state": after_st,
            }, ensure_ascii=False)


@mcp.tool()
async def browser_click_xy(x: float, y: float, double_click: bool = False) -> str:
    """Click exact normalized coordinates (x, y) in 1280x800 space on the visible Mac Chrome tab."""
    global _step_counter
    nx = max(0.0, min(float(NORM_W), float(x)))
    ny = max(0.0, min(float(NORM_H), float(y)))
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            await cdp.send("Page.bringToFront")
            vw, vh = await cdp.get_viewport()
            css_x = nx * (vw / NORM_W)
            css_y = ny * (vh / NORM_H)
            before_png = await cdp.screenshot_norm("png")
            _step_counter += 1
            step = _step_counter
            before_path = SHOT_DIR / f"mac_step{step}_before.png"
            annotate_click(before_png, nx, ny, f"xy ({int(nx)},{int(ny)})", before_path)
            clicks = 2 if double_click else 1
            await cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": css_x, "y": css_y})
            for i in range(1, clicks + 1):
                await cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": css_x, "y": css_y, "button": "left", "clickCount": i})
                await cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": css_x, "y": css_y, "button": "left", "clickCount": i})
            await asyncio.sleep(0.9)
            after_png = await cdp.screenshot_norm("png")
            after_path = SHOT_DIR / f"mac_step{step}_after.png"
            after_path.write_bytes(after_png)
            after_st = await cdp.read_state()
            return json.dumps({
                "ok": True,
                "step": step,
                "coords": [nx, ny],
                "css_coords": [round(css_x, 1), round(css_y, 1)],
                "before_shot": str(before_path),
                "after_shot": str(after_path),
                "after_state": after_st,
            }, ensure_ascii=False)


@mcp.tool()
async def browser_type(text: str, press_enter: bool = False) -> str:
    """Type Unicode/Chinese text into the currently focused input or contenteditable element."""
    global _step_counter
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            await cdp.send("Input.insertText", {"text": text})
            if press_enter:
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
            await asyncio.sleep(0.5)
            _step_counter += 1
            after_png = await cdp.screenshot_norm("png")
            after_path = SHOT_DIR / f"mac_step{_step_counter}_type.png"
            after_path.write_bytes(after_png)
            st = await cdp.read_state()
            return json.dumps({"ok": True, "typed": text, "after_shot": str(after_path), "after_state": st}, ensure_ascii=False)


@mcp.tool()
async def browser_key(key: str) -> str:
    """Send a special key (Enter, Backspace, Escape, Tab, or SelectAllDelete) to the active element."""
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            if key == "SelectAllDelete":
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "code": "KeyA", "modifiers": 4, "windowsVirtualKeyCode": 65})
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA", "modifiers": 4, "windowsVirtualKeyCode": 65})
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            else:
                vk = {"Enter": 13, "Backspace": 8, "Escape": 27, "Tab": 9}.get(key, 0)
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": key, "code": key, "windowsVirtualKeyCode": vk})
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "code": key, "windowsVirtualKeyCode": vk})
            await asyncio.sleep(0.3)
            st = await cdp.read_state()
            return json.dumps({"ok": True, "key": key, "after_state": st}, ensure_ascii=False)


@mcp.tool()
async def browser_scroll(direction: str = "down", pixels: int = 400) -> str:
    """Scroll the visible Mac Chrome page 'up' or 'down' by pixels."""
    global _step_counter
    dy = abs(int(pixels)) if direction.lower() != "up" else -abs(int(pixels))
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            vw, vh = await cdp.get_viewport()
            await cdp.send("Input.dispatchMouseEvent", {
                "type": "mouseWheel", "x": vw / 2, "y": vh / 2, "deltaX": 0, "deltaY": dy
            })
            await asyncio.sleep(0.5)
            _step_counter += 1
            after_png = await cdp.screenshot_norm("png")
            after_path = SHOT_DIR / f"mac_step{_step_counter}_scroll.png"
            after_path.write_bytes(after_png)
            st = await cdp.read_state()
            return json.dumps({"ok": True, "direction": direction, "deltaY": dy, "after_shot": str(after_path), "after_state": st}, ensure_ascii=False)


@mcp.tool()
async def browser_upload(file_paths: list[str], selector: str = "input[type=file]") -> str:
    """Attach one or more local files from uploads/ to a page <input type=file> via CDP DOM.setFileInputFiles."""
    global _step_counter
    root = UPLOAD_DIR.resolve()
    resolved: list[str] = []
    for raw in file_paths:
        cand = Path(raw)
        if not cand.is_absolute():
            cand = root / cand
        cand = cand.resolve()
        if not str(cand).startswith(str(root) + "/") or not cand.is_file():
            avail = [p.name for p in root.glob("*") if p.is_file()]
            return json.dumps({"ok": False, "error": f"File not in uploads/: {raw}. Available: {avail}"}, ensure_ascii=False)
        resolved.append(str(cand))
    if not resolved:
        return json.dumps({"ok": False, "error": "file_paths cannot be empty"}, ensure_ascii=False)

    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            doc = await cdp.send("DOM.getDocument", {"depth": -1, "pierce": True})
            root_id = doc["root"]["nodeId"]
            q = await cdp.send("DOM.querySelector", {"nodeId": root_id, "selector": selector})
            node_id = q.get("nodeId", 0)
            if not node_id:
                return json.dumps({"ok": False, "error": f"No element matched selector: {selector}"}, ensure_ascii=False)
            await cdp.send("DOM.setFileInputFiles", {"nodeId": node_id, "files": resolved})
            await asyncio.sleep(2.5)
            _step_counter += 1
            after_png = await cdp.screenshot_norm("png")
            after_path = SHOT_DIR / f"mac_step{_step_counter}_upload.png"
            after_path.write_bytes(after_png)
            after_st = await cdp.read_state()
            return json.dumps({"ok": True, "files": resolved, "selector": selector, "after_shot": str(after_path), "after_state": after_st}, ensure_ascii=False)


@mcp.tool()
async def browser_state() -> str:
    """Inspect current URL, title, file inputs, and visible text of the Mac Chrome tab."""
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            st = await cdp.read_state()
            return json.dumps({"ok": True, **st}, ensure_ascii=False)


@mcp.tool()
async def browser_screenshot(tag: str = "snap", include_image: bool = True):
    """Capture a 1280x800 screenshot of the visible Mac Chrome tab (returns inline JPEG image for visual inspection)."""
    safe_tag = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in tag)[:40] or "snap"
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            png = await cdp.screenshot_norm("png")
            jpg = await cdp.screenshot_norm("jpeg", quality=82)
            out_path = SHOT_DIR / f"mac_{int(time.time())}_{safe_tag}.png"
            out_path.write_bytes(png)
            st = await cdp.read_state()
            meta = json.dumps({"ok": True, "shot_path": str(out_path), "url": st.get("url"), "title": st.get("title")}, ensure_ascii=False)
            if not include_image:
                return meta
            return [
                TextContent(type="text", text=meta),
                ImageContent(type="image", data=base64.b64encode(jpg).decode("ascii"), mimeType="image/jpeg"),
            ]


async def health_route(_request):
    cdp_ok = False
    active_url = ""
    try:
        active_url, _ = await get_page_ws_url()
        cdp_ok = True
    except Exception as e:
        active_url = f"err: {e}"
    return JSONResponse({
        "status": "ok" if cdp_ok else "waiting_for_chrome",
        "mode": "mac-visible-chrome",
        "cdp_connected": cdp_ok,
        "active_url": active_url,
        "dexter_api": DEXTER_V1_URL,
        "uploads": [p.name for p in UPLOAD_DIR.glob("*") if p.is_file()],
    })


if __name__ == "__main__":
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:8001", "localhost:8001"],
    )
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=False,
        stateless_http=True,
        transport_security=security,
        host=LISTEN_HOST,
    )
    app.routes.append(Route("/health", health_route, methods=["GET"]))
    uvicorn.run(app, host=LISTEN_HOST, port=LISTEN_PORT, log_level="warning")
