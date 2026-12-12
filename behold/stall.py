"""Per-lane stall detection from the session log (swarm-wr2ec).

Operator decision 2026-12-11 (19:15 EST): behold showed ``working`` during
provider retry loops. ``behold.liveness.classify`` reads quietness, and a
retry loop keeps appending session entries, so the session stays fresh and
the lane reads working while making no progress. This module supplies the
missing fact: whether the lane's *active branch* has produced progress —
a tool call issuance or a successful tool result — recently, or whether
provider errors are arriving instead.

The mapping, in the order it decides (each step is a measured fact, never a
guess):

1. Progress is measured on the **active branch only**, the ancestor chain
   from the leaf entry, exactly like every other session aggregate in
   :mod:`behold.session`. Successes on an abandoned branch are quotations,
   not progress, and never count. Entry shapes used (measured on this
   fleet, 2026-12-12): an assistant message with ``toolCall`` content
   blocks is a tool-call issuance; a ``toolResult`` message carries
   ``isError`` (now parsed as ``tool_is_error``); an assistant message with
   ``stopReason == "error"`` is a provider error. ``aborted`` assistant
   messages are not provider errors.
2. A *successful tool result* (``toolResult`` with ``isError`` false) and a
   *tool call issuance* each count as progress. A failed tool result counts
   as neither successful nor progress. A legacy result with no ``isError``
   fact is unknown, not successful-by-default.
3. The flag is a pure function of the active-branch facts against named
   constants, by two arms:

   * **errors-dominate**: at least ``ERROR_MIN`` provider errors inside
     ``ERROR_WINDOW_S`` with zero successful tool results in that window,
     while session entries are still arriving and no tool call was issued
     after the most recent error (an issuance after the errors means a
     call is in flight, which is progress, not a retry loop).
   * **no-progress**: no progress for at least ``NO_PROGRESS_S`` while the
     lane is in an active turn — a recent session entry that is not a
     completed assistant message. The active-turn condition is the guard
     for the long-tool-call trap: pi writes nothing while a legitimate
     10-minute tool call runs, and session evidence alone cannot tell
     executing from wedged, so quietness alone never fires this arm.

   Otherwise the flag is ``ok``. Unmeasurable shapes — no entries, no
   timestamps, no progress record and no turn start, or a bounded tail
   that does not cover the error window — are ``cannot-measure`` with
   null values, never ``ok`` and never 0.
4. The bead lease cross-check is **injected facts only**. The caller may
   pass ``lease_fact`` (``{"bead": ..., "lease_expires_at": ...}``); without
   one the lease subfield is ``cannot-measure``, never fresh-by-default.
   This module spawns nothing: a per-tick ``bd`` subprocess in the daemon
   would need its cost measured first, so the consumer that owns a lease
   source (pre-overlord-check, swarm-hbhvi) injects it.

Everything here is evidence. Nothing reaches ``behold.liveness.classify``:
the classification stays pure and unchanged, exactly as ``laneModel`` and
``rss`` do. No message text, tool arguments or error text is retained or
published — roles, stop reasons, names' presence and timestamps only,
under the same parser doctrine as :mod:`behold.session`.
"""

from __future__ import annotations

import time
from typing import Any, Mapping, Sequence

from . import guard, lane_model, session, util

#: The measured / cannot-measure vocabulary, shared with behold.lane_model
#: so a consumer branches on one spelling.
MEASURED = lane_model.MEASURED
CANNOT_MEASURE = lane_model.CANNOT_MEASURE

#: Stall thresholds, named once and tested at their boundaries (swarm-wr2ec).
#: ERROR_WINDOW_S / ERROR_MIN: three provider failures inside ten minutes
#: with no successful tool result in between cannot be a healthy lane —
#: one failure is a blip the provider retry absorbs, three is the loop.
#: NO_PROGRESS_S: fifteen minutes without a tool call or a successful
#: result exceeds any healthy pause between tool steps on this fleet, and
#: the active-turn guard keeps a single long tool call out of the arm.
#: ACTIVE_WINDOW_S: an entry this recent is the lane still arriving at the
#: log; older than this, session evidence cannot separate a long-running
#: tool call from a wedge, so the block says so instead of guessing.
ERROR_WINDOW_S = 600
ERROR_MIN = 3
NO_PROGRESS_S = 900
ACTIVE_WINDOW_S = 600

#: The flag values published in flag.value.
FLAG_OK = "ok"
FLAG_STALLED = "stalled"

#: The arm values published in arm.value: which rule fired, or none.
ARM_ERRORS = "errors-dominate"
ARM_NO_PROGRESS = "no-progress"
ARM_NONE = "none"

#: Stop reasons that end a turn: the last entry being one of these means the
#: lane is waiting on its operator, not stalled mid-turn.
_COMPLETED_STOP_REASONS = frozenset({"stop"})


def _measured(value: Any, reason: str | None = None) -> dict[str, Any]:
    return {"state": MEASURED, "value": value, "reason": reason}


def _cannot(reason: str) -> dict[str, Any]:
    return {"state": CANNOT_MEASURE, "value": None, "reason": reason}


def is_provider_error(entry: session.Entry) -> bool:
    """A provider failure: an assistant message that stopped on error.

    ``aborted`` carries an error message too but is an operator/turn abort,
    not a provider retry, so it never counts (measured on this fleet).
    """
    return (entry.type == "message" and entry.role == "assistant"
            and entry.stop_reason == "error")


def is_tool_call(entry: session.Entry) -> bool:
    """A tool-call issuance: an assistant message carrying tool calls."""
    return (entry.type == "message" and entry.role == "assistant"
            and bool(entry.tool_calls))


def is_successful_tool(entry: session.Entry) -> bool:
    """A successful tool result: ``isError`` measured false.

    A result whose ``isError`` fact is absent (legacy entries) is unknown,
    never successful-by-default; a failed result is not successful.
    """
    return (entry.type == "message" and entry.role == "toolResult"
            and getattr(entry, "tool_is_error", None) is False)


def is_progress(entry: session.Entry) -> bool:
    """Progress: a tool call issued, or a tool result that succeeded."""
    return is_tool_call(entry) or is_successful_tool(entry)


def active_suffix(entries: Sequence[session.Entry]) -> list[session.Entry]:
    """The active branch of a file-order entry list: leaf, then ancestors.

    The leaf is the last entry in file order — the same reconstruction
    :meth:`behold.session.SessionView` performs for a full read. A missing
    parent ends the walk (the reachable prefix is real, the rest is not
    measured), and a cycle stops instead of looping. Entries not reachable
    from the leaf are an abandoned branch and are excluded.
    """
    rows = list(entries or [])
    if not rows:
        return []
    by_id: dict[str, session.Entry] = {}
    for entry in rows:
        if entry.id and entry.id not in by_id:
            by_id[entry.id] = entry
    chain: list[session.Entry] = []
    seen: set[str] = set()
    current: session.Entry | None = rows[-1]
    while current is not None:
        if current.id:
            if current.id in seen:
                break
            seen.add(current.id)
        chain.append(current)
        if current.parent is None:
            break
        current = by_id.get(current.parent)
    chain.reverse()
    return chain


def derive_lease(lease_fact: Any, now: float) -> dict[str, Any]:
    """The lease cross-check subfield, from an injected fact only.

    ``lease_fact`` is ``{"bead": <id>, "lease_expires_at": <epoch|iso>}`` or
    ``None``. Absent facts are ``cannot-measure`` — never fresh-by-default:
    an unbound lane and a lane whose lease source was never injected must
    not read identically.
    """
    if lease_fact is None:
        return {
            "state": CANNOT_MEASURE,
            "leaseState": CANNOT_MEASURE,
            "bead": None,
            "leaseExpiresAt": None,
            "reason": ("no lease fact injected: bead lease unknown "
                       "(cannot-measure, never fresh-by-default)"),
        }
    if not isinstance(lease_fact, Mapping):
        return {
            "state": CANNOT_MEASURE,
            "leaseState": CANNOT_MEASURE,
            "bead": None,
            "leaseExpiresAt": None,
            "reason": "lease fact is not a mapping: cannot-measure",
        }
    bead = lease_fact.get("bead") or lease_fact.get("bead_id")
    bead = bead if isinstance(bead, str) and bead else None
    if lease_fact.get("error"):
        return {
            "state": CANNOT_MEASURE,
            "leaseState": CANNOT_MEASURE,
            "bead": bead,
            "leaseExpiresAt": None,
            "reason": f"lease fact unavailable: {lease_fact['error']}",
        }
    raw = lease_fact.get("lease_expires_at", lease_fact.get("leaseExpiresAt"))
    if raw is None:
        return {
            "state": CANNOT_MEASURE,
            "leaseState": CANNOT_MEASURE,
            "bead": bead,
            "leaseExpiresAt": None,
            "reason": (f"bound bead {bead or '(unnamed)'} has no lease expiry "
                       "fact: no lease expiry to cross-check"),
        }
    if isinstance(raw, bool):
        expiry = None
    elif isinstance(raw, (int, float)):
        expiry = float(raw)
    elif isinstance(raw, str):
        expiry = util.parse_iso(raw)
    else:
        expiry = None
    if expiry is None:
        return {
            "state": CANNOT_MEASURE,
            "leaseState": CANNOT_MEASURE,
            "bead": bead,
            "leaseExpiresAt": None,
            "reason": f"lease expiry for {bead or '(unnamed)'} is unparseable: "
                      "cannot-measure",
        }
    if expiry <= now:
        return {
            "state": "stale",
            "leaseState": "stale",
            "bead": bead,
            "leaseExpiresAt": util.iso(expiry),
            "reason": (f"lease for {bead or '(unnamed)'} expired "
                       f"{int(now - expiry)}s ago"),
        }
    return {
        "state": "fresh",
        "leaseState": "fresh",
        "bead": bead,
        "leaseExpiresAt": util.iso(expiry),
        "reason": (f"lease for {bead or '(unnamed)'} expires in "
                   f"{int(expiry - now)}s"),
    }


def cannot_measure_block(reason: str, *, lease_fact: Any = None,
                         now: float | None = None) -> dict[str, Any]:
    """The full stall block in its cannot-measure shape, one reason throughout."""
    at = time.time() if now is None else float(now)

    def field() -> dict[str, Any]:
        return _cannot(reason)

    return {
        "state": CANNOT_MEASURE,
        "flag": field(),
        "arm": field(),
        "lastProgressAt": field(),
        "lastToolCallAt": field(),
        "lastSuccessfulToolAt": field(),
        "recentProviderErrors": {
            "state": CANNOT_MEASURE, "value": None,
            "windowSeconds": ERROR_WINDOW_S, "reason": reason,
        },
        "recentToolCalls": field(),
        "recentSuccessfulTools": field(),
        "noProgressSeconds": field(),
        "activeTurn": field(),
        "lease": derive_lease(lease_fact, at),
        "reason": reason,
    }


def derive(entries: Sequence[session.Entry], now: float, *,
           turn_started_ts: float | None = None,
           window_covered: bool = True,
           lease_fact: Any = None) -> dict[str, Any]:
    """Build the stall evidence block from active-branch entries. Pure.

    ``entries`` are session entries in file order (a full read or a bounded
    tail — the active suffix is taken either way). ``window_covered`` says
    the evidence covers the whole error window; a tail that starts inside
    the window cannot prove there was no success in the unread part, so it
    answers ``cannot-measure`` instead of guessing.
    """
    now = float(now)
    lease = derive_lease(lease_fact, now)
    rows = list(entries or [])
    if not rows:
        block = cannot_measure_block(
            "no session entries on the active branch: nothing to measure "
            "progress from", lease_fact=lease_fact, now=now)
        return block
    active = active_suffix(rows)
    timestamped = [e for e in active if e.ts is not None]
    if not timestamped:
        return cannot_measure_block(
            "no timestamped entries on the active branch of the session: "
            "progress cannot be measured",
            lease_fact=lease_fact, now=now)
    if not window_covered:
        return cannot_measure_block(
            f"session tail does not cover the full {ERROR_WINDOW_S}s error "
            "window: a successful tool result in the unread part cannot "
            "be ruled out",
            lease_fact=lease_fact, now=now)

    progress_ts = [e.ts for e in active
                   if e.ts is not None and is_progress(e)]
    tool_call_ts = [e.ts for e in active
                    if e.ts is not None and is_tool_call(e)]
    success_ts = [e.ts for e in active
                  if e.ts is not None and is_successful_tool(e)]
    if progress_ts:
        last_progress = max(progress_ts)
        progress_origin = "last tool-call issuance or successful tool result"
    elif turn_started_ts is not None:
        # A complete history with no tool progress record: the turn start
        # is the origin. No tool step has happened since the turn began.
        last_progress = float(turn_started_ts)
        progress_origin = ("turn start (no tool progress record on the "
                           "active branch)")
    else:
        return cannot_measure_block(
            "no tool-call or successful tool-result progress record on the "
            "active branch and no turn start to measure from",
            lease_fact=lease_fact, now=now)

    window_start = now - ERROR_WINDOW_S
    recent_errors = [e for e in active
                     if e.ts is not None and e.ts >= window_start
                     and is_provider_error(e)]
    recent_successes = [e for e in active
                        if e.ts is not None and e.ts >= window_start
                        and is_successful_tool(e)]
    recent_calls = sum(
        len(e.tool_calls) for e in active
        if e.ts is not None and e.ts >= window_start and is_tool_call(e))
    error_ts = [e.ts for e in active
                if e.ts is not None and is_provider_error(e)]
    last_error_ts = max(error_ts) if error_ts else None
    last_call_ts = max(tool_call_ts) if tool_call_ts else None
    last_success_ts = max(success_ts) if success_ts else None

    latest = timestamped[-1]
    latest_ts = float(latest.ts)  # type: ignore[arg-type]
    completed = (latest.type == "message" and latest.role == "assistant"
                 and latest.stop_reason in _COMPLETED_STOP_REASONS)
    recent_entry = latest_ts >= now - ACTIVE_WINDOW_S
    active_turn = recent_entry and not completed
    if completed:
        active_reason = ("last entry is a completed assistant message: "
                         "the turn is not active")
    elif recent_entry:
        active_reason = (f"session entry arrived {int(max(0.0, now - latest_ts))}s "
                         "ago inside the active window and the turn has not "
                         "completed")
    else:
        active_reason = ("no recent session entry inside the active window: "
                         "a long-running tool call cannot be distinguished "
                         "from a wedge on session evidence alone")

    no_progress_s = int(round(max(0.0, now - last_progress)))
    call_after_last_error = (last_call_ts is not None
                             and last_error_ts is not None
                             and last_call_ts > last_error_ts)
    errors_arm = (len(recent_errors) >= ERROR_MIN
                  and not recent_successes
                  and recent_entry and not completed
                  and not call_after_last_error)
    no_progress_arm = no_progress_s >= NO_PROGRESS_S and active_turn

    if errors_arm:
        flag = FLAG_STALLED
        arm = ARM_ERRORS
        arm_reason = (
            f"{len(recent_errors)} provider errors in the last "
            f"{ERROR_WINDOW_S}s with no successful tool result in that "
            "window while session entries are still arriving")
    elif no_progress_arm:
        flag = FLAG_STALLED
        arm = ARM_NO_PROGRESS
        arm_reason = (
            f"no progress for {no_progress_s}s (>= {NO_PROGRESS_S}s) while "
            "session entries are still arriving in an active turn")
    else:
        flag = FLAG_OK
        arm = ARM_NONE
        if not recent_entry:
            arm_reason = (
                "none: no recent session entry in the active window; a "
                "single long-running tool call cannot be distinguished "
                "from a wedge on session evidence alone")
        elif completed:
            arm_reason = ("none: last entry is a completed assistant "
                          "message; the turn is not active")
        elif call_after_last_error:
            arm_reason = (
                "none: a tool call was issued after the most recent "
                "provider error and is in flight")
        else:
            arm_reason = (
                f"none: progress {no_progress_s}s ago within thresholds "
                f"(provider errors {len(recent_errors)}/{ERROR_MIN} in "
                f"{ERROR_WINDOW_S}s, successful tools "
                f"{len(recent_successes)} in window)")

    return {
        "state": MEASURED,
        "flag": {"state": flag, "value": flag, "reason": arm_reason},
        "arm": _measured(arm, arm_reason),
        "lastProgressAt": _measured(util.iso(last_progress), progress_origin),
        "lastToolCallAt": (
            _measured(util.iso(last_call_ts))
            if last_call_ts is not None
            else _cannot("no tool call on the active branch")),
        "lastSuccessfulToolAt": (
            _measured(util.iso(last_success_ts))
            if last_success_ts is not None
            else _cannot("no successful tool result on the active branch")),
        "recentProviderErrors": {
            "state": MEASURED,
            "value": len(recent_errors),
            "windowSeconds": ERROR_WINDOW_S,
            "reason": (f"{len(recent_errors)} provider error(s) in the last "
                       f"{ERROR_WINDOW_S}s on the active branch"),
        },
        "recentToolCalls": _measured(
            recent_calls,
            f"{recent_calls} tool call(s) issued in the last "
            f"{ERROR_WINDOW_S}s"),
        "recentSuccessfulTools": _measured(
            len(recent_successes),
            f"{len(recent_successes)} successful tool result(s) in the "
            f"last {ERROR_WINDOW_S}s"),
        "noProgressSeconds": _measured(
            no_progress_s,
            f"now minus last progress ({util.iso(last_progress)}; "
            f"{progress_origin})"),
        "activeTurn": _measured(active_turn, active_reason),
        "lease": lease,
        "reason": None,
    }


def read_lane_stall(path: str, policy: guard.Policy, *,
                    now: float | None = None,
                    tail_bytes: int = 256 * 1024,
                    lease_fact: Any = None) -> dict[str, Any]:
    """The default provider body: one bounded session tail in, stall block out.

    Reads only the bounded tail through the same ``_compact`` parser as the
    roster and the daemon (never a full-file read), and retains no message
    text: the parser drops content before this module sees an entry.
    """
    at = time.time() if now is None else float(now)
    try:
        view = session.load_tail(path, policy, max_bytes=int(tail_bytes))
    except guard.DeniedRead as exc:
        return cannot_measure_block(
            f"session unreadable: policy denied the read ({exc})",
            lease_fact=lease_fact, now=at)
    except OSError as exc:
        return cannot_measure_block(
            f"session unreadable: {exc.__class__.__name__} reading the "
            "session tail",
            lease_fact=lease_fact, now=at)
    turn = view.turn_span() or {}
    started = (util.parse_iso(turn.get("start"))
               if isinstance(turn.get("start"), str) else None)
    start_byte = 0
    for diagnostic in view.diagnostics:
        if diagnostic.startswith("tail_start_byte:"):
            try:
                start_byte = int(diagnostic.split(":", 1)[1])
            except ValueError:
                start_byte = 0
    earliest_ts = min((e.ts for e in view.entries if e.ts is not None),
                      default=None)
    window_covered = start_byte == 0 or (
        earliest_ts is not None and earliest_ts <= at - ERROR_WINDOW_S)
    return derive(view.entries, at, turn_started_ts=started,
                  window_covered=window_covered, lease_fact=lease_fact)
