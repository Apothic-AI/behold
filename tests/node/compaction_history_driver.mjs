const { register, resolveSummarizer, contextTokens, storeDir, appendRecord } = await import(MODULE);
import { mkdtempSync, readFileSync, readdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const failures = [];
let checks = 0;
const check = (name, ok, detail) => {
  checks += 1;
  if (!ok) failures.push(name + ": " + JSON.stringify(detail));
};

check("totalTokens preferred", contextTokens({ totalTokens: 1200, input: 5 }) === 1200, null);
check("sum fallback", contextTokens({ input: 100, output: 20, cacheRead: 300, cacheWrite: 0 }) === 420, null);
check("zero usage is null", contextTokens({ totalTokens: 0 }) === null, null);
check("missing usage is null", contextTokens(undefined) === null, null);

const config = { summarizer: { model: "codex-lb/gpt-6.3-astra", thinking: "medium", modelOverrides: {
  "codex-lb/gpt-6.1-terra": { model: "codex-lb/gpt-6.3-astra", thinking: "medium" },
  "subrouter-gpt/*": { thinking: "high" } } } };
let s = resolveSummarizer(config, "codex-lb/gpt-6.1-terra", true, "high");
check("exact override", s.model === "codex-lb/gpt-6.3-astra" && s.thinking === "medium" && s.source === "configured", s);
s = resolveSummarizer(config, "subrouter-gpt/gpt-6.1-sol", true, "high");
check("glob override takes thinking, keeps top model", s.model === "codex-lb/gpt-6.3-astra" && s.thinking === "high", s);
s = resolveSummarizer(config, "opencode/space-bunny-free", true, "high");
check("no override uses the top-level summarizer", s.model === "codex-lb/gpt-6.3-astra" && s.thinking === "medium", s);
s = resolveSummarizer(config, "opencode/space-bunny-free", false, "high");
check("pi's own summary is the session model", s.model === "opencode/space-bunny-free" && s.source === "session-model" && s.thinking === "high", s);
s = resolveSummarizer(null, "a/b", true, null);
check("no config is unknown, not guessed", s.source === "unknown", s);

check("env override wins", storeDir({ BEHOLD_COMPACTIONS_DIR: "/x/y" }) === "/x/y", null);
check("xdg default", storeDir({ XDG_STATE_HOME: "/s" }) === "/s/behold/compactions", storeDir({ XDG_STATE_HOME: "/s" }));

const dir = mkdtempSync(join(tmpdir(), "chist-"));
const handlers = new Map();
const pi = { on(name, fn) { handlers.set(name, fn); } };
const written = [];
const fixedNow = new Date("2026-12-16T18:00:00.000Z");
register(pi, {
  env: { PI_ROOMS_NAME: "beta-worker", HERDR_PANE_ID: "w1B:p1" },
  dir: () => dir,
  config: () => config,
  append: (d, sid, rec) => { written.push({ sid, rec }); appendRecord(d, sid, rec); },
  now: () => fixedNow,
});
const SID = "01abcdef-0000-7000-8000-000000000001";
const ctx = {
  cwd: "/work",
  sessionManager: { getSessionId: () => SID },
  model: { provider: "codex-lb", id: "gpt-6.1-terra", contextWindow: 1050000 },
  thinkingLevel: "high",
};
await handlers.get("session_compact")({
  type: "session_compact", fromExtension: true, reason: "threshold", willRetry: false,
  compactionEntry: { id: "c0ffee01", timestamp: "2026-12-16T17:50:00.000Z", tokensBefore: 268000, fromHook: true },
}, ctx);
check("one compacted record", written.length === 1 && written[0].rec.kind === "compacted", written.length);
const c = written[0] ? written[0].rec : {};
check("compacted fields", c.session_id === SID && c.entry_id === "c0ffee01" && c.ts === "2026-12-16T17:50:00.000Z"
  && c.lane === "beta-worker" && c.pane === "w1B:p1" && c.reason === "threshold" && c.tokens_before === 268000
  && c.window === 1050000 && c.model === "codex-lb/gpt-6.1-terra" && c.from_hook === true && c.from_extension === true, c);
check("configured summarizer recorded", c.summarizer && c.summarizer.source === "configured"
  && c.summarizer.model === "codex-lb/gpt-6.3-astra", c.summarizer);

await handlers.get("turn_end")({ message: { role: "user", content: "hi" } }, ctx);
check("a user turn writes nothing", written.length === 1, written.length);
await handlers.get("turn_end")({ message: { role: "assistant", usage: { totalTokens: 0 } } }, ctx);
check("zero usage writes nothing", written.length === 1, written.length);
await handlers.get("turn_end")({ message: { role: "assistant",
  usage: { input: 90000, output: 1200, cacheRead: 40000, cacheWrite: 0, totalTokens: 131200 } } }, ctx);
check("retained written from the first measured turn", written.length === 2 && written[1].rec.kind === "retained"
  && written[1].rec.tokens_after === 131200 && written[1].rec.entry_id === "c0ffee01", written[1] ? written[1].rec : null);
await handlers.get("turn_end")({ message: { role: "assistant", usage: { totalTokens: 5000 } } }, ctx);
check("retained is written once", written.length === 2, written.length);

await handlers.get("session_compact")({ type: "session_compact", fromExtension: false, reason: "manual",
  compactionEntry: { id: "x1", timestamp: "2026-12-16T18:00:00.000Z", tokensBefore: 10 } }, {});
check("no session id means no record", written.length === 2, written.length);

const failing = new Map();
register({ on(name, fn) { failing.set(name, fn); } }, {
  env: {}, dir: () => dir, config: () => null, now: () => fixedNow,
  append: () => { throw new Error("disk full"); },
});
let threw = false;
try {
  await failing.get("session_compact")({ type: "session_compact", fromExtension: false, reason: "manual",
    compactionEntry: { id: "x2", timestamp: "2026-12-16T18:00:00.000Z", tokensBefore: 10 } }, ctx);
} catch {
  threw = true;
}
check("a failing write never escapes into pi", !threw, threw);

const files = readdirSync(dir);
check("one file per session", files.length === 1 && files[0] === SID + ".jsonl", files);
const text = readFileSync(join(dir, files[0]), "utf8");
const lines = text.trim().split("\n").map((line) => JSON.parse(line));
check("two lines, compacted then retained", lines.length === 2 && lines[0].kind === "compacted"
  && lines[1].kind === "retained", lines);
check("no summary or message text is stored", !/summary|Goal|messages/i.test(text), text.slice(0, 160));

if (failures.length) {
  console.log(failures.join("\n"));
  process.exit(1);
}
console.log("ok " + checks + " checks");
