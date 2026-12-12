"""Stalled-lane detection from the session log (swarm-wr2ec): RED-first arms.

The defect under test: a lane in a provider retry loop keeps appending
session entries, so the quietness signals in ``behold.liveness.classify``
stay fresh and the lane reads ``working`` while making no progress. These
arms pin the evidence-only ``behold.stall`` block, published beside ``rss``:

1. retry loop (fresh provider errors, zero successful tool results in the
   error window) -> ``stalled`` by the errors-dominate arm;
2. healthy tool use (successful results inside the window) -> ``ok``;
3. a single long-running tool call with no errors -> ``ok`` (the stall
   derivation cannot distinguish executing from stalled, and says so);
4. no progress for the no-progress threshold while session entries are
   still arriving in an active turn -> ``stalled`` by the no-progress arm;
5. unmeasurable shapes (no entries, no timestamps, a tail that does not
   cover the error window) -> ``cannot-measure`` with null values, never
   ``ok`` and never 0;
6. boundaries at each named threshold constant (N-1 vs N);
7. active branch only: successes on an abandoned branch do not count;
8. lease cross-check from injected facts only: a stale lease is named
   beside the stall flag, and an absent lease fact is ``cannot-measure``,
   never fresh-by-default.

Everything is hermetic: entries are built in memory or written to a
temporary session file, the daemon arms use a fixture snapshot and a
fixture ``/proc`` tree, and no live lane, daemon or ``bd`` is touched.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest

from tests.helpers import ROOT

sys.path.insert(0, ROOT)

from behold import guard, liveness, session, util  # noqa: E402
from behold.sources import Paths, herdr  # noqa: E402

try:
    from behold import stall  # noqa: E402
except ImportError:  # pragma: no cover - the pre-change tree has no such module
    stall = None


def require_stall() -> None:
    """The stall arms need the module; say so rather than failing on ``None``."""
    if stall is None:
        raise AssertionError(
            "behold.stall is absent from this tree: the stall mapping does not exist")


NOW = 1_800_000_000.0


def _entry(seq: int, ts: float | None, role: str | None = None, **kw) -> session.Entry:
    return session.Entry(
        type=kw.pop("type", "message"),
        id=f"e{seq}",
        parent=f"e{seq - 1}" if seq > 0 else None,
        ts=ts,
        role=role,
        **kw,
    )


def user(seq: int, ts: float) -> session.Entry:
    return _entry(seq, ts, "user")


def tool_call(seq: int, ts: float, name: str = "bash") -> session.Entry:
    return _entry(seq, ts, "assistant", tool_calls=[name], stop_reason="toolUse")


def tool_result(seq: int, ts: float, *, is_error: bool | None = False) -> session.Entry:
    entry = _entry(seq, ts, "toolResult")
    # ``getattr`` keeps this red on a tree whose Entry has no such field yet:
    # the attribute is simply absent, which is the failure being measured.
    if hasattr(entry, "tool_is_error"):
        entry.tool_is_error = is_error
    return entry


def provider_error(seq: int, ts: float) -> session.Entry:
    return _entry(seq, ts, "assistant", stop_reason="error",
                  has_error_message=True)


def assistant_text(seq: int, ts: float, *, stop: str | None = "stop") -> session.Entry:
    return _entry(seq, ts, "assistant", stop_reason=stop)


def custom(seq: int, ts: float) -> session.Entry:
    return _entry(seq, ts, None, type="custom", custom_type="pi-test-heartbeat")


def retry_loop_entries(*, success_at: float, error_ats: list[float],
                       start_seq: int = 0) -> list[session.Entry]:
    """One old success, then provider errors: the retry-loop shape."""
    entries = [
        user(start_seq, success_at - 100),
        tool_call(start_seq + 1, success_at - 10),
        tool_result(start_seq + 2, success_at),
    ]
    seq = start_seq + 3
    for ts in error_ats:
        entries.append(provider_error(seq, ts))
        seq += 1
    return entries


# --- constants and boundaries ----------------------------------------------------


class StallThresholdTests(unittest.TestCase):
    def test_thresholds_are_named_constants(self) -> None:
        require_stall()
        self.assertEqual(stall.ERROR_WINDOW_S, 600)
        self.assertEqual(stall.ERROR_MIN, 3)
        self.assertEqual(stall.NO_PROGRESS_S, 900)
        self.assertEqual(stall.ACTIVE_WINDOW_S, 600)

    def test_error_count_boundary(self) -> None:  # N-1 vs N at ERROR_MIN
        require_stall()
        # ERROR_MIN - 1 errors, zero successes in window, but a tool call was
        # issued 10s ago (progress), so neither arm may fire.
        below = retry_loop_entries(
            success_at=NOW - 3600,
            error_ats=[NOW - 50, NOW - 40])
        below.append(tool_call(5, NOW - 10))
        block = stall.derive(below, NOW, turn_started_ts=NOW - 3700)
        self.assertEqual(block["recentProviderErrors"]["value"], 2)
        self.assertEqual(block["flag"]["value"], "ok")
        self.assertNotEqual(block["arm"]["value"], "errors-dominate")

        at = retry_loop_entries(
            success_at=NOW - 3600,
            error_ats=[NOW - 50, NOW - 40, NOW - 30])
        block = stall.derive(at, NOW, turn_started_ts=NOW - 3700)
        self.assertEqual(block["recentProviderErrors"]["value"], 3)
        self.assertEqual(block["flag"]["value"], "stalled")
        self.assertEqual(block["arm"]["value"], "errors-dominate")

    def test_error_window_boundary(self) -> None:
        require_stall()
        # The third error sits exactly on the window edge: it counts.
        on_edge = retry_loop_entries(
            success_at=NOW - 3600,
            error_ats=[NOW - stall.ERROR_WINDOW_S, NOW - 40, NOW - 30])
        block = stall.derive(on_edge, NOW, turn_started_ts=NOW - 3700)
        self.assertEqual(block["recentProviderErrors"]["value"], 3)
        self.assertEqual(block["flag"]["value"], "stalled")

        outside = retry_loop_entries(
            success_at=NOW - 3600,
            error_ats=[NOW - stall.ERROR_WINDOW_S - 1, NOW - 40, NOW - 30])
        outside.append(tool_call(6, NOW - 10))
        block = stall.derive(outside, NOW, turn_started_ts=NOW - 3700)
        self.assertEqual(block["recentProviderErrors"]["value"], 2)
        self.assertEqual(block["flag"]["value"], "ok")

    def test_no_progress_boundary(self) -> None:  # N-1 vs N at NO_PROGRESS_S
        require_stall()
        for delta, expected_flag, expected_arm in (
                (stall.NO_PROGRESS_S - 1, "ok", "none"),
                (stall.NO_PROGRESS_S, "stalled", "no-progress")):
            with self.subTest(delta=delta):
                entries = [
                    user(0, NOW - delta - 100),
                    tool_result(1, NOW - delta),
                    custom(2, NOW - 30),  # entries still arriving, no progress
                ]
                block = stall.derive(
                    entries, NOW, turn_started_ts=NOW - delta - 100)
                self.assertEqual(block["noProgressSeconds"]["value"], delta)
                self.assertEqual(block["flag"]["value"], expected_flag)
                self.assertEqual(block["arm"]["value"], expected_arm)


# --- the two arms ------------------------------------------------------------------


class StallArmTests(unittest.TestCase):
    def test_retry_loop_is_stalled_by_errors_dominating(self) -> None:
        require_stall()
        entries = retry_loop_entries(
            success_at=NOW - 3600,
            error_ats=[NOW - 50, NOW - 40, NOW - 30, NOW - 20])
        block = stall.derive(entries, NOW, turn_started_ts=NOW - 3700)
        self.assertEqual(block["state"], "measured")
        self.assertEqual(block["flag"]["state"], "stalled")
        self.assertEqual(block["flag"]["value"], "stalled")
        self.assertEqual(block["arm"]["value"], "errors-dominate")
        self.assertEqual(block["recentProviderErrors"]["value"], 4)
        self.assertEqual(block["recentProviderErrors"]["windowSeconds"],
                         stall.ERROR_WINDOW_S)
        self.assertEqual(block["recentSuccessfulTools"]["value"], 0)
        self.assertEqual(block["lastSuccessfulToolAt"]["value"],
                         util.iso(NOW - 3600))
        self.assertEqual(block["lastToolCallAt"]["value"], util.iso(NOW - 3610))
        json.dumps(block)

    def test_healthy_tool_use_is_ok(self) -> None:
        require_stall()
        entries = [
            user(0, NOW - 300),
            tool_call(1, NOW - 290),
            tool_result(2, NOW - 280),
            provider_error(3, NOW - 100),
            tool_call(4, NOW - 90),
            tool_result(5, NOW - 80),
        ]
        block = stall.derive(entries, NOW, turn_started_ts=NOW - 300)
        self.assertEqual(block["flag"]["value"], "ok")
        self.assertEqual(block["arm"]["value"], "none")
        self.assertEqual(block["recentSuccessfulTools"]["value"], 2)
        self.assertEqual(block["recentProviderErrors"]["value"], 1)

    def test_tool_call_issuance_counts_as_progress(self) -> None:
        require_stall()
        # No result yet, but the call was issued 10s ago: progress is fresh.
        entries = [
            user(0, NOW - 3600),
            tool_result(1, NOW - 3500),
            tool_call(2, NOW - 10),
        ]
        block = stall.derive(entries, NOW, turn_started_ts=NOW - 3600)
        self.assertEqual(block["lastProgressAt"]["value"], util.iso(NOW - 10))
        self.assertEqual(block["noProgressSeconds"]["value"], 10)
        self.assertEqual(block["flag"]["value"], "ok")

    def test_a_failed_tool_result_is_not_successful_or_progress(self) -> None:
        require_stall()
        entries = [
            user(0, NOW - 300),
            tool_call(1, NOW - 290),
            tool_result(2, NOW - 280, is_error=True),
            tool_call(3, NOW - 270),
            tool_result(4, NOW - 260, is_error=True),
        ]
        block = stall.derive(entries, NOW, turn_started_ts=NOW - 300)
        self.assertEqual(block["recentSuccessfulTools"]["value"], 0)
        # Issuance still counts as progress; the failed results do not add to it.
        self.assertEqual(block["lastSuccessfulToolAt"]["state"],
                         "cannot-measure")
        self.assertIsNone(block["lastSuccessfulToolAt"]["value"])
        self.assertEqual(block["lastProgressAt"]["value"], util.iso(NOW - 270))

    def test_long_single_tool_call_is_ok(self) -> None:
        """20 minutes inside one tool call, no errors, nothing arriving.

        The session evidence cannot distinguish this from a wedged call, so
        the no-progress arm must not fire on quietness alone: no entries
        have arrived inside the active window, which is the guard.
        """
        require_stall()
        entries = [
            user(0, NOW - 2100),
            tool_result(1, NOW - 2000),
            tool_call(2, NOW - 1200),
        ]
        block = stall.derive(entries, NOW, turn_started_ts=NOW - 2100)
        self.assertGreaterEqual(block["noProgressSeconds"]["value"],
                                stall.NO_PROGRESS_S)
        self.assertEqual(block["activeTurn"]["value"], False)
        self.assertEqual(block["flag"]["value"], "ok")
        self.assertEqual(block["arm"]["value"], "none")
        self.assertIn("no recent", block["arm"]["reason"])

    def test_no_progress_in_an_active_turn_is_stalled(self) -> None:
        require_stall()
        entries = [
            user(0, NOW - 2000),
            tool_result(1, NOW - 1000),
            custom(2, NOW - 30),
        ]
        block = stall.derive(entries, NOW, turn_started_ts=NOW - 2000)
        self.assertEqual(block["flag"]["value"], "stalled")
        self.assertEqual(block["arm"]["value"], "no-progress")
        self.assertEqual(block["activeTurn"]["value"], True)
        self.assertEqual(block["noProgressSeconds"]["value"], 1000)

    def test_no_progress_since_turn_start_without_any_tool_entry(self) -> None:
        require_stall()
        # A turn that started 1000s ago and is still producing (non-progress)
        # entries: the turn start is the progress origin when no tool entry
        # exists on a complete history.
        entries = [
            user(0, NOW - 1000),
            assistant_text(1, NOW - 30, stop=None),
        ]
        block = stall.derive(entries, NOW, turn_started_ts=NOW - 1000)
        self.assertEqual(block["lastProgressAt"]["value"], util.iso(NOW - 1000))
        self.assertEqual(block["flag"]["value"], "stalled")
        self.assertEqual(block["arm"]["value"], "no-progress")

    def test_a_completed_turn_is_not_an_active_turn(self) -> None:
        require_stall()
        # The last entry is a finished assistant message: the lane is waiting
        # on its operator, not stalled mid-turn, however old the progress is.
        entries = [
            user(0, NOW - 2000),
            tool_result(1, NOW - 1000),
            assistant_text(2, NOW - 30, stop="stop"),
        ]
        block = stall.derive(entries, NOW, turn_started_ts=NOW - 2000)
        self.assertEqual(block["activeTurn"]["value"], False)
        self.assertEqual(block["flag"]["value"], "ok")
        self.assertEqual(block["arm"]["value"], "none")

    def test_aborted_assistant_is_not_a_provider_error(self) -> None:
        require_stall()
        entries = [
            user(0, NOW - 300),
            tool_result(1, NOW - 290),
            _entry(2, NOW - 50, "assistant", stop_reason="aborted",
                   has_error_message=True),
            _entry(3, NOW - 40, "assistant", stop_reason="aborted",
                   has_error_message=True),
            _entry(4, NOW - 30, "assistant", stop_reason="aborted",
                   has_error_message=True),
            tool_call(5, NOW - 10),
        ]
        block = stall.derive(entries, NOW, turn_started_ts=NOW - 300)
        self.assertEqual(block["recentProviderErrors"]["value"], 0)
        self.assertEqual(block["flag"]["value"], "ok")


# --- active branch -------------------------------------------------------------------


class StallActiveBranchTests(unittest.TestCase):
    def test_abandoned_branch_successes_do_not_count(self) -> None:
        require_stall()
        # File order carries an abandoned success (ts NOW-20) that is NOT an
        # ancestor of the leaf. The active chain's last success is NOW-3600,
        # so the errors-dominate arm must fire and must not see the
        # abandoned success inside the window.
        entries = [
            user(0, NOW - 3700),
            tool_result(1, NOW - 3600),
            tool_call(2, NOW - 3500),
            tool_result(3, NOW - 20),  # abandoned branch, parent e2
            provider_error(4, NOW - 50),
            provider_error(5, NOW - 40),
            provider_error(6, NOW - 30),
        ]
        # Rewire: the leaf chain is e0-e1-e2-e4-e5-e6; e3 hangs off e2 only.
        entries[4] = _entry(4, NOW - 50, "assistant", stop_reason="error",
                            has_error_message=True)
        entries[4].parent = "e2"
        active = stall.active_suffix(entries)
        self.assertNotIn("e3", [e.id for e in active])
        block = stall.derive(entries, NOW, turn_started_ts=NOW - 3700)
        self.assertEqual(block["recentSuccessfulTools"]["value"], 0)
        self.assertEqual(block["lastSuccessfulToolAt"]["value"],
                         util.iso(NOW - 3600))
        self.assertEqual(block["flag"]["value"], "stalled")
        self.assertEqual(block["arm"]["value"], "errors-dominate")


# --- cannot-measure --------------------------------------------------------------------


class StallCannotMeasureTests(unittest.TestCase):
    def _assert_cannot(self, block: dict) -> None:
        self.assertEqual(block["state"], "cannot-measure")
        self.assertEqual(block["flag"]["state"], "cannot-measure")
        self.assertIsNone(block["flag"]["value"])
        self.assertNotEqual(block["flag"]["value"], "ok")
        for key in ("lastProgressAt", "lastToolCallAt", "noProgressSeconds"):
            if block[key]["state"] == "cannot-measure":
                self.assertIsNone(block[key]["value"], key)
                self.assertNotEqual(block[key]["value"], 0, key)
        json.dumps(block)

    def test_no_entries_is_cannot_measure(self) -> None:
        require_stall()
        self._assert_cannot(stall.derive([], NOW))

    def test_entries_without_timestamps_are_cannot_measure(self) -> None:
        require_stall()
        entries = [user(0, None), tool_call(1, None)]  # type: ignore[arg-type]
        self._assert_cannot(stall.derive(entries, NOW))

    def test_no_progress_record_and_no_turn_start_is_cannot_measure(self) -> None:
        require_stall()
        entries = [user(0, NOW - 1000), assistant_text(1, NOW - 30, stop=None)]
        block = stall.derive(entries, NOW)
        self._assert_cannot(block)
        self.assertIn("no tool", block["reason"])

    def test_a_tail_that_does_not_cover_the_error_window_is_cannot_measure(
            self) -> None:
        require_stall()
        entries = retry_loop_entries(
            success_at=NOW - 3600,
            error_ats=[NOW - 50, NOW - 40, NOW - 30])
        block = stall.derive(
            entries, NOW, turn_started_ts=NOW - 3700, window_covered=False)
        self._assert_cannot(block)
        self.assertIn("tail", block["reason"])
        self.assertEqual(block["recentProviderErrors"]["state"],
                         "cannot-measure")
        self.assertIsNone(block["recentProviderErrors"]["value"])

    def test_missing_session_file_is_cannot_measure_via_the_reader(self) -> None:
        require_stall()
        with tempfile.TemporaryDirectory(prefix="behold-stall-") as tmp:
            block = stall.read_lane_stall(
                os.path.join(tmp, "absent.jsonl"), guard.Policy(), now=NOW)
        self._assert_cannot(block)
        self.assertIn("session", block["reason"])


# --- lease cross-check -------------------------------------------------------------------


class StallLeaseTests(unittest.TestCase):
    def _stalled_entries(self) -> list[session.Entry]:
        return retry_loop_entries(
            success_at=NOW - 3600,
            error_ats=[NOW - 50, NOW - 40, NOW - 30])

    def test_stale_lease_is_named_beside_the_stall_flag(self) -> None:
        require_stall()
        block = stall.derive(
            self._stalled_entries(), NOW, turn_started_ts=NOW - 3700,
            lease_fact={"bead": "swarm-x", "lease_expires_at": NOW - 60})
        self.assertEqual(block["flag"]["value"], "stalled")
        self.assertEqual(block["lease"]["state"], "stale")
        self.assertEqual(block["lease"]["leaseState"], "stale")
        self.assertEqual(block["lease"]["bead"], "swarm-x")

    def test_fresh_lease_does_not_clear_a_stall(self) -> None:
        require_stall()
        block = stall.derive(
            self._stalled_entries(), NOW, turn_started_ts=NOW - 3700,
            lease_fact={"bead": "swarm-x",
                        "lease_expires_at": util.iso(NOW + 240)})
        self.assertEqual(block["lease"]["state"], "fresh")
        self.assertEqual(block["flag"]["value"], "stalled")

    def test_absent_lease_fact_is_cannot_measure_never_fresh(self) -> None:
        require_stall()
        block = stall.derive(
            self._stalled_entries(), NOW, turn_started_ts=NOW - 3700)
        self.assertEqual(block["lease"]["state"], "cannot-measure")
        self.assertEqual(block["lease"]["leaseState"], "cannot-measure")
        self.assertIsNone(block["lease"]["bead"])
        # The stall flag is still derived from the session alone.
        self.assertEqual(block["flag"]["value"], "stalled")

    def test_bound_bead_without_expiry_is_cannot_measure(self) -> None:
        require_stall()
        block = stall.derive(
            self._stalled_entries(), NOW, turn_started_ts=NOW - 3700,
            lease_fact={"bead": "swarm-x", "lease_expires_at": None})
        self.assertEqual(block["lease"]["state"], "cannot-measure")
        self.assertEqual(block["lease"]["bead"], "swarm-x")
        self.assertIn("no lease expiry", block["lease"]["reason"])


# --- parser + reader -----------------------------------------------------------------------


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _write_session(path: str, rows: list[dict]) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "type": "session", "version": 3, "id": "session-1",
            "timestamp": rows[0]["timestamp"] if rows else _iso(NOW - 4000)}) + "\n")
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def _msg(mid: str, parent: str | None, ts: float, message: dict) -> dict:
    return {"type": "message", "id": mid, "parentId": parent,
            "timestamp": _iso(ts), "message": message}


class StallParserTests(unittest.TestCase):
    def test_tool_result_is_error_is_parsed_as_a_bool_fact(self) -> None:
        # The parser previously dropped ``isError`` entirely, so a failed
        # tool result was indistinguishable from a successful one.
        with tempfile.TemporaryDirectory(prefix="behold-stall-") as tmp:
            path = os.path.join(tmp, "session.jsonl")
            _write_session(path, [
                _msg("u1", None, NOW - 300,
                     {"role": "user", "content": "go"}),
                _msg("t1", "u1", NOW - 200,
                     {"role": "toolResult", "toolCallId": "c1",
                      "toolName": "bash", "content": "ok", "isError": False,
                      "timestamp": int((NOW - 200) * 1000)}),
                _msg("t2", "t1", NOW - 100,
                     {"role": "toolResult", "toolCallId": "c2",
                      "toolName": "bash", "content": "bad", "isError": True,
                      "timestamp": int((NOW - 100) * 1000)}),
                _msg("t3", "t2", NOW - 50,
                     {"role": "toolResult", "toolCallId": "c3",
                      "toolName": "bash", "content": "legacy",
                      "timestamp": int((NOW - 50) * 1000)}),
            ])
            view = session.load_tail(path, guard.Policy())
        results = [e for e in view.entries if e.role == "toolResult"]
        self.assertIs(getattr(results[0], "tool_is_error", None), False)
        self.assertIs(getattr(results[1], "tool_is_error", None), True)
        self.assertIsNone(getattr(results[2], "tool_is_error", None),
                          "absent isError stays unknown, never False-by-default")

    def test_the_reader_derives_a_retry_loop_from_a_real_session_file(self) -> None:
        require_stall()
        with tempfile.TemporaryDirectory(prefix="behold-stall-") as tmp:
            path = os.path.join(tmp, "session.jsonl")
            _write_session(path, [
                _msg("u1", None, NOW - 3700,
                     {"role": "user", "content": "SENTINEL_SESSION_MESSAGE"}),
                _msg("a1", "u1", NOW - 3610,
                     {"role": "assistant", "provider": "p", "model": "m",
                      "content": [{"type": "toolCall", "name": "bash",
                                   "arguments": {"command": "SENTINEL_TOOL_ARGUMENTS"}}],
                      "stopReason": "toolUse"}),
                _msg("t1", "a1", NOW - 3600,
                     {"role": "toolResult", "toolCallId": "c1",
                      "toolName": "bash", "content": "ok", "isError": False,
                      "timestamp": int((NOW - 3600) * 1000)}),
                _msg("e1", "t1", NOW - 50,
                     {"role": "assistant", "provider": "p", "model": "m",
                      "content": [], "stopReason": "error",
                      "errorMessage": "SENTINEL_PROVIDER_ERROR"}),
                _msg("e2", "e1", NOW - 40,
                     {"role": "assistant", "provider": "p", "model": "m",
                      "content": [], "stopReason": "error",
                      "errorMessage": "SENTINEL_PROVIDER_ERROR"}),
                _msg("e3", "e2", NOW - 30,
                     {"role": "assistant", "provider": "p", "model": "m",
                      "content": [], "stopReason": "error",
                      "errorMessage": "SENTINEL_PROVIDER_ERROR"}),
            ])
            block = stall.read_lane_stall(path, guard.Policy(), now=NOW)
        self.assertEqual(block["flag"]["value"], "stalled")
        self.assertEqual(block["arm"]["value"], "errors-dominate")
        self.assertEqual(block["recentProviderErrors"]["value"], 3)
        rendered = json.dumps(block)
        for sentinel in ("SENTINEL_SESSION_MESSAGE", "SENTINEL_TOOL_ARGUMENTS",
                         "SENTINEL_PROVIDER_ERROR"):
            self.assertNotIn(sentinel, rendered)

    def test_a_short_tail_that_misses_the_window_is_cannot_measure(self) -> None:
        require_stall()
        with tempfile.TemporaryDirectory(prefix="behold-stall-") as tmp:
            path = os.path.join(tmp, "session.jsonl")
            rows = [
                _msg("u1", None, NOW - 3700,
                     {"role": "user", "content": "go"}),
                _msg("t1", "u1", NOW - 3600,
                     {"role": "toolResult", "toolCallId": "c1",
                      "toolName": "bash", "content": "ok", "isError": False,
                      "timestamp": int((NOW - 3600) * 1000)}),
            ]
            parent = "t1"
            for index in range(40):
                mid = f"e{index}"
                rows.append(_msg(mid, parent, NOW - 3000 + index,
                                 {"role": "assistant", "content": "filler",
                                  "stopReason": "stop"}))
                parent = mid
            for index in range(3):
                mid = f"x{index}"
                rows.append(_msg(mid, parent, NOW - 50 + index * 10,
                                 {"role": "assistant", "content": [],
                                  "stopReason": "error",
                                  "errorMessage": "boom"}))
                parent = mid
            _write_session(path, rows)
            # A tail that begins after the error window opens cannot prove
            # there was no success inside the part of the window it missed.
            block = stall.read_lane_stall(
                path, guard.Policy(), now=NOW, tail_bytes=512)
        self.assertEqual(block["state"], "cannot-measure")
        self.assertIn("tail", block["reason"])


# --- daemon publication -----------------------------------------------------------------------


def _write_proc_stat(root: str, pid: int, ticks: int = 1000) -> None:
    directory = os.path.join(root, str(pid))
    os.makedirs(directory, exist_ok=True)
    fields = ["0"] * 20
    fields[0] = "S"
    fields[1] = "1"
    fields[11] = str(ticks)
    fields[12] = "0"
    with open(os.path.join(directory, "stat"), "w", encoding="utf-8") as handle:
        handle.write(f"{pid} (fake) {' '.join(fields)}\n")


class StallDaemonFixture(unittest.TestCase):
    """One fixture lane whose session is a retry loop, driven through the daemon."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="behold-stall-daemon-")
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.now = NOW
        self.proc_root = os.path.join(self.root, "proc")
        self.worktree = os.path.join(self.root, "worktree")
        self.session_path = os.path.join(self.root, "session.jsonl")
        self.with_session = True
        os.makedirs(self.proc_root)
        os.makedirs(self.worktree)
        source = os.path.join(self.worktree, "main.go")
        with open(source, "w", encoding="utf-8") as handle:
            handle.write("package main\n")
        os.utime(source, (self.now - 10, self.now - 10))
        os.utime(self.worktree, (self.now - 10, self.now - 10))
        _write_proc_stat(self.proc_root, 200)
        _write_session(self.session_path, [
            _msg("u1", None, self.now - 3700,
                 {"role": "user", "content": "go"}),
            _msg("a1", "u1", self.now - 3610,
                 {"role": "assistant", "provider": "p", "model": "m",
                  "content": [{"type": "toolCall", "name": "bash",
                               "arguments": {"command": "true"}}],
                  "stopReason": "toolUse"}),
            _msg("t1", "a1", self.now - 3600,
                 {"role": "toolResult", "toolCallId": "c1",
                  "toolName": "bash", "content": "ok", "isError": False,
                  "timestamp": int((self.now - 3600) * 1000)}),
            _msg("e1", "t1", self.now - 50,
                 {"role": "assistant", "provider": "p", "model": "m",
                  "content": [], "stopReason": "error",
                  "errorMessage": "boom"}),
            _msg("e2", "e1", self.now - 40,
                 {"role": "assistant", "provider": "p", "model": "m",
                  "content": [], "stopReason": "error",
                  "errorMessage": "boom"}),
            _msg("e3", "e2", self.now - 30,
                 {"role": "assistant", "provider": "p", "model": "m",
                  "content": [], "stopReason": "error",
                  "errorMessage": "boom"}),
        ])

    def snapshot(self) -> herdr.Snapshot:
        agent: dict = {"pane_id": "wT:p1", "workspace_id": "wT",
                       "tab_id": "wT:t1", "agent": "pi",
                       "agent_status": "working"}
        if self.with_session:
            agent["agent_session"] = {"source": "herdr:pi", "agent": "pi",
                                      "kind": "path", "value": self.session_path}
        pane = dict(agent)
        pane["cwd"] = self.worktree
        return herdr.Snapshot(
            protocol=22, agents=[agent], panes=[pane],
            workspaces=[{"workspace_id": "wT",
                         "worktree": {"checkout_path": self.worktree}}],
            tabs=[{"tab_id": "wT:t1"}], source="stall-test-fixture",
            bytes=0, duration_ms=0.0)

    def daemon(self, **kw) -> liveness.LivenessDaemon:
        paths = Paths(root=None)
        paths.snapshot = None
        paths.proc_root = self.proc_root
        config = liveness.DaemonConfig(
            output_path=os.path.join(self.root, "state", "liveness.json"),
            interval_s=30.0)
        return liveness.LivenessDaemon(
            policy=guard.Policy(), paths=paths, config=config,
            snapshot_loader=self.snapshot, clock=lambda: self.now,
            process_info_provider=lambda pane: liveness.PaneProcess(
                pane_id=pane, pids=(200,), group_id=200),
            **kw)

    def lane(self, **kw) -> dict:
        return self.daemon(**kw).tick()["lanes"]["wT:p1"]


class StallDaemonPublicationTests(StallDaemonFixture):
    def test_the_daemon_publishes_stall_beside_rss_and_classify_is_untouched(
            self) -> None:
        lane = self.lane()
        evidence = lane["evidence"]
        self.assertIn("rss", evidence, "stall is published beside the rss block")
        block = evidence["stall"]
        self.assertEqual(block["flag"]["value"], "stalled")
        self.assertEqual(block["arm"]["value"], "errors-dominate")
        self.assertEqual(block["recentProviderErrors"]["value"], 3)
        # Evidence only: the retry loop still classifies working, because
        # classify reads quietness, which fresh error entries defeat. That
        # is the bead's defect stated honestly; this tranche does not move it.
        self.assertEqual(lane["state"], "working")
        json.dumps(lane)

    def test_no_session_path_is_cannot_measure(self) -> None:
        self.with_session = False
        block = self.lane()["evidence"]["stall"]
        self.assertEqual(block["flag"]["state"], "cannot-measure")
        self.assertIsNone(block["flag"]["value"])
        self.assertIn("no agent_session path", block["reason"])

    def test_a_stall_failure_still_publishes_the_field_shape(self) -> None:
        def boom(path, entries, now):
            raise OSError("boom")

        block = self.lane(stall_provider=boom)["evidence"]["stall"]
        self.assertEqual(block["state"], "cannot-measure")
        self.assertEqual(block["flag"]["state"], "cannot-measure")
        self.assertIn("boom", block["reason"])
        for key in ("lastProgressAt", "lastToolCallAt", "lastSuccessfulToolAt",
                    "recentProviderErrors", "recentToolCalls",
                    "recentSuccessfulTools", "noProgressSeconds", "lease"):
            self.assertIn(key, block)
            self.assertEqual(block[key]["state"], "cannot-measure", key)
        json.dumps(block)

    def test_an_injected_lease_fact_reaches_the_published_block(self) -> None:
        lane = self.lane(lease_fact_provider=lambda pane: {
            "bead": "swarm-x", "lease_expires_at": self.now - 60})
        block = lane["evidence"]["stall"]
        self.assertEqual(block["lease"]["state"], "stale")
        self.assertEqual(block["lease"]["bead"], "swarm-x")

    def test_without_a_lease_provider_the_lease_is_cannot_measure(self) -> None:
        block = self.lane()["evidence"]["stall"]
        self.assertEqual(block["lease"]["state"], "cannot-measure")
        self.assertIsNone(block["lease"]["bead"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
