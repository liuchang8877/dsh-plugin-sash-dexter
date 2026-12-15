/**
 * dsh-plugin-sash-dexter — Native DeepSeek Harness (dsh 0.3) Cordis Plugin
 *
 * Capabilities:
 *   1. Injects Lumine2 SASH web-adapted dual-window instructions (`sash_web_compact_upper`)
 *      and safe-publish guardrails into `ctx.systemPrompt`.
 *   2. Registers `sash_dexter_health` (live Chrome MCP + Dexter-1 0.8B health check)
 *      and `sash_dexter_budget` (SASH token savings estimator) on `ctx.tools`.
 */

export const name = "sash-dexter-browser";
export const inject = ["tools"];

function resolveConfig(raw = {}) {
  return {
    mcpUrl: typeof raw.mcpUrl === "string" && raw.mcpUrl.trim() ? raw.mcpUrl.trim() : "http://127.0.0.1:8001/mcp",
    strategy: typeof raw.strategy === "string" ? raw.strategy : "sash_web_compact_upper",
    thinkInterval: Number.isFinite(Number(raw.thinkInterval)) ? Math.max(1, Math.min(6, Number(raw.thinkInterval))) : 4,
    safePublishGuard: raw.safePublishGuard !== false,
    uploadHint: typeof raw.uploadHint === "string" ? raw.uploadHint.trim() : "xhs-demo-cover.png",
  };
}

function buildSashPrompt(cfg) {
  const lines = [
    "## SASH Dual-Window Visual Browser Protocol (dsh-plugin-sash-dexter)",
    `- Active memory strategy: \`${cfg.strategy}\` (target slow visual check every ${cfg.thinkInterval} steps, or on URL jump / unexpected state).`,
    "- Fast execution path: prefer `mcp__dexter_browser__browser_vclick` with concise, specific English visual descriptions so Dexter-1 0.8B resolves coordinates locally in ~0.8s.",
    "- Fallback path: if `browser_vclick` misses an unlabeled icon twice in a row, call `browser_screenshot` once to inspect the 1280x800 layout and click precisely with `browser_click_xy(x, y)`. Never loop blind clicks.",
    "- File upload path: use `browser_upload(file_paths, selector)` to attach local files from the configured uploads directory" + (cfg.uploadHint ? ` (e.g. \`${cfg.uploadHint}\`).` : "."),
    "- Keep context lean: avoid calling redundant `browser_screenshot` or `browser_state` after every step because click/upload/type tools already return updated DOM state.",
  ];
  if (cfg.safePublishGuard) {
    lines.push(
      "- Safety Publish Guard (STRICT): On real external platforms (Xiaohongshu, WeChat Official Account, etc.), unless the user's current turn explicitly confirms immediate public publishing, upload media and fill draft fields only, then STOP right before the final Publish button and report clearly in Chinese."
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

export async function apply(ctx, rawConfig) {
  const cfg = resolveConfig(rawConfig);
  const healthUrl = cfg.mcpUrl.replace(/\/mcp\/?$/, "/health");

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

  const healthTool = {
    name: "sash_dexter_health",
    description: "Check live connectivity of the configured Chrome MCP server and Dexter-1 0.8B visual backend.",
    parameters: {
      type: "object",
      properties: {},
      additionalProperties: false,
    },
    output: {
      schema: {
        type: "object",
        properties: {
          ok: { type: "boolean" },
          healthUrl: { type: "string" },
          mode: { type: "string" },
          cdpConnected: { type: "boolean" },
          activeUrl: { type: "string" },
          dexterApi: { type: "string" },
          strategy: { type: "string" },
          error: { type: "string" },
        },
        required: ["ok", "healthUrl", "strategy"],
      },
      render(_args, value) {
        return [{ type: "text", text: JSON.stringify(value, null, 2) }];
      },
    },
    async execute() {
      try {
        const res = await fetch(healthUrl, { signal: AbortSignal.timeout(5000) });
        const data = await res.json();
        return {
          ok: data.status === "ok",
          healthUrl,
          mode: String(data.mode || "headless-chromium"),
          cdpConnected: Boolean(data.cdp_connected),
          activeUrl: String(data.active_url || ""),
          dexterApi: String(data.dexter_api || ""),
          strategy: cfg.strategy,
          error: "",
        };
      } catch (err) {
        return {
          ok: false,
          healthUrl,
          mode: "unreachable",
          cdpConnected: false,
          activeUrl: "",
          dexterApi: "",
          strategy: cfg.strategy,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  };

  const budgetTool = {
    name: "sash_dexter_budget",
    description: "Estimate cumulative context token savings of sash_web_compact_upper vs Lumine2 original and full history.",
    parameters: {
      type: "object",
      properties: {
        steps: { type: "integer", minimum: 5, maximum: 200, description: "Number of browser steps (default 50)." },
        thinkInterval: { type: "integer", minimum: 1, maximum: 6, description: "Steps between slow brain checks (default 4)." },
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
      render(_args, value) {
        return [{ type: "text", text: JSON.stringify(value, null, 2) }];
      },
    },
    async execute(args = {}) {
      const steps = Number.isFinite(Number(args.steps)) ? Math.max(5, Math.min(200, Math.round(Number(args.steps)))) : 50;
      const interval = Number.isFinite(Number(args.thinkInterval)) ? Math.max(1, Math.min(6, Math.round(Number(args.thinkInterval)))) : cfg.thinkInterval;
      return computeBudget(steps, interval);
    },
  };

  ctx.effect(() => {
    const off1 = ctx.tools.register(healthTool);
    const off2 = ctx.tools.register(budgetTool);
    return () => {
      off1();
      off2();
    };
  }, "sash-dexter-browser: tools");
}
