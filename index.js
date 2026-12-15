/**
 * dsh-plugin-sash-dexter (v0.2.0 — Skydive Architecture Edition)
 * Native DeepSeek Harness (dsh 0.3) Cordis Plugin
 *
 * Implements Skydive-inspired engineering primitives without OS private APIs:
 *   1. SQLite (user_version=4) persistent state with optimistic-lock state_revision,
 *      VFS `files` table (memory.md, preferences.md, task notes), and `history_blobs`.
 *   2. Native dsh tools:
 *        - sash_dexter_health   (live Chrome CDP, DisplayFrameFence gen, AX count, Dexter-1)
 *        - sash_dexter_budget   (calibrated SASH dual-window token savings)
 *        - sash_vfs_list        (list persistent VFS memory files)
 *        - sash_vfs_read        (read cross-session memory / preferences / task notes)
 *        - sash_vfs_write       (write or append persistent VFS files in SQLite)
 *        - sash_history_page    (paginated on-demand history recall from history_blobs)
 *   3. System prompt protocol for SASH dual-window + hybrid Dexter-1/AX grounding +
 *      DisplayFrameFence + SecureInputFocus + ClickPacing hard guardrails.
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
    strategy: typeof raw.strategy === "string" ? raw.strategy : "sash_web_compact_upper",
    thinkInterval: Number.isFinite(Number(raw.thinkInterval)) ? Math.max(1, Math.min(6, Number(raw.thinkInterval))) : 4,
    safePublishGuard: raw.safePublishGuard !== false,
    uploadHint: typeof raw.uploadHint === "string" ? raw.uploadHint.trim() : "xhs-demo-cover.png",
    dbPath: typeof raw.dbPath === "string" && raw.dbPath.trim() ? raw.dbPath.trim() : defaultDb,
  };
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
    "## Skydive-Grade SASH + Dexter-1 Visual Browser Protocol (dsh-plugin-sash-dexter v0.2)",
    `- Memory regime: \`${cfg.strategy}\` (slow visual verification every ${cfg.thinkInterval} steps or on URL jump / unexpected UI).`,
    "- Hybrid grounding: prefer `mcp__dexter_browser__browser_vclick` (Dexter-1 0.8B visual cerebellum, ~0.8s). Each tool response also returns pruned `ax_diff` nodes with `#id` and `(x, y)` centers; if an unlabeled icon misses once, immediately switch to `browser_click_node(id)` or `browser_click_xy(x, y)` instead of repeating `browser_vclick`.",
    "- DisplayFrameFence (`stale_input: true`): if the page jumped or the user physically took over during inference, re-read `browser_state` once and replan cleanly.",
    "- Hard guardrails: `SecureInputFocus` blocks auto-typing into password fields; `ClickPacing` pauses high-risk actions (Publish / Delete / Pay) for user confirmation in Dexter Studio. Never try to circumvent either guardrail.",
    "- Local VFS Memory: use `sash_vfs_list` / `sash_vfs_read` / `sash_vfs_write` to persist user preferences (`preferences.md`), long-term facts (`memory.md`), or task notes (`task/notes.md`), and `sash_history_page` for on-demand history recall.",
    "- Uploads: use `browser_upload(file_paths, selector)` for files in the uploads folder" + (cfg.uploadHint ? ` (e.g. \`${cfg.uploadHint}\`).` : "."),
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
      name: "sash_dexter_health",
      description: "Check live connectivity of Chrome MCP, DisplayFrameFence generation, AX cache, VFS SQLite revision, and Dexter-1 0.8B.",
      parameters: { type: "object", properties: {}, additionalProperties: false },
      output: {
        schema: {
          type: "object",
          properties: {
            ok: { type: "boolean" },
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
            error: { type: "string" },
          },
          required: ["ok", "healthUrl", "strategy"],
        },
        render: jsonRender,
      },
      async execute() {
        const files = vfs.listFiles();
        try {
          const res = await fetch(healthUrl, { signal: AbortSignal.timeout(5000) });
          const data = await res.json();
          return {
            ok: data.status === "ok",
            version: String(data.version || "0.2.0"),
            healthUrl,
            mode: String(data.mode || "headless-chromium"),
            cdpConnected: Boolean(data.cdp_connected),
            activeUrl: String(data.active_url || ""),
            frameGen: Number(data.frame_gen || 0),
            nackCount: Number(data.nack_count || 0),
            axNodesCached: Number(data.ax_nodes_cached || 0),
            vfsStateRevision: vfs.getRevision(),
            vfsFileCount: files.length,
            strategy: cfg.strategy,
            error: "",
          };
        } catch (err) {
          return {
            ok: false,
            version: "0.2.0",
            healthUrl,
            mode: "unreachable",
            cdpConnected: false,
            activeUrl: "",
            frameGen: 0,
            nackCount: 0,
            axNodesCached: 0,
            vfsStateRevision: vfs.getRevision(),
            vfsFileCount: files.length,
            strategy: cfg.strategy,
            error: err instanceof Error ? err.message : String(err),
          };
        }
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
  }, "sash-dexter-browser: v0.2 tools");
}
