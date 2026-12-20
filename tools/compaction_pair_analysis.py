#!/usr/bin/env python3
"""Read-only compaction analysis over Pi session logs: intervals, retention, thrash candidates."""
import datetime
import json
import os
import subprocess

SESS = os.path.expanduser("~/.pi/agent/sessions")
MODELS = os.path.expanduser("~/.pi/agent/models.json")
OUT = "/tmp/zetyy/compaction-events.tsv"


def parse_ts(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def load_windows():
    with open(MODELS, encoding="utf-8") as fh:
        doc = json.load(fh)
    out = {}
    for provider, body in (doc.get("providers") or {}).items():
        for model in (body or {}).get("models") or []:
            if isinstance(model, dict) and isinstance(model.get("id"), str):
                win = model.get("contextWindow")
                if isinstance(win, (int, float)) and win > 0:
                    out.setdefault((provider, model["id"]), int(win))
    return out


def tokens_of(usage):
    if not isinstance(usage, dict):
        return 0
    total = usage.get("totalTokens")
    if isinstance(total, (int, float)) and total > 0:
        return int(total)
    return int(sum(usage.get(k) or 0 for k in ("input", "output", "cacheRead", "cacheWrite")))


def scan(path):
    session_id = None
    events = []
    asst = 0
    model = None
    pending = None
    with open(path, "rb") as fh:
        for index, raw in enumerate(fh):
            if index == 0:
                try:
                    head = json.loads(raw)
                    session_id = head.get("id") if head.get("type") == "session" else None
                except ValueError:
                    pass
                continue
            if b'"type":"compaction"' in raw:
                try:
                    o = json.loads(raw)
                except ValueError:
                    continue
                if o.get("type") != "compaction":
                    continue
                ts = o.get("timestamp")
                before = o.get("tokensBefore")
                ev = {
                    "entry_id": o.get("id"),
                    "ts": parse_ts(ts) if isinstance(ts, str) else None,
                    "ts_iso": ts,
                    "tokens_before": before if isinstance(before, (int, float)) else None,
                    "from_hook": o.get("fromHook") is True,
                    "model": model,
                    "asst_before": asst,
                    "tokens_after": None,
                }
                events.append(ev)
                pending = ev
                continue
            if b'"role":"assistant"' in raw:
                try:
                    o = json.loads(raw)
                except ValueError:
                    continue
                msg = o.get("message") or {}
                if msg.get("role") != "assistant":
                    continue
                asst += 1
                if isinstance(msg.get("provider"), str) and isinstance(msg.get("model"), str):
                    model = (msg["provider"], msg["model"])
                total = tokens_of(msg.get("usage"))
                if total > 0 and pending is not None:
                    pending["tokens_after"] = total
                    pending = None
    return session_id, events


def pct(vals, p):
    s = sorted(vals)
    if not s:
        return None
    return s[min(len(s) - 1, int(round((len(s) - 1) * p)))]


def fmt(x):
    return "-" if x is None else ("%.3f" % x)


def main():
    windows = load_windows()
    listing = subprocess.run(
        ["rg", "-l", "-m1", '"type":"compaction"', "-g", "*.jsonl", SESS],
        capture_output=True, text=True, check=False).stdout.split()
    listing.sort()
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    sessions = []
    rows = []
    for path in listing:
        session_id, events = scan(path)
        if not events:
            continue
        seq = []
        prev = None
        for ev in events:
            model_key = ev["model"]
            win = windows.get(model_key) if model_key else None
            before, after = ev["tokens_before"], ev["tokens_after"]
            row = {
                "file": os.path.relpath(path, SESS), "session": session_id, "entry": ev["entry_id"],
                "ts": ev["ts_iso"], "hook": int(ev["from_hook"]),
                "model": "%s/%s" % model_key if model_key else "", "window": win,
                "before": before, "after": after,
                "util": (before / win) if (win and before) else None,
                "interval_s": None, "turns": None, "regrow": None, "regrow_frac": None,
                "retained_after": (after / before) if (after and before) else None,
            }
            if prev is not None and ev["ts"] is not None and prev["ts"] is not None:
                row["interval_s"] = ev["ts"] - prev["ts"]
                row["turns"] = ev["asst_before"] - prev["asst_before"]
                if prev["tokens_after"] is not None and before is not None:
                    row["regrow"] = before - prev["tokens_after"]
                    if win:
                        row["regrow_frac"] = row["regrow"] / win
            seq.append(row)
            prev = ev
        sessions.append(seq)
        rows.extend(seq)
    cols = ["file", "session", "entry", "ts", "hook", "model", "window", "before", "after",
            "util", "interval_s", "turns", "regrow", "regrow_frac", "retained_after"]
    with open(OUT, "w", encoding="utf-8") as out:
        out.write("\t".join(cols) + "\n")
        for r in rows:
            out.write("\t".join("" if r[c] is None else str(r[c]) for c in cols) + "\n")
    pairs = [r for r in rows if r["interval_s"] is not None]
    print("files_with_compactions", len(sessions), "events", len(rows))
    print("with_window", sum(1 for r in rows if r["window"]), "with_tokens_after", sum(1 for r in rows if r["after"] is not None),
          "from_hook", sum(r["hook"] for r in rows), "pairs", len(pairs))
    print("sessions_with_3plus", sum(1 for s in sessions if len(s) >= 3), "max_events_in_one_session", max(len(s) for s in sessions))
    for name, key, scale in (("interval_min", "interval_s", 60.0), ("turns_between", "turns", 1.0),
                             ("regrow_frac_of_window", "regrow_frac", 1.0),
                             ("retained_after_ratio", "retained_after", 1.0), ("util_at_trigger", "util", 1.0)):
        vals = [r[key] / scale for r in (pairs if key in ("interval_s", "turns", "regrow_frac") else rows)
                if r.get(key) is not None]
        print("dist", name, "n=%d" % len(vals), " ".join("p%d=%s" % (int(p * 100), fmt(pct(vals, p))) for p in (0.0, 0.1, 0.25, 0.5, 0.75, 0.9, 1.0)))

    def hits(pred):
        pair_hits = triple_hits = 0
        hit_sessions = set()
        for si, seq in enumerate(sessions):
            for i in range(1, len(seq)):
                if pred(seq[i - 1], seq[i]):
                    pair_hits += 1
                    if i >= 2 and pred(seq[i - 2], seq[i - 1]):
                        triple_hits += 1
                        hit_sessions.add(si)
        return pair_hits, triple_hits, len(hit_sessions)

    print("candidate rules: pair_hits triple_hits sessions_with_triple")
    for t in (5, 10, 15, 20, 30, 60, 120):
        print("interval<=%dmin" % t, *hits(lambda p, c, t=t: c["interval_s"] is not None and c["interval_s"] <= t * 60))
    for k in (1, 2, 3, 5, 10):
        print("turns<=%d" % k, *hits(lambda p, c, k=k: c["turns"] is not None and c["turns"] <= k))
    for f in (0.05, 0.10, 0.15, 0.20, 0.25):
        print("regrow_frac<=%.2f" % f, *hits(lambda p, c, f=f: c["regrow_frac"] is not None and c["regrow_frac"] <= f))
    for r_ in (0.5, 0.6, 0.7, 0.8, 0.9):
        print("retained_after_prev>=%.1f" % r_, *hits(lambda p, c, r_=r_: p["retained_after"] is not None and p["retained_after"] >= r_))
    print("shortest_intervals (min)")
    for r in sorted(pairs, key=lambda r: r["interval_s"])[:12]:
        print("  %6.1f min turns=%s regrow_frac=%s retained_prev=%s session=%s ts=%s" % (
            r["interval_s"] / 60.0, r["turns"], fmt(r["regrow_frac"]),
            fmt(None if r["retained_after"] is None else r["retained_after"]), r["session"], r["ts"]))
    print("tsv", OUT)


if __name__ == "__main__":
    main()
