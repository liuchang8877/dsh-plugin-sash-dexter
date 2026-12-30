/**
 * dsh-plugin-sash-dexter (v0.3.0 — Dual-Engine Edition)
 * Native DeepSeek Harness (dsh 0.3) Cordis Plugin
 *
 * Dual-Engine Browser Architecture:
 *   - Fast Lane  (`blood_browser` MCP, ~26 MB single binary, ~5-20ms, ~5 MB RAM):
 *       Public docs/articles/search, batch scraping/Markdown/extract, local dev smoke checks.
 *   - Heavy Lane (`dexter_browser` Mac visible Chrome + Dexter-1 0.8B + DisplayFrameFence):
 *       Auth/login/QR/anti-bot platforms (Xiaohongshu, WeChat MP, X), visual/Canvas/game UI,
 *       file uploads, ClickPacing Guardian confirmation, and human live takeover.
 *
 * Native dsh tools:
 *   - sash_engine_route    (deterministic Fast-Lane vs Heavy-Lane routing with safety rules)
 *   - sash_dexter_health   (live dual-engine health: Mac Chrome/Dexter-1 + Blood Browser MCP)
 *   - sash_dexter_budget   (calibrated SASH dual-window token savings)
 *   - sash_vfs_list / sash_vfs_read / sash_vfs_write / sash_history_page (SQLite VFS)
 */

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import crypto from "node:crypto";
import { DatabaseSync } from "node:sqlite";

export const name = "sash-dexter-browser";
export const inject = ["tools"];

function resolveConfig(raw = {}) {
  const defaultDb = path.join(process.env.DSH_HOME || path.join(os.homedir(), ".dsh-sash"), "sash_vfs.sqlite");
  return {
    mcpUrl: typeof raw.mcpUrl === "string" && raw.mcpUrl.trim() ? raw.mcpUrl.trim() : "http://127.0.0.1:8001/mcp",
    bloodMcpUrl: typeof raw.bloodMcpUrl === "string" && raw.bloodMcpUrl.trim() ? raw.bloodMcpUrl.trim() : "http://127.0.0.1:9225/mcp",
    bloodEnabled: raw.bloodEnabled !== false,
    strategy: typeof raw.strategy === "string" ? raw.strategy : "sash_web_compact_upper",
    thinkInterval: Number.isFinite(Number(raw.thinkInterval)) ? Math.max(1, Math.min(6, Number(raw.thinkInterval))) : 4,
    safePublishGuard: raw.safePublishGuard !== false,
    uploadHint: typeof raw.uploadHint === "string" ? raw.uploadHint.trim() : "xhs-demo-cover.png",
    dbPath: typeof raw.dbPath === "string" && raw.dbPath.trim() ? raw.dbPath.trim() : defaultDb,
  };
}

const HEAVY_ONLY_DOMAINS = [
  "xiaohongshu.com",
  "creator.xiaohongshu.com",
  "mp.weixin.qq.com",
  "weixin.qq.com",
  "x.com",
  "twitter.com",
  "douyin.com",
  "creator.douyin.com",
  "bilibili.com",
  "zhihu.com",
  "taobao.com",
  "tmall.com",
  "jd.com",
  "weibo.com",
  "linkedin.com",
  "instagram.com",
  "facebook.com",
  "tiktok.com",
  "alipay.com",
  "paypal.com",
  "stripe.com",
];

const HEAVY_INTENT_RE =
  /登录|扫码|账号|密码|cookie|发布|草稿|上传|支付|下单|付款|删除|验证码|滑块|小红书|公众号|推特|抖音|游戏|画布|视频|音频|截屏点击|人工接管|login|signin|sign-in|auth|oauth|publish|draft|upload|checkout|pay|payment|captcha|canvas|webgl|video|audio|game|moba/i;

const FAST_INTENT_RE =
  /抓取|批量|爬虫|调研|搜索|文档|提取|摘要|正文|链接|markdown|scrape|crawl|batch|extract|links|docs|readme|search|rss|json|html|smoke/i;

export function routeBrowserEngine(input = {}, bloodAvailable = true) {
  const rawUrl = String(input.url || "").trim();
  const intent = String(input.intent || "").trim();
  const requiresLogin = Boolean(input.requiresLogin);
  const requiresVisual = Boolean(input.requiresVisual);
  const batchCount = Number.isFinite(Number(input.batchCount)) ? Math.max(1, Math.round(Number(input.batchCount))) : 1;

  let hostname = "";
  if (rawUrl) {
    try {
      const normalized = /^https?:\/\//i.test(rawUrl) ? rawUrl : `https://${rawUrl}`;
      hostname = new URL(normalized).hostname.toLowerCase();
    } catch {
      hostname = rawUrl.toLowerCase();
    }
  }

  const matchedHeavyDomain = HEAVY_ONLY_DOMAINS.find((d) => hostname === d || hostname.endsWith(`.${d}`));
  const reasons = [];

  if (matchedHeavyDomain) {
    reasons.push(`domain '${matchedHeavyDomain}' enforces anti-bot/login controls (Blood Browser has no stealth and no TLS security audit)`);
  }
  if (requiresLogin) {
    reasons.push("task requires login/cookies/secrets (never send credentials through unaudited pre-alpha headless TLS)");
  }
  if (requiresVisual) {
    reasons.push("task requires visual pixel accuracy, Canvas/WebGL, media playback, or Dexter-1 0.8B grounding");
  }
  if (HEAVY_INTENT_RE.test(intent)) {
    reasons.push("intent matches auth/publish/upload/visual/media workflow requiring visible Chrome + Guardian guardrails");
  }

  if (reasons.length > 0) {
    return {
      engine: "dexter_browser",
      lane: "heavy_interactive",
      mcpPrefix: "mcp__dexter_browser__",
      recommendedTools: ["browser_state", "browser_vclick", "browser_click_node", "browser_type", "browser_upload"],
      reasons,
      fallback: "none (do not downgrade auth/anti-bot/publish tasks to blood_browser)",
    };
  }

  if (!bloodAvailable) {
    return {
      engine: "dexter_browser",
      lane: "heavy_interactive",
      mcpPrefix: "mcp__dexter_browser__",
      recommendedTools: ["browser_open", "browser_state", "browser_vclick"],
      reasons: ["blood_browser fast-lane is disabled or unreachable; falling back to dexter_browser"],
      fallback: "start blood-browser via scripts/04_start_blood_fastlane.sh",
    };
  }

  const fastReasons = [];
  if (batchCount >= 2) fastReasons.push(`batch workload (${batchCount} pages) benefits from Blood Browser ~5 MB RAM and ~5-20ms render`);
  if (hostname === "127.0.0.1" || hostname === "localhost") fastReasons.push("local loopback dev/test target works cleanly on fast headless lane");
  if (FAST_INTENT_RE.test(intent)) fastReasons.push("public read/extract/search workload needs zero 1280x800 screenshot tokens");
  if (fastReasons.length === 0) fastReasons.push("public non-authenticated page with no anti-bot/visual constraints -> default to fast headless lane");

  return {
    engine: "blood_browser",
    lane: "fast_headless",
    mcpPrefix: "mcp__blood_browser__",
    recommendedTools: ["goto", "markdown", "tree", "extract", "links", "click", "fill"],
    reasons: fastReasons,
    fallback: "if page blocks bots or layout diverges from Chrome, escalate immediately to mcp__dexter_browser__",
  };
}

export async function probeBloodMcp(bloodMcpUrl) {
  const t0 = Date.now();
  try {
    const res = await fetch(bloodMcpUrl, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json, text/event-stream",
      },
      body: JSON.stringify({
        jsonrpc: "2.0",
        id: 1,
        method: "initialize",
        params: {
          protocolVersion: "2025-11-25",
          capabilities: {},
          clientInfo: { name: "sash-dexter-health", version: "0.3.0" },
        },
      }),
      signal: AbortSignal.timeout(2500),
    });
    const latencyMs = Date.now() - t0;
    if (!res.ok) {
      return { ok: false, mcpUrl: bloodMcpUrl, latencyMs, protocol: "", error: `HTTP ${res.status}` };
    }
    const sid = res.headers.get("mcp-session-id") || res.headers.get("Mcp-Session-Id") || "";
    const text = await res.text();
    let protocol = "";
    try {
      const parsed = JSON.parse(text);
      protocol = String(parsed?.result?.protocolVersion || "2025-11-25");
    } catch {
      protocol = text.includes("protocolVersion") ? "2025-11-25" : "streamable-http";
    }
    if (sid) {
      fetch(bloodMcpUrl, { method: "DELETE", headers: { "Mcp-Session-Id": sid }, signal: AbortSignal.timeout(1000) }).catch(() => {});
    }
    return { ok: true, mcpUrl: bloodMcpUrl, latencyMs, protocol, error: "" };
  } catch (err) {
    return {
      ok: false,
      mcpUrl: bloodMcpUrl,
      latencyMs: Date.now() - t0,
      protocol: "",
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

class LocalSashVfsStore {
  constructor(dbPath) {
    fs.mkdirSync(path.dirname(dbPath), { recursive: true });
    this.dbPath = dbPath;
    this.db = new DatabaseSync(dbPath);
    this._initSchema();
  }

  _initSchema() {
    this.db.exec(`
      PRAGMA journal_mode = WAL;
      PRAGMA user_version = 4;
      CREATE TABLE IF NOT EXISTS state (
        key TEXT PRIMARY KEY,
        state_revision INTEGER NOT NULL DEFAULT 1,
        payload_json TEXT NOT NULL,
        updated_at INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS files (
        path TEXT PRIMARY KEY,
        content TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        updated_at INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS history_blobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        step INTEGER NOT NULL,
        url TEXT NOT NULL,
        summary TEXT NOT NULL,
        timing_json TEXT NOT NULL DEFAULT '{}',
        created_at INTEGER NOT NULL
      );
    `);
    const now = Date.now();
    const row = this.db.prepare("SELECT state_revision FROM state WHERE key = 'session'").get();
    if (!row) {
      this.db.prepare("INSERT INTO state (key, state_revision, payload_json, updated_at) VALUES ('session', 1, '{}', ?)").run(now);
    }
    const mem = this.db.prepare("SELECT path FROM files WHERE path = 'preferences.md'").get();
    if (!mem) {
      this.writeFile(
        "preferences.md",
        "# User Browser Preferences\n- 外部平台（小红书、公众号等）默认仅准备草稿，严格停在发布按钮前等待用户确认。\n- 优先使用中文简洁汇报结果。\n",
        "replace"
      );
    }
  }

  _normalizePath(rawPath) {
    const clean = String(rawPath || "").replace(/\\/g, "/").replace(/^\/+/, "").trim();
    if (!clean || clean.includes("..") || clean.length > 120) {
      throw new Error(`Invalid VFS path: ${rawPath}`);
    }
    return clean;
  }

  getRevision() {
    const row = this.db.prepare("SELECT state_revision FROM state WHERE key = 'session'").get();
    return row ? Number(row.state_revision) : 1;
  }

  bumpRevision() {
    const now = Date.now();
    this.db.prepare("UPDATE state SET state_revision = state_revision + 1, updated_at = ? WHERE key = 'session'").run(now);
    return this.getRevision();
  }

  listFiles() {
    return this.db.prepare("SELECT path, revision, length(content) AS bytes, updated_at FROM files ORDER BY path ASC").all();
  }

  readFile(rawPath) {
    const p = this._normalizePath(rawPath);
    const row = this.db.prepare("SELECT path, content, revision, updated_at FROM files WHERE path = ?").get(p);
    return row || null;
  }

  writeFile(rawPath, content, mode = "replace") {
    const p = this._normalizePath(rawPath);
    const now = Date.now();
    const prev = this.readFile(p);
    const nextContent = mode === "append" && prev ? `${prev.content}\n${content}` : String(content);
    const sha = crypto.createHash("sha256").update(nextContent).digest("hex").slice(0, 16);
    const nextRev = prev ? Number(prev.revision) + 1 : 1;
    this.db.prepare(`
      INSERT INTO files (path, content, sha256, revision, updated_at)
      VALUES (?, ?, ?, ?, ?)
      ON CONFLICT(path) DO UPDATE SET content = excluded.content, sha256 = excluded.sha256, revision = excluded.revision, updated_at = excluded.updated_at
    `).run(p, nextContent, sha, nextRev, now);
    const stateRev = this.bumpRevision();
    return { path: p, revision: nextRev, bytes: Buffer.byteLength(nextContent, "utf8"), stateRevision: stateRev };
  }

  appendHistory(step, url, summary, timing = {}) {
    this.db.prepare("INSERT INTO history_blobs (step, url, summary, timing_json, created_at) VALUES (?, ?, ?, ?, ?)").run(
      Number(step || 0),
      String(url || ""),
      String(summary || ""),
      JSON.stringify(timing || {}),
      Date.now()
    );
  }

  readHistoryPage(page = 1, pageSize = 10) {
    const p = Math.max(1, Math.round(Number(page) || 1));
    const ps = Math.max(1, Math.min(30, Math.round(Number(pageSize) || 10)));
    const totalRow = this.db.prepare("SELECT COUNT(*) AS cnt FROM history_blobs").get();
    const total = totalRow ? Number(totalRow.cnt) : 0;
    const rows = this.db
      .prepare("SELECT id, step, url, summary, timing_json, created_at FROM history_blobs ORDER BY id DESC LIMIT ? OFFSET ?")
      .all(ps, (p - 1) * ps);
    return {
      page: p,
      pageSize: ps,
      total,
      stateRevision: this.getRevision(),
      items: rows.map((r) => ({
        id: Number(r.id),
        step: Number(r.step),
        url: String(r.url),
        summary: String(r.summary),
        timing: JSON.parse(String(r.timing_json || "{}")),
        createdAt: Number(r.created_at),
      })),
    };
  }
}

function buildSashPrompt(cfg) {
  const lines = [
    "## Dual-Engine SASH + Dexter-1 Visual Browser Protocol (dsh-plugin-sash-dexter v0.3)",
    `- Memory regime: \`${cfg.strategy}\` (slow visual verification every ${cfg.thinkInterval} steps or on URL jump / unexpected UI).`,
    "- Dual-Engine Routing (call `sash_engine_route` when unsure):",
    "  1. **Fast Lane (`mcp__blood_browser__*`: `goto`, `markdown`, `tree`, `links`, `extract`, `click`, `fill`)**: prefer for public articles/docs, batch scraping/research, structured extraction, and non-visual localhost checks (~5-20ms, ~5 MB RAM, zero screenshot tokens). If a site blocks bots or renders inconsistently, escalate immediately to `mcp__dexter_browser__*`.",
    "  2. **Heavy Interactive Lane (`mcp__dexter_browser__*`: Mac visible Chrome + Dexter-1 0.8B)**: REQUIRED for Xiaohongshu / WeChat MP / X / Douyin / any login, QR scan, cookies, secrets, file upload, Canvas/WebGL/video, human takeover, or publish workflow. NEVER send credentials or private cookies to `blood_browser`.",
    "- Hybrid grounding on Heavy Lane: prefer `mcp__dexter_browser__browser_vclick` (Dexter-1 0.8B visual cerebellum, ~0.8s). Each tool response also returns pruned `ax_diff` nodes with `#id` and `(x, y)` centers; if an unlabeled icon misses once, immediately switch to `browser_click_node(id)` or `browser_click_xy(x, y)` instead of repeating `browser_vclick`.",
    "- DisplayFrameFence (`stale_input: true`): if the page jumped or the user physically took over during inference, re-read `browser_state` once and replan cleanly.",
    "- Hard guardrails: `SecureInputFocus` blocks auto-typing into password fields; `ClickPacing` pauses high-risk actions (Publish / Delete / Pay) for user confirmation in Dexter Studio. Never try to circumvent either guardrail.",
    "- Local VFS Memory: use `sash_vfs_list` / `sash_vfs_read` / `sash_vfs_write` to persist user preferences (`preferences.md`), long-term facts (`memory.md`), or task notes (`task/notes.md`), and `sash_history_page` for on-demand history recall.",
    "- Uploads: use `mcp__dexter_browser__browser_upload(file_paths, selector)` for files in the uploads folder" + (cfg.uploadHint ? ` (e.g. \`${cfg.uploadHint}\`).` : "."),
  ];
  if (cfg.safePublishGuard) {
    lines.push(
      "- Safety Publish Policy: On external platforms (Xiaohongshu, WeChat Official Account, etc.), prepare drafts only and stop cleanly before clicking final Publish unless explicitly instructed in the current turn."
    );
  }
  return lines.join("\n");
}

function computeBudget(steps, thinkInterval) {
  const calibrated50 = { 1: 80.6, 2: 83.4, 3: 85.4, 4: 86.8, 5: 87.9, 6: 88.6 };
  const fullPerStep = 5680;
  let fullCum = 0;
  let origCum = 0;
  for (let s = 1; s <= steps; s++) {
    const lowerN = Math.min(s, 2);
    const histN = Math.max(0, s - lowerN);
    fullCum += s * fullPerStep;
    const slowOrig = Math.max(1, Math.floor((histN + 2) / 3));
    origCum += lowerN * 5500 + slowOrig * fullPerStep + histN * 90;
  }
  const basePct = calibrated50[thinkInterval] ?? 86.8;
  const horizonAdj = steps === 50 ? 0 : Math.max(-12, Math.min(5, (steps - 50) * 0.12));
  const compactSavePct = Number(Math.max(40, Math.min(92, basePct + horizonAdj)).toFixed(1));
  const compactCum = Math.round(fullCum * (1 - compactSavePct / 100));
  const origSavePct = steps === 50 ? 68.0 : Number((((fullCum - origCum) / fullCum) * 100).toFixed(1));
  return {
    steps,
    thinkInterval,
    fullTokens: fullCum,
    lumine2OriginalTokens: origCum,
    sashCompactUpperTokens: compactCum,
    lumine2OriginalSavePct: origSavePct,
    sashCompactUpperSavePct: compactSavePct,
    savedTokens: fullCum - compactCum,
  };
}

function jsonRender(_args, value) {
  return [{ type: "text", text: JSON.stringify(value, null, 2) }];
}

export async function apply(ctx, rawConfig) {
  const cfg = resolveConfig(rawConfig);
  const healthUrl = cfg.mcpUrl.replace(/\/mcp\/?$/, "/health");
  const vfs = new LocalSashVfsStore(cfg.dbPath);

  ctx.inject(["systemPrompt"], (inner) => {
    const retired = "The SASH Dexter-1 browser plugin instructions are no longer active.";
    inner.systemPrompt.section({
      name: "plugin:sash-dexter-browser",
      order: inner.systemPrompt.getSectionOrder("MCP_SERVERS") + 1,
      interpolate: false,
      text: () => buildSashPrompt(cfg),
      replacement: retired,
      retirement: retired,
    });
  });

  const tools = [
    {
      name: "sash_engine_route",
      description: "Deterministically choose between Blood Browser Fast-Lane (public/batch/markdown/localhost) and Mac Chrome + Dexter-1 0.8B Heavy-Lane (login/anti-bot/visual/upload/publish).",
      parameters: {
        type: "object",
        properties: {
          url: { type: "string", description: "Target URL or hostname (optional)" },
          intent: { type: "string", description: "Plain description of what the user wants to do on the page" },
          requiresLogin: { type: "boolean", description: "True if task needs credentials, cookies, or QR login" },
          requiresVisual: { type: "boolean", description: "True if task needs exact Chrome visual layout, Canvas/WebGL, video, or Dexter-1 0.8B visual clicks" },
          batchCount: { type: "integer", minimum: 1, maximum: 500, description: "Number of pages to process" },
        },
        additionalProperties: false,
      },
      output: {
        schema: {
          type: "object",
          properties: {
            engine: { type: "string" },
            lane: { type: "string" },
            mcpPrefix: { type: "string" },
            recommendedTools: { type: "array", items: { type: "string" } },
            reasons: { type: "array", items: { type: "string" } },
            fallback: { type: "string" },
          },
          required: ["engine", "lane", "mcpPrefix", "reasons"],
        },
        render: jsonRender,
      },
      async execute(args = {}) {
        const bloodState = cfg.bloodEnabled ? await probeBloodMcp(cfg.bloodMcpUrl) : { ok: false };
        return routeBrowserEngine(args, bloodState.ok);
      },
    },
    {
      name: "sash_dexter_health",
      description: "Check live dual-engine connectivity: Mac Chrome / Dexter-1 0.8B Heavy-Lane + Blood Browser Fast-Lane MCP + VFS SQLite.",
      parameters: { type: "object", properties: {}, additionalProperties: false },
      output: {
        schema: {
          type: "object",
          properties: {
            ok: { type: "boolean" },
            dualEngineReady: { type: "boolean" },
            version: { type: "string" },
            healthUrl: { type: "string" },
            mode: { type: "string" },
            cdpConnected: { type: "boolean" },
            activeUrl: { type: "string" },
            frameGen: { type: "integer" },
            nackCount: { type: "integer" },
            axNodesCached: { type: "integer" },
            vfsStateRevision: { type: "integer" },
            vfsFileCount: { type: "integer" },
            strategy: { type: "string" },
            bloodBrowser: { type: "object" },
            error: { type: "string" },
          },
          required: ["ok", "healthUrl", "strategy"],
        },
        render: jsonRender,
      },
      async execute() {
        const files = vfs.listFiles();
        const bloodPromise = cfg.bloodEnabled
          ? probeBloodMcp(cfg.bloodMcpUrl)
          : Promise.resolve({ ok: false, mcpUrl: cfg.bloodMcpUrl, latencyMs: 0, protocol: "", error: "disabled" });
        const dexterPromise = (async () => {
          try {
            const res = await fetch(healthUrl, { signal: AbortSignal.timeout(5000) });
            const data = await res.json();
            return { ok: data.status === "ok", data, error: "" };
          } catch (err) {
            return { ok: false, data: {}, error: err instanceof Error ? err.message : String(err) };
          }
        })();

        const [bloodBrowser, dexter] = await Promise.all([bloodPromise, dexterPromise]);
        const data = dexter.data || {};
        return {
          ok: dexter.ok || bloodBrowser.ok,
          dualEngineReady: Boolean(dexter.ok && bloodBrowser.ok),
          version: String(data.version || "0.3.0"),
          healthUrl,
          mode: dexter.ok ? String(data.mode || "headless-chromium") : bloodBrowser.ok ? "blood-fastlane-only" : "unreachable",
          cdpConnected: Boolean(data.cdp_connected),
          activeUrl: String(data.active_url || ""),
          frameGen: Number(data.frame_gen || 0),
          nackCount: Number(data.nack_count || 0),
          axNodesCached: Number(data.ax_nodes_cached || 0),
          vfsStateRevision: vfs.getRevision(),
          vfsFileCount: files.length,
          strategy: cfg.strategy,
          bloodBrowser,
          error: dexter.error,
        };
      },
    },
    {
      name: "sash_dexter_budget",
      description: "Estimate cumulative context token savings of sash_web_compact_upper vs Lumine2 original and full history.",
      parameters: {
        type: "object",
        properties: {
          steps: { type: "integer", minimum: 5, maximum: 200 },
          thinkInterval: { type: "integer", minimum: 1, maximum: 6 },
        },
        additionalProperties: false,
      },
      output: {
        schema: {
          type: "object",
          properties: {
            steps: { type: "integer" },
            thinkInterval: { type: "integer" },
            fullTokens: { type: "integer" },
            lumine2OriginalTokens: { type: "integer" },
            sashCompactUpperTokens: { type: "integer" },
            lumine2OriginalSavePct: { type: "number" },
            sashCompactUpperSavePct: { type: "number" },
            savedTokens: { type: "integer" },
          },
          required: ["steps", "thinkInterval", "sashCompactUpperSavePct", "savedTokens"],
        },
        render: jsonRender,
      },
      async execute(args = {}) {
        const steps = Number.isFinite(Number(args.steps)) ? Math.max(5, Math.min(200, Math.round(Number(args.steps)))) : 50;
        const interval = Number.isFinite(Number(args.thinkInterval)) ? Math.max(1, Math.min(6, Math.round(Number(args.thinkInterval)))) : cfg.thinkInterval;
        return computeBudget(steps, interval);
      },
    },
    {
      name: "sash_vfs_list",
      description: "List persistent local SQLite VFS memory files (e.g. preferences.md, memory.md, task/notes.md).",
      parameters: { type: "object", properties: {}, additionalProperties: false },
      output: {
        schema: {
          type: "object",
          properties: {
            stateRevision: { type: "integer" },
            files: { type: "array", items: { type: "object" } },
          },
          required: ["stateRevision", "files"],
        },
        render: jsonRender,
      },
      async execute() {
        return { stateRevision: vfs.getRevision(), files: vfs.listFiles() };
      },
    },
    {
      name: "sash_vfs_read",
      description: "Read a persistent VFS file from local SQLite memory (e.g. preferences.md, memory.md, task/notes.md).",
      parameters: {
        type: "object",
        properties: { path: { type: "string", description: "Relative VFS path such as preferences.md or task/notes.md" } },
        required: ["path"],
        additionalProperties: false,
      },
      output: {
        schema: {
          type: "object",
          properties: {
            found: { type: "boolean" },
            path: { type: "string" },
            revision: { type: "integer" },
            content: { type: "string" },
          },
          required: ["found", "path"],
        },
        render: jsonRender,
      },
      async execute(args = {}) {
        const row = vfs.readFile(args.path);
        if (!row) return { found: false, path: String(args.path || ""), revision: 0, content: "" };
        return { found: true, path: String(row.path), revision: Number(row.revision), content: String(row.content) };
      },
    },
    {
      name: "sash_vfs_write",
      description: "Write or append persistent notes/preferences into local SQLite VFS (`files` table, bumps state_revision).",
      parameters: {
        type: "object",
        properties: {
          path: { type: "string", description: "Relative VFS path (e.g. memory.md, preferences.md, task/notes.md)" },
          content: { type: "string", description: "Markdown or plain text content to store" },
          mode: { type: "string", enum: ["replace", "append"], description: "replace (default) or append" },
        },
        required: ["path", "content"],
        additionalProperties: false,
      },
      output: {
        schema: {
          type: "object",
          properties: {
            ok: { type: "boolean" },
            path: { type: "string" },
            revision: { type: "integer" },
            bytes: { type: "integer" },
            stateRevision: { type: "integer" },
          },
          required: ["ok", "path", "revision", "stateRevision"],
        },
        render: jsonRender,
      },
      async execute(args = {}) {
        const res = vfs.writeFile(args.path, args.content, args.mode || "replace");
        return { ok: true, ...res };
      },
    },
    {
      name: "sash_history_page",
      description: "Retrieve paginated task history entries from local SQLite history_blobs on demand.",
      parameters: {
        type: "object",
        properties: {
          page: { type: "integer", minimum: 1 },
          pageSize: { type: "integer", minimum: 1, maximum: 30 },
        },
        additionalProperties: false,
      },
      output: {
        schema: {
          type: "object",
          properties: {
            page: { type: "integer" },
            pageSize: { type: "integer" },
            total: { type: "integer" },
            stateRevision: { type: "integer" },
            items: { type: "array", items: { type: "object" } },
          },
          required: ["page", "total", "items"],
        },
        render: jsonRender,
      },
      async execute(args = {}) {
        return vfs.readHistoryPage(args.page || 1, args.pageSize || 10);
      },
    },
  ];

  ctx.effect(() => {
    const offs = tools.map((t) => ctx.tools.register(t));
    return () => {
      for (const off of offs) off();
    };
  }, "sash-dexter-browser: v0.3 dual-engine tools");
}
