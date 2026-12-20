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

## 2026-12-04 — The hold is a record-layer property, and the document says so (swarm-7oe)

- **Date:** 2026-12-04
- **Problem:** the roster withholds a held workspace's lanes (59/59 fields `held`, value `null`),
  but `herdr agent read <pane id> --source visible` returns that pane's terminal text — mode, rooms,
  profile. `held` therefore *looks* like containment and is not one. Nothing in the fields says
  which fact a `held` value is, and the only thing preventing an accidental crossing was one call
  site's predicate in the leader board, commented and tested in `67c52a928`.
- **Change:** `behold.privacy.scope` is published in every roster document (`layer: "record"`,
  what it is enforced in, what it is not — naming `herdr agent read` — the limit `values, not
  existence`, and the list's single source). The Markdown rendition gains one line saying the same.
  `tests/test_topology_privacy.py::test_the_privacy_block_states_where_the_holds_stop` asserts it.
- **Why this approach:** the hold is this component's own constant
  (`guard.DENIED_WORKSPACES` / `--deny-workspace`); herdr's tree has **0** references to any hold
  concept, its `handle_agent_read` is resolve → lookup → `read_terminal_snapshot` with no policy
  stage, and herdr already uses `panes[].held` for an unrelated *keeper* hold. So a transport
  refusal is a new fail-able feature with a second policy source, not a bug fix, and it is the
  herdr owner's and the operator's decision. Rejected: enforcing in the transport from here;
  forbidding hand-built pane ids (the id is in `herdr api snapshot`); withholding the id from the
  roster (kills the "a held lane cannot vanish silently" property for no gain). The follow-up worth
  doing is the inverse — herdr owns the setting, behold reads it — so both layers agree by
  construction.
- **Tested:** full suite `tests/run-tests.sh`: `Ran 536 tests ... OK`, `PASSED` (535 before; the
  new test is the +1, and it is listed by name in the run). Evidence for the decision, all
  read-only: 34/49 lanes `held` at 59/59 fields under `--deny-workspace w17` with 68 denials and no
  open attempt for a denied lane; `herdr agent read w17:p7T --source visible` serving a held pane's
  footer (rc=0, 5125 B); `herdr agent read w2:p1A --lines 0` refusing only because that pane runs
  no agent (`agent_not_found`, 0 bytes); pane content absent from `session.json` and both herdr
  logs. The reserved pane's text was never read. Full record:
  `docs/fleet-model/DECISION-held-workspace-scope-2026-12-04.md`.
- **If reverted:** the roster goes back to implying containment it does not have, and the next
  consumer that reads footers "for every row" crosses a held pane with every test still green.

## 2026-12-05 — the held set is derived from herdr's published policy, not kept beside it (swarm-emdo)

- **Problem:** the hold was this component's constant, enforced only in the roster's read path, so
  the transport served the text the roster withheld — the finding the previous entry records. The
  recommended follow-up there was to invert the source of truth rather than duplicate it, which
  needed herdr to own a policy first.
- **Change:** herdr now owns it (see `src/apps/herdr/DECISIONS.md`, same date) and publishes the
  effective lists as `content_policy` in `herdr api snapshot`. `guard.Policy.adopt_content_policy`
  **replaces** the denied sets with those published lists — including when they are empty — and the
  roster and the liveness daemon both adopt it from the snapshot they already read, before the
  admission map is built and before any lane path is opened. **One case deliberately does not
  adopt:** a block whose `source` is `missing:<path>` — herdr has the concept but no policy
  configured on this machine. That is not "the operator released everything", and it is not a
  reason to drop this component's floor, because public workspace ids restart at `w1` per install
  and what `w2` names here is a decision about this machine. The run says `used: legacy-constant`
  *and* prints herdr's own `missing:` path, so both facts travel together. `behold.guard.DENIED_*` survive only
  as a compatibility floor for a herdr too old to publish a policy; `behold.privacy.policy_source`
  says which of the two was used (`used: "herdr"` with herdr's own `source: file:<path>`,
  or `used: "legacy-constant"` when herdr reports `missing:<path>` or publishes no block). `--deny-workspace`/`--deny-pane` are now
  unioned with either source, so an explicit flag can never be undone by the transport.
  `behold.privacy.scope.layer` becomes `transport+record`, and the block names what is still not
  covered: the client's own subscription stream, and any process running as the same uid.
- **Why this approach:** the two layers agree by construction only if exactly one of them holds the
  policy. Deriving from the snapshot also means no new child process, no new file read, and no new
  credential — the capture this component already makes carries the answer. Rejected: keeping the
  constant as a floor *and* using the published lists (a union cannot observe "herdr no longer
  withholds this", so the constant stays the real policy while the document claims otherwise);
  reading herdr's policy file directly (a second implementation of its format, and a second read
  path that could disagree with the transport's own answer); and treating a snapshot without a
  policy block as "nothing held" (that is the one direction that would silently unhold `w2` on a
  machine running an older herdr).
- **Fail closed, twice:** a snapshot whose `content_policy` carries `load_error` stops the run with
  a source error (exit 3) rather than publishing a fleet state whose guardrail is down, and a
  malformed published list is an error rather than a partial list (dropping an entry would widen
  what is readable).
- **Tested:** the full suite `tests/run-tests.sh`: `Ran 546 tests ... OK`, `PASSED` (536 before; the
  new module adds 10, and the privacy-scope test was rewritten for the new statement).
  `tests/test_content_policy.py` asserts both directions through the real CLI over a synthetic
  topology: a published empty policy **unholds** the workspace the legacy constant held (the
  inversion — the assertion a half-migration would fail); a published hold on a workspace this
  component never knew about is honoured by the record layer; no policy block leaves the legacy
  floor and says `used: legacy-constant`; an explicit `--deny-workspace` survives a published
  policy; `load_error` and a malformed list each exit 3; and the `Policy` unit tests cover
  idempotent adoption and CLI overrides across repeated ticks.
- **If reverted:** the roster goes back to its own constant, which no longer matches what the
  transport enforces the moment the operator changes `herdr policy` — the document would claim a
  hold the server does not apply, or hide one it does.

## 2026-12-04 — a per-lane pane-content hash for delta filters (swarm-5iz6)

- **Date:** 2026-12-04
- **Problem:** checkers re-read every lane's pane text on every run to decide what changed
  (the Muse fleet check reads yellowstone-leader and every Yellowstone worker pane each
  time, ~1.15M input tokens per run at a 15-minute cadence). Behold had no value a checker
  could diff: its only hashing was mode-definition fingerprints, and `liveness.json` tracked
  activity ages but no content.
- **Change:** `behold/pane_content.py` (new): `read_visible(pane_id)` is one bounded,
  one-shot `herdr agent read <pane> --source visible --format text` under a new guard
  purpose (`herdr-pane-content-read`), and `content_hash(text)` is SHA-256 over the
  normalised tail (`sha256:<64 hex>`). The roster gains lane field **`H-7`**; the daemon's
  per-lane `evidence` gains `paneContentHash` + `paneContentHashState`
  (`present`/`unknown`/`held`) and, when not present, `paneContentHashMarker:
  "unreadable"` with a typed `paneContentHashReason` (and the `missing` entry). Both
  surfaces use the same reader and the same construction, so a roster value and a daemon
  value for the same content are equal.
- **Why this input construction:** the hash is a **contract other checkers build on**, so
  the only property that matters is that equal content means an equal value. Hence a
  framing-free input — no pane id, tick, timestamp, pid or duration — and only invisible
  chrome normalised (CRLF, ANSI escapes, trailing line padding, trailing blank lines). The
  empty-string hash is deliberately never published: `""` has a perfectly valid
  `sha256:` value, so an unreadable pane reports the `unreadable` marker (outside the
  `sha256:` grammar, therefore uncollidable) with a state a consumer must branch on. Two
  `unknown` ticks are not "unchanged".
- **Why volatile content is normalised in exactly one place:** a working lane's tail carries
  a ticking clock, a spinner and token counters; those are left in, because they are real
  visible changes and a working lane is the one worth reading. The exception is pi's own
  repeat badge: measured 2026-12-04 over 67 panes 90 s apart, the only non-working lane that
  changed changed `×3` -> `×4` on `✕ Mode definitions changed … again ×N`, and six idle/done
  lanes carried that counter. A counter that increments on an idle lane would make a delta
  filter read it forever, so the badge is normalised to `×N` on lines starting with a
  notification glyph — narrow on purpose: a changed message still changes the hash, and a
  `×2` inside real output is untouched. Rejected: normalising all parenthesised durations or
  the token counters (that would equate states a reader can distinguish), and normalising
  `×N` everywhere rather than on notification lines (it would hide real output).
- **Why the read is gated:** a snapshot-file run has no pane behind the topology, so `H-7`
  there is `unknown` with "no live pane to hash" rather than a hash of a fixture; a
  projection that does not name `H-7` reads no pane (the same cost rule as
  `read_sessions`). Rejected: hashing the session JSONL tail the daemon already reads
  (cheap, but it is not the visible content checkers see — a lane can be visually changed
  with an unchanged tail, and the contract would be about the wrong artefact); hashing the
  empty string for unreadable panes; and normalising clocks/spinners.
- **Cost:** one pane read per lane per tick, measured 3.5 ms p50 / 5.8 ms max / 230 ms for
  65 panes; the daemon tick moved 0.45 s → 0.65 s in-process on this machine. The roster
  additionally records each read in the guard receipt (`herdr-pane-content-read`), so
  `behold.guard.spawns` still answers "what ran".
- **Tested:** new `tests/test_pane_content.py` (28 tests): stability across moment and pane
  id; one-visible-character sensitivity; cosmetic normalisation; the exact argv; the
  ticking-clock and token-counter cases pinned as *intended* change; unreadable as
  exit/timeout/empty/malformed-id with no value; the daemon's evidence in present,
  unreadable and held forms, two-tick stability and two-tick change, and that the hash does
  not alter the liveness verdict; the roster field present/unknown/held; and the
  repeat-badge normalisation both ways (badge count equal, message change different,
  `×N` inside real output untouched). Full suite `tests/run-tests.sh`:
  `Ran 575 tests ... OK`, `PASSED` (547 before; the new file adds 28). Live evidence,
  2026-12-04: two daemon ticks 120 s apart, 69 lanes — 18 idle/done lanes held their value
  byte for byte (five of them while their repeat badge sat at ×209), every changed lane was
  working, and the roster's H-7 agreed with the daemon on all 18. A third tick pair
  showed a lane that had just finished holding steady (`wE:p1` d9e4b47d… unchanged).
- **If reverted:** checkers go back to reading every pane's text on every run. Any consumer
  that has started diffing `H-7`/`paneContentHash` would see the field disappear rather
  than a wrong value, which is the failure mode this field's state vocabulary is for.

## 2026-12-11 — Per-lane provider/model/thinking in liveness evidence (swarm-pcx1)

- **Date:** 2026-12-11
- **Problem:** liveness.json carried no provider/model/thinking per lane, so which route a lane is on needed hand /proc reads and the instruments disagreed (footer vs session vs instance); a deleted instance dir was indistinguishable from unmeasured.
- **Change:** new behold/lane_model.py resolves, per pane tick, the pi child owning PI_CODING_AGENT_DIR (newest /proc starttime) among herdr-reported pids and reads its settings.json: defaultProvider, defaultModel (string and object shapes), defaultThinkingLevel, modelThinkingLevels. liveness.py publishes evidence laneModel with measured/cannot-measure per field; classify is untouched. Tests: tests/test_lane_model.py, 19 arms.
- **Why this approach:** selection by env ownership, not first pid (the pi-profile wrapper carries none, which once read as 0 of 8 on qwen4); only the pi key resolves an object defaultModel — another key is an unexplained schema and answers cannot-measure rather than a guess; a deleted instance dir answers cannot-measure WITH the path. Rejected: session model_change (describes the turn and resurrects dead routes) and footer parsing (describes the process, once said 524288 on a 65536 server).
- **Tested:** 19/19 new arms green; RED against the pre-change tree reproduced by leader (base copy + new test file); full suite tests/run-tests.sh PASSED rc=0 (594 tests); manifest 72/72. Live probe pre-install: 16 lanes with agent-dir owners -> 13 measured, 3 cannot-measure with paths (qwen4-vast-leader launch-SVQ3g4, r-830g-mcp-draft-publish launch-lDCW0O, summaries-twice launch-n5mkBu).
- **If reverted:** liveness loses laneModel again; route questions go back to hand /proc+settings reads and deleted-dir lanes read as absent instead of named-unmeasurable.

## 2026-12-11 - Lane profile/mode and worker-leader mismatch in liveness evidence (swarm-k5vn)

- **Date:** 2026-12-11
- **Problem:** operator 2026-12-11: a worker lane (qwen4-clearing, muse-for-linux space) ran the leader profile since recreation, undetected. The laneModel block (swarm-pcx1) reported provider/model/thinking but not PI_PROFILE/PI_MODE, and nothing flagged worker-mode-on-leader-profile. No pil role record existed for that lane either, so no downstream record named its intended role.
- **Change:** behold/lane_model.py reads PI_PROFILE and PI_MODE from the SELECTED pi child env (the same selection pcx1 uses; never the wrapper) and publishes profile, mode, and profileModeMismatch in the laneModel block. Mismatch is narrow: PI_MODE=worker with PI_PROFILE=leader, or PI_MODE=leader with PI_PROFILE=worker or worker-*. Measured pairs outside that rule are matched (custom profile names and overlord included); a missing value on either side is cannot-measure with that side named. liveness.py's exception fallback carries the same three keys as cannot-measure. Evidence only: classify is untouched.
- **Why this approach:** the selected child's env is the measured fact; lane names, models and settings are guesses this component exists to avoid. A deleted instance dir still answers profile/mode from the env (the process is measurable even when its settings file is not). Rejected: inferring the intended role from the pil role record (absent for qwen4-clearing, and that absence is itself the gap) and widening mismatch to any profile!=mode pair (custom worker profiles such as worker-sysops are legitimate).
- **Tested:** tests/test_lane_model.py 29/29 OK (10 new methods: the qwen4 worker+leader mismatch shape, matched pairs including worker-sysops/custom/overlord, leader-on-worker/worker-qwen4-vast mismatches, absent PI_PROFILE, absent PI_MODE, selected-child-not-wrapper, no-process shape, deleted-instance-dir env, daemon end-to-end publication, daemon fallback shape). Red-proof: parent d779c35b5 archived to /tmp/behold-red with only the new test file copied in - Ran 29, FAILED errors=15, every failure a new arm (KeyError profile/profileModeMismatch), no import noise. Full suite tests/run-tests.sh PASSED rc=0 (604 tests). MANIFEST.sha256 re-stamped and verified 72/72.
- **If reverted:** liveness loses profile/mode/mismatch again; a worker running a leader profile is invisible until someone reads /proc by hand.

## 2026-12-11 - Per-lane RSS in liveness evidence (swarm-u9vdg, BEHOLD-RSS-ADDENDUM-20261211)

- **Date:** 2026-12-11
- **Problem:** operator 2026-12-11: behold tracked profile/mode/provider/model/liveness but not memory; a leader session held ~1 GB invisibly during laptop memory pressure. No per-lane RSS existed in the daemon snapshot, so memory pressure had no named lane.
- **Change:** new behold/rss.py reads VmRSS from /proc/<pid>/status of the selected pi child (the same lane_model selection: owner of PI_CODING_AGENT_DIR, newest starttime) and publishes evidence rss beside laneModel: rssBytes (bytes, null when cannot-measure), rssFlag (ok/warn/alert), pid, and sessionAgeSeconds cannot-measure (the daemon already publishes sessionAgeSeconds/quietSeconds at the evidence top level). Thresholds are named constants RSS_WARN_BYTES = 800 MiB and RSS_ALERT_BYTES = 1536 MiB. liveness.py gains an injectable rss_provider and an exception fallback with the same shape; classify untouched. FIELD-LEDGER P-11 row notes the rss block is daemon evidence, not P-11. MANIFEST.sha256 restamped (73 rows, rss.py added).
- **Why this approach:** measured from the lane's own pi process only, never agent_status, cwd, tab label or session file size. The wrapper (newer, herdr group leader) lacks PI_CODING_AGENT_DIR so it can never be selected; its small RSS cannot masquerade as the lane's. Unmeasurable renders cannot-measure with value null, never 0 (0 would claim the lane uses no memory). Threshold wording change vs the bead: 800MB/1.5GB read as MiB/GiB-exact (838860800 / 1610612736 bytes) so boundary tests state exact bytes. Session/process age is not derived in this tranche (it needs a starttime+btime+uptime derivation); the existing top-level ages are already published. Rejected: first/foreground pid (the wrapper), summing the pane tree (tool children inflate it), session-file size (disk, not resident memory), and a roster field (the daemon snapshot is the surface consumers read; swarm-pcx1/k5vn set the precedent of daemon evidence blocks).
- **Tested:** tests/test_lane_model.py RssMappingTests (5) + DaemonRssPublicationTests (3): pi-child RSS wins over a newer wrapper, threshold boundaries at both constants, missing status / no pi child / no process are cannot-measure never 0, daemon publishes rss for the selected child, unreadable status and provider failure still publish the field shape. Red proof: pre-fix tree (archive of HEAD) with only the new test file, at /tmp/behold-red-u9vdg: Ran 8, FAILED (failures=5, errors=3), rc=1. Green: RSS arms 8/8 OK; targeted test_lane_model + test_liveness Ran 52 OK; full suite tests/run-tests.sh Ran 612 tests OK, PASSED rc=0. MANIFEST.sha256 verified 73/73. Tests ran only against temp fixtures, never the live daemon or live liveness.json.
- **If reverted:** liveness loses evidence rss again; per-lane memory goes back to hand /proc reads and an over-threshold lane is invisible until someone measures it.


## 2026-12-12 - Per-lane stall evidence from the session log (swarm-wr2ec, BEHOLD-STALL-20261212)

- **Problem:** operator 2026-12-11 (19:15 EST): behold showed ``working`` during provider retry loops. ``classify`` reads quietness (session/worktree/CPU ages), and a retry loop keeps appending session entries, so the session stays fresh and the lane reads working while making no progress. No per-lane fact named last progress, recent provider errors, or bead-lease staleness beside the RSS flag.
- **Change:** new ``behold/stall.py`` derives, from the active branch of the bounded session tail only, an evidence block published beside ``rss``: ``flag`` (ok/stalled) and ``arm`` (errors-dominate/no-progress/none), ``lastProgressAt``, ``lastToolCallAt``, ``lastSuccessfulToolAt``, ``recentProviderErrors`` (count + window), ``recentToolCalls``, ``recentSuccessfulTools``, ``noProgressSeconds``, ``activeTurn``, and a ``lease`` cross-check subfield. ``session.py`` now parses ``toolResult.isError`` as ``tool_is_error`` (measured on this fleet: the field was dropped before, so a failed result was indistinguishable from a successful one; absent stays ``None``, never false-by-default). ``liveness.py`` gains injectable ``stall_provider`` and ``lease_fact_provider``; the default derivation consumes the same bounded tail ``_session_activity`` already read this tick (no second read, no full-file read), and the exception fallback publishes the cannot-measure shape. ``FIELD-LEDGER.md`` P-11 row notes the ``stall`` block is daemon evidence, not P-11 (roster field counts unchanged: 60 per-lane / 61 lane-global / 65 unique, pinned by test_v3_residuals). MANIFEST.sha256 restamped (75 rows, stall.py and test_stall.py added).
- **Why this approach:** evidence-only exactly like ``rss``/``laneModel`` -- ``classify`` is untouched, so a retry-loop lane still classifies ``working`` in this tranche and the new block is what names the stall. Progress is a tool-call issuance or a successful tool result on the ACTIVE branch (ancestors of the leaf); an abandoned branch's success is a quotation, not progress. Thresholds are named constants tested at their boundaries: ``ERROR_WINDOW_S = 600`` / ``ERROR_MIN = 3`` (three provider failures in ten minutes with zero successful results is the loop; one is a blip the retry absorbs), ``NO_PROGRESS_S = 900`` (fifteen minutes without a tool step exceeds a healthy pause between steps), ``ACTIVE_WINDOW_S = 600`` (an entry this recent means the lane is still arriving at the log). The no-progress arm requires an active turn (recent entry, not a completed assistant message), which is the long-tool-call guard: pi writes nothing during a legitimate long call, and session evidence alone cannot tell executing from wedged, so quietness alone never fires it. Provider error is ``stopReason == "error"`` only; ``aborted`` is not a provider retry (measured). Unmeasurable (no session, no timestamps, no progress record and no turn start, or a tail that does not cover the error window) is cannot-measure with null values, never ok and never 0. The lease cross-check takes injected facts only: absent is cannot-measure, never fresh-by-default, and the daemon spawns no ``bd`` per tick. Rejected: wiring stall into ``classify`` (evidence-only is the component doctrine; activation is a later decision), quietness-only derivation (that is the defect), pane-text scraping (chrome over measurement), a roster field (the daemon snapshot is the surface RSS/laneModel set as precedent), and per-tick ``bd`` subprocesses (unmeasured cost; the consumer that owns a lease source injects it). Hookup: pre-overlord-check (swarm-hbhvi) consumes ``stall.flag == stalled`` cross-checked with its lease rule when its activation tranche lands; live prompting stays out of this tranche.
- **Tested:** ``tests/test_stall.py`` (31 tests): retry-loop shape, healthy tool use, issuance-as-progress, failed-result exclusion, long single tool call guarded ok, no-progress active turn, turn-start origin, completed-turn guard, aborted-not-provider-error, active-branch abandonment, cannot-measure shapes (empty, untimestamped, no-origin, short tail, missing file), lease arms (stale named beside stall, fresh does not clear, absent is cannot-measure, bound-without-expiry), parser ``isError`` fact, reader sentinel-freedom (no message text, arguments or error text in the block), and daemon publication beside rss with classify still ``working`` on the retry-loop fixture. RED before the module existed: Ran 31, FAILED (failures=26, errors=5), exit 1. GREEN after: Ran 31, OK. Full suite ``tests/run-tests.sh``: Ran 643 tests, OK, PASSED rc=0 (612 before; the new file adds 31). MANIFEST.sha256 verified 75/75 via ``awk '{print $1"  "$2}' MANIFEST.sha256 | sha256sum -c -`` rc=0. Hermetic only: temp session files, fixture snapshot and /proc, synthetic clock; no live lane, daemon, install or bd read was touched, and no session text was retained.
- **If reverted:** liveness loses evidence ``stall`` again; a lane in a provider retry loop reads only ``working`` with a fresh session, and last-progress / recent-error / lease facts go back to hand session-log reads per lane.

## 2026-12-12 - Bounded-memory roster session loading (swarm-xvaqz, MEMCAP-20261212)

- Problem: operator 2026-12-12 (04:20 EST, measured on vici): behold roster PSS 2.25 GB on 30 s scans, during fleet-wide swap pressure (30 GiB RAM, load about 25). A live roster --cache off --json was measured at 2,041,392 KiB RSS and a plain roster --json at 1,061,366 KiB PSS; the fleet session files total about 994 MiB and the largest single file (overlord) is 658.7 MiB. The mechanism: session.load parsed each file whole (util.read_jsonl reads bytes, decodes, splits into lines, and retains every raw dict), then _compact built a second full copy, and Context.session_cache retained every lane view for the whole run. The daemon was not the cost (MemoryCurrent about 19 MiB, MemoryPeak 58.9 MiB, interval 30 s) and the roster --cache flag only gates the SQLite reporter cache, not session parsing.
- Change: util.iter_jsonl_counted streams a JSONL file line by line with read_jsonl counting semantics (bytes_read, lines, malformed, partial_tail with the same final-line rule, duplicate_ids) and an empty entries list by design. session.load consumes it and compacts each raw entry before reading the next, so peak memory tracks the compact view plus the largest line, never the raw file twice over. Context.session_cache is now an LRU OrderedDict bounded by SESSION_CACHE_MAX_FILES = 8 files and SESSION_CACHE_MAX_ENTRIES = 250000 retained compact entries; a view larger than the entry bound is returned but not retained, and eviction only costs a re-parse. session_reads gains evicted and retained_entries counters, published as session_cache_evicted and session_cache_retained_entries in behold.session_reads. read_jsonl remains as the compat API. MANIFEST.sha256 restamped (76 rows, test_session_memory.py added). No roster field values change; classify thresholds untouched.
- Why this approach: aggregates (totals, context tokens, cache stats) are computed over the active chain, so a bounded tail read (load_tail) cannot replace full parsing for the roster -- it would fabricate chain_partial aggregates or drop fields. Streaming keeps every derived value identical while removing the raw-file retention, and the LRU bound caps what the run retains across lanes, which was the unbounded term. Rejected: a TTL roster snapshot cache (serves stale lane state and would need its own invalidation contract), lengthening the daemon interval (the daemon is already cheap; the roster invocations from leader-board and ad-hoc panels are the cost), and mtime gates inside a one-shot roster (nothing persists between runs to gate against). Eviction is safe because the cache is a parse dedupe keyed by resolved path, never a result cache.
- Tested: tests/test_session_memory.py (9 tests): streaming load never calls the whole-file reader, counts and diagnostics preserved (malformed mid-file, partial final line, duplicate ids, bytes_read, lines), compact view retains no message text (sentinel), read_jsonl compat unchanged, LRU eviction order with dedupe hit refresh, oversized view returned not retained, default bounds pinned. RED before the fix: Ran 9, FAILED (failures=1, errors=3), rc=1 -- the streaming arm failed on the whole-file read and the cache arms on the missing bound. GREEN after: targeted run (test_session_memory + test_units + test_context_tokens + test_incarnation + test_stall + test_liveness) Ran 91, OK (skipped=2), rc=0. Full suite tests/run-tests.sh: Ran 652 tests, OK, PASSED rc=0 (643 before; the new file adds 9). Hermetic only: temp session files; no live roster, daemon, install or fleet store was touched by the tests, and no session text is retained.
- If reverted: roster parsing holds the raw file and the compact copy together again and retains every lane view for the run; on this fleet that is the measured multi-GiB transient during memory pressure.

## 2026-12-13 — the drift fallback reads sibling .md prompts (swarm-dx0st MODEMD-20261213)

- **Problem:** mode prompts moved out of JSON `systemPrompt` fields into sibling `<key>.md` files. `pi_state.mode_drift`'s no-runner fallback hashed `mode.get("systemPrompt")` from the JSON alone, so after the move it would fingerprint `None` and report every global-mode lane as drift (or unverifiable noise) — the replica disagreeing with the owner, the exact defect this fallback's comments record.
- **Change:** when a sibling `.md` exists beside the recorded definition, the fallback reads it through the same guard funnel, normalizes exactly as the loader does (one leading BOM dropped, trimmed unless `replace_final`), and refuses as unverifiable when the JSON also carries `systemPrompt`. The composed-runner path (the normal one) is untouched; inline prompts still work for pre-migration files.
- **Why:** the fallback must fingerprint the prompt the lane actually loads; storage location is not identity. Rejected: deleting the fallback (it is the only path when no node runner/cwd is available, and its honesty contract is already pinned by tests).
- **Tested:** manual exercise against a five-key JSON + sibling `.md` fixture through `mode_drift` with no runner (matched), plus the existing fingerprint/drift suites (`test_units.py`, `test_v3_residuals.py`) which still pin the inline path.
- **If reverted:** sibling-`.md` modes fingerprint as `None` in the fallback and healthy lanes read as drift whenever the composed runner is unavailable.

## 2026-12-16 — Singleflight derivation lock; --cache off no longer bypasses serialization (swarm-6v8g7, BEHOLD1-20261216)

- **Problem:** operator Dec 16 — overlapping live `behold roster` derivations (especially `--cache off`, which skipped the cache entirely and each ran a full census) multiplied fleet-wide load to ~40 with swap thrash. Nothing serialized live derivations across processes.
- **Change:** `behold/cache.py` gains `derivation_lock_path()` (absolute cache path + `.lock`, e.g. `behold.db` -> `behold.db.lock`), `DerivationLock` (exclusive `flock` with a monotonic 50 ms poll deadline; kernel releases on holder death), `DerivationLockTimeout` (names lock path + bound), and `fresh_cached_snapshot()` (the follower-reuse rule in one place). `behold/cli.py`: a live `Runner` acquires that lock under the existing `cache_write_scope` before opening the cache, holds it until `close()`, and releases on every path (init failure, `_run_roster` finally, success/error/exception). `--cache off` still locks but never reads/writes the DB. Offline fixture/snapshot runs and reused watch snapshots never lock. `CacheRead` now carries `observed_at_epoch`.
- **Why this approach (lock path / wait bound / reuse / cache-off):** lock path is textual beside the resolved cache DB, so all processes resolving the same cache (default, `$BEHOLD_CACHE_DB`, `--cache-db`) contend on one lock and different caches never block each other. Wait bound: named constant `DERIVATION_LOCK_WAIT_S = 180.0` (env `BEHOLD_DERIVATION_LOCK_WAIT_S`, per-run `derivation_lock_wait_s`); a healthy derivation is seconds-to-tens-of-seconds, so 180 s outlasts any plausible leader while failing loudly instead of piling up. Follower reuse rule (pinned): a follower that waited, whose mode is not `off`, re-reads the cache read-only after acquiring and reuses iff `read_herdr_snapshot` is `fresh` (wall-clock age <= `DEFAULT_FRESHNESS_S` = 120 s) with a protocol-22 payload carrying all four topology lists; it keeps the leader's observation moment (kind `cache_snapshot`) and does not re-stamp the row. Stale/absent/unreadable => derive. `--cache off`: lock yes, cache read no, topology store no (preserves explicit off). Rejected: SQLite-only locking (cache-off bypasses SQLite; WAL allows readers during writes), a roster-result cache (would serve stale lane state and needs its own invalidation contract), unbounded flock wait (silent pile-up is the failure being fixed).
- **Tested:** RED first: `tests/test_singleflight.py` before the implementation — Ran 11, FAILED (failures=4, errors=3), including measured overlap (max_active=2) and follower re-derivation. GREEN after: Ran 11, OK. Covers (a) no concurrent census (instrumented overlap counter + span ordering), (b) cache-off serializes against auto and never opens/reads the DB, (c) follower reuse when fresh + re-derive when stale (ages the cached row past 120 s mid-leader-derivation), (d) release after build exception and after failed capture, dead-holder flock release via a killed child process, bounded timeout naming path+bound, lock creation inside `guard.enforce()`, and offline fixture/snapshot runs creating no lock file. Base suite at HEAD before changes: Ran 652 tests, OK. Full suite after: `tests/run-tests.sh` Ran 663 tests, OK, PASSED rc=0 (652 + 11). Hermetic only: tmp cache DBs in the isolation sandbox, slowed injected capture, empty `--proc-root`; no live `behold roster` was run and no operator cache touched — leader owns the one serialized live-verify.
- **If reverted:** concurrent live derivations overlap again (cache-off included), and the Dec 16 load-40 failure shape returns; offline runs are unaffected either way.
- **CANNOT MEASURE (worker tranche):** real fleet load reduction and live timeout rates — by the brief's hard ban the worker ran no live roster; leader measures load before/after its single serialized live-verify.

## 2026-12-16 — per-lane compaction history: a durable store, K-1/K-2, and a back-to-back and thrash flag (swarm-zetyy)

**Problem.** A leader cannot tell when a lane folds its context again and again without progress. Pi writes each fold into the session log, but the log does not record what triggered it (`threshold`, `overflow` or `manual`) or how much context survived, and behold kept no history per lane. Pi 1.10.0 emits `session_before_compact` and `session_compact` with `reason`. The persisted `compaction` entry carries `id`, `timestamp`, `tokensBefore`, `fromHook` and `usage`, and nothing about the summarizer. The session logs hold 758 compaction entries in 113 files (5.4 GiB).

**Change.**
- `pi-extension/compaction-history.ts`: a companion Pi extension. It changes neither pi-auto-compact nor Pi core. On `session_compact` it appends a `compacted` record: entry id and timestamp, `tokens_before`, the model's context window, the reason, `from_hook`, the lane name and pane from `PI_ROOMS_NAME` and `HERDR_PANE_ID`, and the summarizer that pi-auto-compact's config resolves for the session model. On the first assistant `turn_end` after the fold it appends a `retained` record with the tokens carried into that turn. One file per Pi session, one writer, and no message or summary text.
- `behold/compactions.py`: the store reader (it skips partial, malformed and unknown-version lines), the live-over-backfill merge, intervals within each session, the flags, the K-1 and K-2 views, `backfill` (streams a session log into `<session>.backfill.jsonl`), `prune` (whole sessions older than 90 days), and the `behold compactions` command.
- Roster: `K-1` on every lane shows the newest two compactions, newest first, with the interval since the previous one, the refill fraction, `back_to_back`, and the lane's `thrash`. `K-2` is the full history and is opt-in (`--fields K-2` or `--full`). Both read the store only, so neither parses a session file (`SESSION_FREE_FIELDS`). Per-lane fields go from 60 to 62. The ledger now counts 63 lane/global and 67 unique ids. `C-1` and `C-2` were already taken by crons, so the family is `K`.

**Thrash rule, measured.** `tools/compaction_pair_analysis.py` over all 645 consecutive compaction pairs in the 113 session logs:
- Back-to-back if the interval is at most 300 s. The three shortest pairs are 0.4, 2.2 and 2.4 minutes; the next is 5.8 minutes, so the bound sits in that gap.
- Or if the context refilled by at most 0.10 of the window before the trigger. Among the 452 pairs at least 60 minutes apart (430 with a measurable refill), the refill ratio has p1 0.101, p5 0.171 and p10 0.202. The 0.10 bound catches 9 of 645 pairs.
- Time alone is a weak signal. Of the 13 pairs within 15 minutes, 6 refilled above 0.10 (healthy fast refills) and 2 cannot be measured, so the rule does not use time alone.
- `thrash` is two back-to-back pairs in a row: three compactions in one session. Two triples meet that, both in one session on 2026-12-10: the pairs 2.2 and 2.4 minutes apart, then 2.4 and 12.1 minutes apart (the second by refill, not by time). No session is thrashing at its latest compaction (0 of 38 sessions with three or more). The longest session (116 compactions, median interval 233 minutes) has 2 back-to-back pairs and no triple, so it is not flagged.
- Of the pairs whose predecessor kept 0.9 or more of its tokens, 7 exist and 5 are back-to-back.

**Why this approach.** The trigger exists only on the emitted event, and the surviving context only at the next turn, so the extension records both when they occur. The session log stays the source of history, reached through an explicit backfill, so the roster never scans gigabytes. Rejected: a time-only flag (it would flag the six healthy fast refills); editing pi-auto-compact to persist its summarizer (a pinned third-party fork, so the configured summarizer is recorded and labelled `configured` instead); writing `behold.db` from Node (two processes would write the SQLite cache).

**Tested against.** `tests/test_compactions.py`: store reading, the live/backfill merge, the pair rule at its bounds, a three-in-a-row fixture, a healthy lane not flagged, back-to-back across two sessions not counted as thrash, the K-1 and K-2 views, backfill with summary text kept out, retention, the CLI, and a roster run on a copy of the fixture tree with a seeded thrashing lane. `tests/test_compaction_history_extension.py`: the TypeScript under node's type stripping (writes, retained once, user turns ignored, failures swallowed, summarizer resolution). Full behold suite: 683 tests, OK. Landing verifier: 83 files covered. Deployment and live verification are recorded on bead swarm-zetyy, not here.

**If reverted.** The roster drops K-1 and K-2, `behold compactions` goes away, and the extension stops writing. Store files then become inert, since nothing reads them. The per-lane count returns to 60, and `test_acceptance.py`, `test_v3_residuals.py` and the ledger must move back with it.

## 2026-12-16 — swarm-zetyy follow-up: backfill join, unknown-not-absent, live probe, extension copy

**Problem.** The first deploy backfilled the 113 session logs (exit 0 in 14 s), and the roster still read every lane absent. A backfilled record carries a session id but no lane or pane, and K-1 joined records by lane name or pane only. The fixture tests seeded lane names, so they passed.

**Change.**
- `28807def5`: `compactions.lane_events` also takes a record with no lane for the lane whose trusted session id it carries. Live records still join by name, and a record naming another lane never joins by session.
- `a3a3fca89`: a lane with no name match whose session this run did not validate reads `unknown` and names P-4. It no longer reads `absent`, which would claim there is no history.
- The extension is copied to `~/.pi/agent/extensions/compaction-history.ts` (sha256 `4ffd4910…`, the same bytes as the component file), on operator approval. That directory is one of the watcher's global roots, so the watcher issues a /reload on its next pass.

**Why this approach.** The session id is already validated for each lane and every record carries it, so backfill needs no re-attribution and the roster needs no pil scan. Rejected: stamping lane names at backfill (a session log names no lane, and lanes share a cwd); trusting the identity state alone (`join_session_id`, reverted: with the session file unread the leader still did not verify, so it stayed absent); reading session files for K-1 (a lean K-1 projection would then parse every lane's session).

**Measured.**
- Leader (`w17:pE0`, session `01a26758…`, 57 compactions), default roster: count 57. Newest 07:52:51.891Z at 40.1% (raw 40.055%), interval 3995.8 s (raw 3995.8). Previous 06:46:16.091Z at 40.7% (raw 40.746%), interval 7435.2 s (raw 7435.2).
- Default roster over 123 lanes: 12 present, 4 absent, 107 unknown. It took 115 s; `--fields key,K-1` took 10 s. The default roster took about 100 s before this change.
- Live probe in temp dirs: a real Pi RPC process loaded the worktree file through `-e`, with model `opencode-go/minimax-m3.1-flash` (zero cost). It wrote a `manual` compacted record at 72,392 tokens before (7.2% of 1,000,000), `summarizer.source = session-model`, and a retained record at 45,568 after. A one-turn probe wrote nothing ("session too small"), so the probe runs five filler turns. Draw: 7 model calls, 345,123 total tokens as Pi reports them, cost 0.
- Tests: the regression test errored before the change, because `lane_events` had no `session_id` argument. Behold suite: 684 after the join, 685 after the unknown-not-absent test. Landing verifier: 83 files, green after each restamp.

**If reverted.** K-1 and K-2 go back to name matching, so backfilled history reads absent again. Removing `~/.pi/agent/extensions/compaction-history.ts` is another global extension change for the watcher.

**Open.** Fleet live verification needs the first real compaction in a fleet lane after its reload, with that lane's roster K-1 checked against the record. Until then the bead stays open.
