# Decisions — behold

Why each change to this component was made. Read this before changing the component;
append an entry after landing a change. A few lines per entry, not an essay.

## Template

- **Date:** YYYY-MM-DD
- **Problem:** what was wrong or what was needed
- **Change:** what was done
- **Why this approach:** why this way, and what was rejected
- **Tested:** what it was tested against, and what happened
- **If reverted:** what breaks

## Entries

(none yet — entries are appended going forward, not backfilled)

## 2026-12-03 — Lane liveness daemon published for herdr (swarm-upov)

- **Date:** 2026-12-03
- **Problem:** herdr derives `agent_status` from terminal tail matching, so a lane waiting on a
  deadlocked child keeps its spinner and reports `working` forever. Measured on w89: spinner
  visible, no worktree write for 2h+, a test "running" 62 min, pi at 1.9% lifetime CPU.
- **Operator override:** the earlier Behold rule — read-only, derive-on-demand, no daemon, no
  liveness claim — was a design choice, and the operator deliberately changed it at ~02:56 EST on
  2026-12-03. `behold daemon` is now the one liveness derivation; the roster keeps its old rules
  and never imports or reads the daemon's file.
- **Change:** new `behold/liveness.py` and `behold daemon [--once]`; `session.load_tail()` and
  `last_entry_kind()` added to the existing parser; `home/.config/systemd/user/behold-daemon.service`
  installs the 30 s loop. It publishes `~/.local/state/behold/liveness.json` (temp file +
  `os.replace`), schemaVersion 1, keyed by pane id.
- **Why this signal set:** four independent signals, all read fresh each tick: (1) the pane's live
  foreground pid from `herdr pane process-info`, checked in `/proc` (never a stored pid); (2) the
  pi session's last timestamped entry, read from a 256 KiB tail through the **same** `_compact`
  parser and `last_entry_ts()` / `turn_span()` the roster uses — no second parser; (3) the newest
  worktree mtime under a bounded walk; (4) the process-tree CPU delta between ticks. Screen/PTY
  output is not an input; herdr's `agent_status` is read only to decide whether a quiet lane is
  claiming work. Signal 4 is what closes the long-tool-call trap: pi writes the tool-call entry,
  then nothing until the tool returns, so a legitimate 10-minute `go test` is session-quiet while
  its children burn CPU. A second parser or a PTY-activity input would have reproduced the defect.
- **Thresholds:** tick 30 s; `stuck_after` 3600 s; `working_window` 300 s; CPU epsilon 0.5 CPU-s
  per 60 s reference window (scaled by the actual tick window); 2 consecutive quiet ticks. The hour
  is the operator's measured floor (62 min of silent test, >2 h of no worktree write) and is above
  normal long calls; a legitimate >1 h tool call is the one known false-positive case, so the age is
  published and both `BEHOLD_STUCK_AFTER_S` and `--stuck-after` exist. Five minutes would false-flag
  the 10-minute test that motivated the trap; two hours would have missed the 62-minute hang. The
  working window never creates a stall by itself — a lane with no activity for 5 minutes stays
  `working` until the hour. Measured idle lanes burn 0.05–0.13 CPU-s per 30 s against the 0.25 CPU-s
  epsilon (about 2× headroom), while working lanes burned 3–10 CPU-s; the incident's wedged child was
  at ~0. Worktree bounds are depth 3, 1500 entries, 50 ms; `.git`/`node_modules` plus generated
  stores (`target`, `.venv`, caches) are never entered. A missing value is named in `missing`, never
  treated as quiet.
- **Tested:** 10 liveness tests (stuck after the sustained window; fresh session working; quiet
  session + busy child working; dead pid; idle; header-only session; unknown rather than a guess;
  atomic contract; tail parser; partial first line), plus the full Behold suite: 513 tests, OK.
  Live pass over 41 agent panes: first tick 430.0 ms (cold: session tails + worktree scans), steady
  tick 161.2 ms (another run: 272/265/177 ms), 6 working / 35 idle, no stuck at that moment. Example:
  w17:p1 session age 524.4 s, `lastEntryKind=tool_call`, tree CPU delta 9.76 s over 30.5 s => working
  (the long-tool-call case in the wild). w1Z:p1 session age 8798 s, CPU delta 0.09 s => idle. A
  header-only session (155 bytes, created never used) uses its header timestamp and reports 28988 s,
  not "unknown". Component costs: snapshot 8.4 ms; process-info 2.36 ms × 41; /proc scan 939 procs
  11–19 ms; 183.8 MB session tail 26.6 ms (typical 1.2 ms); worst worktree 57 ms at the 1501-entry cap.
- **If reverted:** `behold daemon` and the snapshot disappear; herdr falls back to screen matching and
  the w89-style hang again reads as `working`. The roster is unaffected either way: it does not import
  `liveness`, does not read `liveness.json`, and its behaviour and tests are unchanged.
