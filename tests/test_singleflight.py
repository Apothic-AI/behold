"""Singleflight derivation lock: concurrent live derivations never overlap.

Hermetic by construction. These tests construct ``Runner`` objects in live mode
against a ``--cache-db`` inside the sandbox, with the herdr capture replaced by a
slowed, instrumented callable (``herdr_capture.capture`` is the documented
injection point) and ``--proc-root`` pointed at an empty sandbox directory. No
live ``behold roster`` is ever run, the real herdr is never spawned, and the
operator cache directory is never touched: every database and lock file lives
under a per-test temporary directory inside the isolation sandbox.

The freshness rule pinned here (acceptance 3): a follower that *waited* for the
derivation lock, whose cache mode allows cache use (not ``off``), re-reads the
cached topology after acquiring the lock and reuses it iff
``Cache.read_herdr_snapshot`` judges it ``fresh`` — wall-clock age
``<= cache.DEFAULT_FRESHNESS_S`` (120 s) at the moment of the re-check. A stale
or absent row means the follower derives. ``--cache off`` never reads the cache
but still serializes.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest

from tests.helpers import FIXTURE_ROOT, ROOT, require_fixtures

sys.path.insert(0, ROOT)

from behold import admission as admission_mod  # noqa: E402
from behold import cache as cache_mod  # noqa: E402
from behold import cli  # noqa: E402
from behold import guard  # noqa: E402
from behold.sources import herdr_capture  # noqa: E402


def lock_path_for(db_path: str) -> str:
    fn = getattr(cache_mod, "derivation_lock_path", None)
    if callable(fn):
        return fn(db_path)
    return os.path.abspath(db_path) + ".lock"


def topology_payload(label: str) -> dict:
    return {
        "protocol": 22,
        "workspaces": [{"workspace_id": "w1A", "label": "fake-ws", "number": 1,
                        "tab_count": 1, "pane_count": 1, "agent_status": "idle"}],
        "tabs": [{"tab_id": "w1A:t1", "workspace_id": "w1A", "label": label}],
        "panes": [{"pane_id": "w1A:p1", "workspace_id": "w1A", "tab_id": "w1A:t1",
                   "label": label, "agent_status": "idle"}],
        "agents": [{"pane_id": "w1A:p1", "workspace_id": "w1A", "tab_id": "w1A:t1",
                    "agent": "pi", "name": label, "cwd": "/tmp",
                    "agent_status": "idle"}],
    }


class SlowCapture:
    """A ``herdr_capture.capture`` stand-in: slowed, counted, overlap-instrumented."""

    def __init__(self, delay: float = 0.0, fail: bool = False):
        self.delay = delay
        self.fail = fail
        self.calls = 0
        self.active = 0
        self.max_active = 0
        self.spans: list[tuple[float, float]] = []
        self.started = threading.Event()
        self._mu = threading.Lock()

    def __call__(self, *args, **kwargs):
        with self._mu:
            self.calls += 1
            n = self.calls
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            t0 = time.monotonic()
        self.started.set()
        try:
            if self.delay:
                time.sleep(self.delay)
            now = time.time()
            if self.fail:
                return herdr_capture.CaptureResult(
                    ok=False, argv=("herdr", "api", "snapshot"),
                    error="herdr-exit-1", message="synthetic capture failure",
                    captured_at_epoch=now)
            return herdr_capture.CaptureResult(
                ok=True, argv=("herdr", "api", "snapshot"),
                document=topology_payload(f"lane-{n}"),
                captured_at_epoch=now, duration_ms=1.0)
        finally:
            with self._mu:
                self.active -= 1
                self.spans.append((t0, time.monotonic()))


def try_lock_nowait(db_path: str) -> bool:
    """True if the derivation lock at ``db_path`` is free right now (flock NB)."""
    import fcntl
    path = lock_path_for(db_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    finally:
        os.close(fd)
    return True


class SingleflightCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir=self._sandbox())
        self.addCleanup(self._tmp.cleanup)
        self.db = os.path.join(self._tmp.name, "behold.db")
        self.proc_root = os.path.join(self._tmp.name, "proc")
        os.makedirs(self.proc_root)
        self._real_capture = herdr_capture.capture
        self.addCleanup(self._restore_capture)

    @staticmethod
    def _sandbox() -> str:
        from tests import isolation
        return isolation.SANDBOX

    def _restore_capture(self) -> None:
        herdr_capture.capture = self._real_capture

    def install_capture(self, capture) -> SlowCapture:
        herdr_capture.capture = capture
        return capture

    def live_args(self, cache: str = "auto", db: str | None = None):
        return cli.build_parser().parse_args([
            "roster", "--live", "--cache", cache,
            "--cache-db", db or self.db, "--proc-root", self.proc_root,
            "--summary",
        ])

    def derive(self, args, *, wait_s=None):
        """One full live derivation; returns (document, meta). Always closes."""
        kwargs = {}
        if wait_s is not None:
            kwargs["derivation_lock_wait_s"] = wait_s
        runner = cli.Runner(args, guard.Policy(), **kwargs)
        meta = {"cache_mode": runner.cache_mode,
                "cache_open": runner.cache is not None,
                "lock_path": lock_path_for(self.db)}
        try:
            lanes, _inputs, _sessions = runner.lanes_and_inputs()
            doc = runner.document(lanes, runner.last_ctx)
            return doc, meta
        finally:
            runner.close()

    def spawn(self, key, results, cache="auto", db=None, wait_s=None):
        def target():
            try:
                doc, meta = self.derive(self.live_args(cache, db), wait_s=wait_s)
                results[key] = ("ok", doc, meta)
            except BaseException as exc:  # recorded, asserted in the main thread
                results[key] = ("err", exc, None)
        t = threading.Thread(target=target, name=f"derive-{key}", daemon=True)
        t.start()
        return t


class TestSingleflightSerialization(SingleflightCase):
    def test_concurrent_derivations_never_overlap(self):
        capture = self.install_capture(SlowCapture(delay=0.8))
        results: dict = {}
        a = self.spawn("a", results)
        self.assertTrue(capture.started.wait(timeout=10), "first capture never started")
        b = self.spawn("b", results)
        for t in (a, b):
            t.join(timeout=30)
            self.assertFalse(t.is_alive(), "derivation thread wedged")
        self.assertEqual(results["a"][0], "ok", repr(results["a"][1]))
        self.assertEqual(results["b"][0], "ok", repr(results["b"][1]))
        self.assertEqual(capture.max_active, 1,
                         "two derivations ran the census at the same time")
        # The follower either waited and reused the fresh cache (1 capture) or,
        # if it had to derive, did so strictly after the leader released the lock.
        self.assertGreaterEqual(capture.calls, 1)
        spans = sorted(capture.spans)
        for (_a0, a1), (b0, _b1) in zip(spans, spans[1:]):
            self.assertLessEqual(a1, b0, "second derivation started before the first finished")

    def test_follower_reuses_fresh_cache_instead_of_rederiving(self):
        capture = self.install_capture(SlowCapture(delay=0.8))
        results: dict = {}
        a = self.spawn("a", results)
        self.assertTrue(capture.started.wait(timeout=10))
        b = self.spawn("b", results)  # waits on the lock; cache mode auto allows reuse
        for t in (a, b):
            t.join(timeout=30)
            self.assertFalse(t.is_alive())
        self.assertEqual(results["a"][0], "ok", repr(results["a"][1]))
        self.assertEqual(results["b"][0], "ok", repr(results["b"][1]))
        self.assertEqual(capture.calls, 1,
                         "follower re-derived although the leader's cache was fresh")
        b_text = json.dumps(results["b"][1])
        self.assertIn("lane-1", b_text)
        self.assertNotIn("lane-2", b_text)
        self.assertTrue(try_lock_nowait(self.db), "lock not released after both derivations")

    def test_stale_cache_after_wait_forces_rederivation(self):
        """The freshness pin, stale side: waited + stale row => derive, do not reuse."""
        capture = self.install_capture(SlowCapture(delay=0.0))
        real_build = cli.lane_mod.build_lane
        aged = threading.Event()

        def slow_build(agent, ctx):
            if not aged.is_set():
                # The leader has stored its topology (Runner init) and still holds
                # the lock; age that row beyond the freshness window now.
                aged.set()
                policy = guard.Policy()
                adm = admission_mod.build_map(
                    policy=policy, panes=topology_payload("x")["agents"],
                    topology_revision="test-stale")
                c = cache_mod.Cache(self.db)
                try:
                    c.upsert_herdr_snapshot(
                        protocol=22, seq=int(time.time() * 1000) + 10_000_000,
                        observed_at="2026-01-01T00:00:00Z",
                        observed_at_epoch=time.time() - (cache_mod.DEFAULT_FRESHNESS_S + 3600),
                        payload=topology_payload("stale-lane"), source="test",
                        policy=policy, admission=adm)
                finally:
                    c.close()
                time.sleep(0.5)  # follower is parked on the lock during this
            return real_build(agent, ctx)

        cli.lane_mod.build_lane = slow_build
        self.addCleanup(setattr, cli.lane_mod, "build_lane", real_build)
        results: dict = {}
        a = self.spawn("a", results)
        self.assertTrue(aged.wait(timeout=10), "leader never reached lane building")
        b = self.spawn("b", results)
        for t in (a, b):
            t.join(timeout=30)
            self.assertFalse(t.is_alive())
        self.assertEqual(results["a"][0], "ok", repr(results["a"][1]))
        self.assertEqual(results["b"][0], "ok", repr(results["b"][1]))
        self.assertEqual(capture.calls, 2,
                         "follower reused a stale cache row instead of re-deriving")
        self.assertNotIn("stale-lane", json.dumps(results["b"][1]))

    def test_cache_off_still_serializes_but_never_touches_cache(self):
        capture = self.install_capture(SlowCapture(delay=0.8))
        results: dict = {}
        a = self.spawn("a", results, cache="auto")
        self.assertTrue(capture.started.wait(timeout=10))
        b = self.spawn("b", results, cache="off")
        for t in (a, b):
            t.join(timeout=30)
            self.assertFalse(t.is_alive())
        self.assertEqual(results["a"][0], "ok", repr(results["a"][1]))
        self.assertEqual(results["b"][0], "ok", repr(results["b"][1]))
        self.assertEqual(capture.max_active, 1, "cache-off derivation overlapped the leader")
        (a0, a1), (b0, b1) = sorted(capture.spans)
        self.assertLessEqual(a1, b0, "cache-off run started before the leader finished")
        self.assertEqual(capture.calls, 2, "cache-off follower must derive, never reuse")
        meta_b = results["b"][2]
        self.assertEqual(meta_b["cache_mode"], "off")
        self.assertFalse(meta_b["cache_open"], "cache-off run opened the cache DB")
        b_text = json.dumps(results["b"][1])
        self.assertIn("lane-2", b_text)       # its own derivation, not the cached lane-1
        self.assertNotIn("lane-1", b_text)

    def test_lock_timeout_is_bounded_and_names_path_and_bound(self):
        capture = self.install_capture(SlowCapture(delay=2.0))
        results: dict = {}
        a = self.spawn("a", results)
        self.assertTrue(capture.started.wait(timeout=10))
        with self.assertRaises(Exception) as cm:
            self.derive(self.live_args("auto"), wait_s=0.3)
        msg = str(cm.exception)
        self.assertIn(lock_path_for(self.db), msg)
        self.assertIn("0.3", msg)
        a.join(timeout=30)
        self.assertEqual(results["a"][0], "ok", repr(results["a"][1]))
        self.assertTrue(try_lock_nowait(self.db))


class TestLockHygiene(SingleflightCase):
    def test_lock_released_when_derivation_raises(self):
        capture = self.install_capture(SlowCapture(delay=0.0))
        real_build = cli.lane_mod.build_lane

        def boom(agent, ctx):
            raise RuntimeError("synthetic build failure")

        cli.lane_mod.build_lane = boom
        self.addCleanup(setattr, cli.lane_mod, "build_lane", real_build)
        with self.assertRaises(RuntimeError):
            cli._run_roster(self.live_args("auto"))
        self.assertTrue(try_lock_nowait(self.db),
                        "lock still held after an exception path")

    def test_lock_released_when_capture_fails(self):
        self.install_capture(SlowCapture(delay=0.0, fail=True))
        with self.assertRaises(Exception):
            self.derive(self.live_args("auto"), wait_s=2.0)
        self.assertTrue(try_lock_nowait(self.db),
                        "lock still held after a failed capture")
        # And a following healthy derivation proceeds immediately.
        self.install_capture(SlowCapture(delay=0.0))
        doc, _meta = self.derive(self.live_args("auto"), wait_s=2.0)
        self.assertIn("lane-1", json.dumps(doc))

    def test_dead_holder_does_not_wedge_followers(self):
        import subprocess as sp
        lock_path = lock_path_for(self.db)
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        ready = os.path.join(self._tmp.name, "holder-ready")
        code = (
            "import fcntl, os, sys, time\n"
            f"fd = os.open({lock_path!r}, os.O_RDWR | os.O_CREAT, 0o644)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            f"open({ready!r}, 'w').write('ready')\n"
            "time.sleep(60)\n"
        )
        from tests import isolation
        proc = sp.Popen([sys.executable, "-c", code],
                        env=isolation.redirect_environment(),
                        stdout=sp.DEVNULL, stderr=sp.DEVNULL)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not os.path.exists(ready):
                time.sleep(0.02)
            self.assertTrue(os.path.exists(ready), "holder child never took the lock")
            self.install_capture(SlowCapture(delay=0.0))
            # While the holder lives, a follower times out (bounded, named).
            with self.assertRaises(Exception):
                self.derive(self.live_args("auto"), wait_s=0.3)
        finally:
            proc.kill()
            proc.wait(timeout=10)
        # The OS released the flock when the holder died: the next run proceeds.
        started = time.monotonic()
        doc, _meta = self.derive(self.live_args("auto"), wait_s=5.0)
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertIn("lane-1", json.dumps(doc))

    def test_lock_file_created_inside_cache_write_scope(self):
        self.install_capture(SlowCapture(delay=0.0))
        with guard.enforce():
            doc, _meta = self.derive(self.live_args("auto"), wait_s=2.0)
            self.assertTrue(os.path.exists(lock_path_for(self.db)))
        self.assertIn("lane-1", json.dumps(doc))


class TestOfflineRunsDoNotLock(SingleflightCase):
    def test_fixture_run_never_creates_lock_file(self):
        require_fixtures()
        args = cli.build_parser().parse_args([
            "roster", "--root", FIXTURE_ROOT, "--cache", "on",
            "--cache-db", self.db, "--summary"])
        runner = cli.Runner(args, guard.Policy())
        try:
            lanes, _i, _s = runner.lanes_and_inputs()
            runner.document(lanes, runner.last_ctx)
        finally:
            runner.close()
        self.assertFalse(os.path.exists(lock_path_for(self.db)),
                         "an offline fixture run touched the lock file")
        self.assertTrue(os.path.exists(self.db), "fixture --cache on must still cache")

    def test_snapshot_file_run_never_creates_lock_file(self):
        require_fixtures()
        snap = os.path.join(FIXTURE_ROOT, "herdr", "snapshot.json")
        args = cli.build_parser().parse_args([
            "roster", "--snapshot", snap, "--cache", "on",
            "--cache-db", self.db, "--summary"])
        runner = cli.Runner(args, guard.Policy())
        try:
            lanes, _i, _s = runner.lanes_and_inputs()
            runner.document(lanes, runner.last_ctx)
        finally:
            runner.close()
        self.assertFalse(os.path.exists(lock_path_for(self.db)),
                         "a snapshot-file run touched the lock file")


if __name__ == "__main__":
    unittest.main()
