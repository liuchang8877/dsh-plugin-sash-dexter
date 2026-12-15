"""OpenAI-compatible HTTP API Gateway for Dexter-1 0.8B VLA mouse policy."""

from __future__ import annotations

import asyncio
import base64
import gc
import hmac
import io
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import torch
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from PIL import Image

import dexter_model.inference as dexter_inf
from dexter_server.config import CAPTURE_SIZES
from dexter_server.runner import Fire, ModelRunner

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("dexter-openai")

NATIVE_SIZES: tuple[tuple[int, int], ...] = tuple((s.width, s.height) for s in CAPTURE_SIZES)
STATUS_LABELS = ("in_progress", "complete", "impossible")


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip("\x27\"")
        os.environ.setdefault(k, v)


load_dotenv(Path(__file__).with_name(".env"))

API_KEYS: tuple[str, ...] = tuple(
    k.strip() for k in os.environ.get("DEXTER_API_KEYS", "").split(",") if k.strip()
)
MODEL_DIR = Path(os.environ.get("DEXTER_MODEL_DIR", str(Path.home() / "dexter-test/model")))
MODEL_ID = os.environ.get("DEXTER_MODEL_ID", "dexter-1-0.8b")
DEVICES: tuple[str, ...] = tuple(
    d.strip() for d in os.environ.get("DEXTER_DEVICES", "cuda:0").split(",") if d.strip()
)
DTYPE_MODE = os.environ.get("DEXTER_DTYPE", "auto").lower()
DEFAULT_TWO_STEP = os.environ.get("DEXTER_TWO_STEP_FOVEA", "true").lower() in ("1", "true", "yes")


def configure_autocast_dtype() -> str:
    """Use native FP16 Tensor Cores on SM < 8.0 (e.g. Turing Quadro RTX 4000) for 2.4x speedup."""
    use_fp16 = DTYPE_MODE == "fp16"
    if DTYPE_MODE == "auto" and torch.cuda.is_available():
        major, _minor = torch.cuda.get_device_capability(0)
        use_fp16 = major < 8
    if use_fp16:
        orig_autocast = torch.autocast

        def fp16_autocast(device_type, dtype=None, *args, **kwargs):
            if device_type == "cuda" and dtype == torch.bfloat16:
                dtype = torch.float16
            return orig_autocast(device_type, dtype, *args, **kwargs)

        dexter_inf.torch.autocast = fp16_autocast
        return "float16"
    return "bfloat16"


@dataclass
class GPUWorker:
    device: str
    runner: ModelRunner
    requests_served: int = 0
    busy: bool = False


@dataclass(frozen=True)
class PreparedFrame:
    jpeg_bytes: bytes
    orig_w: int
    orig_h: int
    target_w: int
    target_h: int
    scale: float
    pad_x: int
    pad_y: int

    def map_point_to_orig(self, norm_x: float, norm_y: float) -> tuple[float, float, float, float]:
        tx = norm_x * self.target_w
        ty = norm_y * self.target_h
        ox = min(max((tx - self.pad_x) / self.scale, 0.0), float(self.orig_w))
        oy = min(max((ty - self.pad_y) / self.scale, 0.0), float(self.orig_h))
        return ox, oy, ox / max(self.orig_w, 1), oy / max(self.orig_h, 1)

    def map_orig_norm_to_target_norm(self, onx: float, ony: float) -> tuple[float, float]:
        ox = onx * self.orig_w
        oy = ony * self.orig_h
        tx = ox * self.scale + self.pad_x
        ty = oy * self.scale + self.pad_y
        return (
            min(max(tx / self.target_w, 0.0), 1.0),
            min(max(ty / self.target_h, 0.0), 1.0),
        )


def pick_native_size(w: int, h: int) -> tuple[int, int]:
    if (w, h) in NATIVE_SIZES:
        return (w, h)
    ar = w / max(h, 1)
    return min(NATIVE_SIZES, key=lambda sz: abs((sz[0] / sz[1]) - ar))


def prepare_image(raw_bytes: bytes) -> PreparedFrame:
    im = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    ow, oh = im.size
    tw, th = pick_native_size(ow, oh)
    if (ow, oh) == (tw, th):
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=92)
        return PreparedFrame(buf.getvalue(), ow, oh, tw, th, 1.0, 0, 0)

    scale = min(tw / ow, th / oh)
    nw = max(1, int(round(ow * scale)))
    nh = max(1, int(round(oh * scale)))
    resized = im.resize((nw, nh), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (tw, th), (0, 0, 0))
    px = (tw - nw) // 2
    py = (th - nh) // 2
    canvas.paste(resized, (px, py))
    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=92)
    return PreparedFrame(buf.getvalue(), ow, oh, tw, th, scale, px, py)


async def decode_image_ref(url: str) -> bytes:
    if url.startswith("data:"):
        _, _, b64 = url.partition(",")
        return base64.b64decode(b64)
    if url.startswith("http://") or url.startswith("https://"):
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.content
    return base64.b64decode(url)


def make_fire(jpegs: list[bytes], task: str, cursor_xy: tuple[float, float]) -> Fire:
    cx, cy = cursor_xy
    states = [[cx, cy, 0.0, 0.0, 0.0] for _ in range(60)]
    times = [round(i / 30.0, 4) for i in range(60)]
    return Fire(
        jpegs=jpegs,
        states=states,
        times=times,
        instruction_start=0.0,
        task=task,
    )


def classify_action(actions_chunk) -> str:
    row0 = actions_chunk[0]
    left0, right0, scroll0 = float(row0[2]), float(row0[3]), float(row0[4])
    if left0 >= 0.5:
        if len(actions_chunk) >= 3 and float(actions_chunk[2][2]) >= 0.5 and float(actions_chunk[1][2]) < 0.5:
            return "double_click"
        return "click"
    if right0 >= 0.5:
        return "right_click"
    if scroll0 >= 0.5:
        return "scroll_up"
    if scroll0 <= -0.5:
        return "scroll_down"
    return "move"


class GatewayState:
    def __init__(self) -> None:
        self.dtype: str = "bfloat16"
        self.pool: asyncio.Queue[GPUWorker] = asyncio.Queue()
        self.workers: list[GPUWorker] = []
        self.ready: bool = False


state = GatewayState()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    state.dtype = configure_autocast_dtype()
    log.info("Starting Dexter OpenAI Gateway | devices=%s | dtype=%s | model=%s", DEVICES, state.dtype, MODEL_DIR)

    # Warmup dummy 1280x800 frame
    dummy = Image.new("RGB", (1280, 800), (24, 24, 24))
    buf = io.BytesIO()
    dummy.save(buf, format="JPEG", quality=85)
    dummy_jpg = buf.getvalue()

    for dev in DEVICES:
        t0 = time.perf_counter()
        log.info("Loading ModelRunner on %s ...", dev)
        runner = ModelRunner.load(MODEL_DIR, device=dev, capture_sizes=CAPTURE_SIZES)
        gc.collect()
        log.info("Loaded on %s in %.1fs; running warmup step on worker thread...", dev, time.perf_counter() - t0)
        t1 = time.perf_counter()
        await runner.fire(make_fire([dummy_jpg, dummy_jpg], "Click the button", (0.5, 0.5)))
        log.info("Warmup on %s finished in %.1fms", dev, (time.perf_counter() - t1) * 1000.0)
        w = GPUWorker(device=dev, runner=runner)
        state.workers.append(w)
        await state.pool.put(w)

    state.ready = True
    log.info("Dexter OpenAI Gateway READY on %d GPU worker(s).", len(state.workers))
    yield
    state.ready = False


app = FastAPI(title="Dexter-1 OpenAI-Compatible API", version="1.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def openai_error(status_code: int, message: str, err_type: str = "invalid_request_error", code: str | None = None):
    return JSONResponse(
        status_code=status_code,
        content={"error": {"message": message, "type": err_type, "param": None, "code": code}},
    )


def verify_auth(authorization: str | None) -> None:
    if not API_KEYS:
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Authorization: Bearer <API_KEY>")
    token = authorization[7:].strip()
    if not any(hmac.compare_digest(token, k) for k in API_KEYS):
        raise HTTPException(status_code=401, detail="Incorrect API key provided.")


@app.exception_handler(HTTPException)
async def http_exc_handler(_request: Request, exc: HTTPException):
    code = "invalid_api_key" if exc.status_code == 401 else None
    err_type = "authentication_error" if exc.status_code == 401 else "invalid_request_error"
    return openai_error(exc.status_code, str(exc.detail), err_type=err_type, code=code)


@app.get("/health")
async def health():
    gpus = []
    if torch.cuda.is_available():
        for i in range(torch.cuda.device_count()):
            free, total = torch.cuda.mem_get_info(i)
            gpus.append({
                "index": i,
                "name": torch.cuda.get_device_name(i),
                "vram_used_mb": round((total - free) / 1048576, 1),
                "vram_total_mb": round(total / 1048576, 1),
            })
    return {
        "status": "ok" if state.ready else "loading",
        "model": MODEL_ID,
        "devices": list(DEVICES),
        "dtype": state.dtype,
        "two_step_fovea_default": DEFAULT_TWO_STEP,
        "workers": [
            {"device": w.device, "busy": w.busy, "requests_served": w.requests_served}
            for w in state.workers
        ],
        "gpus": gpus,
    }


@app.get("/v1/models")
async def list_models(authorization: str | None = Header(default=None)):
    verify_auth(authorization)
    now = int(time.time())
    return {
        "object": "list",
        "data": [
            {
                "id": MODEL_ID,
                "object": "model",
                "created": now,
                "owned_by": "steelman-labs-local",
            }
        ],
    }


@app.get("/v1/models/{model_id}")
async def get_model(model_id: str, authorization: str | None = Header(default=None)):
    verify_auth(authorization)
    if model_id != MODEL_ID:
        raise HTTPException(status_code=404, detail=f"Model {model_id!r} not found")
    return {
        "id": MODEL_ID,
        "object": "model",
        "created": int(time.time()),
        "owned_by": "steelman-labs-local",
    }


async def extract_task_and_images(messages: list[dict[str, Any]]) -> tuple[str, list[bytes]]:
    texts: list[str] = []
    image_urls: list[str] = []
    for msg in messages:
        if msg.get("role") not in ("user", "developer", "system"):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            if msg.get("role") == "user" and content.strip():
                texts.append(content.strip())
        elif isinstance(content, list):
            msg_texts = []
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype in ("text", "input_text") and part.get("text"):
                    msg_texts.append(str(part["text"]).strip())
                elif ptype in ("image_url", "input_image"):
                    iu = part.get("image_url")
                    if isinstance(iu, dict) and iu.get("url"):
                        image_urls.append(str(iu["url"]))
                    elif isinstance(iu, str):
                        image_urls.append(iu)
            if msg.get("role") == "user" and msg_texts:
                texts.append(" ".join(msg_texts))

    task = texts[-1] if texts else "Click the target element"
    raw_images = [await decode_image_ref(u) for u in image_urls[-2:]]
    return task, raw_images


def build_completion_response(
    *,
    req_id: str,
    created: int,
    model_name: str,
    content_str: str,
    tools: list[dict[str, Any]] | None,
    prompt_tokens: int,
    completion_tokens: int,
) -> dict[str, Any]:
    if tools:
        tool0 = tools[0]
        fn = tool0.get("function", {}) if isinstance(tool0, dict) else {}
        fn_name = fn.get("name") or "mouse_action"
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": f"call_{uuid.uuid4().hex[:20]}",
                    "type": "function",
                    "function": {"name": fn_name, "arguments": content_str},
                }
            ],
        }
        finish_reason = "tool_calls"
    else:
        message = {"role": "assistant", "content": content_str}
        finish_reason = "stop"

    return {
        "id": req_id,
        "object": "chat.completion",
        "created": created,
        "model": model_name,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def make_sse_stream(resp_obj: dict[str, Any]):
    req_id = resp_obj["id"]
    created = resp_obj["created"]
    model_name = resp_obj["model"]
    choice = resp_obj["choices"][0]
    msg = choice["message"]
    finish_reason = choice["finish_reason"]

    async def gen():
        first_delta: dict[str, Any] = {"role": "assistant"}
        if msg.get("content") is not None:
            first_delta["content"] = msg["content"]
        if msg.get("tool_calls") is not None:
            first_delta["tool_calls"] = [
                {**tc, "index": i} for i, tc in enumerate(msg["tool_calls"])
            ]
        chunk1 = {
            "id": req_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model_name,
            "choices": [{"index": 0, "delta": first_delta, "finish_reason": None}],
        }
        yield f"data: {json.dumps(chunk1, ensure_ascii=False)}\n\n"
        chunk2 = {
            "id": req_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model_name,
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
        }
        yield f"data: {json.dumps(chunk2, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.post("/v1/chat/completions")
async def chat_completions(request: Request, authorization: str | None = Header(default=None)):
    verify_auth(authorization)
    if not state.ready:
        raise HTTPException(status_code=503, detail="Model is still warming up, retry shortly.")

    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}")

    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise HTTPException(status_code=400, detail="messages must be a non-empty list")

    req_model = body.get("model") or MODEL_ID
    stream = bool(body.get("stream", False))
    tools = body.get("tools")
    req_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())

    task, raw_images = await extract_task_and_images(messages)

    # Friendly response for text-only connectivity checks from OpenAI clients
    if not raw_images:
        ping_reply = json.dumps(
            {
                "status": "ready",
                "model": MODEL_ID,
                "message": "Dexter-1 0.8B vision-action gateway is online. Send an image_url screenshot + mouse instruction to predict coordinates.",
            },
            ensure_ascii=False,
        )
        resp_obj = build_completion_response(
            req_id=req_id,
            created=created,
            model_name=req_model,
            content_str=ping_reply,
            tools=None,
            prompt_tokens=max(1, len(task) // 4),
            completion_tokens=len(ping_reply) // 4,
        )
        return make_sse_stream(resp_obj) if stream else resp_obj

    try:
        frames = [prepare_image(b) for b in raw_images]
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to decode input image: {exc}")

    latest_frame = frames[-1]
    jpegs = [frames[0].jpeg_bytes, frames[-1].jpeg_bytes] if len(frames) == 2 else [latest_frame.jpeg_bytes, latest_frame.jpeg_bytes]

    # Optional Dexter parameters (either top-level or inside extra_body)
    extra = body.get("extra_body") if isinstance(body.get("extra_body"), dict) else {}
    raw_cursor = body.get("cursor_xy", extra.get("cursor_xy"))
    two_step = body.get("two_step_fovea", extra.get("two_step_fovea"))
    if two_step is None:
        two_step = DEFAULT_TWO_STEP and (raw_cursor is None)

    if isinstance(raw_cursor, (list, tuple)) and len(raw_cursor) == 2:
        cx, cy = float(raw_cursor[0]), float(raw_cursor[1])
        if cx > 1.0 or cy > 1.0:
            cx /= max(latest_frame.orig_w, 1)
            cy /= max(latest_frame.orig_h, 1)
        start_cursor = latest_frame.map_orig_norm_to_target_norm(cx, cy)
    else:
        start_cursor = (0.5, 0.5)

    worker = await state.pool.get()
    worker.busy = True
    t0 = time.perf_counter()
    try:
        res1 = await worker.runner.fire(make_fire(jpegs, task, start_cursor))
        steps_run = 1
        final_res = res1
        if two_step:
            p1 = (float(res1.pointer_xy[0]), float(res1.pointer_xy[1]))
            final_res = await worker.runner.fire(make_fire(jpegs, task, p1))
            steps_run = 2
        worker.requests_served += 1
    except Exception as exc:
        log.exception("Inference failed")
        raise HTTPException(status_code=500, detail=f"Inference error: {exc}")
    finally:
        worker.busy = False
        await state.pool.put(worker)

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    ox, oy, onx, ony = latest_frame.map_point_to_orig(
        float(final_res.pointer_xy[0]), float(final_res.pointer_xy[1])
    )
    act0 = final_res.actions[0]
    status_probs = {
        STATUS_LABELS[i]: round(float(final_res.task_status[i]), 4) for i in range(3)
    }
    top_status = max(status_probs.items(), key=lambda kv: kv[1])[0]

    payload = {
        "action": classify_action(final_res.actions),
        "x": round(ox, 1),
        "y": round(oy, 1),
        "norm_x": round(onx, 4),
        "norm_y": round(ony, 4),
        "left_click": round(float(act0[2]), 3),
        "right_click": round(float(act0[3]), 3),
        "scroll_v": round(float(act0[4]), 3),
        "task_status": top_status,
        "task_status_probs": status_probs,
        "image_size": [latest_frame.orig_w, latest_frame.orig_h],
        "steps_run": steps_run,
        "latency_ms": latency_ms,
        "device": worker.device,
    }
    content_str = json.dumps(payload, ensure_ascii=False)
    resp_obj = build_completion_response(
        req_id=req_id,
        created=created,
        model_name=req_model,
        content_str=content_str,
        tools=tools if isinstance(tools, list) and tools else None,
        prompt_tokens=max(1, len(task) // 4) + 256,
        completion_tokens=max(1, len(content_str) // 4),
    )
    return make_sse_stream(resp_obj) if stream else resp_obj


if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("DEXTER_HOST", "0.0.0.0")
    port = int(os.environ.get("DEXTER_PORT", "8766"))
    uvicorn.run(app, host=host, port=port, log_level="info")
