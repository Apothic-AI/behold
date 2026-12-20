"""Per-lane compaction history: the durable store, the derived views, and the thrash flag.

Pi writes each compaction into the lane's session log, but the log does not record what triggered
the fold or how much context survived it. The companion extension
`pi-extension/compaction-history.ts` records both when Pi emits them, one JSON line per event under
`<behold state>/compactions/<session-id>.jsonl`. This module reads that store, backfills the same
facts from session logs written before the extension existed, and derives the roster fields K-1 (the
last two compactions, the interval since the previous one, and the back-to-back and thrash flags) and
K-2 (the full history, opt-in).

Store records (version 1), one JSON object per line:

kind "compacted"
    One compaction. session_id and entry_id identify it, ts is the entry timestamp, tokens_before is
    the context Pi measured at the trigger, window is the model's context window, reason is threshold,
    overflow, manual or unknown, and lane/pane name the lane that wrote it.

kind "retained"
    The context the lane carried into its first assistant turn after that compaction (tokens_after).

source is "live" (the extension wrote it) or "session-log" (backfill wrote it). When both exist for
one entry, the live record wins.

Back-to-back and thrash are derived within one session, never across sessions. A compaction is
back-to-back with the one before it in its session when the interval is at most SHORT_INTERVAL_S, or
when the context refilled by at most REFILL_BACK_TO_BACK of the window before the trigger. A lane is
thrashing when its last three compactions share one session and both pairs are back-to-back. The
thresholds were measured on 645 consecutive pairs in the session logs; see DECISIONS.md.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

STORE_VERSION = 1
STORE_NAME = "compactions"
RETENTION_DAYS = 90
VIEW_CAP = 1000
SHORT_INTERVAL_S = 300
REFILL_BACK_TO_BACK = 0.10
THRASH_RUN = 2
REASONS = ("threshold", "overflow", "manual", "unknown")
EXIT_OK, EXIT_ERROR, EXIT_USAGE = 0, 1, 2
RULE: dict[str, Any] = {
    "back_to_back": ("interval to the previous compaction in the same session <= short_interval_s, or the "
                     "context refilled by <= refill_back_to_back of the window before the trigger"),
    "thrash": "the last three compactions share one session and both pairs are back-to-back",
    "short_interval_s": SHORT_INTERVAL_S,
    "refill_back_to_back": REFILL_BACK_TO_BACK,
    "measured_on": "645 consecutive compaction pairs in 113 Pi session logs, 2026-12-16",
}


@dataclass(eq=False)
class Event:
    session_id: str
    entry_id: str
    ts: float
    ts_iso: str
    source: str
    lane: str | None
    pane: str | None
    reason: str
    tokens_before: int | None
    window: int | None
    model: str | None
    summarizer: dict[str, Any] | None
    from_hook: bool | None
    tokens_after: int | None = None
    interval_s: float | None = None
    refill_fraction: float | None = None
    back_to_back: bool = False

    @property
    def utilization_pct(self) -> float | None:
        if self.tokens_before is None or not self.window:
            return None
        return 100.0 * self.tokens_before / self.window

    @property
    def retained_fraction(self) -> float | None:
        if self.tokens_after is None or not self.tokens_before:
            return None
        return self.tokens_after / self.tokens_before


@dataclass
class Index:
    store_dir: str | None
    events: list[Event] = field(default_factory=list)
    error: str | None = None


def default_agent_dir(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    return env.get("PI_CODING_AGENT_DIR") or os.path.join(os.path.expanduser("~"), ".pi", "agent")


def default_behold_state_dir(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    base = env.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "behold")


def _epoch(text: Any) -> float | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        parsed = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.timestamp()


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _round(value: float | None, places: int) -> float | None:
    return None if value is None else round(value, places)


def _safe_name(session_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", session_id) or "session"


def _loads(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return None


def tokens_of(usage: Any) -> int:
    """Tokens a turn carries: the same measure behold reports as T-1."""
    if not isinstance(usage, dict):
        return 0
    total = usage.get("totalTokens")
    if isinstance(total, (int, float)) and not isinstance(total, bool) and total > 0:
        return int(total)
    return int(sum(_count(usage.get(key)) or 0 for key in ("input", "output", "cacheRead", "cacheWrite")))


def read_records(store_dir: str) -> list[dict[str, Any]]:
    """Every store record under store_dir. Malformed, unknown-version and unterminated lines are skipped."""
    records: list[dict[str, Any]] = []
    try:
        names = sorted(os.listdir(store_dir))
    except FileNotFoundError:
        return records
    for name in names:
        if name.endswith(".jsonl"):
            records.extend(_read_file(os.path.join(store_dir, name)))
    return records


def _read_file(path: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    with open(path, "rb") as fh:
        for raw in fh:
            if not raw.endswith(b"\n"):
                break  # the writer appends whole lines; an unterminated tail is a write in progress
            rec = _loads(raw)
            if isinstance(rec, dict) and rec.get("v") == STORE_VERSION and rec.get("kind") in ("compacted", "retained"):
                out.append(rec)
    return out


def pair_back_to_back(interval_s: float | None, refill_fraction: float | None) -> bool:
    if interval_s is not None and interval_s <= SHORT_INTERVAL_S:
        return True
    return refill_fraction is not None and refill_fraction <= REFILL_BACK_TO_BACK


def build_events(records: Iterable[Mapping[str, Any]]) -> list[Event]:
    """Merge live and backfill records into one event per (session, entry), then derive intervals and flags."""
    compacted: dict[tuple[str, str], Mapping[str, Any]] = {}
    retained: dict[tuple[str, str], Mapping[str, Any]] = {}
    for rec in records:
        sid, eid = rec.get("session_id"), rec.get("entry_id")
        if not isinstance(sid, str) or not sid or not isinstance(eid, str) or not eid:
            continue
        table = compacted if rec.get("kind") == "compacted" else retained
        prior = table.get((sid, eid))
        if prior is None or (prior.get("source") != "live" and rec.get("source") == "live"):
            table[(sid, eid)] = rec
    events: list[Event] = []
    for key, rec in compacted.items():
        ts = _epoch(rec.get("ts"))
        if ts is None:
            continue
        ret = retained.get(key)
        reason = rec.get("reason") if rec.get("reason") in REASONS else "unknown"
        events.append(Event(
            session_id=key[0],
            entry_id=key[1],
            ts=ts,
            ts_iso=str(rec.get("ts")),
            source=str(rec.get("source") or "unknown"),
            lane=_text(rec.get("lane")),
            pane=_text(rec.get("pane")),
            reason=reason,
            tokens_before=_count(rec.get("tokens_before")),
            window=_count(rec.get("window")),
            model=_text(rec.get("model")),
            summarizer=rec.get("summarizer") if isinstance(rec.get("summarizer"), dict) else None,
            from_hook=rec.get("from_hook") if isinstance(rec.get("from_hook"), bool) else None,
            tokens_after=_count(ret.get("tokens_after")) if ret is not None else None,
        ))
    events.sort(key=lambda ev: (ev.ts, ev.session_id, ev.entry_id))
    last: dict[str, Event] = {}
    for ev in events:
        prev = last.get(ev.session_id)
        if prev is not None:
            ev.interval_s = ev.ts - prev.ts
            if prev.tokens_after is not None and ev.tokens_before is not None and ev.window:
                ev.refill_fraction = (ev.tokens_before - prev.tokens_after) / ev.window
        ev.back_to_back = pair_back_to_back(ev.interval_s, ev.refill_fraction)
        last[ev.session_id] = ev
    return events


def is_thrashing(events: Sequence[Event]) -> bool:
    """True when the last three compactions share one session and both pairs are back-to-back."""
    if len(events) < THRASH_RUN + 1:
        return False
    tail = events[-(THRASH_RUN + 1):]
    if len({ev.session_id for ev in tail}) != 1:
        return False
    return all(ev.back_to_back for ev in tail[1:])


def lane_events(events: Iterable[Event], *, name: str | None, pane: str | None,
                session_id: str | None = None) -> list[Event]:
    """Events a lane owns. A record that names a lane belongs to that lane alone. A record without a lane
    (a session-log backfill has neither lane nor pane) belongs to the lane whose pane or verified session it carries."""
    out: list[Event] = []
    for ev in events:
        if name and ev.lane == name:
            out.append(ev)
        elif ev.lane is None and ((pane and ev.pane == pane) or (session_id and ev.session_id == session_id)):
            out.append(ev)
    return out


def serialize(ev: Event) -> dict[str, Any]:
    return {
        "entry_id": ev.entry_id,
        "session_id": ev.session_id,
        "ts": ev.ts_iso,
        "reason": ev.reason,
        "source": ev.source,
        "lane": ev.lane,
        "pane": ev.pane,
        "model": ev.model,
        "from_hook": ev.from_hook,
        "tokens_before": ev.tokens_before,
        "window": ev.window,
        "utilization_pct": _round(ev.utilization_pct, 1),
        "tokens_after": ev.tokens_after,
        "retained_fraction": _round(ev.retained_fraction, 3),
        "refill_fraction": _round(ev.refill_fraction, 3),
        "interval_since_previous_s": _round(ev.interval_s, 1),
        "back_to_back": ev.back_to_back,
        "summarizer": ev.summarizer,
    }


def summary_view(events: Sequence[Event]) -> dict[str, Any]:
    """K-1: the newest two compactions (newest first) and the flags for the lane."""
    last = events[-1] if events else None
    return {
        "count": len(events),
        "shown": [serialize(ev) for ev in reversed(events[-2:])],
        "last_at": last.ts_iso if last is not None else None,
        "back_to_back": bool(last is not None and last.back_to_back),
        "thrash": is_thrashing(events),
        "rule": RULE,
        "retention_days": RETENTION_DAYS,
    }


def full_view(events: Sequence[Event]) -> dict[str, Any]:
    """K-2: every compaction the lane owns, newest first, capped at VIEW_CAP."""
    newest_first = list(reversed(events))
    return {
        "count": len(events),
        "events": [serialize(ev) for ev in newest_first[:VIEW_CAP]],
        "truncated": len(events) > VIEW_CAP,
        "thrash": is_thrashing(events),
        "rule": RULE,
        "retention_days": RETENTION_DAYS,
    }


def load_index(behold_state_dir: str | None, *, now: float | None = None) -> Index:
    if not behold_state_dir:
        return Index(None)
    store = os.path.join(behold_state_dir, STORE_NAME)
    try:
        records = read_records(store)
    except OSError as exc:
        return Index(store, error=f"{type(exc).__name__}: {exc}")
    events = build_events(records)
    if now is not None:
        cutoff = now - RETENTION_DAYS * 86400
        events = [ev for ev in events if ev.ts >= cutoff]
    return Index(store, events)


def load_windows(models_path: str | None = None) -> dict[tuple[str, str], int]:
    """Context windows keyed by (provider, model id), from pi's models.json registry."""
    path = models_path or os.path.join(default_agent_dir(), "models.json")
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return {}
    out: dict[tuple[str, str], int] = {}
    providers = doc.get("providers") if isinstance(doc, dict) else None
    for provider, body in (providers or {}).items():
        models = body.get("models") if isinstance(body, dict) else None
        for model in models or []:
            if isinstance(model, dict) and isinstance(model.get("id"), str):
                win = _count(model.get("contextWindow"))
                if win and win > 0:
                    out.setdefault((provider, model["id"]), win)
    return out


def _write_atomic(path: str, lines: Sequence[str]) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.writelines(lines)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def backfill_session(path: str, store_dir: str, *, lane: str | None = None,
                     models_path: str | None = None) -> dict[str, Any]:
    """Write the compactions and retained turns of one Pi session log to <session>.backfill.jsonl.

    Streams the file: only compaction lines and assistant lines are parsed. The summary text is never
    copied. Rewriting the backfill file is idempotent, and the live extension's file is never touched.
    """
    windows = load_windows(models_path)
    header_id: str | None = None
    cwd: str | None = None
    model: tuple[str, str] | None = None
    pending: str | None = None
    compacted: list[dict[str, Any]] = []
    retained: list[dict[str, Any]] = []
    with open(path, "rb") as fh:
        for index, raw in enumerate(fh):
            if index == 0:
                head = _loads(raw)
                if isinstance(head, dict) and head.get("type") == "session":
                    if isinstance(head.get("id"), str) and head["id"]:
                        header_id = head["id"]
                    if isinstance(head.get("cwd"), str):
                        cwd = head["cwd"]
                continue
            if b'"type":"compaction"' in raw:
                entry = _loads(raw)
                if not isinstance(entry, dict) or entry.get("type") != "compaction":
                    continue
                if not isinstance(entry.get("id"), str) or not isinstance(entry.get("timestamp"), str):
                    continue
                compacted.append({
                    "v": STORE_VERSION, "kind": "compacted", "source": "session-log",
                    "entry_id": entry["id"], "ts": entry["timestamp"],
                    "lane": lane, "pane": None, "cwd": cwd,
                    "reason": "unknown", "will_retry": None,
                    "from_hook": entry.get("fromHook") is True, "from_extension": None,
                    "tokens_before": _count(entry.get("tokensBefore")),
                    "window": windows.get(model) if model else None,
                    "model": "%s/%s" % model if model else None,
                    "summarizer": None,
                })
                pending = entry["id"]
                continue
            if b'"role":"assistant"' in raw:
                line = _loads(raw)
                msg = line.get("message") if isinstance(line, dict) else None
                if not isinstance(msg, dict) or msg.get("role") != "assistant":
                    continue
                provider, name = msg.get("provider"), msg.get("model")
                if isinstance(provider, str) and isinstance(name, str):
                    model = (provider, name)
                total = tokens_of(msg.get("usage"))
                if total and pending is not None:
                    retained.append({"v": STORE_VERSION, "kind": "retained", "source": "session-log",
                                     "entry_id": pending, "ts": line.get("timestamp"),
                                     "tokens_after": total})
                    pending = None
    sid = header_id or os.path.splitext(os.path.basename(path))[0]
    records = compacted + retained
    for rec in records:
        rec["session_id"] = sid
    if records:
        _write_atomic(os.path.join(store_dir, _safe_name(sid) + ".backfill.jsonl"),
                      [json.dumps(rec, sort_keys=True) + "\n" for rec in records])
    return {"session_id": sid, "file": path, "compacted": len(compacted), "retained": len(retained)}


def prune_store(store_dir: str, *, now: float, days: int = RETENTION_DAYS, dry_run: bool = False) -> dict[str, Any]:
    """Remove whole sessions whose newest record is older than the window. A session with no dated record is kept."""
    cutoff = now - days * 86400
    files: dict[str, list[str]] = {}
    newest: dict[str, float] = {}
    try:
        names = sorted(os.listdir(store_dir))
    except FileNotFoundError:
        return {"store": store_dir, "removed": [], "kept": 0, "dry_run": dry_run, "retention_days": days}
    for name in names:
        if not name.endswith(".jsonl"):
            continue
        sid = name.split(".", 1)[0]
        path = os.path.join(store_dir, name)
        files.setdefault(sid, []).append(path)
        for rec in _read_file(path):
            ts = _epoch(rec.get("ts") or rec.get("recorded_at"))
            if ts is not None:
                newest[sid] = max(newest.get(sid, ts), ts)
    removed: list[dict[str, Any]] = []
    kept = 0
    for sid in sorted(files):
        last = newest.get(sid)
        if last is None or last >= cutoff:
            kept += 1
            continue
        removed.append({"session_id": sid, "newest": _dt.datetime.fromtimestamp(last, _dt.timezone.utc).isoformat(),
                        "files": [os.path.basename(p) for p in files[sid]]})
        if not dry_run:
            for path in files[sid]:
                os.unlink(path)
    return {"store": store_dir, "removed": removed, "kept": kept, "dry_run": dry_run, "retention_days": days}


def run_cli(args: Any, *, out: Any = None, now: float | None = None) -> int:
    """`behold compactions [list|backfill|prune]`. Output is JSON on stdout; diagnostics on stderr."""
    out = sys.stdout if out is None else out
    now = time.time() if now is None else now
    state = getattr(args, "state_dir", None) or default_behold_state_dir()
    store = os.path.join(state, STORE_NAME)
    action = getattr(args, "action", None) or "list"
    if action == "list":
        index = load_index(state, now=now)
        if index.error is not None:
            print("behold compactions: the store is unreadable: %s" % index.error, file=sys.stderr)
            return EXIT_ERROR
        events = index.events
        lane = getattr(args, "lane", None)
        if lane:
            events = lane_events(events, name=lane, pane=lane)
        session = getattr(args, "session", None)
        if session:
            events = [ev for ev in events if ev.session_id == session]
        limit = getattr(args, "limit", None) or VIEW_CAP
        newest = list(reversed(events))
        doc = {"store": store, "count": len(events), "retention_days": RETENTION_DAYS,
               "events": [serialize(ev) for ev in newest[:limit]], "truncated": len(events) > limit}
        print(json.dumps(doc, indent=2, sort_keys=True), file=out)
        return EXIT_OK
    if action == "backfill":
        paths = list(getattr(args, "paths", None) or [])
        if not paths:
            print("behold compactions backfill: give at least one Pi session .jsonl path", file=sys.stderr)
            return EXIT_USAGE
        results = []
        for path in paths:
            try:
                results.append(backfill_session(path, store, lane=getattr(args, "lane", None)))
            except OSError as exc:
                print("behold compactions backfill: %s: %s" % (path, exc), file=sys.stderr)
                return EXIT_ERROR
        print(json.dumps({"store": store, "backfilled": results}, indent=2, sort_keys=True), file=out)
        return EXIT_OK
    if action == "prune":
        days = getattr(args, "days", None) or RETENTION_DAYS
        doc = prune_store(store, now=now, days=days, dry_run=bool(getattr(args, "dry_run", False)))
        print(json.dumps(doc, indent=2, sort_keys=True), file=out)
        return EXIT_OK
    print("behold compactions: unknown action %r" % action, file=sys.stderr)
    return EXIT_USAGE
