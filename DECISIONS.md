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
- **Tested:** 12 liveness tests (stuck after the sustained window; fresh session working; quiet
  session + busy child working; dead pid; idle; header-only session; unknown rather than a guess;
  atomic contract; tail parser; partial first line), plus the full Behold suite: 515 tests, OK.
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

## 2026-12-03 — jj workspaces are their own shape (swarm-bl0)

- **Date:** 2026-12-03
- **Problem:** the fleet now creates jj workspaces (`jw add`). Herdr surfaces them as root
  workspaces that publish `jj_bookmark`/`jj_change`/`jj_status` metadata and, when not
  colocated, **no `worktree` record**. Behold called that "no worktree record and no git
  adapter" (R-2), read only `jj_bookmark` (R-5), dropped `jj_change`/`jj_status` in the cache
  sanitizer, and gave a workspace with no agent pane no representation at all — only a number
  in `behold.snapshot.workspaces`. A plain git worktree in a colocated repo publishes no jj
  tokens and is invisible to jj, so the two shapes must not be conflated in either direction.
- **Change:** `sources/repo.py` gains `jj_tokens()`, `token_values()` and `workspace_shape()`
  (pure snapshot reads: jj tokens and/or `workspaces[].worktree` → `jj_workspace`,
  `jj_colocated`, `git_worktree`, `git_checkout`, `none`). R-2 is `absent(jj workspace: no
  git worktree record)` for a jj workspace instead of `unknown(no worktree ...)`; R-5 exposes
  the published change id and status beside the bookmark, is workspace-scoped (a subdirectory
  lane is still recognised), and names which source answered. The cache token allowlist keeps
  all three jj keys. New `behold/workspaces.py` emits a top-level `workspaces` block with four
  workspace-only fields (`W-1` identity, `W-2` VCS shape, `W-3` coverage, `W-4` herdr's raw
  agent status), plus Markdown rendering. The liveness daemon gains the same shape rule:
  `_workspace_paths` uses `worktree.checkout_path` when herdr reports one and, only for a
  workspace that publishes jj tokens, falls back to the cwd of that workspace's panes (at
  most four, deduped), publishing `evidence.worktreePathSource`.
- **Why this approach:** the workspace's own published tokens are the only jj signal available
  without running jj (V3 removed the adapter for good reason), and they are workspace-scoped,
  so they answer the question R-5 was trying to answer from a lane cwd stat. The inventory is
  the smallest thing that can display an agentless jj workspace as itself: it reads the same
  one snapshot, walks nothing, and adds no liveness claim. The daemon fallback exists because
  without it a jj workspace's activity signal silently disappears (herdr prefers
  `quietSeconds`, which would then be session-only) and a lane writing files during a quiet
  session can read idle. Rejected: a second `.jj` stat walk of workspace roots
  (unbounded-adjacent, and herdr's tokens are authoritative), treating a missing worktree as
  an unknown repo (that is exactly the confusion), adding a workspaces subcommand (the roster
  is one document; a section keeps the join trivial), and letting the daemon fall back to a
  pane cwd for *every* workspace (a git pane cwd can be a subdirectory, which would weaken a
  signal that is currently authoritative).
- **Tested:** `tests/test_workspace_vcs.py` (17 tests): the fixture gains a full-token jj
  workspace, a colocated workspace, a linked git worktree with no tokens, and an agentless jj
  workspace. Tests pin both directions — jj recognised from tokens (including change/status)
  and a git worktree's R-2/R-5 unchanged — plus the cache round-trip, token expiry, held
  workspace omission, and the Markdown table; `tests/test_liveness.py` gains three tests (a
  git workspace still uses its worktree record; a jj workspace uses the pane cwd and reads
  working from a fresh file write; a plain workspace does not fall back to a pane cwd). Full
  suite: 535 tests, OK (was 515).
  Live snapshot (protocol 22, 55 workspaces): w6A starla and wF apothic-website-v2 read
  `jj_workspace` with bookmark/change/status, `agent_panes=0`, status `unknown` (the bead's
  shape); w1X sibyl reads `jj_colocated`; w7S/w7T (the `jj-*` named git worktrees) read
  `git_worktree`, no jj tokens, and their lanes' R-5 is `absent`; w17/wE are unchanged.
- **If reverted:** jj workspaces go back to reading as a missing git worktree, `jj_change`
  (the actual workspace identity) and `jj_status` disappear, an agentless jj workspace becomes
  invisible again, and the cache drops two of the three published jj tokens. A lane in a jj
  workspace loses the worktree activity signal in `liveness.json`, so a file-writing lane with
  a quiet session can be published as idle. Git worktrees are unaffected in either direction:
  R-2 for a reported worktree, R-5 `absent`, and `worktree.checkout_path` as the daemon path
  are pinned.
