"""Liveness: the daemon's one derivation, tested in both directions.

The daemon exists because herdr's screen-derived ``working`` outlived the work (swarm-upov:
a spinner on a lane whose test had been "running" for 62 minutes). These tests pin the two
directions that matter:

* frozen session + live pid + quiet tree  => ``stuck`` (after the sustained window);
* quiet session + busy child tree         => ``working`` (the legitimate long tool call).

They also pin the roster's independence: nothing here imports or drives the roster, and
the roster's own suite is unchanged.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest

from tests.helpers import ROOT

import sys
sys.path.insert(0, ROOT)

from behold import cli, guard, liveness, session, util  # noqa: E402
from behold.sources import Paths, herdr  # noqa: E402


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _write_session(path: str, last_ts: float, *, kind: str = "tool_call",
                   start_ts: float | None = None) -> None:
    """A tiny valid pi session: a user turn, then the last entry of ``kind``."""
    turn_start = start_ts if start_ts is not None else last_ts - 4
    entries = [
        {"type": "session", "version": 3, "id": "session-1",
         "timestamp": _iso(turn_start - 5)},
        {"type": "message", "id": "u1", "parentId": None,
         "timestamp": _iso(turn_start),
         "message": {"role": "user", "content": "do the thing"}},
    ]
    if kind == "tool_call":
        entries.append({
            "type": "message", "id": "a1", "parentId": "u1",
            "timestamp": _iso(last_ts),
            "message": {"role": "assistant", "content": [
                {"type": "toolCall", "name": "bash", "arguments": {"command": "go test"}}]},
        })
    elif kind == "assistant_message":
        entries.append({
            "type": "message", "id": "a1", "parentId": "u1",
            "timestamp": _iso(last_ts),
            "message": {"role": "assistant", "content": "done"},
        })
    else:  # pragma: no cover - the two kinds the tests need
        raise AssertionError(kind)
    with open(path, "w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry) + "\n")
    os.utime(path, (last_ts, last_ts))


def _write_empty_session(path: str, ts: float) -> None:
    """A session pi created but never used: the header is the only real write."""
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "type": "session", "version": 3, "id": "session-1",
            "cwd": "/tmp", "timestamp": _iso(ts)}) + "\n")
    os.utime(path, (ts, ts))


def _write_proc_stat(root: str, pid: int, ppid: int, ticks: int, state: str = "S") -> None:
    directory = os.path.join(root, str(pid))
    os.makedirs(directory, exist_ok=True)
    fields = ["0"] * 20
    fields[0] = state
    fields[1] = str(ppid)
    fields[11] = str(ticks)          # utime (field 14 overall)
    fields[12] = "0"                 # stime (field 15 overall)
    with open(os.path.join(directory, "stat"), "w", encoding="utf-8") as handle:
        handle.write(f"{pid} (fake) {' '.join(fields)}\n")


class LaneFixture:
    """One fixture lane: a workspace worktree, a pi session, and a two-process tree."""

    def __init__(self, root: str):
        self.root = root
        self.proc_root = os.path.join(root, "proc")
        self.worktree = os.path.join(root, "worktree")
        self.state_dir = os.path.join(root, "state")
        self.session_path = os.path.join(root, "session.jsonl")
        self.now = 1_800_000_000.0
        self.pid = 100
        self.child = 200
        self.status = "working"
        self.cpu_ticks = 1000
        #: A jj workspace publishes jj tokens and no worktree record; its path comes from
        #: the pane cwd. A git workspace uses the worktree record.
        self.jj = False
        self.worktree_record = True
        os.makedirs(self.proc_root)
        os.makedirs(self.worktree)
        os.makedirs(self.state_dir)
        self.write_worktree(self.now - 10)
        _write_session(self.session_path, self.now - 10)
        self.write_proc()

    def write_proc(self) -> None:
        _write_proc_stat(self.proc_root, self.pid, 1, self.cpu_ticks)
        _write_proc_stat(self.proc_root, self.child, self.pid, self.cpu_ticks)

    def write_worktree(self, mtime: float) -> None:
        source = os.path.join(self.worktree, "main.go")
        with open(source, "w", encoding="utf-8") as handle:
            handle.write("package main\n")
        os.utime(source, (mtime, mtime))
        os.utime(self.worktree, (mtime, mtime))

    def set_session(self, ts: float, kind: str = "tool_call") -> None:
        _write_session(self.session_path, ts, kind=kind)

    def snapshot(self) -> herdr.Snapshot:
        pin = {"source": "herdr:pi", "agent": "pi", "kind": "path",
               "value": self.session_path}
        agent = {
            "pane_id": "wT:p1", "workspace_id": "wT", "tab_id": "wT:t1",
            "agent": "pi", "agent_status": self.status, "agent_session": pin,
        }
        pane = dict(agent)
        pane["cwd"] = self.worktree
        workspace: dict[str, object] = {"workspace_id": "wT"}
        if self.worktree_record:
            workspace["worktree"] = {"checkout_path": self.worktree}
        if self.jj:
            workspace["tokens"] = {"jj_change": "@xjt", "jj_bookmark": "master:: @x"}
        return herdr.Snapshot(
            protocol=22,
            agents=[agent],
            panes=[pane],
            workspaces=[workspace],
            tabs=[{"tab_id": "wT:t1"}],
            source="liveness-test-fixture",
            bytes=0,
            duration_ms=0.0,
        )

    def daemon(self, *, provider=None, pane_content_provider=None,
               snapshot_override=None) -> liveness.LivenessDaemon:
        paths = Paths(root=None)
        paths.snapshot = None
        paths.proc_root = self.proc_root
        config = liveness.DaemonConfig(
            output_path=os.path.join(self.state_dir, "liveness.json"),
            interval_s=30.0,
            thresholds=liveness.Thresholds(
                stuck_after_s=3600.0,
                working_window_s=300.0,
                cpu_epsilon_s=0.5,
                cpu_epsilon_window_s=60.0,
                sustained_ticks=2,
            ),
            worktree_max_depth=3,
            worktree_max_entries=1000,
            worktree_deadline_s=0.5,
        )
        provider = provider or (lambda pane: liveness.PaneProcess(
            pane_id=pane, pids=(self.pid, self.child), group_id=self.pid))
        return liveness.LivenessDaemon(
            policy=guard.Policy(),
            paths=paths,
            config=config,
            snapshot_loader=snapshot_override or self.snapshot,
            process_info_provider=provider,
            pane_content_provider=pane_content_provider,
            clock=lambda: self.now,
        )

    def advance(self, seconds: float, *, cpu_seconds: float = 0.0) -> None:
        self.now += seconds
        self.cpu_ticks += int(round(cpu_seconds * liveness.CLK_TCK))
        self.write_proc()


class LivenessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="behold-liveness-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = LaneFixture(self._tmp.name)

    def _lane(self, daemon: liveness.LivenessDaemon) -> dict:
        return daemon.tick()["lanes"]["wT:p1"]

    def test_a_git_workspace_still_uses_its_worktree_record(self) -> None:
        lane = self._lane(self.fx.daemon())
        self.assertEqual(lane["evidence"]["worktreePathSource"], "worktree.checkout_path")
        self.assertEqual(lane["evidence"]["worktreePaths"], [self.fx.worktree])

    def test_a_jj_workspace_uses_the_pane_cwd_for_its_activity_signal(self) -> None:
        # A jj workspace publishes jj tokens and no worktree record. Without the fallback
        # the worktree signal silently disappears and a lane writing files reads quiet.
        self.fx.jj = True
        self.fx.worktree_record = False
        self.fx.set_session(self.fx.now - 7200)
        lane = self._lane(self.fx.daemon())
        self.assertEqual(lane["evidence"]["worktreePathSource"],
                         "pane.cwd (jj workspace: no worktree record)")
        self.assertEqual(lane["evidence"]["worktreePaths"], [self.fx.worktree])
        self.assertLess(lane["evidence"]["worktreeAgeSeconds"], 60)
        self.assertEqual(lane["state"], "working")

    def test_a_plain_workspace_does_not_fall_back_to_a_pane_cwd(self) -> None:
        # The fallback is for a jj workspace only: a git workspace whose worktree record is
        # missing must report the gap, not scan a pane subdirectory and call it a checkout.
        self.fx.worktree_record = False
        lane = self._lane(self.fx.daemon())
        self.assertNotIn("worktreePaths", lane["evidence"])
        self.assertTrue(any(item.startswith("worktree: no workspace worktree path")
                            for item in lane["missing"]))

    def test_frozen_session_with_live_pid_is_stuck(self) -> None:
        self.fx.set_session(self.fx.now - 7200)
        self.fx.write_worktree(self.fx.now - 7210)
        daemon = self.fx.daemon()
        # Tick 1 establishes the CPU baseline and cannot yet claim stuck.
        first = self._lane(daemon)
        self.assertEqual(first["state"], "working")
        self.fx.advance(30, cpu_seconds=0.0)
        second = self._lane(daemon)
        self.assertEqual(second["state"], "working")  # one quiet tick is not a verdict
        self.fx.advance(30, cpu_seconds=0.0)
        third = self._lane(daemon)
        self.assertEqual(third["state"], "stuck")
        self.assertTrue(third["evidence"]["pidAlive"])
        self.assertGreaterEqual(third["evidence"]["sessionAgeSeconds"], 7200)
        self.assertGreaterEqual(third["evidence"]["quietSeconds"], 7200)
        self.assertEqual(third["evidence"]["lastEntryKind"], "tool_call")
        self.assertLessEqual(third["evidence"]["treeCpuDeltaSeconds"], 0.01)
        self.assertIn("screen says working", third["reasons"])
        self.assertTrue(any("no session write" in reason for reason in third["reasons"]))

    def test_fresh_session_is_working_and_never_stuck(self) -> None:
        self.fx.set_session(self.fx.now - 10)
        daemon = self.fx.daemon()
        first = self._lane(daemon)
        self.assertEqual(first["state"], "working")
        self.assertFalse(any("no session write" in reason for reason in first["reasons"]))
        self.fx.advance(30, cpu_seconds=0.0)
        second = self._lane(daemon)
        self.assertEqual(second["state"], "working")
        self.assertLess(second["evidence"]["sessionAgeSeconds"], 60)
        self.assertLess(second["evidence"]["quietSeconds"], 60)

    def test_quiet_session_with_busy_child_tree_is_working(self) -> None:
        """The long-tool-call trap: session is old, the child is burning CPU."""
        self.fx.set_session(self.fx.now - 7200)
        self.fx.write_worktree(self.fx.now - 7210)
        daemon = self.fx.daemon()
        self._lane(daemon)  # CPU baseline
        self.fx.advance(30, cpu_seconds=30.0)
        second = self._lane(daemon)
        self.assertEqual(second["state"], "working")
        self.assertGreater(second["evidence"]["treeCpuDeltaSeconds"], 1.0)
        self.assertTrue(any("tree cpu delta" in reason for reason in second["reasons"]))
        self.fx.advance(30, cpu_seconds=30.0)
        third = self._lane(daemon)
        self.assertEqual(third["state"], "working")
        self.assertFalse(any("no session write" in reason for reason in third["reasons"]))

    def test_dead_foreground_pid_is_dead(self) -> None:
        for pid in (self.fx.pid, self.fx.child):
            path = os.path.join(self.fx.proc_root, str(pid), "stat")
            os.unlink(path)
        lane = self._lane(self.fx.daemon())
        self.assertEqual(lane["state"], "dead")
        self.assertFalse(lane["evidence"]["pidAlive"])

    def test_dead_leader_with_live_child_is_dead(self) -> None:
        """pidAlive is about the named pid; a live orphan does not revive the lane."""
        os.unlink(os.path.join(self.fx.proc_root, str(self.fx.pid), "stat"))
        lane = self._lane(self.fx.daemon())
        self.assertEqual(lane["state"], "dead")
        self.assertFalse(lane["evidence"]["pidAlive"])
        self.assertEqual(lane["evidence"]["pid"], self.fx.pid)

    def test_idle_lane_is_idle(self) -> None:
        self.fx.status = "idle"
        self.fx.set_session(self.fx.now - 7200)
        self.fx.write_worktree(self.fx.now - 7210)
        daemon = self.fx.daemon()
        self._lane(daemon)
        self.fx.advance(30, cpu_seconds=0.0)
        lane = self._lane(daemon)
        self.assertEqual(lane["state"], "idle")
        self.assertIn("screen status idle", lane["reasons"][0])

    def test_created_never_used_session_uses_header_timestamp(self) -> None:
        _write_empty_session(self.fx.session_path, self.fx.now - 7200)
        self.fx.status = "idle"
        self.fx.write_worktree(self.fx.now - 7210)
        daemon = self.fx.daemon()
        self._lane(daemon)
        self.fx.advance(30, cpu_seconds=0.0)
        lane = self._lane(daemon)
        self.assertEqual(lane["state"], "idle")
        self.assertAlmostEqual(lane["evidence"]["sessionAgeSeconds"], 7230, delta=2)
        self.assertEqual(lane["evidence"]["lastEntryKind"], "session_header")
        self.assertFalse(any(item.startswith("session:") for item in lane["missing"]))

    def test_cli_daemon_once_exits_and_publishes(self) -> None:
        """The CLI one-pass mode must publish and EXIT, not linger like the bug."""
        herdr_dir = os.path.join(self.fx.root, "herdr")
        os.makedirs(herdr_dir, exist_ok=True)
        with open(os.path.join(herdr_dir, "snapshot.json"), "w", encoding="utf-8") as handle:
            json.dump({"protocol": 22, "agents": [], "panes": [],
                       "workspaces": [], "tabs": []}, handle)
        output = os.path.join(self.fx.state_dir, "cli-liveness.json")
        code = cli.main(
            ["daemon", "--once", "--root", self.fx.root, "--output", output],
            clock=lambda: self.fx.now,
        )
        self.assertEqual(code, 0)
        with open(output, encoding="utf-8") as handle:
            published = json.load(handle)
        self.assertEqual(published["lanes"], {})
        self.assertEqual(published["source"], "behold-daemon")

    def test_unmeasurable_lane_is_unknown_not_a_guess(self) -> None:
        self.fx.snapshot = lambda: herdr.Snapshot(  # type: ignore[method-assign]
            protocol=22,
            agents=[{"pane_id": "wT:p1", "workspace_id": "wT", "tab_id": "wT:t1",
                     "agent": "pi", "agent_status": "working"}],
            panes=[{"pane_id": "wT:p1", "workspace_id": "wT", "tab_id": "wT:t1",
                    "agent_status": "working"}],
            workspaces=[{"workspace_id": "wT"}],
            tabs=[],
            source="liveness-test-fixture",
            bytes=0,
            duration_ms=0.0,
        )

        def broken(pane: str):
            raise liveness.LivenessError("herdr-timeout")

        lane = self._lane(self.fx.daemon(provider=broken))
        self.assertEqual(lane["state"], "unknown")
        self.assertTrue(any(item.startswith("process:") for item in lane["missing"]))
        self.assertTrue(any(item.startswith("session:") for item in lane["missing"]))
        self.assertTrue(any(item.startswith("worktree:") for item in lane["missing"]))

    def test_publish_is_atomic_and_carries_the_contract(self) -> None:
        daemon = self.fx.daemon()
        document = daemon.tick()
        target = daemon.publish(document)
        with open(target, encoding="utf-8") as handle:
            published = json.load(handle)
        self.assertEqual(published["schemaVersion"], 1)
        self.assertEqual(published["source"], "behold-daemon")
        self.assertIn("observedAt", published)
        lane = published["lanes"]["wT:p1"]
        self.assertEqual(set(lane), {"state", "observedAt", "evidence", "reasons", "missing"})
        self.assertEqual(lane["evidence"]["pane"], "wT:p1")
        self.assertEqual(lane["evidence"]["workspaceId"], "wT")
        leftovers = [name for name in os.listdir(self.fx.state_dir)
                     if name.startswith(".liveness-")]
        self.assertEqual(leftovers, [])
        # A second publish replaces the file, not the directory's files.
        daemon.publish(document)
        self.assertEqual([name for name in os.listdir(self.fx.state_dir)
                          if name.startswith("liveness")], ["liveness.json"])


class SessionTailTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="behold-tail-")
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "session.jsonl")
        self.policy = guard.Policy()

    def test_load_tail_reuses_the_parser_for_terminal_facts(self) -> None:
        start = 1_800_000_000.0
        _write_session(self.path, start - 60, kind="tool_call", start_ts=start - 70)
        view = session.load_tail(self.path, self.policy)
        self.assertEqual(view.chain_state, session.CHAIN_TAIL)
        self.assertAlmostEqual(view.last_entry_ts(), start - 60, places=0)
        self.assertEqual(view.last_entry_kind(), "tool_call")
        span = view.turn_span()
        self.assertIsNotNone(span)
        self.assertEqual(span["start"], _iso(start - 70))

    def test_load_tail_drops_the_fragment_it_started_in(self) -> None:
        start = 1_800_000_000.0
        for index in range(80):
            entry = {"type": "message", "id": f"m{index}", "parentId": None,
                     "timestamp": _iso(start + index),
                     "message": {"role": "assistant", "content": f"line {index}"}}
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry) + "\n")
        os.utime(self.path, (start + 79, start + 79))
        view = session.load_tail(self.path, self.policy, max_bytes=512)
        self.assertGreater(view.bytes_read, 0)
        self.assertLessEqual(view.bytes_read, 512)
        self.assertGreater(view.last_entry_ts() or 0, start + 60)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
