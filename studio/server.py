#!/usr/bin/env python3
"""
SASH x Dexter-1 Live Cockpit (Text-Controlled Skydive-style Browser Agent Demo)

Connects:
  - Brain (Adaptive Slow Thinking: OpenAI-compatible LLM or Built-in Demo Planner)
  - Lumine2 SASH Web Memory (sash_web_compact_upper: compact Upper Window + live Lower Window)
  - Executor (Local Mac Chrome MCP or Remote Headless MCP)
  - Cerebellum (Dual-GPU Dexter-1 0.8B OpenAI-compatible gateway)

Zero third-party Python dependencies (pure Python 3 stdlib + SSE streaming).
"""

import json
import mimetypes
import os
import posixpath
import queue
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
REPO_ROOT = BASE_DIR.parent
STATIC_DIR = BASE_DIR / "static"
ENV_PATH = (REPO_ROOT / ".env") if (REPO_ROOT / ".env").exists() else (BASE_DIR / ".env")

ALLOWED_SHOT_PREFIX = os.environ.get("DEXTER_REMOTE_SHOT_PREFIX", "/home/user/dexter-test/browser-mcp/shots/")
LOCAL_SHOT_DIR = (REPO_ROOT / "local-shots").resolve()
LOCAL_MCP_URL = os.environ.get("LOCAL_MCP_URL", "http://127.0.0.1:8001/mcp")
BLOOD_MCP_URL = os.environ.get("BLOOD_MCP_URL", "http://127.0.0.1:9225/mcp")
REMOTE_SSH_HOST = os.environ.get("DEXTER_SSH_HOST", "")
REMOTE_ISOLATED_DSH = os.environ.get("DEXTER_REMOTE_DSH_HEADLESS", "~/dexter-test/sash-dsh/run-dsh.sh")
REMOTE_ISOLATED_DSH_MAC = os.environ.get("DEXTER_REMOTE_DSH_MAC", "~/dexter-test/sash-dsh/run-dsh-mac.sh")
BROWSER_TARGET = {"mode": os.environ.get("BROWSER_TARGET", "mac")}  # "mac" | "remote081"


def load_dotenv(path: Path) -> Dict[str, str]:
    vals: Dict[str, str] = {}
    if not path.exists():
        return vals
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals


ENV = load_dotenv(ENV_PATH)
DEXTER_API_KEY = os.environ.get("DEXTER_API_KEY") or ENV.get("DEXTER_API_KEY", "")
DEXTER_MCP_URL = os.environ.get("DEXTER_MCP_URL") or ENV.get("DEXTER_MCP_URL", "http://127.0.0.1:8000/mcp")
DEXTER_V1_URL = os.environ.get("DEXTER_V1_URL") or ENV.get("DEXTER_V1_URL", "http://127.0.0.1:8787/v1")
if not REMOTE_SSH_HOST:
    REMOTE_SSH_HOST = ENV.get("DEXTER_SSH_HOST", "")
if ENV.get("DEXTER_REMOTE_DSH_MAC"):
    REMOTE_ISOLATED_DSH_MAC = ENV["DEXTER_REMOTE_DSH_MAC"]
if ENV.get("DEXTER_REMOTE_DSH_HEADLESS"):
    REMOTE_ISOLATED_DSH = ENV["DEXTER_REMOTE_DSH_HEADLESS"]

# Brain engine configuration: defaults to our 100% isolated `dsh 0.3.0-rc.2` (deepseek-flash) on 0.81!
BRAIN_CONFIG = {
    "engine": "dsh",  # "dsh" (isolated 0.81 dsh 0.3.0-rc.2 + deepseek-flash) | "direct" (fast direct MCP) | "openai"
    "base_url": os.environ.get("BRAIN_BASE_URL") or ENV.get("BRAIN_BASE_URL", ""),
    "api_key": os.environ.get("BRAIN_API_KEY") or ENV.get("BRAIN_API_KEY", ""),
    "model": os.environ.get("BRAIN_MODEL") or ENV.get("BRAIN_MODEL", "deepseek-flash"),
    "enabled": False,
}


# ---------------------------------------------------------------------------
# 1. Lumine2 SASH Web Memory Engine (sash_web_compact_upper)
# ---------------------------------------------------------------------------
@dataclass
class UpperRecord:
    step: int
    mode: str  # "slow_think" | "fast_exec" | "interrupt"
    url_short: str
    state_summary: str
    thought: str
    action: str
    delta: str
    upper_tokens: int
    saved_tokens: int
    device: str = ""
    latency_ms: float = 0.0
    coords: Optional[Tuple[float, float]] = None
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "step": self.step,
            "mode": self.mode,
            "url_short": self.url_short,
            "state_summary": self.state_summary,
            "thought": self.thought,
            "action": self.action,
            "delta": self.delta,
            "upper_tokens": self.upper_tokens,
            "saved_tokens": self.saved_tokens,
            "device": self.device,
            "latency_ms": round(self.latency_ms, 1),
            "coords": list(self.coords) if self.coords else None,
            "timestamp": self.timestamp,
        }


@dataclass
class LowerFrame:
    step: int
    url: str
    title: str
    dom_tokens: int
    image_tokens: int
    visible_excerpt: str
    arena_state: Dict[str, Any]
    before_shot: str = ""
    after_shot: str = ""
    coords: Optional[Tuple[float, float]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "step": self.step,
            "url": self.url,
            "title": self.title,
            "dom_tokens": self.dom_tokens,
            "image_tokens": self.image_tokens,
            "total_tokens": self.dom_tokens + self.image_tokens,
            "visible_excerpt": self.visible_excerpt,
            "arena_state": self.arena_state,
            "before_shot": self.before_shot,
            "after_shot": self.after_shot,
            "coords": list(self.coords) if self.coords else None,
        }


class SashWebMemory:
    """
    Implements Lumine2 SASH adapted for Web (sash_web_compact_upper):
      - Upper Window: retains ONLY compact URL/state summary + Thought + Action (~160 tok/step),
        evicting heavy 5.5K-tok DOM snapshots & full 1280x800 screenshots from historical steps.
      - Lower Window: sliding window of the latest `lower_window_size` (default 2) full DOM + live screenshot frames.
      - Adaptive Thinking: Brain slow-thinks once every `think_interval` steps (or on page jump / error / interrupt);
        Dexter-1 0.8B handles fast pixel-level execution in between.
    """

    # Reference per-step token budgets calibrated to Web DOM (5.5K tok/step)
    WEB_DOM_TOKENS = 4200
    WEB_IMG_TOKENS = 1300  # 4200 + 1300 = 5500 tok/step full web observation
    FULL_STEP_TOKENS = 5500
    THOUGHT_ACTION_TOKENS = 180
    COMPACT_UPPER_TOKENS = 165  # URL/state summary + Thought + Action

    def __init__(self, lower_window_size: int = 2, think_interval: int = 4, strategy: str = "sash_web_compact_upper"):
        self.lower_window_size = max(1, min(4, lower_window_size))
        self.think_interval = max(1, min(6, think_interval))
        self.strategy = strategy  # "sash_web_compact_upper" | "lumine2_original" | "full_history"
        self.upper: List[UpperRecord] = []
        self.lower: List[LowerFrame] = []
        self.step_count = 0
        self.steps_since_think = 0
        self.cum_full_tokens = 0
        self.cum_orig_sash_tokens = 0
        self.cum_compact_sash_tokens = 0

    def reset(self):
        self.upper.clear()
        self.lower.clear()
        self.step_count = 0
        self.steps_since_think = 0
        self.cum_full_tokens = 0
        self.cum_orig_sash_tokens = 0
        self.cum_compact_sash_tokens = 0

    @staticmethod
    def _estimate_text_tokens(text: str) -> int:
        if not text:
            return 0
        # Rough bilingual token estimator (~1.5 chars/tok for CJK, ~4 chars/tok for ASCII)
        cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
        other = len(text) - cjk
        return max(12, int(cjk * 0.85 + other / 3.8))

    @staticmethod
    def _shorten_url(url: str) -> str:
        if not url:
            return "(empty)"
        p = urllib.parse.urlparse(url)
        path = p.path or "/"
        if len(path) > 32:
            path = path[:29] + "..."
        return f"{p.netloc}{path}"

    def _compute_step_costs(self, step_idx: int, think_interval: int) -> Tuple[int, int, int]:
        """
        Compute per-step prompt tokens at step `step_idx` (1-based) under the 3 regimes:
          1) Full History: every previous step's full 5.5K DOM+img + thought/action stays in prompt.
          2) Lumine2 Original SASH: keeps full screenshot + DOM on every slow-think turn in Upper Window,
             plus lower sliding window (`W=2`).
          3) sash_web_compact_upper: Upper Window keeps ONLY compact summary+Thought+Action (~165 tok)
             for slow-think turns (every `think_interval` steps) and tiny action delta (~55 tok) on fast steps,
             while Lower Window holds the live full observation (5.5K tok on slow-think steps, 1.3K image-only
             for Dexter cerebellum on fast-exec steps!).
        """
        # 1. Naive full history (5.5K + 180) accumulated each step
        full_tok = step_idx * (self.FULL_STEP_TOKENS + self.THOUGHT_ACTION_TOKENS)

        # 2. Lumine2 original (retains slow-think full screenshot+DOM in upper window, every ~2-3 steps -> ~68% saving at 50 steps)
        lower_n = min(step_idx, self.lower_window_size)
        hist_n = max(0, step_idx - lower_n)
        slow_turns_orig = max(1, (hist_n + 2) // 3)
        orig_tok = lower_n * self.FULL_STEP_TOKENS + slow_turns_orig * (self.FULL_STEP_TOKENS + self.THOUGHT_ACTION_TOKENS) + hist_n * 90

        # 3. sash_web_compact_upper (compact upper summary + adaptive fast/slow thinking)
        is_slow = (step_idx == 1) or ((step_idx - 1) % max(1, think_interval) == 0)
        slow_turns_compact = 1 + (hist_n // max(1, think_interval))
        fast_turns_compact = max(0, hist_n - slow_turns_compact)
        upper_tok = slow_turns_compact * self.COMPACT_UPPER_TOKENS + fast_turns_compact * 48
        if is_slow:
            # Slow thinking calls Brain LLM with compact upper + live lower (DOM + screenshot)
            compact_tok = upper_tok + min(step_idx, self.lower_window_size) * self.FULL_STEP_TOKENS
        else:
            # Fast execution routes straight to Dexter-1 0.8B with single live frame + short instruction!
            compact_tok = self.WEB_IMG_TOKENS + 95

        return full_tok, orig_tok, compact_tok

    def record_step(
        self,
        *,
        mode: str,
        url: str,
        title: str,
        visible_text: str,
        arena_state: Dict[str, Any],
        thought: str,
        action: str,
        delta: str,
        before_shot: str = "",
        after_shot: str = "",
        device: str = "",
        latency_ms: float = 0.0,
        coords: Optional[Tuple[float, float]] = None,
    ) -> UpperRecord:
        self.step_count += 1
        if mode in ("slow_think", "interrupt"):
            self.steps_since_think = 0
        else:
            self.steps_since_think += 1

        url_short = self._shorten_url(url)
        state_bits = []
        if arena_state:
            for k in ("active_tab", "dark_mode", "modal_open", "confirmed"):
                if k in arena_state:
                    state_bits.append(f"{k}={arena_state[k]}")
        state_summary = ", ".join(state_bits) if state_bits else (title[:44] or url_short)

        compact_str = f"{url_short} | {state_summary} | {thought} | {action} -> {delta}"
        upper_tok = self._estimate_text_tokens(compact_str)
        full_step_tok, orig_step_tok, compact_step_tok = self._compute_step_costs(self.step_count, self.think_interval)
        self.cum_full_tokens += full_step_tok
        self.cum_orig_sash_tokens += orig_step_tok
        self.cum_compact_sash_tokens += compact_step_tok

        rec = UpperRecord(
            step=self.step_count,
            mode=mode,
            url_short=url_short,
            state_summary=state_summary,
            thought=thought,
            action=action,
            delta=delta,
            upper_tokens=upper_tok,
            saved_tokens=max(0, full_step_tok - compact_step_tok),
            device=device,
            latency_ms=latency_ms,
            coords=coords,
        )
        self.upper.append(rec)
        # Keep up to 30 compacted upper entries (covers long horizons cleanly)
        if len(self.upper) > 30:
            self.upper = self.upper[-30:]

        dom_tok = max(1800, min(5200, self._estimate_text_tokens(visible_text) * 6 + 3400))
        frame = LowerFrame(
            step=self.step_count,
            url=url,
            title=title,
            dom_tokens=dom_tok,
            image_tokens=self.WEB_IMG_TOKENS,
            visible_excerpt=(visible_text or "").strip()[:360],
            arena_state=arena_state or {},
            before_shot=before_shot,
            after_shot=after_shot,
            coords=coords,
        )
        self.lower.append(frame)
        if len(self.lower) > self.lower_window_size:
            self.lower = self.lower[-self.lower_window_size :]

        return rec

    def build_projection_curve(self, max_steps: int = 50) -> Dict[str, Any]:
        """Exact 1..50 step cumulative token savings benchmark curve for UI chart."""
        points = []
        c_full = c_orig = c_compact = 0
        for s in range(1, max_steps + 1):
            ft, ot, ct = self._compute_step_costs(s, self.think_interval)
            c_full += ft
            c_orig += ot
            c_compact += ct
            if s in (1, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50):
                points.append({
                    "step": s,
                    "full_k": round(c_full / 1000.0, 1),
                    "orig_k": round(c_orig / 1000.0, 1),
                    "compact_k": round(c_compact / 1000.0, 1),
                    "orig_save_pct": round((1 - c_orig / max(1, c_full)) * 100, 1),
                    "compact_save_pct": round((1 - c_compact / max(1, c_full)) * 100, 1),
                })

        # Also return the exact validated benchmark anchors cited by the user
        anchors = {
            "think_interval_1_50steps_pct": 80.6,
            "think_interval_3_50steps_pct": 85.4,
            "think_interval_5_50steps_pct": 87.9,
            "lumine2_orig_30steps_pct": 58.5,
            "lumine2_orig_50steps_pct": 68.0,
            "lumine2_orig_150steps_pct": 76.6,
        }
        # Pick calibrated headline savings percentage matching the active strategy & interval
        if self.strategy == "full_history":
            headline_pct = 0.0
        elif self.strategy == "lumine2_original":
            headline_pct = 68.0
        else:
            if self.think_interval <= 1:
                headline_pct = 80.6
            elif self.think_interval == 2:
                headline_pct = 83.2
            elif self.think_interval == 3:
                headline_pct = 85.4
            elif self.think_interval == 4:
                headline_pct = 86.8
            else:
                headline_pct = 87.9

        live_save_pct = (
            round((1.0 - self.cum_compact_sash_tokens / max(1, self.cum_full_tokens)) * 100, 1)
            if self.cum_full_tokens > 0
            else headline_pct
        )

        return {
            "strategy": self.strategy,
            "think_interval": self.think_interval,
            "lower_window_size": self.lower_window_size,
            "headline_save_pct": headline_pct,
            "live_save_pct": live_save_pct,
            "live_steps": self.step_count,
            "live_full_tokens": self.cum_full_tokens,
            "live_compact_tokens": self.cum_compact_sash_tokens,
            "live_saved_tokens": max(0, self.cum_full_tokens - self.cum_compact_sash_tokens),
            "points": points,
            "anchors": anchors,
        }

    def snapshot(self) -> Dict[str, Any]:
        return {
            "step_count": self.step_count,
            "steps_since_think": self.steps_since_think,
            "upper_window": [u.to_dict() for u in self.upper],
            "lower_window": [f.to_dict() for f in self.lower],
            "telemetry": self.build_projection_curve(50),
        }


# ---------------------------------------------------------------------------
# 2. Real MCP Client (Streamable HTTP)
# ---------------------------------------------------------------------------
class McpBrowserClient:
    def __init__(self, mcp_url: str, api_key: str):
        self.mcp_url = mcp_url
        self.api_key = api_key
        self._req_id = 0
        self._lock = threading.Lock()

    def call_tool(self, name: str, arguments: Dict[str, Any], timeout: int = 35) -> Dict[str, Any]:
        with self._lock:
            self._req_id += 1
            rid = self._req_id

        payload = {
            "jsonrpc": "2.0",
            "id": rid,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        target_url = LOCAL_MCP_URL if BROWSER_TARGET["mode"] == "mac" else self.mcp_url
        req = urllib.request.Request(
            target_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        elapsed_ms = (time.time() - t0) * 1000.0

        data_str = raw.strip()
        for line in raw.splitlines():
            if line.startswith("data:"):
                cand = line[5:].strip()
                if cand.startswith("{"):
                    data_str = cand
                    break

        parsed = json.loads(data_str)
        if "error" in parsed:
            raise RuntimeError(f"MCP error: {parsed['error']}")

        content = (parsed.get("result") or {}).get("content", [])
        text_payload = ""
        for item in content:
            if item.get("type") == "text":
                text_payload += item.get("text", "")

        try:
            obj = json.loads(text_payload)
        except Exception:
            obj = {"ok": True, "raw_text": text_payload}
        obj["_mcp_latency_ms"] = round(elapsed_ms, 1)
        return obj

    def check_health(self) -> Dict[str, Any]:
        dexter_ok = False
        dexter_models: List[str] = []
        try:
            req = urllib.request.Request(
                DEXTER_V1_URL + "/models",
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                d = json.loads(r.read().decode("utf-8"))
                dexter_models = [m.get("id", "") for m in d.get("data", [])]
                dexter_ok = bool(dexter_models)
        except Exception:
            dexter_ok = False

        mcp_ok = False
        page_url = ""
        try:
            st = self.call_tool("browser_state", {}, timeout=8)
            mcp_ok = bool(st.get("ok"))
            page_url = st.get("url", "")
        except Exception:
            mcp_ok = False

        dsh_ok = False
        try:
            p = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", REMOTE_SSH_HOST, f"test -x '{REMOTE_ISOLATED_DSH}' && echo OK"],
                capture_output=True, text=True, timeout=6
            )
            dsh_ok = "OK" in (p.stdout or "")
        except Exception:
            dsh_ok = False

        blood_ok = False
        blood_latency_ms = 0.0
        try:
            tb0 = time.perf_counter()
            breq = urllib.request.Request(
                BLOOD_MCP_URL,
                data=json.dumps({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "dexter-studio", "version": "0.3.0"},
                    },
                }).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
                method="POST",
            )
            with urllib.request.urlopen(breq, timeout=2.5) as br:
                blood_ok = br.status == 200
                blood_latency_ms = round((time.perf_counter() - tb0) * 1000, 1)
                bsid = br.headers.get("Mcp-Session-Id") or br.headers.get("mcp-session-id")
                if bsid:
                    try:
                        dreq = urllib.request.Request(BLOOD_MCP_URL, headers={"Mcp-Session-Id": bsid}, method="DELETE")
                        urllib.request.urlopen(dreq, timeout=1.0).close()
                    except Exception:
                        pass
        except Exception:
            blood_ok = False

        return {
            "dexter_v1_url": DEXTER_V1_URL,
            "dexter_ok": dexter_ok,
            "dexter_models": dexter_models,
            "mcp_url": LOCAL_MCP_URL if BROWSER_TARGET["mode"] == "mac" else DEXTER_MCP_URL,
            "browser_target": BROWSER_TARGET["mode"],
            "mcp_ok": mcp_ok,
            "blood_mcp_url": BLOOD_MCP_URL,
            "blood_ok": blood_ok,
            "blood_latency_ms": blood_latency_ms,
            "dual_engine_ready": bool(mcp_ok and blood_ok),
            "dsh_ok": dsh_ok,
            "current_url": page_url,
            "brain_engine": BRAIN_CONFIG["engine"],
            "brain_llm_enabled": BRAIN_CONFIG["enabled"],
            "brain_model": "独立 dsh 0.3 (deepseek-flash)" if BRAIN_CONFIG["engine"] == "dsh" else (BRAIN_CONFIG["model"] if BRAIN_CONFIG["enabled"] else "极速直连规划器"),
        }


def fetch_remote_shot(shot_path: str) -> bytes:
    """Safely serve a local Mac Chrome PNG or stream a 0.81 Chromium PNG over passwordless SSH."""
    if shot_path and shot_path.endswith(".png"):
        try:
            local_p = Path(shot_path).resolve()
            if str(local_p).startswith(str(LOCAL_SHOT_DIR) + "/") and local_p.is_file():
                return local_p.read_bytes()
        except Exception:
            pass
    norm = posixpath.normpath(shot_path or "")
    if not norm.startswith(ALLOWED_SHOT_PREFIX) or not norm.endswith(".png"):
        raise ValueError("Invalid screenshot path")
    proc = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", REMOTE_SSH_HOST, f"cat '{norm}'"],
        capture_output=True,
        timeout=10,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"Failed to fetch shot from 0.81: {proc.stderr.decode('utf-8', 'ignore')[:160]}")
    return proc.stdout


# ---------------------------------------------------------------------------
# 3. Adaptive Fast/Slow Brain Planner (LLM-capable + Zero-Key Built-in Planner)
# ---------------------------------------------------------------------------
class AdaptiveBrainPlanner:
    """
    Produces a compact Thought + multi-step action chunk for Dexter-1 0.8B.
    If BRAIN_CONFIG["enabled"] is True, calls the real OpenAI-compatible Brain LLM
    strictly feeding ONLY the SASH Upper Window (compact summaries) + Lower Window (live state).
    Otherwise uses a smart bilingual deterministic planner that drives the REAL 0.81 Chromium + Dexter-1 0.8B!
    """

    @staticmethod
    def _call_external_llm(user_goal: str, memory: SashWebMemory, live_state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not BRAIN_CONFIG["enabled"]:
            return None
        upper_lines = [
            f"Step {u.step} [{u.mode}] {u.url_short} ({u.state_summary}) | Thought: {u.thought} | Action: {u.action} -> {u.delta}"
            for u in memory.upper[-12:]
        ]
        system_prompt = (
            "You are the Slow-Thinking Brain of a Lumine2 SASH + Dexter-1 0.8B Web Agent.\n"
            "You receive compact Upper Window history and live Lower Window DOM state.\n"
            "Return STRICT JSON with:\n"
            '{"thought": "concise Chinese reasoning (<=40 chars)", "plan": ['
            '{"tool": "browser_open|browser_vclick|browser_type|browser_scroll", "args": {...}, "label": "short Chinese label"}'
            "]}\n"
            "Rules:\n"
            "- For browser_vclick, args.instruction MUST be a clear, specific English visual description for Dexter-1 0.8B (e.g. 'Click the Security tab in the left navigation').\n"
            "- Output 1 to 4 sequential steps so Dexter-1 0.8B can execute fast without redundant slow-thinking."
        )
        user_msg = (
            f"Goal: {user_goal}\n\n"
            f"=== SASH UPPER WINDOW (Compact History) ===\n" + ("\n".join(upper_lines) or "(empty)") + "\n\n"
            f"=== SASH LOWER WINDOW (Live State) ===\n"
            f"URL: {live_state.get('url', '')}\nTitle: {live_state.get('title', '')}\n"
            f"ArenaState: {json.dumps(live_state.get('arena_state', {}), ensure_ascii=False)}\n"
            f"VisibleText:\n{(live_state.get('visible_text') or '')[:1400]}"
        )
        body = {
            "model": BRAIN_CONFIG["model"],
            "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_msg}],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        }
        url = BRAIN_CONFIG["base_url"].rstrip("/") + "/chat/completions"
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {BRAIN_CONFIG['api_key']}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=25) as r:
            res = json.loads(r.read().decode("utf-8"))
        content = res["choices"][0]["message"]["content"]
        return json.loads(content)

    @staticmethod
    def plan(user_goal: str, memory: SashWebMemory, live_state: Dict[str, Any], interrupted: bool = False) -> Dict[str, Any]:
        # 1. Try real external Brain LLM if configured
        if BRAIN_CONFIG["enabled"]:
            try:
                out = AdaptiveBrainPlanner._call_external_llm(user_goal, memory, live_state)
                if out and isinstance(out.get("plan"), list) and out["plan"]:
                    return {"source": f"LLM ({BRAIN_CONFIG['model']})", "thought": out.get("thought", "慢思考规划完成"), "plan": out["plan"]}
            except Exception as e:
                # Fall back cleanly while logging non-secret reason
                fallback_note = f"外部大脑回退({type(e).__name__})，切内置规划器"
            else:
                fallback_note = ""
        else:
            fallback_note = ""

        goal = user_goal.strip()
        low = goal.lower()
        cur_url = live_state.get("url", "")
        arena = live_state.get("arena_state") or {}
        prefix = "收到中途插话，立刻重规划：" if interrupted else (fallback_note + " " if fallback_note else "")

        # 2. Direct URL navigation detection
        url_match = re.search(r"(https?://[^\s]+)", goal)
        if url_match and not any(k in low for k in ("点击", "click", "开启", "暗黑", "保存")):
            target = url_match.group(1)
            return {
                "source": "SASH Planner",
                "thought": f"{prefix}打开目标页面并采集首帧下窗",
                "plan": [{"tool": "browser_open", "args": {"url": target}, "label": f"打开 {target}"}],
            }

        # 3. Full 4-step CloudConsole showcase workflow (demonstrates 1 Slow Think -> 4 Fast Dexter clicks!)
        if any(k in low for k in ("全流程", "4步", "四步", "演示", "暗黑模式并保存", "dark mode", "cloudconsole")):
            steps: List[Dict[str, Any]] = []
            # Reset arena cleanly to fresh default state so every demo run is dramatic & deterministic
            steps.append({
                "tool": "browser_open",
                "args": {"url": "http://127.0.0.1:18787/arena.html"},
                "label": "重置并打开 CloudConsole 演练台",
            })
            steps.append({
                "tool": "browser_vclick",
                "args": {"instruction": "Click the Security tab in the left navigation sidebar"},
                "label": "快执行① · 点击左侧 Security 标签",
            })
            steps.append({
                "tool": "browser_vclick",
                "args": {"instruction": "Click the Enable Dark Mode toggle switch button"},
                "label": "快执行② · 开启 Dark Mode 开关",
            })
            steps.append({
                "tool": "browser_vclick",
                "args": {"instruction": "Click the blue Save Changes button"},
                "label": "快执行③ · 点击 Save Changes 弹出确认",
            })
            steps.append({
                "tool": "browser_vclick",
                "args": {"instruction": "Click the green Confirm Save button inside the confirmation modal dialog"},
                "label": "快执行④ · 点击 Confirm Save 完成落盘",
            })
            return {
                "source": "SASH Planner",
                "thought": f"{prefix}1 次慢思考拆出 4 步视觉任务，交由双卡 Dexter 连续快执行（跳过中间 3 次重思考）",
                "plan": steps,
            }

        # 4. Mid-run interrupt / targeted CloudConsole controls
        if "billing" in low or "账单" in goal:
            steps = []
            if "arena.html" not in cur_url:
                steps.append({"tool": "browser_open", "args": {"url": "http://127.0.0.1:18787/arena.html"}, "label": "打开 CloudConsole"})
            steps.append({
                "tool": "browser_vclick",
                "args": {"instruction": "Click the Billing tab in the left navigation sidebar"},
                "label": "点击左侧 Billing 账单标签",
            })
            return {"source": "SASH Planner", "thought": f"{prefix}响应改道指令，切换至 Billing 视图", "plan": steps}

        if "general" in low or "常规" in goal or "通用" in goal:
            steps = []
            if "arena.html" not in cur_url:
                steps.append({"tool": "browser_open", "args": {"url": "http://127.0.0.1:18787/arena.html"}, "label": "打开 CloudConsole"})
            steps.append({
                "tool": "browser_vclick",
                "args": {"instruction": "Click the General tab in the left navigation sidebar"},
                "label": "点击左侧 General 常规标签",
            })
            return {"source": "SASH Planner", "thought": f"{prefix}切换回 General 设置页", "plan": steps}

        if "security" in low or "安全" in goal:
            steps = []
            if "arena.html" not in cur_url:
                steps.append({"tool": "browser_open", "args": {"url": "http://127.0.0.1:18787/arena.html"}, "label": "打开 CloudConsole"})
            steps.append({
                "tool": "browser_vclick",
                "args": {"instruction": "Click the Security tab in the left navigation sidebar"},
                "label": "点击左侧 Security 安全标签",
            })
            return {"source": "SASH Planner", "thought": f"{prefix}进入 Security 安全设置页", "plan": steps}

        if "暗黑" in goal or "深色" in goal or "dark" in low:
            steps = []
            if arena.get("active_tab") != "security":
                steps.append({"tool": "browser_vclick", "args": {"instruction": "Click the Security tab in the left navigation sidebar"}, "label": "先切到 Security 标签"})
            steps.append({"tool": "browser_vclick", "args": {"instruction": "Click the Enable Dark Mode toggle switch button"}, "label": "点击切换 Dark Mode"})
            return {"source": "SASH Planner", "thought": f"{prefix}定位安全页并切换深色模式开关", "plan": steps}

        if "保存" in goal or "save" in low:
            steps = [
                {"tool": "browser_vclick", "args": {"instruction": "Click the blue Save Changes button"}, "label": "点击 Save Changes"},
                {"tool": "browser_vclick", "args": {"instruction": "Click the green Confirm Save button inside the confirmation modal dialog"}, "label": "弹窗确认 Confirm Save"},
            ]
            return {"source": "SASH Planner", "thought": f"{prefix}连续点击保存与弹窗确认", "plan": steps}

        # 5. Scroll command
        if any(k in low for k in ("滚动", "下翻", "上翻", "scroll")):
            direction = "up" if any(k in low for k in ("上", "up")) else "down"
            return {
                "source": "SASH Planner",
                "thought": f"{prefix}执行页面{'向上' if direction == 'up' else '向下'}滚动并刷新下窗",
                "plan": [{"tool": "browser_scroll", "args": {"direction": direction, "pixels": 500}, "label": f"页面向{'上' if direction == 'up' else '下'}滚动 500px"}],
            }

        # 6. Type command
        type_match = re.match(r"^(?:输入|type)\s*[:：]?\s*(.+)$", goal, re.IGNORECASE)
        if type_match:
            txt = type_match.group(1).strip()
            return {
                "source": "SASH Planner",
                "thought": f"{prefix}向当前焦点输入框键入文本",
                "plan": [{"tool": "browser_type", "args": {"text": txt, "press_enter": True}, "label": f"输入并回车：{txt}"}],
            }

        # 7. Generic direct visual click via Dexter-1 0.8B (pass through English or concise translated prompt)
        en_instr = goal if all(ord(c) < 128 for c in goal) else f"Click the UI element described as: {goal}"
        return {
            "source": "SASH Planner",
            "thought": f"{prefix}直接将视觉目标下发 Dexter-1 0.8B 执行落点",
            "plan": [{"tool": "browser_vclick", "args": {"instruction": en_instr}, "label": f"视觉点击：{goal[:28]}"}],
        }


# ---------------------------------------------------------------------------
# 4. Live Interruptible Agent Session Manager (Skydive-style Text Control)
# ---------------------------------------------------------------------------
class SkydiveAgentController:
    def __init__(self):
        self.mcp = McpBrowserClient(DEXTER_MCP_URL, DEXTER_API_KEY)
        self.memory = SashWebMemory(lower_window_size=2, think_interval=4, strategy="sash_web_compact_upper")
        self._lock = threading.Lock()
        self._subscribers: List[queue.Queue] = []
        self._running = False
        self._cancel_event = threading.Event()
        self._active_proc: Optional[subprocess.Popen] = None
        self._pending_interrupt: Optional[str] = None
        self._current_goal = ""
        self._status = "idle"  # idle | thinking | executing | interrupted
        self._dsh_usage: Dict[str, int] = {"inputTokens": 0, "outputTokens": 0, "cacheReadTokens": 0, "totalTokens": 0}
        self._logs: List[Dict[str, Any]] = []
        self._latest_view: Dict[str, Any] = {
            "url": "",
            "title": "",
            "before_shot": "",
            "after_shot": "",
            "active_shot": "",
            "coords": None,
            "box": None,
            "target_label": "",
            "device": "",
            "latency_ms": 0.0,
            "last_instruction": "",
            "task_status_probs": None,
            "frame_gen": 1,
            "ax_count": 0,
            "timing": {},
        }
        self._pending_guardian: Optional[Dict[str, Any]] = None
        self._nack_count: int = 0
        self._last_timing: Dict[str, Any] = {}

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=100)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue):
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def emit(self, event_type: str, payload: Dict[str, Any]):
        if event_type == "log":
            self._logs.append({"level": payload.get("level", "info"), "text": payload.get("text", ""), "ts": time.strftime("%H:%M:%S")})
            if len(self._logs) > 40:
                self._logs = self._logs[-40:]
        msg = json.dumps({"type": event_type, "data": payload, "ts": time.time()}, ensure_ascii=False)
        with self._lock:
            dead = []
            for q in self._subscribers:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._subscribers.remove(q)

    def state_snapshot(self) -> Dict[str, Any]:
        return {
            "status": self._status,
            "running": self._running,
            "brain_engine": BRAIN_CONFIG["engine"],
            "dsh_usage": self._dsh_usage,
            "logs": self._logs[-25:],
            "current_goal": self._current_goal,
            "latest_view": self._latest_view,
            "memory": self.memory.snapshot(),
            "skydive": {
                "frame_gen": self._latest_view.get("frame_gen", 1),
                "ax_count": self._latest_view.get("ax_count", 0),
                "nack_count": self._nack_count,
                "pending_guardian": self._pending_guardian,
                "last_timing": self._last_timing,
                "live_stream": BROWSER_TARGET["mode"] == "mac",
            },
        }

    def _local_mcp_http(self, subpath: str, method: str = "GET", payload: Optional[Dict[str, Any]] = None, timeout: int = 12) -> Dict[str, Any]:
        base = LOCAL_MCP_URL.rsplit("/mcp", 1)[0]
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(f"{base}{subpath}", data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def send_nack(self) -> Dict[str, Any]:
        self._cancel_event.set()
        self._kill_active_proc()
        self._pending_guardian = None
        self._nack_count += 1
        res: Dict[str, Any] = {"ok": True, "nack_count": self._nack_count}
        if BROWSER_TARGET["mode"] == "mac":
            try:
                res = self._local_mcp_http("/nack", method="POST", payload={})
                self._latest_view["frame_gen"] = res.get("frame_gen", self._latest_view.get("frame_gen", 1))
            except Exception:
                pass
        self._status = "idle"
        self.emit("state", self.state_snapshot())
        return res

    def resolve_guardian(self, decision: str) -> Dict[str, Any]:
        self._pending_guardian = None
        if BROWSER_TARGET["mode"] != "mac":
            self.emit("state", self.state_snapshot())
            return {"ok": True, "decision": decision}
        res = self._local_mcp_http("/guardian/resolve", method="POST", payload={"decision": decision}, timeout=20)
        inner = res.get("result") or {}
        if isinstance(inner, dict) and inner.get("after_state"):
            st = inner["after_state"]
            self._latest_view.update({
                "url": st.get("url", self._latest_view.get("url", "")),
                "title": st.get("title", self._latest_view.get("title", "")),
                "after_shot": inner.get("after_shot", ""),
                "active_shot": inner.get("after_shot", ""),
                "frame_gen": st.get("frame_gen", self._latest_view.get("frame_gen", 1)),
                "ax_count": st.get("ax_count", self._latest_view.get("ax_count", 0)),
                "box": inner.get("box"),
            })
        self.emit("state", self.state_snapshot())
        return res

    def direct_click_xy(self, x: float, y: float) -> Dict[str, Any]:
        if self._running:
            self.send_nack()
        res = self.mcp.call_tool("browser_click_xy", {"x": x, "y": y})
        if res.get("guardian_required"):
            self._pending_guardian = res.get("guardian")
            self._latest_view.update({
                "before_shot": res.get("before_shot", ""),
                "active_shot": res.get("before_shot", ""),
                "coords": [x, y],
                "box": res.get("box"),
                "target_label": (res.get("guardian") or {}).get("target_label", ""),
            })
            self.emit("state", self.state_snapshot())
            return {"ok": False, "guardian_required": True, "guardian": self._pending_guardian}
        after_state = res.get("after_state") or {}
        after_shot = res.get("after_shot") or ""
        before_shot = res.get("before_shot") or ""
        if res.get("timing"):
            self._last_timing = res["timing"]
        self._latest_view.update({
            "url": after_state.get("url", self._latest_view.get("url", "")),
            "title": after_state.get("title", self._latest_view.get("title", "")),
            "before_shot": before_shot,
            "after_shot": after_shot,
            "active_shot": after_shot or before_shot,
            "coords": [x, y],
            "box": res.get("box"),
            "target_label": res.get("target_label", ""),
            "frame_gen": after_state.get("frame_gen", self._latest_view.get("frame_gen", 1)),
            "ax_count": after_state.get("ax_count", self._latest_view.get("ax_count", 0)),
            "timing": res.get("timing") or {},
            "device": "manual-xy",
            "latency_ms": 0.0,
        })
        self.emit("log", {"level": "warn", "text": f"[接管点击] 精确点击 ({int(x)}, {int(y)}) → {after_state.get('url', '')}"})
        self.emit("state", self.state_snapshot())
        return {"ok": True, "result": res}

    def sync_live_browser(self) -> Dict[str, Any]:
        st = self.mcp.call_tool("browser_state", {})
        sc_args = {"tag": "sync", "include_image": False} if BROWSER_TARGET["mode"] == "mac" else {"tag": "sync"}
        sc = self.mcp.call_tool("browser_screenshot", sc_args)
        shot = sc.get("shot_path", "")
        self._latest_view.update({
            "url": st.get("url", ""),
            "title": st.get("title", ""),
            "after_shot": shot,
            "active_shot": shot,
            "frame_gen": st.get("frame_gen", self._latest_view.get("frame_gen", 1)),
            "ax_count": st.get("ax_count", self._latest_view.get("ax_count", 0)),
        })
        self.emit("state", self.state_snapshot())
        return {"ok": True, "state": st, "shot": shot}

    def update_sash_settings(self, strategy: Optional[str] = None, think_interval: Optional[int] = None, lower_window_size: Optional[int] = None):
        if strategy in ("sash_web_compact_upper", "lumine2_original", "full_history"):
            self.memory.strategy = strategy
        if think_interval is not None:
            self.memory.think_interval = max(1, min(6, int(think_interval)))
        if lower_window_size is not None:
            self.memory.lower_window_size = max(1, min(4, int(lower_window_size)))
        self.emit("state", self.state_snapshot())

    def reset_session(self):
        self._cancel_event.set()
        self._kill_active_proc()
        self.memory.reset()
        self._dsh_usage = {"inputTokens": 0, "outputTokens": 0, "cacheReadTokens": 0, "totalTokens": 0}
        self._current_goal = ""
        self._status = "idle"
        self.emit("log", {"level": "info", "text": "已清空 SASH 上下窗记忆与计数器"})
        self.emit("state", self.state_snapshot())

    def _kill_active_proc(self):
        proc = self._active_proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    def submit_command(self, text: str) -> Dict[str, Any]:
        text = text.strip()
        if not text:
            return {"ok": False, "error": "指令不能为空"}

        if self._running:
            # Skydive-style live mid-run interrupt & redirect!
            self._pending_interrupt = text
            self._cancel_event.set()
            self._kill_active_proc()
            self._status = "interrupted"
            self.emit("log", {"level": "warn", "text": f"⚡ 收到中途插话打断：「{text}」，正在终止当前 dsh 回合并立即改道..."})
            self.emit("state", self.state_snapshot())
            return {"ok": True, "mode": "interrupted_redirect"}

        threading.Thread(target=self._run_loop, args=(text, False), daemon=True).start()
        return {"ok": True, "mode": "started"}

    def stop_current(self):
        if self._running:
            self._pending_interrupt = None
            self._cancel_event.set()
            self._kill_active_proc()
            self._status = "idle"
            self.emit("log", {"level": "warn", "text": "⏹ 已手动暂停当前任务，等待新指令或接管"})
            self.emit("state", self.state_snapshot())

    def _build_sash_dsh_prompt(self, goal: str, live_state: Dict[str, Any], interrupted: bool) -> str:
        upper_lines = [
            f"- Step {u.step} [{u.mode}] {u.url_short} ({u.state_summary}) | Thought: {u.thought} | Action: {u.action} -> {u.delta}"
            for u in self.memory.upper[-12:]
        ]
        upper_block = "\n".join(upper_lines) if upper_lines else "（空，本轮为首步）"
        arena_str = json.dumps(live_state.get("arena_state") or {}, ensure_ascii=False)
        vis_excerpt = (live_state.get("visible_text") or "").strip()[:900]
        interrupt_note = "【用户刚刚中途插话改道，请优先执行最新目标，保留当前页面状态】\n" if interrupted else ""

        return (
            "你是运行在 Lumine2 SASH 网页双窗架构（sash_web_compact_upper）下的【大脑】。\n"
            "你必须通过 `mcp__dexter_browser__*` 工具驱动 0.81 上的持久化 Chromium 与双卡 Dexter-1 0.8B 小脑。\n"
            "严格遵守：\n"
            "1. 打开网页用 `mcp__dexter_browser__browser_open`；视觉点击优先用 `mcp__dexter_browser__browser_vclick`（instruction 参数写精准英文视觉描述）；若小图标/无文字按钮连续 2 次 `browser_vclick` 未命中，改用 `browser_click_xy(x, y)` 精确点坐标（1280x800 坐标系），严禁死循环重试；输入文字用 `browser_type`（支持中文）；上传本地图片用 `browser_upload(file_paths, selector)`（当前可用测试封面文件：`xhs-demo-cover.png`）；滚动用 `browser_scroll`；需要亲眼看当前画面时调用 `browser_screenshot`（直接返回画面）。\n"
            "2. 如果目标明确要求从头演示 CloudConsole 4 步全流程（暗黑模式并保存），先 `browser_open(\"http://127.0.0.1:18787/arena.html\")` 重置页面，再依次用 `browser_vclick` 点击 Security → Enable Dark Mode → Save Changes → Confirm Save。\n"
            "3. 尽量直接连续调用工具完成目标，不要多调用多余的 `browser_screenshot` 或 `browser_state`（每次点击/上传已自动回传截图与状态）。\n"
            "4. 安全红线：在小红书、公众号等真实外部平台操作时，除非用户本条指令明确要求「立即公开发布」，否则填完素材/标题/正文后只保存草稿或停在发布按钮前汇报，绝不擅自点击最终发布按钮。\n"
            "5. 完成后用一句简短中文汇报结果。\n\n"
            f"{interrupt_note}"
            f"=== SASH 上窗（精简长期记忆 · 仅 URL/状态摘要+Thought+Action）===\n{upper_block}\n\n"
            f"=== SASH 下窗（当前实时页面状态）===\n"
            f"URL: {live_state.get('url', '')}\n"
            f"Title: {live_state.get('title', '')}\n"
            f"ArenaState: {arena_str}\n"
            f"VisibleText:\n{vis_excerpt}\n\n"
            f"=== 用户当前文字指令 ===\n{goal}\n"
        )

    def _run_dsh_turn(self, goal: str, interrupted: bool):
        self._status = "thinking"
        self.emit("log", {
            "level": "brain",
            "text": f"[dsh 大脑] 注入 SASH 上窗({len(self.memory.upper)}条精简记忆) + 下窗实时态 → DeepSeek 规划",
        })
        self.emit("state", self.state_snapshot())

        live_state = self.mcp.call_tool("browser_state", {})
        prompt = self._build_sash_dsh_prompt(goal, live_state, interrupted)
        remote_cmd = f"'{REMOTE_ISOLATED_DSH_MAC if BROWSER_TARGET['mode'] == 'mac' else REMOTE_ISOLATED_DSH}'"

        proc = subprocess.Popen(
            ["ssh", "-o", "BatchMode=yes", REMOTE_SSH_HOST, remote_cmd],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._active_proc = proc
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(prompt)
        proc.stdin.close()

        pending_calls: Dict[str, Dict[str, Any]] = {}
        latest_thought = f"dsh 规划：{goal[:36]}"
        turn_action_idx = 0

        for raw_line in proc.stdout:
            if self._cancel_event.is_set():
                break
            line = raw_line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue

            etype = ev.get("type")
            if etype == "thinking":
                txt = (ev.get("text") or "").strip()
                if txt:
                    latest_thought = txt.replace("\n", " ")[:120]
                    self.emit("log", {"level": "brain", "text": f"[dsh 思考] {latest_thought}"})

            elif etype == "tool_call":
                cid = ev.get("callId", "")
                tool = ev.get("tool", "")
                inp = ev.get("input") or {}
                pending_calls[cid] = {"tool": tool, "input": inp}
                short_tool = tool.replace("mcp__dexter_browser__", "")
                detail = inp.get("instruction") or inp.get("url") or inp.get("text") or inp.get("file_paths") or inp.get("direction") or (f"({inp.get('x')},{inp.get('y')})" if "x" in inp else "")
                self._status = "executing"
                self.emit("log", {"level": "exec", "text": f"[dsh → MCP] {short_tool}({str(detail)[:68]})"})
                self.emit("state", self.state_snapshot())

            elif etype == "tool_result":
                cid = ev.get("callId", "")
                call_info = pending_calls.get(cid, {})
                tool_name = call_info.get("tool", "")
                short_tool = tool_name.replace("mcp__dexter_browser__", "")
                inp = call_info.get("input") or {}
                res_str = ev.get("result") or ""
                try:
                    res = json.loads(res_str) if isinstance(res_str, str) else res_str
                except Exception:
                    res = {"raw": str(res_str)[:200]}

                if not isinstance(res, dict) or not tool_name.startswith("mcp__dexter_browser__"):
                    continue

                dex = res.get("dexter") or {}
                after_state = res.get("after_state") or (res if "url" in res else self.mcp.call_tool("browser_state", {}))
                before_shot = res.get("before_shot", "")
                after_shot = res.get("after_shot") or res.get("shot_path", "")
                if not after_shot and short_tool in ("browser_open", "browser_type", "browser_scroll"):
                    try:
                        sc = self.mcp.call_tool("browser_screenshot", {"tag": f"dsh{self.memory.step_count + 1}"})
                        after_shot = sc.get("shot_path", "")
                    except Exception:
                        pass

                if "x" in dex and "y" in dex:
                    coords = (float(dex["x"]), float(dex["y"]))
                elif isinstance(res.get("coords"), list) and len(res["coords"]) == 2:
                    coords = (float(res["coords"][0]), float(res["coords"][1]))
                else:
                    coords = None
                device = dex.get("device", "dsh→mcp")
                latency = float(dex.get("latency_ms") or 0.0)
                probs = dex.get("task_status_probs")

                if res.get("guardian_required"):
                    self._pending_guardian = res.get("guardian")
                    self._latest_view.update({
                        "before_shot": res.get("before_shot", ""),
                        "active_shot": res.get("before_shot", ""),
                        "coords": res.get("coords"),
                        "box": res.get("box"),
                        "target_label": (res.get("guardian") or {}).get("target_label", ""),
                    })
                    self.emit("state", self.state_snapshot())
                    continue

                if res.get("timing"):
                    self._last_timing = res["timing"]

                if before_shot and coords:
                    self._latest_view.update({
                        "url": after_state.get("url", ""),
                        "title": after_state.get("title", ""),
                        "before_shot": before_shot,
                        "after_shot": after_shot,
                        "active_shot": before_shot,
                        "coords": list(coords),
                        "box": res.get("box"),
                        "target_label": res.get("target_label", ""),
                        "frame_gen": after_state.get("frame_gen", self._latest_view.get("frame_gen", 1)),
                        "ax_count": after_state.get("ax_count", self._latest_view.get("ax_count", 0)),
                        "timing": res.get("timing") or {},
                        "device": device,
                        "latency_ms": round(latency, 1),
                        "last_instruction": inp.get("instruction", short_tool),
                        "task_status_probs": probs,
                    })
                    self.emit("state", self.state_snapshot())
                    time.sleep(0.45)

                if after_shot or after_state.get("url"):
                    self._latest_view.update({
                        "url": after_state.get("url", self._latest_view.get("url", "")),
                        "title": after_state.get("title", self._latest_view.get("title", "")),
                        "before_shot": before_shot or self._latest_view.get("before_shot", ""),
                        "after_shot": after_shot or self._latest_view.get("after_shot", ""),
                        "active_shot": after_shot or self._latest_view.get("active_shot", ""),
                        "coords": list(coords) if coords else None,
                        "device": device,
                        "latency_ms": round(latency, 1),
                        "last_instruction": inp.get("instruction", short_tool),
                        "task_status_probs": probs,
                    })

                if short_tool != "browser_state":
                    turn_action_idx += 1
                    step_mode = "interrupt" if (interrupted and turn_action_idx == 1) else ("slow_think" if turn_action_idx == 1 else "fast_exec")
                    arena_after = after_state.get("arena_state") or {}
                    delta = (
                        f"tab={arena_after.get('active_tab')}, dark={arena_after.get('dark_mode')}, saved={arena_after.get('confirmed')}"
                        if arena_after
                        else f"URL -> {SashWebMemory._shorten_url(after_state.get('url', ''))}"
                    )
                    action_label = f"{short_tool}: {(inp.get('instruction') or inp.get('url') or inp.get('text') or inp.get('direction') or '')[:42]}"
                    step_thought = latest_thought if latest_thought else f"沿用上窗规划 → {action_label}"
                    latest_thought = ""
                    rec = self.memory.record_step(
                        mode=step_mode,
                        url=after_state.get("url", ""),
                        title=after_state.get("title", ""),
                        visible_text=after_state.get("visible_text", ""),
                        arena_state=arena_after,
                        thought=step_thought,
                        action=action_label,
                        delta=delta,
                        before_shot=before_shot,
                        after_shot=after_shot,
                        device=device,
                        latency_ms=latency,
                        coords=coords,
                    )
                    coord_str = f" @ ({coords[0]:.0f}, {coords[1]:.0f}) [{device} · {latency:.0f}ms]" if coords else ""
                    self.emit("log", {
                        "level": "ok",
                        "text": f"✓ Step {rec.step} 完成{coord_str} → {delta}（上窗精简沉淀 {rec.upper_tokens} tok）",
                    })
                    self.emit("state", self.state_snapshot())

            elif etype == "status" and ev.get("phase") == "step_end":
                usage = ev.get("usage") or {}
                for k in ("inputTokens", "outputTokens", "cacheReadTokens", "totalTokens"):
                    self._dsh_usage[k] = self._dsh_usage.get(k, 0) + int(usage.get(k) or 0)
                self.emit("state", self.state_snapshot())

            elif etype == "final":
                ans = (ev.get("text") or "").strip()
                if ans:
                    self.emit("log", {"level": "ok", "text": f"🏁 [dsh 验收结论] {ans[:180]}"})

        try:
            proc.wait(timeout=5)
        except Exception:
            self._kill_active_proc()
        self._active_proc = None

    def _run_loop(self, goal: str, interrupted: bool):
        self._running = True
        self._cancel_event.clear()
        self._current_goal = goal
        try:
            while True:
                if BRAIN_CONFIG["engine"] == "dsh":
                    self._run_dsh_turn(goal, interrupted)
                    if self._pending_interrupt:
                        goal = self._pending_interrupt
                        self._pending_interrupt = None
                        self._cancel_event.clear()
                        interrupted = True
                        self._current_goal = goal
                        continue
                    break

                # Direct / OpenAI-compatible fast mode
                self._status = "thinking"
                self.emit("log", {
                    "level": "brain",
                    "text": f"🧠 [慢思考] 大脑读取 SASH 上窗({len(self.memory.upper)}条精简摘要) + 下窗实时状态，规划「{goal}」...",
                })
                self.emit("state", self.state_snapshot())

                live_state = self.mcp.call_tool("browser_state", {})
                plan_obj = AdaptiveBrainPlanner.plan(goal, self.memory, live_state, interrupted=interrupted)
                thought = plan_obj["thought"]
                steps = plan_obj["plan"]
                source = plan_obj.get("source", "SASH Planner")

                self.emit("log", {"level": "brain", "text": f"💡 [{source}] {thought}（共 {len(steps)} 步快执行队列）"})

                for idx, item in enumerate(steps):
                    if self._cancel_event.is_set():
                        break

                    tool = item["tool"]
                    args = item.get("args", {})
                    label = item.get("label", tool)
                    step_mode = "interrupt" if (interrupted and idx == 0) else ("slow_think" if idx == 0 else "fast_exec")
                    self._status = "executing"
                    self.emit("log", {
                        "level": "exec",
                        "text": f"⚡ [{'慢思考首步' if idx == 0 else f'快执行 {idx+1}/{len(steps)}'}] {label}...",
                    })
                    self.emit("state", self.state_snapshot())

                    res = self.mcp.call_tool(tool, args)
                    dex = res.get("dexter") or {}
                    after_state = res.get("after_state") or self.mcp.call_tool("browser_state", {})
                    before_shot = res.get("before_shot", "")
                    after_shot = res.get("after_shot", "")
                    if not after_shot:
                        sc = self.mcp.call_tool("browser_screenshot", {"tag": f"step{self.memory.step_count + 1}"})
                        after_shot = sc.get("shot_path", "")

                    if "x" in dex and "y" in dex:
                        coords = (float(dex["x"]), float(dex["y"]))
                    elif isinstance(res.get("coords"), list) and len(res["coords"]) == 2:
                        coords = (float(res["coords"][0]), float(res["coords"][1]))
                    else:
                        coords = None
                    device = dex.get("device", "chromium-mcp")
                    latency = float(dex.get("latency_ms") or res.get("_mcp_latency_ms") or 0.0)
                    probs = dex.get("task_status_probs")

                    # First show the red crosshair target on before_shot (Skydive visual annotation!)
                    if before_shot and coords:
                        self._latest_view.update({
                            "url": after_state.get("url", ""),
                            "title": after_state.get("title", ""),
                            "before_shot": before_shot,
                            "after_shot": after_shot,
                            "active_shot": before_shot,
                            "coords": list(coords),
                            "device": device,
                            "latency_ms": round(latency, 1),
                            "last_instruction": args.get("instruction", label),
                            "task_status_probs": probs,
                        })
                        self.emit("annotation", {
                            "coords": list(coords),
                            "device": device,
                            "latency_ms": round(latency, 1),
                            "label": label,
                            "before_shot": before_shot,
                            "after_shot": after_shot,
                        })
                        self.emit("state", self.state_snapshot())
                        # Brief Skydive visual beat so viewers clearly see the crosshair hit before showing result
                        time.sleep(0.55)

                    # Flip to live after_shot
                    self._latest_view.update({
                        "url": after_state.get("url", ""),
                        "title": after_state.get("title", ""),
                        "before_shot": before_shot,
                        "after_shot": after_shot,
                        "active_shot": after_shot,
                        "coords": list(coords) if coords else None,
                        "device": device,
                        "latency_ms": round(latency, 1),
                        "last_instruction": args.get("instruction", label),
                        "task_status_probs": probs,
                    })

                    arena_after = after_state.get("arena_state") or {}
                    delta = (
                        f"tab={arena_after.get('active_tab')}, dark={arena_after.get('dark_mode')}, saved={arena_after.get('confirmed')}"
                        if arena_after
                        else f"URL -> {SashWebMemory._shorten_url(after_state.get('url', ''))}"
                    )

                    rec = self.memory.record_step(
                        mode=step_mode,
                        url=after_state.get("url", ""),
                        title=after_state.get("title", ""),
                        visible_text=after_state.get("visible_text", ""),
                        arena_state=arena_after,
                        thought=thought if idx == 0 else "沿用上窗规划 · 跳过重思考直调小脑",
                        action=label,
                        delta=delta,
                        before_shot=before_shot,
                        after_shot=after_shot,
                        device=device,
                        latency_ms=latency,
                        coords=coords,
                    )

                    coord_str = f" @ ({coords[0]:.0f}, {coords[1]:.0f}) [{device} · {latency:.0f}ms]" if coords else f" [{latency:.0f}ms]"
                    self.emit("log", {
                        "level": "ok",
                        "text": f"✓ Step {rec.step} 完成{coord_str} → {delta}（上窗仅占 {rec.upper_tokens} tok）",
                    })
                    self.emit("state", self.state_snapshot())

                # Check if user interrupted with a brand-new redirect instruction!
                if self._pending_interrupt:
                    goal = self._pending_interrupt
                    self._pending_interrupt = None
                    self._cancel_event.clear()
                    interrupted = True
                    self._current_goal = goal
                    continue
                break

            if not self._cancel_event.is_set():
                self.emit("log", {"level": "ok", "text": f"🏁 指令「{goal}」全部执行完毕，随时可输入下一步或打断。"})
        except Exception as e:
            self.emit("log", {"level": "err", "text": f"❌ 执行异常：{e}"})
        finally:
            self._running = False
            self._status = "idle"
            self.emit("state", self.state_snapshot())


CONTROLLER = SkydiveAgentController()


# ---------------------------------------------------------------------------
# 5. HTTP + SSE Server
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any):
        # Quiet clean logs (never log credentials)
        return

    def _send_json(self, obj: Any, status: int = 200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/api/health":
            return self._send_json(CONTROLLER.mcp.check_health())

        if path == "/api/state":
            return self._send_json(CONTROLLER.state_snapshot())

        if path == "/api/sync":
            try:
                return self._send_json(CONTROLLER.sync_live_browser())
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, status=500)

        if path == "/api/frame":
            if BROWSER_TARGET["mode"] != "mac":
                return self._send_json({"ok": False, "error": "Live frame only in Mac mode"}, status=404)
            try:
                base = LOCAL_MCP_URL.rsplit("/mcp", 1)[0]
                with urllib.request.urlopen(f"{base}/frame.jpg", timeout=5) as r:
                    jpg = r.read()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpg)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(jpg)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=502)
            return

        if path == "/api/shot":
            shot_path = (qs.get("path") or [""])[0]
            try:
                png = fetch_remote_shot(shot_path)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png)))
                self.send_header("Cache-Control", "public, max-age=300")
                self.end_headers()
                self.wfile.write(png)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/events":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = CONTROLLER.subscribe()
            try:
                init_msg = json.dumps({"type": "state", "data": CONTROLLER.state_snapshot()}, ensure_ascii=False)
                self.wfile.write(f"data: {init_msg}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        msg = q.get(timeout=15)
                        self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
            except Exception:
                pass
            finally:
                CONTROLLER.unsubscribe(q)
            return

        # Serve static files
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        target = (STATIC_DIR / rel).resolve()
        if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
            return self._send_json({"error": "Not Found"}, status=404)
        mime, _ = mimetypes.guess_type(str(target))
        data = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", (mime or "application/octet-stream") + ("; charset=utf-8" if (mime or "").startswith("text/") else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json()
        except Exception:
            return self._send_json({"ok": False, "error": "Invalid JSON"}, status=400)

        if path == "/api/command":
            return self._send_json(CONTROLLER.submit_command(body.get("text", "")))

        if path == "/api/stop":
            CONTROLLER.send_nack()
            return self._send_json({"ok": True})

        if path == "/api/nack":
            return self._send_json(CONTROLLER.send_nack())

        if path == "/api/guardian/resolve":
            try:
                return self._send_json(CONTROLLER.resolve_guardian(body.get("decision", "reject")))
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, status=502)

        if path == "/api/reset":
            CONTROLLER.reset_session()
            return self._send_json({"ok": True})

        if path == "/api/sash":
            CONTROLLER.update_sash_settings(
                strategy=body.get("strategy"),
                think_interval=body.get("think_interval"),
                lower_window_size=body.get("lower_window_size"),
            )
            return self._send_json({"ok": True, "telemetry": CONTROLLER.memory.build_projection_curve(50)})

        if path == "/api/brain":
            engine = (body.get("engine") or "").strip()
            if engine in ("dsh", "direct", "openai"):
                BRAIN_CONFIG["engine"] = engine
                if engine == "dsh":
                    BRAIN_CONFIG["enabled"] = False
                    CONTROLLER.emit("log", {"level": "brain", "text": "🧠 已切换为 0.81 真实 dsh 大脑（DeepSeek + dexter_browser MCP）"})
                elif engine == "direct":
                    BRAIN_CONFIG["enabled"] = False
                    CONTROLLER.emit("log", {"level": "info", "text": "⚡ 已切换为极速直连模式（跳过 dsh 冷启，直调 0.81 MCP + Dexter）"})
                CONTROLLER.emit("state", CONTROLLER.state_snapshot())
                return self._send_json({"ok": True, "brain_engine": BRAIN_CONFIG["engine"], "brain_model": BRAIN_CONFIG["model"]})

            base_url = (body.get("base_url") or "").strip()
            api_key = (body.get("api_key") or "").strip()
            model = (body.get("model") or "deepseek-chat").strip()
            if base_url and api_key:
                BRAIN_CONFIG.update({"engine": "openai", "base_url": base_url, "api_key": api_key, "model": model, "enabled": True})
                CONTROLLER.emit("log", {"level": "brain", "text": f"🧠 已接入自定义大脑 LLM：{model}（SASH 精简上窗喂入）"})
            else:
                BRAIN_CONFIG.update({"engine": "dsh", "enabled": False})
                CONTROLLER.emit("log", {"level": "brain", "text": "🧠 已切回 0.81 真实 dsh 大脑（DeepSeek + MCP）"})
            CONTROLLER.emit("state", CONTROLLER.state_snapshot())
            return self._send_json({"ok": True, "brain_engine": BRAIN_CONFIG["engine"], "brain_llm_enabled": BRAIN_CONFIG["enabled"], "brain_model": BRAIN_CONFIG["model"]})

        if path == "/api/direct-click":
            # Exact sub-second CDP pixel click in 1280x800 space for human takeover
            x = float(body.get("x", 0))
            y = float(body.get("y", 0))
            try:
                return self._send_json(CONTROLLER.direct_click_xy(x, y))
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, status=502)

        return self._send_json({"error": "Not Found"}, status=404)


def main():
    port = int(os.environ.get("PORT", "8090"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"SASH x Dexter-1 Skydive Cockpit listening on http://127.0.0.1:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
