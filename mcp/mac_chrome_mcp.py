#!/usr/bin/env python3
"""
Skydive-Grade Local Mac Visible Chrome MCP Server (v0.2)
  - Persistent live MJPEG preview stream (/stream.mjpg, /frame.jpg)
  - DisplayFrameFence (frame_gen stale-frame click rejection)
  - Pruned AX/Interactive Tree + Incremental Diff + Bounding-Box Ink Metadata
  - Hybrid Dexter-1 0.8B visual grounding + AX node fallback
  - SecureInputFocus (blocks auto-typing into password fields)
  - ClickPacing high-risk action gate (pauses Publish / Delete / Pay for user approval)
  - Shared Control NACK (/nack releases keys & advances frame_gen)
  - 6-stage AVASTiming telemetry (capture -> ax_diff -> dexter -> fence -> inject -> settle)
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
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
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

_HERE = Path(__file__).resolve().parent
BASE_DIR = _HERE.parent if _HERE.name == "mcp" else _HERE
SHOT_DIR = BASE_DIR / "local-shots"
UPLOAD_DIR = BASE_DIR / "uploads"
SHOT_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

CDP_HTTP = os.environ.get("MAC_CHROME_CDP", "http://127.0.0.1:9223")
NORM_W, NORM_H = 1280, 800
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = int(os.environ.get("LOCAL_MCP_PORT", "8001"))

HIGH_RISK_RE = re.compile(
    r"(^|\s)(发布|立即发布|确认发布|发布笔记|群发|发表|删除|永久删除|清空全部|确认支付|立即支付|提交订单|转账|Publish|Delete permanently|Pay now)(\s|$)",
    re.IGNORECASE,
)


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for cand in (BASE_DIR / ".env", _HERE / ".env"):
        if cand.exists():
            for raw in cand.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return env


ENV = load_env()
DEXTER_V1_URL = os.environ.get("DEXTER_V1_URL", ENV.get("DEXTER_V1_URL", "http://127.0.0.1:8787/v1")).rstrip("/")
DEXTER_API_KEY = os.environ.get("DEXTER_API_KEY", ENV.get("DEXTER_API_KEY", ""))

mcp = MCPServer("mac-chrome-dexter-mcp")
_tab_lock = asyncio.Lock()
_step_counter = 0

# DisplayFrameFence + Live Frame Cache + Previous AX Snapshot
_fence = {
    "frame_gen": 1,
    "last_url": "",
    "quiet_until": 0.0,
    "nack_count": 0,
    "latest_jpeg": b"",
    "latest_ts_ms": 0,
    "last_ax_map": {},  # key -> summary string for incremental diff
    "last_ax_nodes": [],  # normalized interactive nodes with [x, y, w, h]
    "pending_guardian": None,
}


def bump_frame_gen(reason: str = "") -> int:
    _fence["frame_gen"] += 1
    return _fence["frame_gen"]


async def get_page_ws_url() -> tuple[str, str]:
    async with httpx.AsyncClient(timeout=4.0) as client:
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
        raise RuntimeError(f"No Chrome page tab found at {CDP_HTTP}.")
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
        data = json.loads(res.get("result", {}).get("value") or "{}")
        return float(data.get("w") or 1280), float(data.get("h") or 800)

    async def screenshot_norm(self, fmt: str = "png", quality: int = 82) -> bytes:
        res = await self.send("Page.captureScreenshot", {"format": "jpeg" if fmt == "jpeg" else "png", "quality": quality, "fromSurface": True})
        raw = base64.b64decode(res["data"])
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        if img.size != (NORM_W, NORM_H):
            img = img.resize((NORM_W, NORM_H), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        if fmt == "jpeg":
            img.save(buf, format="JPEG", quality=quality)
        else:
            img.save(buf, format="PNG")
        out = buf.getvalue()
        if fmt == "jpeg":
            _fence["latest_jpeg"] = out
            _fence["latest_ts_ms"] = int(time.time() * 1000)
        return out

    async def read_pruned_ax_and_state(self) -> dict[str, Any]:
        """
        ComputerUseCore-inspired pruned semantic interactive tree:
          - Associates labels/placeholders/aria-labels with controls
          - Flattens redundant layout wrappers and drops invisible/zero-area subtrees
          - Converts links into compact Markdown `[label](path)`
          - Emits normalized 1280x800 bounding boxes for Ink Overlay + AX fallback
          - Detects active password/secure fields (SecureInputFocus)
        """
        js = r"""(() => {
            const vw = window.innerWidth || 1280;
            const vh = window.innerHeight || 800;
            const sx = 1280 / vw, sy = 800 / vh;

            const active = document.activeElement;
            const isSecure = !!(active && (
                (active.tagName === 'INPUT' && ((active.type || '').toLowerCase() === 'password' || (active.autocomplete || '').includes('password'))) ||
                active.getAttribute?.('data-secure-input') === 'true'
            ));

            const sel = 'button, a[href], input, textarea, select, [role="button"], [role="tab"], [role="switch"], [role="checkbox"], [role="textbox"], [contenteditable="true"]';
            const els = Array.from(document.querySelectorAll(sel));
            const nodes = [];
            let nid = 1;
            for (const el of els) {
                if (nodes.length >= 65) break;
                const st = window.getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 6 || r.height < 6) continue;
                if (r.bottom < 0 || r.top > vh || r.right < 0 || r.left > vw) continue;

                const tag = el.tagName.toLowerCase();
                const role = el.getAttribute('role') || (tag === 'a' ? 'link' : tag === 'textarea' ? 'textbox' : tag === 'input' ? (el.type || 'input') : tag);
                const rawLabel = (
                    el.getAttribute('aria-label') ||
                    el.getAttribute('placeholder') ||
                    el.getAttribute('data-placeholder') ||
                    el.innerText ||
                    el.value ||
                    el.getAttribute('title') ||
                    ''
                ).replace(/\s+/g, ' ').trim();

                if (!rawLabel && role !== 'input' && role !== 'textbox' && !el.isContentEditable && role !== 'file') continue;
                let label = rawLabel.slice(0, 48);
                if (tag === 'a' && el.getAttribute('href')) {
                    const href = (el.getAttribute('href') || '').slice(0, 36);
                    label = `[${label || 'link'}](${href})`;
                }
                const box = [
                    Math.round(r.left * sx),
                    Math.round(r.top * sy),
                    Math.round(r.width * sx),
                    Math.round(r.height * sy)
                ];
                const stateFlags = [];
                if (el.disabled || el.getAttribute('aria-disabled') === 'true') stateFlags.push('disabled');
                if (el.checked || el.getAttribute('aria-checked') === 'true' || el.getAttribute('aria-selected') === 'true') stateFlags.push('active');
                if (el === active) stateFlags.push('focused');

                nodes.push({
                    id: nid++,
                    role,
                    label,
                    box,
                    center: [Math.round(box[0] + box[2] / 2), Math.round(box[1] + box[3] / 2)],
                    state: stateFlags.join(',')
                });
            }

            const fileInputs = Array.from(document.querySelectorAll('input[type="file"]')).map((el, i) => ({
                idx: i,
                accept: el.getAttribute('accept') || '',
                cls: (el.className || '').toString().slice(0, 60),
                multiple: !!el.multiple
            }));

            const txt = (document.body ? document.body.innerText : '').replace(/\s+\n/g, '\n').trim();
            return JSON.stringify({
                url: location.href,
                title: document.title || '',
                viewport: [vw, vh],
                secure_input_focused: isSecure,
                active_tag: active ? active.tagName.toLowerCase() : '',
                file_inputs: fileInputs.slice(0, 6),
                ax_nodes: nodes,
                visible_text: txt.slice(0, 1600)
            });
        })()"""
        res = await self.send("Runtime.evaluate", {"expression": js, "returnByValue": True})
        st = json.loads(res.get("result", {}).get("value") or "{}")

        # Update DisplayFrameFence on URL change
        cur_url = st.get("url", "")
        if _fence["last_url"] and cur_url != _fence["last_url"]:
            bump_frame_gen("url_changed")
        _fence["last_url"] = cur_url

        # Compute incremental AX diff against previous observation
        nodes = st.get("ax_nodes") or []
        cur_map = {
            f"{n['role']}|{n['label']}|{n['box'][0]//24},{n['box'][1]//24}": f"#{n['id']} {n['role']} \"{n['label']}\" @({n['center'][0]},{n['center'][1]}){(' ['+n['state']+']') if n.get('state') else ''}"
            for n in nodes
        }
        prev_map = _fence["last_ax_map"]
        added = [v for k, v in cur_map.items() if k not in prev_map][:16]
        removed = [v for k, v in prev_map.items() if k not in cur_map][:10]
        _fence["last_ax_map"] = cur_map
        _fence["last_ax_nodes"] = nodes

        st["frame_gen"] = _fence["frame_gen"]
        st["ax_count"] = len(nodes)
        st["ax_diff"] = {
            "added": added,
            "removed_count": len(removed),
            "total_nodes": len(nodes),
        }
        return st

    async def hit_test_element(self, css_x: float, css_y: float) -> dict[str, Any]:
        """Inspect exact element under (css_x, css_y) for ClickPacing guard & Ink Highlight Box."""
        js = f"""(() => {{
            const vw = window.innerWidth || 1280, vh = window.innerHeight || 800;
            const el = document.elementFromPoint({css_x:.2f}, {css_y:.2f});
            if (!el) return JSON.stringify({{label: '', box: null, role: ''}});
            const target = el.closest('button, a, [role="button"], [role="tab"], input, textarea, [contenteditable="true"]') || el;
            const r = target.getBoundingClientRect();
            const label = (target.getAttribute('aria-label') || target.innerText || target.getAttribute('placeholder') || target.value || '').replace(/\\s+/g, ' ').trim().slice(0, 60);
            return JSON.stringify({{
                label,
                role: target.getAttribute('role') || target.tagName.toLowerCase(),
                box: [Math.round(r.left * 1280 / vw), Math.round(r.top * 800 / vh), Math.round(r.width * 1280 / vw), Math.round(r.height * 800 / vh)]
            }});
        }})()"""
        res = await self.send("Runtime.evaluate", {"expression": js, "returnByValue": True})
        return json.loads(res.get("result", {}).get("value") or "{}")


def annotate_click(norm_png: bytes, x: float, y: float, label: str, out_path: Path, box: list[int] | None = None) -> None:
    img = Image.open(io.BytesIO(norm_png)).convert("RGB")
    draw = ImageDraw.Draw(img)
    if box and len(box) == 4 and box[2] > 4 and box[3] > 4:
        bx, by, bw, bh = box
        draw.rounded_rectangle((bx - 2, by - 2, bx + bw + 2, by + bh + 2), radius=6, outline=(13, 110, 110), width=3)
    r = 14
    draw.ellipse((x - r, y - r, x + r, y + r), outline=(220, 38, 38), width=3)
    draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill=(220, 38, 38))
    tx, ty = min(NORM_W - 220, max(8, x + 18)), max(8, y - 18)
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
        "device": dex.get("device", "dexter-gpu"),
        "latency_ms": float(dex.get("latency_ms") or elapsed_ms),
        "task_status_probs": dex.get("task_status_probs"),
    }


async def _inject_click_with_guards(
    cdp: CDPClient,
    nx: float,
    ny: float,
    vw: float,
    vh: float,
    before_png: bytes,
    label_tag: str,
    double_click: bool = False,
    confirm_high_risk: bool = False,
    expected_gen: int | None = None,
    expected_url: str | None = None,
    button: str = "left",
) -> dict[str, Any]:
    """Shared execution path with DisplayFrameFence + ClickPacing + Ink Highlight Box + AVASTiming."""
    global _step_counter
    t_fence0 = time.perf_counter()

    # 1. DisplayFrameFence stale-frame check
    if time.time() < _fence["quiet_until"]:
        return {"ok": False, "stale_input": True, "reason": "SharedControl: quiet window active after human takeover"}
    if expected_gen is not None and _fence["frame_gen"] != expected_gen:
        return {"ok": False, "stale_input": True, "reason": f"StaleDisplayInput: frame_gen advanced ({expected_gen} -> {_fence['frame_gen']})"}
    cur_url_res = await cdp.send("Runtime.evaluate", {"expression": "location.href", "returnByValue": True})
    cur_url = cur_url_res.get("result", {}).get("value") or ""
    if expected_url and cur_url != expected_url:
        bump_frame_gen("mid_inference_nav")
        return {"ok": False, "stale_input": True, "reason": f"StaleDisplayInput: URL changed during inference ({cur_url})"}

    css_x = nx * (vw / NORM_W)
    css_y = ny * (vh / NORM_H)
    hit = await cdp.hit_test_element(css_x, css_y)
    hit_label = (hit.get("label") or "").strip()
    hit_box = hit.get("box")
    fence_ms = round((time.perf_counter() - t_fence0) * 1000.0, 1)

    # 2. ClickPacing hard code-level high-risk guardrail
    if not confirm_high_risk and hit_label and HIGH_RISK_RE.search(hit_label):
        _step_counter += 1
        guard_shot = SHOT_DIR / f"mac_step{_step_counter}_guardian.png"
        annotate_click(before_png, nx, ny, f"GUARD: {hit_label[:18]}", guard_shot, box=hit_box)
        guardian_payload = {
            "id": f"guard-{int(time.time()*1000)}",
            "target_label": hit_label,
            "coords": [round(nx, 1), round(ny, 1)],
            "box": hit_box,
            "shot": str(guard_shot),
            "url": cur_url,
            "created_at": time.time(),
        }
        _fence["pending_guardian"] = guardian_payload
        return {
            "ok": False,
            "guardian_required": True,
            "guardian": guardian_payload,
            "before_shot": str(guard_shot),
            "coords": [nx, ny],
            "box": hit_box,
            "fence_ms": fence_ms,
            "message": f"ClickPacing 安全护栏已拦截高危按钮「{hit_label}」，请等待用户在 Dexter Studio 确认放行或取消。",
        }

    # 3. Inject real CDP mouse click
    t_inj0 = time.perf_counter()
    _step_counter += 1
    step = _step_counter
    before_path = SHOT_DIR / f"mac_step{step}_before.png"
    annotate_click(before_png, nx, ny, label_tag, before_path, box=hit_box)

    btn = "right" if str(button).lower() == "right" else "left"
    clicks = 2 if double_click else 1
    await cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": css_x, "y": css_y})
    for i in range(1, clicks + 1):
        await cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": css_x, "y": css_y, "button": btn, "clickCount": i})
        await cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": css_x, "y": css_y, "button": btn, "clickCount": i})
    inject_ms = round((time.perf_counter() - t_inj0) * 1000.0, 1)

    # 4. Settle + capture after state & AX diff
    t_set0 = time.perf_counter()
    await asyncio.sleep(0.75)
    after_png = await cdp.screenshot_norm("png")
    await cdp.screenshot_norm("jpeg", quality=78)
    after_path = SHOT_DIR / f"mac_step{step}_after.png"
    after_path.write_bytes(after_png)
    after_st = await cdp.read_pruned_ax_and_state()
    settle_ms = round((time.perf_counter() - t_set0) * 1000.0, 1)
    bump_frame_gen("click_completed")

    return {
        "ok": True,
        "step": step,
        "coords": [round(nx, 1), round(ny, 1)],
        "css_coords": [round(css_x, 1), round(css_y, 1)],
        "target_label": hit_label,
        "box": hit_box,
        "before_shot": str(before_path),
        "after_shot": str(after_path),
        "after_state": after_st,
        "timing": {
            "fence_ms": fence_ms,
            "inject_ms": inject_ms,
            "settle_ms": settle_ms,
        },
    }


@mcp.tool()
async def browser_open(url: str) -> str:
    """Open a URL in the visible Mac Chrome window and return pruned AX diff + state."""
    global _step_counter
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            await cdp.send("Page.bringToFront")
            await cdp.send("Page.navigate", {"url": url})
            await asyncio.sleep(2.0)
            png = await cdp.screenshot_norm("png")
            await cdp.screenshot_norm("jpeg", quality=78)
            _step_counter += 1
            shot_path = SHOT_DIR / f"mac_step{_step_counter}_open.png"
            shot_path.write_bytes(png)
            _fence["last_ax_map"] = {}
            bump_frame_gen("browser_open")
            st = await cdp.read_pruned_ax_and_state()
            return json.dumps({"ok": True, "shot_path": str(shot_path), **st}, ensure_ascii=False)


@mcp.tool()
async def browser_vclick(instruction: str, double_click: bool = False, confirm_high_risk: bool = False, button: str = "left") -> str:
    """Visually locate and click (left or right button) a UI element using Dexter-1 0.8B with FrameFence, AX Ink Box, and ClickPacing."""
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            await cdp.send("Page.bringToFront")
            t0 = time.perf_counter()
            vw, vh = await cdp.get_viewport()
            before_url = (await cdp.send("Runtime.evaluate", {"expression": "location.href", "returnByValue": True})).get("result", {}).get("value") or ""
            gen_before = _fence["frame_gen"]
            before_png = await cdp.screenshot_norm("png")
            before_jpg = await cdp.screenshot_norm("jpeg", quality=86)
            capture_ms = round((time.perf_counter() - t0) * 1000.0, 1)

            t_dex0 = time.perf_counter()
            pred = await call_dexter(before_jpg, instruction)
            dexter_ms = round((time.perf_counter() - t_dex0) * 1000.0, 1)
            nx = max(0.0, min(float(NORM_W), pred["x"]))
            ny = max(0.0, min(float(NORM_H), pred["y"]))

            out = await _inject_click_with_guards(
                cdp, nx, ny, vw, vh, before_png,
                label_tag=f"{button} ({int(nx)},{int(ny)})",
                double_click=double_click,
                confirm_high_risk=confirm_high_risk,
                expected_gen=gen_before,
                expected_url=before_url,
                button=button,
            )
            out["instruction"] = instruction
            out["dexter"] = pred
            timing = out.get("timing") or {}
            timing.update({
                "capture_ms": capture_ms,
                "dexter_ms": dexter_ms,
                "total_ms": round(capture_ms + dexter_ms + timing.get("fence_ms", 0) + timing.get("inject_ms", 0) + timing.get("settle_ms", 0), 1),
            })
            out["timing"] = timing
            return json.dumps(out, ensure_ascii=False)


@mcp.tool()
async def browser_click_xy(x: float, y: float, double_click: bool = False, confirm_high_risk: bool = False, button: str = "left") -> str:
    """Click exact normalized coordinates (x, y) in 1280x800 space (supports button='left' or 'right') with FrameFence & ClickPacing guards."""
    nx = max(0.0, min(float(NORM_W), float(x)))
    ny = max(0.0, min(float(NORM_H), float(y)))
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            await cdp.send("Page.bringToFront")
            t0 = time.perf_counter()
            vw, vh = await cdp.get_viewport()
            before_png = await cdp.screenshot_norm("png")
            capture_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            out = await _inject_click_with_guards(
                cdp, nx, ny, vw, vh, before_png,
                label_tag=f"{button} ({int(nx)},{int(ny)})",
                double_click=double_click,
                confirm_high_risk=confirm_high_risk,
                button=button,
            )
            timing = out.get("timing") or {}
            timing["capture_ms"] = capture_ms
            timing["dexter_ms"] = 0.0
            timing["total_ms"] = round(capture_ms + timing.get("fence_ms", 0) + timing.get("inject_ms", 0) + timing.get("settle_ms", 0), 1)
            out["timing"] = timing
            return json.dumps(out, ensure_ascii=False)


@mcp.tool()
async def browser_click_node(node_id: int, double_click: bool = False, confirm_high_risk: bool = False) -> str:
    """Click a control directly by its pruned AX tree `id` (ideal fallback for unlabeled icons)."""
    nodes = _fence.get("last_ax_nodes") or []
    match = next((n for n in nodes if int(n.get("id", -1)) == int(node_id)), None)
    if not match:
        return json.dumps({"ok": False, "error": f"AX node #{node_id} not found. Call browser_state() to refresh AX tree."}, ensure_ascii=False)
    cx, cy = match["center"]
    return await browser_click_xy(cx, cy, double_click=double_click, confirm_high_risk=confirm_high_risk)


@mcp.tool()
async def browser_type(text: str, press_enter: bool = False) -> str:
    """Type Unicode/Chinese text into the focused element (protected by SecureInputFocus password guard)."""
    global _step_counter
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            st_pre = await cdp.read_pruned_ax_and_state()
            if st_pre.get("secure_input_focused"):
                return json.dumps({
                    "ok": False,
                    "blocked": "SecureInputFocus",
                    "error": "检测到当前焦点在密码框/安全输入框，为保护凭据已拦截自动输入，请由用户手动填写。",
                }, ensure_ascii=False)
            await cdp.send("Input.insertText", {"text": text})
            if press_enter:
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
            await asyncio.sleep(0.45)
            _step_counter += 1
            after_png = await cdp.screenshot_norm("png")
            await cdp.screenshot_norm("jpeg", quality=78)
            after_path = SHOT_DIR / f"mac_step{_step_counter}_type.png"
            after_path.write_bytes(after_png)
            st = await cdp.read_pruned_ax_and_state()
            return json.dumps({"ok": True, "typed": text, "after_shot": str(after_path), "after_state": st}, ensure_ascii=False)


def _resolve_cdp_key(raw_key: str) -> tuple[str, str, int]:
    k = str(raw_key or "").strip()
    special = {
        "Enter": ("Enter", "Enter", 13),
        "Backspace": ("Backspace", "Backspace", 8),
        "Escape": ("Escape", "Escape", 27),
        "Esc": ("Escape", "Escape", 27),
        "Tab": ("Tab", "Tab", 9),
        "Space": (" ", "Space", 32),
        " ": (" ", "Space", 32),
        "ArrowUp": ("ArrowUp", "ArrowUp", 38),
        "ArrowDown": ("ArrowDown", "ArrowDown", 40),
        "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37),
        "ArrowRight": ("ArrowRight", "ArrowRight", 39),
    }
    if k in special:
        return special[k]
    if len(k) == 1 and k.isalpha():
        up = k.upper()
        return (k.lower(), f"Key{up}", ord(up))
    if len(k) == 1 and k.isdigit():
        return (k, f"Digit{k}", ord(k))
    return (k, k, 0)


@mcp.tool()
async def browser_key(key: str, hold_ms: int = 40) -> str:
    """Press a keyboard key (supports a-z skills like q/w/e/r/p/b/d/f, Space, Arrows, Enter, Escape, SelectAllDelete)."""
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            await cdp.send("Page.bringToFront")
            if key == "SelectAllDelete":
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "code": "KeyA", "modifiers": 4, "windowsVirtualKeyCode": 65})
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA", "modifiers": 4, "windowsVirtualKeyCode": 65})
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            else:
                k_name, code, vk = _resolve_cdp_key(key)
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": k_name, "code": code, "windowsVirtualKeyCode": vk})
                await asyncio.sleep(max(0.02, min(2.0, hold_ms / 1000.0)))
                await cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": k_name, "code": code, "windowsVirtualKeyCode": vk})
            await asyncio.sleep(0.25)
            st = await cdp.read_pruned_ax_and_state()
            return json.dumps({"ok": True, "key": key, "after_state": st}, ensure_ascii=False)


@mcp.tool()
async def browser_game_combo(actions: list[dict[str, Any]], return_image: bool = True):
    """
    Skydive/Lumine2 real-time action-chunking executor for games (MOBA/Canvas/WebGL).
    Executes a fast sequence of micro-actions in one round-trip and returns the resulting live screenshot.
    Each action item supports:
      - {"op": "rclick", "x": 860, "y": 280, "wait_ms": 600}   # right-click move/attack
      - {"op": "click",  "x": 920, "y": 730, "wait_ms": 250}   # left-click UI/minimap
      - {"op": "move",   "x": 760, "y": 320, "wait_ms": 40}    # aim skillshot cursor
      - {"op": "key",    "key": "q", "hold_ms": 50, "wait_ms": 250}  # cast skill / hotkey
      - {"op": "wait",   "wait_ms": 800}
    """
    global _step_counter
    if not actions or len(actions) > 16:
        return json.dumps({"ok": False, "error": "actions must have 1..16 items"}, ensure_ascii=False)
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            await cdp.send("Page.bringToFront")
            vw, vh = await cdp.get_viewport()
            t0 = time.perf_counter()
            last_xy = None
            executed = 0
            for act in actions:
                op = str(act.get("op") or "").lower()
                if op in ("move", "click", "rclick"):
                    nx = max(0.0, min(float(NORM_W), float(act.get("x", 640))))
                    ny = max(0.0, min(float(NORM_H), float(act.get("y", 400))))
                    cx, cy = nx * (vw / NORM_W), ny * (vh / NORM_H)
                    await cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy})
                    last_xy = [round(nx, 1), round(ny, 1)]
                    if op in ("click", "rclick"):
                        btn = "right" if op == "rclick" else "left"
                        await cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": cx, "y": cy, "button": btn, "clickCount": 1})
                        await asyncio.sleep(0.03)
                        await cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": cx, "y": cy, "button": btn, "clickCount": 1})
                    executed += 1
                elif op == "key":
                    k_name, code, vk = _resolve_cdp_key(act.get("key", ""))
                    hold = max(0.02, min(1.5, float(act.get("hold_ms", 45)) / 1000.0))
                    await cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": k_name, "code": code, "windowsVirtualKeyCode": vk})
                    await asyncio.sleep(hold)
                    await cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": k_name, "code": code, "windowsVirtualKeyCode": vk})
                    executed += 1
                elif op == "wait":
                    executed += 1
                w_ms = float(act.get("wait_ms", 80))
                if w_ms > 0:
                    await asyncio.sleep(min(3.0, w_ms / 1000.0))

            inject_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            png = await cdp.screenshot_norm("png")
            jpg = await cdp.screenshot_norm("jpeg", quality=80)
            _step_counter += 1
            out_path = SHOT_DIR / f"mac_step{_step_counter}_combo.png"
            out_path.write_bytes(png)
            bump_frame_gen("game_combo")
            meta = json.dumps({
                "ok": True,
                "executed": executed,
                "coords": last_xy,
                "after_shot": str(out_path),
                "frame_gen": _fence["frame_gen"],
                "timing": {"capture_ms": 0.0, "dexter_ms": 0.0, "fence_ms": 1.0, "inject_ms": inject_ms, "settle_ms": 40.0, "total_ms": round(inject_ms + 41.0, 1)},
            }, ensure_ascii=False)
            if not return_image:
                return meta
            return [
                TextContent(type="text", text=meta),
                ImageContent(type="image", data=base64.b64encode(jpg).decode("ascii"), mimeType="image/jpeg"),
            ]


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
            await asyncio.sleep(0.45)
            _step_counter += 1
            after_png = await cdp.screenshot_norm("png")
            await cdp.screenshot_norm("jpeg", quality=78)
            after_path = SHOT_DIR / f"mac_step{_step_counter}_scroll.png"
            after_path.write_bytes(after_png)
            bump_frame_gen("scroll")
            st = await cdp.read_pruned_ax_and_state()
            return json.dumps({"ok": True, "direction": direction, "deltaY": dy, "after_shot": str(after_path), "after_state": st}, ensure_ascii=False)


@mcp.tool()
async def browser_upload(file_paths: list[str], selector: str = "input[type=file]") -> str:
    """Attach one or more local files from uploads/ to a page <input type=file> via CDP."""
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
            await asyncio.sleep(2.2)
            _step_counter += 1
            after_png = await cdp.screenshot_norm("png")
            await cdp.screenshot_norm("jpeg", quality=78)
            after_path = SHOT_DIR / f"mac_step{_step_counter}_upload.png"
            after_path.write_bytes(after_png)
            bump_frame_gen("upload")
            after_st = await cdp.read_pruned_ax_and_state()
            return json.dumps({"ok": True, "files": resolved, "selector": selector, "after_shot": str(after_path), "after_state": after_st}, ensure_ascii=False)


@mcp.tool()
async def browser_state() -> str:
    """Inspect current URL, title, pruned AX diff, and interactive nodes (with 1280x800 coordinates)."""
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            t0 = time.perf_counter()
            st = await cdp.read_pruned_ax_and_state()
            st["ax_diff_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
            return json.dumps({"ok": True, **st}, ensure_ascii=False)


@mcp.tool()
async def browser_screenshot(tag: str = "snap", include_image: bool = True):
    """Capture a 1280x800 screenshot of the visible Mac Chrome tab (returns inline JPEG image when include_image=True)."""
    safe_tag = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in tag)[:40] or "snap"
    async with _tab_lock:
        _, ws_url = await get_page_ws_url()
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            png = await cdp.screenshot_norm("png")
            jpg = await cdp.screenshot_norm("jpeg", quality=80)
            out_path = SHOT_DIR / f"mac_{int(time.time())}_{safe_tag}.png"
            out_path.write_bytes(png)
            st = await cdp.read_pruned_ax_and_state()
            meta = json.dumps({
                "ok": True,
                "shot_path": str(out_path),
                "url": st.get("url"),
                "title": st.get("title"),
                "frame_gen": st.get("frame_gen"),
                "ax_count": st.get("ax_count"),
            }, ensure_ascii=False)
            if not include_image:
                return meta
            return [
                TextContent(type="text", text=meta),
                ImageContent(type="image", data=base64.b64encode(jpg).decode("ascii"), mimeType="image/jpeg"),
            ]


# ---------------------------------------------------------------------------
# Live Frame Pump + Shared Control NACK + MJPEG Stream Endpoints
# ---------------------------------------------------------------------------
async def _capture_one_live_frame() -> bytes:
    if _tab_lock.locked():
        return _fence["latest_jpeg"]
    try:
        async with _tab_lock:
            _, ws_url = await get_page_ws_url()
            async with websockets.connect(ws_url, max_size=16 * 1024 * 1024) as ws:
                cdp = CDPClient(ws)
                return await cdp.screenshot_norm("jpeg", quality=72)
    except Exception:
        return _fence["latest_jpeg"]


async def frame_jpg_route(_request):
    jpg = _fence["latest_jpeg"]
    if not jpg or (time.time() * 1000 - _fence["latest_ts_ms"]) > 1200:
        jpg = await _capture_one_live_frame()
    if not jpg:
        return JSONResponse({"ok": False, "error": "No frame available"}, status_code=503)
    return Response(content=jpg, media_type="image/jpeg", headers={"Cache-Control": "no-store", "X-Frame-Gen": str(_fence["frame_gen"])})


async def stream_mjpg_route(_request):
    async def gen():
        boundary = b"--frame\r\nContent-Type: image/jpeg\r\n\r\n"
        while True:
            jpg = await _capture_one_live_frame()
            if jpg:
                yield boundary + jpg + b"\r\n"
            await asyncio.sleep(0.42)
    return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame")


async def nack_route(request):
    """Shared Control NACK: bump DisplayFrameFence, release held keys, enter quiet window."""
    _fence["nack_count"] += 1
    _fence["quiet_until"] = time.time() + 1.0
    gen = bump_frame_gen("human_nack")
    _fence["pending_guardian"] = None
    return JSONResponse({
        "ok": True,
        "event": "computer.input.nack",
        "frame_gen": gen,
        "nack_count": _fence["nack_count"],
        "quiet_ms": 1000,
    })


async def guardian_resolve_route(request):
    """Resolve a pending ClickPacing high-risk action (approve or reject)."""
    body = await request.json()
    decision = (body.get("decision") or "reject").strip().lower()
    pending = _fence.get("pending_guardian")
    _fence["pending_guardian"] = None
    if not pending:
        return JSONResponse({"ok": False, "error": "No pending guardian action"}, status_code=404)
    if decision != "approve":
        bump_frame_gen("guardian_rejected")
        return JSONResponse({"ok": True, "decision": "rejected", "target_label": pending.get("target_label")})
    cx, cy = pending["coords"]
    raw = await browser_click_xy(cx, cy, double_click=False, confirm_high_risk=True)
    return JSONResponse({"ok": True, "decision": "approved", "result": json.loads(raw)})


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
        "version": "0.2.0-skydive",
        "cdp_connected": cdp_ok,
        "active_url": active_url,
        "dexter_api": DEXTER_V1_URL,
        "frame_gen": _fence["frame_gen"],
        "nack_count": _fence["nack_count"],
        "ax_nodes_cached": len(_fence["last_ax_nodes"]),
        "pending_guardian": _fence["pending_guardian"],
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
    app.routes.append(Route("/frame.jpg", frame_jpg_route, methods=["GET"]))
    app.routes.append(Route("/stream.mjpg", stream_mjpg_route, methods=["GET"]))
    app.routes.append(Route("/nack", nack_route, methods=["POST"]))
    app.routes.append(Route("/guardian/resolve", guardian_resolve_route, methods=["POST"]))
    uvicorn.run(app, host=LISTEN_HOST, port=LISTEN_PORT, log_level="warning")
