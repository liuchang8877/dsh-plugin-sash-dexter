#!/usr/bin/env python3
"""
Test 01: Verify Dexter-1 0.8B OpenAI-compatible gateway health & visual grounding latency.
Usage:
  export DEXTER_V1_URL=http://<gpu-server-ip>:8787/v1
  export DEXTER_API_KEY=sk-dexter-replace-me
  python3 examples/test_01_dexter_api.py
"""
import base64
import io
import json
import os
import time
import urllib.request
from PIL import Image, ImageDraw

BASE_URL = os.environ.get("DEXTER_V1_URL", "http://127.0.0.1:8787/v1").rstrip("/")
API_KEY = os.environ.get("DEXTER_API_KEY", "")
if not API_KEY:
    raise SystemExit("Please export DEXTER_API_KEY before running.")

# 1. Check /v1/models
req = urllib.request.Request(f"{BASE_URL}/models", headers={"Authorization": f"Bearer {API_KEY}"})
with urllib.request.urlopen(req, timeout=10) as r:
    models = json.loads(r.read().decode("utf-8"))
print("[1/2] /v1/models:", [m["id"] for m in models.get("data", [])])

# 2. Generate a clean 1280x800 synthetic UI screen with a Save button at (960, 620)
img = Image.new("RGB", (1280, 800), (245, 247, 250))
draw = ImageDraw.Draw(img)
draw.rounded_rectangle((860, 590, 1060, 650), radius=10, fill=(13, 110, 110))
draw.text((925, 612), "Save Changes", fill=(255, 255, 255))
buf = io.BytesIO()
img.save(buf, format="JPEG", quality=90)
b64 = base64.b64encode(buf.getvalue()).decode("ascii")

payload = {
    "model": "dexter-1-0.8b",
    "temperature": 0.0,
    "messages": [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Click the Save Changes button"},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
            ],
        }
    ],
}
t0 = time.perf_counter()
req2 = urllib.request.Request(
    f"{BASE_URL}/chat/completions",
    data=json.dumps(payload).encode("utf-8"),
    headers={"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"},
    method="POST",
)
with urllib.request.urlopen(req2, timeout=30) as r:
    res = json.loads(r.read().decode("utf-8"))
dt_ms = (time.perf_counter() - t0) * 1000.0
dex = res.get("dexter") or {}
content = res.get("choices", [{}])[0].get("message", {}).get("content", "")
if content:
    try:
        dex = {**json.loads(content), **dex}
    except Exception:
        pass
print(f"[2/2] Grounding OK in {dt_ms:.1f}ms -> coords=({dex.get('x')}, {dex.get('y')}) device={dex.get('device')}")
