#!/usr/bin/env python3
"""
Skydive-Grade Pure-Vision Real-Time MOBA Autopilot for Starglade Astra
Uses ONLY live 1280x800 visual perception (HP bar, red/blue unit bars, skill-up icons,
read-only HUD text) + genuine CDP mouse/keyboard inputs (zero game state tampering).

Tactics:
  1. Strict survival: immediate kite-back + E escape + recall (B) when HP < 46%
  2. Auto skill rank-up (R > Q > W > E) & optimal 6-item shopping at base
  3. Wave discipline: stay behind ally minions, never solo-tank enemy turrets
  4. Orb-walk / kite + aim Q/W/R skillshots at enemy heroes, minions, and turrets
  5. Push mid lane through T1 -> T2 -> Base -> Enemy Nexus until Victory!
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import re
import time
from pathlib import Path
from typing import Any

import httpx
import websockets
from PIL import Image

CDP_HTTP = "http://127.0.0.1:9223"
NORM_W, NORM_H = 1280, 800
OUT_DIR = Path(__file__).resolve().parent.parent / "local-shots"
OUT_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = OUT_DIR / "moba-pilot.log"
VICTORY_SHOT = OUT_DIR / "starglade-victory.png"

# Shop item coordinates in 1280x800 (verified from live Shop screenshot)
SHOP_BUILD = [
    ("Ember plate", 800, 560, 325),
    ("Long edge", 900, 230, 325),
    ("Swift band", 850, 890, 440),
    ("Keen shard", 1100, 230, 555),
]
SKILL_UP_COORDS = [
    ("R", 712, 658),
    ("Q", 533, 658),
    ("W", 593, 658),
    ("E", 652, 658),
]


def log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


async def get_game_ws() -> str:
    async with httpx.AsyncClient(timeout=5.0) as client:
        targets = (await client.get(f"{CDP_HTTP}/json/list")).json()
    for t in targets:
        if t.get("type") == "page" and "starglade" in str(t.get("url", "")).lower():
            return str(t["webSocketDebuggerUrl"])
    raise RuntimeError("Starglade Astra tab not found in Chrome CDP 9223")


class FastCDP:
    def __init__(self, ws):
        self.ws = ws
        self._id = 0
        self.vw = 1280.0
        self.vh = 800.0

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._id += 1
        rid = self._id
        await self.ws.send(json.dumps({"id": rid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(await self.ws.recv())
            if msg.get("id") == rid:
                return msg.get("result", {})

    async def refresh_viewport(self) -> None:
        r = await self.send("Runtime.evaluate", {"expression": "JSON.stringify([window.innerWidth||1280, window.innerHeight||800])", "returnByValue": True})
        arr = json.loads(r.get("result", {}).get("value") or "[1280,800]")
        self.vw, self.vh = float(arr[0]), float(arr[1])

    def to_css(self, nx: float, ny: float) -> tuple[float, float]:
        return nx * (self.vw / NORM_W), ny * (self.vh / NORM_H)

    async def capture_rgb(self) -> Image.Image:
        res = await self.send("Page.captureScreenshot", {"format": "jpeg", "quality": 65, "fromSurface": True})
        img = Image.open(io.BytesIO(base64.b64decode(res["data"]))).convert("RGB")
        if img.size != (NORM_W, NORM_H):
            img = img.resize((NORM_W, NORM_H), Image.Resampling.BILINEAR)
        return img

    async def read_hud_text(self) -> str:
        r = await self.send("Runtime.evaluate", {"expression": "(document.body ? document.body.innerText : '').slice(0, 900)", "returnByValue": True})
        return str(r.get("result", {}).get("value") or "")

    async def move(self, nx: float, ny: float) -> None:
        cx, cy = self.to_css(max(5, min(1275, nx)), max(5, min(795, ny)))
        await self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy})

    async def click(self, nx: float, ny: float, button: str = "left") -> None:
        cx, cy = self.to_css(max(5, min(1275, nx)), max(5, min(795, ny)))
        await self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy})
        await self.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": cx, "y": cy, "button": button, "clickCount": 1})
        await asyncio.sleep(0.02)
        await self.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": cx, "y": cy, "button": button, "clickCount": 1})

    async def press_key(self, k: str, hold_s: float = 0.03) -> None:
        special = {
            "Escape": ("Escape", "Escape", 27),
            "Space": (" ", "Space", 32),
            "Enter": ("Enter", "Enter", 13),
        }
        if k in special:
            kn, code, vk = special[k]
        else:
            up = k.upper()
            kn, code, vk = k.lower(), f"Key{up}", ord(up)
        await self.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": kn, "code": code, "windowsVirtualKeyCode": vk})
        await asyncio.sleep(hold_s)
        await self.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": kn, "code": code, "windowsVirtualKeyCode": vk})


def analyze_frame(img: Image.Image) -> dict[str, Any]:
    """
    Fast pure-vision battlefield perception (~18ms on CPU):
      - Reads Sola's HUD HP bar fill ratio
      - Detects enemy red health bars (heroes/towers vs minions) & ally blue health bars
      - Detects Sola's own green health bar on battlefield (or defaults near center)
      - Detects gold skill-upgrade `+` indicators above Q/W/E/R
    """
    px = img.load()

    # 1. Bottom HUD HP bar top clean stripe (x=361..473, y=726 — untouched by white text!)
    green_cols = 0
    total_cols = 112
    for x in range(361, 473):
        r, g, b = px[x, 726]
        if g > 120 and g > r + 25:
            green_cols += 1
    hp_pct = green_cols / total_cols

    # 2. Check teal/white skill-up `+` pills above Q/W/E/R (y=648..666)
    skill_ups = []
    for name, sx, sy in SKILL_UP_COORDS:
        bright = 0
        for dx in range(-10, 11, 2):
            for dy in range(-8, 9, 2):
                r, g, b = px[sx + dx, sy + dy]
                if r > 175 and g > 195 and b > 195:
                    bright += 1
        if bright >= 3:
            skill_ups.append((name, sx, sy))

    # 3. Scan battlefield (x=90..1180, y=72..640) on 4px vertical / 3px horizontal stride for HP bars
    red_runs: list[tuple[int, int, int]] = []   # (cx, y, width)
    blue_runs: list[tuple[int, int, int]] = []  # (cx, y, width)
    hero_green_pts: list[tuple[int, int]] = []

    for y in range(76, 636, 4):
        x = 95
        while x < 1180:
            r, g, b = px[x, y]
            # Enemy red HP bar
            if r > 175 and g < 78 and b < 78 and (r - g) > 105:
                x0 = x
                while x < 1180:
                    rr, gg, bb = px[x, y]
                    if rr > 160 and gg < 88 and bb < 88 and (rr - gg) > 90:
                        x += 2
                    else:
                        break
                w = x - x0
                if 14 <= w <= 150:
                    red_runs.append(((x0 + x) // 2, y, w))
                continue
            # Ally blue/cyan HP bar
            if b > 170 and g > 110 and r < 95 and (b - r) > 85:
                x0 = x
                while x < 1180:
                    rr, gg, bb = px[x, y]
                    if bb > 155 and gg > 95 and rr < 110:
                        x += 2
                    else:
                        break
                w = x - x0
                if 14 <= w <= 130:
                    blue_runs.append(((x0 + x) // 2, y, w))
                continue
            # Sola green HP bar on field
            if g > 175 and r < 110 and b < 120 and (g - r) > 75:
                x0 = x
                while x < 1180:
                    rr, gg, bb = px[x, y]
                    if gg > 160 and rr < 125 and bb < 130:
                        x += 2
                    else:
                        break
                w = x - x0
                if 28 <= w <= 100:
                    hero_green_pts.append(((x0 + x) // 2, y))
                continue
            x += 3

    def cluster_bars(runs: list[tuple[int, int, int]]) -> list[dict[str, Any]]:
        clusters: list[dict[str, Any]] = []
        for cx, y, w in runs:
            merged = False
            for c in clusters:
                if abs(c["x"] - cx) < 34 and abs(c["y"] - y) < 22:
                    c["max_w"] = max(c["max_w"], w)
                    c["cnt"] += 1
                    c["x"] = (c["x"] * (c["cnt"] - 1) + cx) / c["cnt"]
                    c["y"] = min(c["y"], y)
                    merged = True
                    break
            if not merged:
                clusters.append({"x": float(cx), "y": float(y), "max_w": w, "cnt": 1})
        # Target body sits ~36px below its floating HP bar
        out = []
        for c in clusters:
            out.append({
                "x": int(c["x"]),
                "y": int(min(640, c["y"] + 34)),
                "bar_y": int(c["y"]),
                "w": int(c["max_w"]),
                "is_major": c["max_w"] >= 46,
            })
        return out

    enemies = cluster_bars(red_runs)
    allies = cluster_bars(blue_runs)

    if hero_green_pts:
        hx = int(sum(p[0] for p in hero_green_pts) / len(hero_green_pts))
        hy = int(sum(p[1] for p in hero_green_pts) / len(hero_green_pts) + 38)
    else:
        hx, hy = 640, 390

    return {
        "hp_pct": round(hp_pct, 3),
        "hero": (hx, hy),
        "enemies": enemies,
        "allies": allies,
        "skill_ups": skill_ups,
    }


def parse_hud_metrics(text: str) -> dict[str, Any]:
    out: dict[str, Any] = {"victory": False, "defeat": False, "gold": 0, "kda": "", "time": ""}
    low = text.lower()
    has_end_btn = ("play again" in low) or ("rematch" in low) or ("new match" in low) or ("match summary" in low) or ("back to menu" in low)
    if has_end_btn and re.search(r"\bvictory\b", low):
        out["victory"] = True
    if has_end_btn and re.search(r"\bdefeat\b", low):
        out["defeat"] = True
    m_time = re.search(r"\b(\d{2}:\d{2})\b", text)
    if m_time:
        out["time"] = m_time.group(1)
    m_kda = re.search(r"\b(\d+\s*/\s*\d+\s*/\s*\d+)\b", text)
    if m_kda:
        out["kda"] = m_kda.group(1).replace(" ", "")
    m_gold = re.search(r"\b(\d{2,5})\s*\n?\s*P\b", text)
    if m_gold:
        out["gold"] = int(m_gold.group(1))
    return out


async def do_shop_buy(cdp: FastCDP, gold: int, bought_idx: int) -> int:
    if bought_idx >= len(SHOP_BUILD):
        return bought_idx
    name, cost, ix, iy = SHOP_BUILD[bought_idx]
    if gold < cost:
        return bought_idx
    log(f"[SHOP] Buying {name} ({cost}g, current gold={gold})")
    await cdp.press_key("p")
    await asyncio.sleep(0.35)
    await cdp.click(ix, iy, "left")
    await asyncio.sleep(0.18)
    await cdp.click(ix, iy, "left")
    await asyncio.sleep(0.18)
    await cdp.press_key("Escape")
    await asyncio.sleep(0.25)
    return bought_idx + 1


async def main() -> None:
    LOG_FILE.write_text("", encoding="utf-8")
    ws_url = await get_game_ws()
    log(f"Connected to Starglade Astra CDP: {ws_url[:48]}...")

    bought_idx = 0
    recalling_until = 0.0
    last_hud_check = 0.0
    last_cast_t = 0.0
    last_move_t = 0.0
    last_space_t = 0.0
    hud = {"gold": 0, "hp_exact_pct": 1.0, "time": "", "kda": ""}
    was_dead = False
    tick = 0
    t_start = time.time()
    max_duration = 12 * 60  # Up to 12 minutes to win a full MOBA match!

    async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
        cdp = FastCDP(ws)
        await cdp.send("Page.bringToFront")
        await cdp.refresh_viewport()

        # Lock camera on Sola & spend any initial gold/skill points at base!
        await cdp.press_key("Space")
        raw_init = await cdp.read_hud_text()
        hud = parse_hud_metrics(raw_init)
        log(f"Starting 5Hz victory loop! Init t={hud.get('time')} KDA={hud.get('kda')} gold={hud.get('gold')}")
        if hud.get("gold", 0) >= 800:
            bought_idx = await do_shop_buy(cdp, hud.get("gold", 0), bought_idx)
        # Claim any pending skill upgrades (R > Q > W > E)
        for _ in range(3):
            for sname, sx, sy in SKILL_UP_COORDS:
                await cdp.click(sx, sy, "left")
                await asyncio.sleep(0.06)

        while (time.time() - t_start) < max_duration:
            tick += 1
            now = time.time()
            img = await cdp.capture_rgb()
            vis = analyze_frame(img)

            # Periodic read-only HUD text check (~every 2.5s)
            if now - last_hud_check >= 2.5:
                last_hud_check = now
                raw_txt = await cdp.read_hud_text()
                hud = parse_hud_metrics(raw_txt)
                if hud.get("victory"):
                    img.save(VICTORY_SHOT, format="PNG")
                    log(f"VICTORY!! Match time={hud.get('time')} KDA={hud.get('kda')} -> saved {VICTORY_SHOT}")
                    return
                if hud.get("defeat"):
                    img.save(VICTORY_SHOT, format="PNG")
                    log(f"DEFEAT detected at {hud.get('time')} KDA={hud.get('kda')}.")
                    return
                if tick % 12 == 0:
                    log(f"[STATUS] t={hud.get('time')} KDA={hud.get('kda')} gold={hud.get('gold')} hp={int(vis['hp_pct']*100)}% enemies={len(vis['enemies'])} allies={len(vis['allies'])} bought={bought_idx}/{len(SHOP_BUILD)}")

            hp_pct = vis["hp_pct"]

            # 0. Dead / Respawning -> wait & auto-shop upon respawn!
            if hp_pct < 0.02:
                was_dead = True
                await asyncio.sleep(0.6)
                continue

            if was_dead and hp_pct > 0.90:
                was_dead = False
                log(f"[RESPAWN] Alive at base (gold={hud.get('gold')})!")
                if hud.get("gold", 0) >= 800:
                    bought_idx = await do_shop_buy(cdp, hud.get("gold", 0), bought_idx)
                    hud["gold"] = max(0, hud.get("gold", 0) - 850)
                await cdp.press_key("Space")

            # 1. Auto-upgrade skills immediately (R > Q > W > E)
            if vis["skill_ups"]:
                sname, sx, sy = vis["skill_ups"][0]
                log(f"[LEVEL UP] Upgrading skill {sname} at ({sx},{sy})")
                await cdp.click(sx, sy, "left")
                await asyncio.sleep(0.1)

            # 2. If currently recalling to base, stay still unless enemy approaches
            if now < recalling_until:
                hx, hy = vis["hero"]
                close_threat = any(math.hypot(e["x"] - hx, e["y"] - hy) < 300 for e in vis["enemies"])
                if close_threat:
                    recalling_until = 0.0
                else:
                    if hp_pct > 0.94 and (recalling_until - now) < 2.0:
                        recalling_until = 0.0
                        if hud.get("gold", 0) >= 800:
                            bought_idx = await do_shop_buy(cdp, hud.get("gold", 0), bought_idx)
                    await asyncio.sleep(0.35)
                    continue

            hx, hy = vis["hero"]
            enemies = vis["enemies"]
            allies = vis["allies"]

            # 3. SURVIVAL FIRST: Retreat & Recall if HP < 46%
            if hp_pct < 0.46:
                if enemies:
                    # Kite back south-west away from nearest threat
                    await cdp.click(230, 600, "right")
                    if now - last_cast_t > 0.7:
                        await cdp.move(230, 600)
                        await cdp.press_key("e")  # Glide escape!
                        if hp_pct < 0.28:
                            await cdp.press_key("f")  # Emergency summoner spell
                            await cdp.press_key("d")
                        last_cast_t = now
                    await asyncio.sleep(0.22)
                    continue
                else:
                    # Safe! Recall to base to heal to 100% + buy items!
                    log(f"[RECALL] Safe at hp={int(hp_pct*100)}%, pressing B to heal & shop!")
                    await cdp.press_key("b")
                    recalling_until = now + 6.5
                    await asyncio.sleep(0.4)
                    continue

            # 4. Keep camera centered occasionally
            if now - last_space_t > 4.0:
                last_space_t = now
                await cdp.press_key("Space", 0.04)

            # 5. Combat & Farming Micro!
            if enemies:
                # Sort enemies by distance to Sola
                enemies.sort(key=lambda e: math.hypot(e["x"] - hx, e["y"] - hy))
                nearest = enemies[0]
                dist_nearest = math.hypot(nearest["x"] - hx, nearest["y"] - hy)

                # Count allies positioned ahead/around us to tank turrets & minions
                allies_front = sum(1 for a in allies if (a["x"] - hx) - (a["y"] - hy) > -40)
                major_enemies = [e for e in enemies if e["is_major"]]

                # Rule A: Don't dive alone into big enemy cluster or solo-tank turret when ally wave is absent
                if (len(enemies) >= len(allies) + 4 and hp_pct < 0.78) or (major_enemies and allies_front == 0 and dist_nearest < 270 and hp_pct < 0.85):
                    # Throw long-range Q poke while stepping back south-west!
                    if now - last_cast_t > 0.55:
                        await cdp.move(nearest["x"], nearest["y"])
                        await cdp.press_key("q")
                        last_cast_t = now
                    await cdp.click(310, 560, "right")
                    await asyncio.sleep(0.22)
                    continue

                # Pick best target: prefer lowest-width (hurt) minion or major enemy if we have ally wave + high HP
                target = nearest
                if allies_front >= 2 and major_enemies and hp_pct > 0.65:
                    target = min(major_enemies, key=lambda e: math.hypot(e["x"] - hx, e["y"] - hy))

                # Aim & unleash combo (R -> W -> Q) + right-click attack!
                tx, ty = target["x"], target["y"]
                if now - last_cast_t > 0.45:
                    await cdp.move(tx, ty)
                    if target["is_major"]:
                        await cdp.press_key("r")
                    await cdp.press_key("q")
                    await cdp.press_key("w")
                    last_cast_t = now

                # Orb-walk: if too close (< 145px) step slightly south-west; otherwise attack target directly!
                if dist_nearest < 145 and hp_pct < 0.80:
                    await cdp.click(hx - 110, hy + 85, "right")
                else:
                    await cdp.click(tx, ty, "right")
                await asyncio.sleep(0.22)
                continue

            # 6. No enemies on screen -> push mid lane cleanly toward enemy Nexus!
            if now - last_move_t > 0.85:
                last_move_t = now
                # March north-east down mid lane (and click upper-right mid-lane minimap if far behind)
                if tick % 5 == 0:
                    await cdp.click(1215, 615, "right")  # Mid lane toward enemy base on minimap!
                else:
                    await cdp.click(960, 220, "right")
            await asyncio.sleep(0.22)

    log("Max duration reached.")


if __name__ == "__main__":
    asyncio.run(main())
