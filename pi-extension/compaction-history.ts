// compaction-history — one durable record for every lane compaction, so a leader can see how
// often a lane folds its context and whether the folds make progress.
//
// WHY THIS EXISTS (swarm-zetyy)
// -----------------------------
// A lane that compacts again and again without freeing context is thrashing: the task needs more
// context than its window allows, and every fold costs a summary request and a cache break. Pi writes
// each fold into the session log, but that entry does not say what triggered the fold (threshold,
// overflow recovery or a manual /compact), and it does not say how much context survived. The trigger
// exists only when Pi emits session_compact; the surviving context exists only at the lane's next
// assistant turn. This extension records both as they happen.
//
// WHAT IT WRITES
// --------------
// One JSON object per line, appended to <store>/<session-id>.jsonl. One Pi process owns a session, so
// each file has one writer and needs no lock.
//   kind "compacted"  at session_compact: entry id and timestamp, tokens before the fold, the model's
//                     context window, the trigger reason, whether an extension supplied the summary,
//                     and the summarizer the session would use.
//   kind "retained"   at the first assistant turn_end after the fold: the tokens the lane carries into
//                     its next turn.
// The store never holds message or summary text. It holds identifiers and numbers.
//
// THE SUMMARIZER IS CONFIGURED, NOT CONFIRMED
// -------------------------------------------
// pi-auto-compact does not persist which model wrote a summary. A record carries the summarizer its
// config resolves for the session model (source "configured"), or the session model when Pi itself
// summarised (source "session-model"). If the configured model is missing from the registry,
// pi-auto-compact falls back to the session model, and nothing outside that extension can see it.
//
// FAIL-OPEN. Every failure is swallowed here. Nothing in this file may break a turn or a compaction.

import { appendFileSync, mkdirSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

export const RECORD_VERSION = 1;

type Env = Record<string, string | undefined>;

export function storeDir(env: Env = process.env): string {
  if (env.BEHOLD_COMPACTIONS_DIR) return env.BEHOLD_COMPACTIONS_DIR;
  const state = env.XDG_STATE_HOME || join(homedir(), ".local", "state");
  return join(state, "behold", "compactions");
}

export function agentDir(env: Env = process.env): string {
  return env.PI_CODING_AGENT_DIR || join(homedir(), ".pi", "agent");
}

function nonEmpty(value: string | undefined): string | null {
  return value && value.length > 0 ? value : null;
}

/** Tokens a lane carries after a turn: the same measure behold reports as T-1. */
export function contextTokens(usage: any): number | null {
  if (!usage || typeof usage !== "object") return null;
  if (typeof usage.totalTokens === "number" && usage.totalTokens > 0) return usage.totalTokens;
  let sum = 0;
  for (const key of ["input", "output", "cacheRead", "cacheWrite"]) {
    if (typeof usage[key] === "number") sum += usage[key];
  }
  return sum > 0 ? sum : null;
}

function globMatches(pattern: string, value: string): boolean {
  const body = pattern
    .split("*")
    .map((part) => part.replace(/[.+?^${}()|[\]\\]/g, "\\$&"))
    .join(".*");
  return new RegExp("^" + body + "$").test(value);
}

export interface Summarizer {
  model: string | null;
  thinking: string | null;
  source: "configured" | "session-model" | "unknown";
}

/**
 * The summarizer for one compaction. Mirrors pi-auto-compact's resolution: the top-level summarizer
 * block, then a modelOverrides entry for the session model (exact key first, then a `*` pattern).
 */
export function resolveSummarizer(
  config: any,
  sessionModel: string | null,
  fromExtension: boolean,
  sessionThinking: string | null,
): Summarizer {
  if (!fromExtension) {
    return { model: sessionModel, thinking: sessionThinking, source: "session-model" };
  }
  if (!config || typeof config !== "object") {
    return { model: sessionModel, thinking: null, source: "unknown" };
  }
  const base = config.summarizer && typeof config.summarizer === "object" ? config.summarizer : {};
  let model: string | null = typeof base.model === "string" && base.model ? base.model : null;
  let thinking: string | null = typeof base.thinking === "string" && base.thinking ? base.thinking : null;
  const overrides = base.modelOverrides && typeof base.modelOverrides === "object" ? base.modelOverrides : {};
  if (sessionModel) {
    let hit: any = Object.prototype.hasOwnProperty.call(overrides, sessionModel) ? overrides[sessionModel] : undefined;
    if (hit === undefined) {
      const pattern = Object.keys(overrides).find((key) => key.includes("*") && globMatches(key, sessionModel));
      hit = pattern === undefined ? undefined : overrides[pattern];
    }
    if (hit && typeof hit === "object") {
      if (typeof hit.model === "string" && hit.model) model = hit.model;
      if (typeof hit.thinking === "string" && hit.thinking) thinking = hit.thinking;
    }
  }
  return { model: model ?? sessionModel, thinking, source: "configured" };
}

export function readConfig(path: string): any {
  try {
    return JSON.parse(readFileSync(path, "utf8"));
  } catch {
    return null;
  }
}

export function appendRecord(dir: string, sessionId: string, record: Record<string, unknown>): void {
  const name = sessionId.replace(/[^A-Za-z0-9_-]/g, "");
  if (!name) return;
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  appendFileSync(join(dir, name + ".jsonl"), JSON.stringify(record) + "\n", { encoding: "utf8", mode: 0o600 });
}

export interface Deps {
  env: Env;
  dir: () => string;
  config: () => any;
  append: (dir: string, sessionId: string, record: Record<string, unknown>) => void;
  now: () => Date;
}

function defaultDeps(): Deps {
  return {
    env: process.env,
    dir: () => storeDir(process.env),
    config: () => readConfig(join(agentDir(process.env), "pi-auto-compact.json")),
    append: appendRecord,
    now: () => new Date(),
  };
}

/** Register the two handlers. Deps are injectable so the test can drive them without a Pi process. */
export function register(pi: any, overrides: Partial<Deps> = {}): void {
  const deps: Deps = { ...defaultDeps(), ...overrides };
  let pending: { sessionId: string; entryId: string } | null = null;

  pi.on("session_compact", (event: any, ctx: any) => {
    try {
      const entry = event?.compactionEntry;
      const sessionId = ctx?.sessionManager?.getSessionId?.();
      if (!entry || typeof entry.id !== "string" || typeof sessionId !== "string") return;
      const model = ctx?.model;
      const sessionModel = model && model.provider && model.id ? model.provider + "/" + model.id : null;
      const contextWindow =
        typeof model?.contextWindow === "number" && model.contextWindow > 0 ? model.contextWindow : null;
      const thinking = typeof ctx?.thinkingLevel === "string" ? ctx.thinkingLevel : null;
      const fromExtension = event.fromExtension === true;
      deps.append(deps.dir(), sessionId, {
        v: RECORD_VERSION,
        kind: "compacted",
        source: "live",
        session_id: sessionId,
        entry_id: entry.id,
        ts: typeof entry.timestamp === "string" ? entry.timestamp : null,
        recorded_at: deps.now().toISOString(),
        lane: nonEmpty(deps.env.PI_ROOMS_NAME),
        pane: nonEmpty(deps.env.HERDR_PANE_ID),
        cwd: typeof ctx?.cwd === "string" ? ctx.cwd : null,
        reason: typeof event.reason === "string" ? event.reason : "unknown",
        will_retry: event.willRetry === true,
        from_hook: entry.fromHook === true,
        from_extension: fromExtension,
        tokens_before: typeof entry.tokensBefore === "number" ? entry.tokensBefore : null,
        window: contextWindow,
        model: sessionModel,
        summarizer: resolveSummarizer(deps.config(), sessionModel, fromExtension, thinking),
      });
      pending = { sessionId, entryId: entry.id };
    } catch {
      /* fail-open: a record that cannot be written never breaks a compaction */
    }
  });

  pi.on("turn_end", (event: any) => {
    if (!pending) return;
    try {
      const message = event?.message;
      if (message?.role !== "assistant") return;
      const tokens = contextTokens(message.usage);
      if (tokens === null) return;
      const { sessionId, entryId } = pending;
      pending = null;
      deps.append(deps.dir(), sessionId, {
        v: RECORD_VERSION,
        kind: "retained",
        source: "live",
        session_id: sessionId,
        entry_id: entryId,
        recorded_at: deps.now().toISOString(),
        tokens_after: tokens,
      });
    } catch {
      /* fail-open */
    }
  });
}

export default function (pi: any): void {
  register(pi);
}
