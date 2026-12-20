"""The compaction store and the derived fields: reading, the live/backfill merge, intervals per session,
the back-to-back and thrash flags (with a synthetic fixture), the K-1 and K-2 views, the session-log
backfill, retention, and the CLI."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from argparse import Namespace
from unittest import mock

from tests import isolation  # noqa: F401  (fail-closed guard for this process)
from tests.helpers import ROOT

sys.path.insert(0, ROOT)

from behold import compactions as C  # noqa: E402
from behold import render  # noqa: E402
from tests.helpers import AS_OF, FIXTURE_ROOT, require_fixtures, roster_json  # noqa: E402

SESSION = "01a1bd58-ed51-70c2-97a7-79354c8745c6"
OTHER = "01a25e02-d970-7135-a095-628d2e140124"
OLD = "01a00000-0000-7000-8000-000000000000"
BASE = dt.datetime(2026, 12, 10, 3, 0, 0, tzinfo=dt.timezone.utc).timestamp()
WINDOW = 1_050_000


def iso(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def compacted(entry: str, at: float, *, sid: str = SESSION, lane: str | None = "beta-worker",
              pane: str | None = "w1B:p1", before: int = 268_000, reason: str = "threshold",
              source: str = "live") -> dict:
    return {"v": 1, "kind": "compacted", "source": source, "session_id": sid, "entry_id": entry,
            "ts": iso(at), "lane": lane, "pane": pane, "reason": reason, "tokens_before": before,
            "window": WINDOW, "model": "codex-lb/gpt-6.1-terra", "from_hook": True,
            "summarizer": {"model": "codex-lb/gpt-6.3-astra", "thinking": "medium", "source": "configured"}}


def retained(entry: str, after: int, *, sid: str = SESSION, source: str = "live") -> dict:
    return {"v": 1, "kind": "retained", "source": source, "session_id": sid, "entry_id": entry,
            "tokens_after": after}


def write_lines(path: str, records: list[dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")


class TempCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="zetyy-comp-")
        self.store = os.path.join(self.tmp, "behold", "compactions")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)


class StoreReadTests(TempCase):
    def test_read_skips_malformed_unknown_version_and_partial_lines(self) -> None:
        os.makedirs(self.store, exist_ok=True)
        path = os.path.join(self.store, SESSION + ".jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(compacted("c1", BASE)) + "\n")
            fh.write("not json\n")
            fh.write(json.dumps({**compacted("c2", BASE + 60), "v": 2}) + "\n")
            fh.write(json.dumps({"v": 1, "kind": "something"}) + "\n")
            fh.write('{"v":1,"kind":"compacted"')
        self.assertEqual([r["entry_id"] for r in C.read_records(self.store)], ["c1"])


class MergeTests(unittest.TestCase):
    def test_live_record_wins_over_backfill_for_the_same_entry(self) -> None:
        events = C.build_events([compacted("c1", BASE, reason="unknown", source="session-log"),
                                 compacted("c1", BASE, reason="manual", source="live")])
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0].reason, events[0].source), ("manual", "live"))

    def test_retained_attaches_and_refill_is_measured(self) -> None:
        c1, c2 = C.build_events([compacted("c1", BASE), retained("c1", 150_000),
                                 compacted("c2", BASE + 4 * 3600, before=300_000)])
        self.assertEqual(c1.tokens_after, 150_000)
        self.assertIsNone(c1.interval_s)
        self.assertAlmostEqual(c2.interval_s, 4 * 3600)
        self.assertAlmostEqual(c2.refill_fraction, (300_000 - 150_000) / WINDOW, places=9)
        self.assertFalse(c2.back_to_back)

    def test_intervals_never_cross_sessions(self) -> None:
        by_id = {e.entry_id: e for e in C.build_events([
            compacted("a1", BASE, sid=SESSION), compacted("b1", BASE + 60, sid=OTHER),
            compacted("a2", BASE + 3 * 3600, sid=SESSION)])}
        self.assertIsNone(by_id["b1"].interval_s)
        self.assertAlmostEqual(by_id["a2"].interval_s, 3 * 3600)
        self.assertFalse(by_id["a2"].back_to_back)

    def test_lane_selection_by_name_and_by_pane_for_unnamed_records_only(self) -> None:
        events = C.build_events([
            compacted("e1", BASE, lane="alpha", pane="w1:p1"),
            compacted("e2", BASE + 60, sid=OTHER, lane=None, pane="w2:p1"),
            compacted("e3", BASE + 120, sid=OTHER, lane="beta", pane="w1:p1")])
        self.assertEqual([e.entry_id for e in C.lane_events(events, name="alpha", pane="w1:p1")], ["e1"])
        self.assertEqual([e.entry_id for e in C.lane_events(events, name="gamma", pane="w2:p1")], ["e2"])

    def test_backfilled_records_reach_a_lane_only_through_its_trusted_session(self) -> None:
        events = C.build_events([
            compacted("b1", BASE, sid=SESSION, lane=None, pane=None, source="session-log"),
            compacted("b2", BASE + 60, sid=OTHER, lane=None, pane=None, source="session-log"),
            compacted("g1", BASE + 120, sid=SESSION, lane="gamma", pane="w2:p2")])
        self.assertEqual([e.entry_id for e in C.lane_events(events, name="beta-worker", pane="w1B:p1",
                                                             session_id=SESSION)], ["b1"])
        self.assertEqual(C.lane_events(events, name="beta-worker", pane="w1B:p1"), [])


class RuleTests(unittest.TestCase):
    def test_pair_rule_thresholds_are_inclusive_at_the_bound(self) -> None:
        p = C.pair_back_to_back
        self.assertTrue(p(240, None))
        self.assertTrue(p(300, None))
        self.assertFalse(p(301, None))
        self.assertFalse(p(600, 0.25))
        self.assertTrue(p(600, 0.05))
        self.assertTrue(p(3600, 0.10))
        self.assertFalse(p(3600, 0.101))
        self.assertFalse(p(None, None))
        self.assertFalse(p(None, 0.2))

    def test_thrash_fixture_three_compactions_in_a_row(self) -> None:
        # Pair one: 2 minutes apart, 10k tokens of regrowth. Pair two: 12 minutes apart, which is not short,
        # but the lane refilled only 7k tokens (0.0067 of the window) before it triggered again.
        events = C.build_events([
            compacted("c1", BASE), retained("c1", 150_000),
            compacted("c2", BASE + 120, before=160_000), retained("c2", 155_000),
            compacted("c3", BASE + 120 + 720, before=162_000), retained("c3", 158_000)])
        self.assertTrue(events[1].back_to_back)
        self.assertTrue(events[2].back_to_back)
        self.assertTrue(C.is_thrashing(events))
        self.assertTrue(C.summary_view(events)["thrash"])

    def test_healthy_lane_is_not_flagged(self) -> None:
        events = C.build_events([
            compacted("c1", BASE), retained("c1", 150_000),
            compacted("c2", BASE + 3 * 3600, before=430_000), retained("c2", 160_000),
            compacted("c3", BASE + 7 * 3600, before=420_000), retained("c3", 150_000)])
        self.assertFalse(any(e.back_to_back for e in events))
        self.assertFalse(C.is_thrashing(events))

    def test_back_to_back_across_two_sessions_is_not_thrash(self) -> None:
        events = C.build_events([
            compacted("a1", BASE, sid=SESSION), retained("a1", 150_000, sid=SESSION),
            compacted("b1", BASE + 60, sid=OTHER), compacted("b2", BASE + 120, sid=OTHER, before=160_000)])
        self.assertTrue(events[-1].back_to_back)
        self.assertFalse(C.is_thrashing(events))


class ViewTests(unittest.TestCase):
    def test_summary_shows_last_two_newest_first_with_intervals(self) -> None:
        view = C.summary_view(C.build_events([
            compacted("c1", BASE), compacted("c2", BASE + 600), compacted("c3", BASE + 3600)]))
        self.assertEqual(view["count"], 3)
        self.assertEqual([e["entry_id"] for e in view["shown"]], ["c3", "c2"])
        self.assertEqual(view["shown"][0]["interval_since_previous_s"], 3000.0)
        self.assertEqual(view["shown"][1]["interval_since_previous_s"], 600.0)
        self.assertEqual(view["rule"]["short_interval_s"], C.SHORT_INTERVAL_S)

    def test_full_history_is_newest_first_and_capped(self) -> None:
        events = C.build_events([compacted(f"c{i}", BASE + i * 3600) for i in range(3)])
        with mock.patch.object(C, "VIEW_CAP", 2):
            view = C.full_view(events)
        self.assertEqual(view["count"], 3)
        self.assertTrue(view["truncated"])
        self.assertEqual([e["entry_id"] for e in view["events"]], ["c2", "c1"])

    def test_roster_fields_are_declared_and_session_free(self) -> None:
        self.assertIn("K-1", render.FIELD_IDS)
        self.assertIn("K-2", render.FIELD_IDS)
        self.assertTrue({"K-1", "K-2"} <= set(render.SESSION_FREE_FIELDS))


class BackfillTests(TempCase):
    def _session_file(self) -> str:
        lines = [
            {"type": "session", "version": 3, "id": SESSION, "timestamp": iso(BASE), "cwd": "/work/beta"},
            {"type": "message", "id": "m1", "parentId": None, "timestamp": iso(BASE + 10),
             "message": {"role": "assistant", "provider": "codex-lb", "model": "gpt-6.1-terra",
                         "usage": {"input": 150000, "output": 2000, "cacheRead": 48000, "cacheWrite": 0,
                                   "totalTokens": 200000}, "content": "x"}},
            {"type": "compaction", "id": "c1", "parentId": "m1", "timestamp": iso(BASE + 20),
             "summary": "SECRET SUMMARY TEXT", "firstKeptEntryId": "m1", "tokensBefore": 268000,
             "fromHook": True},
            {"type": "message", "id": "m2", "parentId": "c1", "timestamp": iso(BASE + 30),
             "message": {"role": "assistant", "provider": "codex-lb", "model": "gpt-6.1-terra",
                         "usage": {"input": 70000, "output": 900, "cacheRead": 9000, "cacheWrite": 0,
                                   "totalTokens": 79900}, "content": "y"}},
        ]
        path = os.path.join(self.tmp, "session.jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            for line in lines:
                fh.write(json.dumps(line, separators=(",", ":")) + "\n")
        return path

    def test_backfill_matches_the_entry_and_keeps_summary_text_out(self) -> None:
        models = os.path.join(self.tmp, "models.json")
        with open(models, "w", encoding="utf-8") as fh:
            json.dump({"providers": {"codex-lb": {"models": [{"id": "gpt-6.1-terra", "contextWindow": WINDOW}]}}}, fh)
        out = C.backfill_session(self._session_file(), self.store, lane="beta-worker", models_path=models)
        self.assertEqual((out["compacted"], out["retained"]), (1, 1))
        with open(os.path.join(self.store, SESSION + ".backfill.jsonl"), encoding="utf-8") as fh:
            self.assertNotIn("SECRET SUMMARY", fh.read())
        (ev,) = C.build_events(C.read_records(self.store))
        self.assertEqual((ev.source, ev.reason, ev.lane), ("session-log", "unknown", "beta-worker"))
        self.assertEqual((ev.tokens_before, ev.window, ev.tokens_after), (268000, WINDOW, 79900))
        self.assertAlmostEqual(ev.utilization_pct, 100 * 268000 / WINDOW, places=9)
        self.assertEqual(ev.ts_iso, iso(BASE + 20))

    def test_a_later_live_record_takes_over_the_backfilled_entry(self) -> None:
        models = os.path.join(self.tmp, "models.json")
        with open(models, "w", encoding="utf-8") as fh:
            json.dump({"providers": {}}, fh)
        C.backfill_session(self._session_file(), self.store, lane="beta-worker", models_path=models)
        write_lines(os.path.join(self.store, SESSION + ".jsonl"), [compacted("c1", BASE + 20, reason="manual")])
        (ev,) = C.build_events(C.read_records(self.store))
        self.assertEqual((ev.reason, ev.source), ("manual", "live"))
        self.assertEqual(ev.tokens_after, 79900)


class RetentionAndCliTests(TempCase):
    def test_prune_removes_whole_sessions_older_than_the_window(self) -> None:
        now = BASE + 200 * 86400
        write_lines(os.path.join(self.store, OLD + ".jsonl"), [compacted("o1", BASE, sid=OLD)])
        write_lines(os.path.join(self.store, SESSION + ".jsonl"), [compacted("n1", now - 3600)])
        dry = C.prune_store(self.store, now=now, days=90, dry_run=True)
        self.assertEqual([r["session_id"] for r in dry["removed"]], [OLD])
        self.assertTrue(os.path.exists(os.path.join(self.store, OLD + ".jsonl")))
        real = C.prune_store(self.store, now=now, days=90)
        self.assertEqual([r["session_id"] for r in real["removed"]], [OLD])
        self.assertFalse(os.path.exists(os.path.join(self.store, OLD + ".jsonl")))
        self.assertTrue(os.path.exists(os.path.join(self.store, SESSION + ".jsonl")))

    def test_cli_lists_one_lane_as_json_and_rejects_backfill_without_a_path(self) -> None:
        state = os.path.join(self.tmp, "behold")
        write_lines(os.path.join(self.store, SESSION + ".jsonl"),
                    [compacted("c1", BASE), compacted("c2", BASE + 60, lane="other", pane="w9:p1")])
        out = io.StringIO()
        args = Namespace(action="list", paths=[], state_dir=state, lane="beta-worker", session=None,
                         limit=10, days=90, dry_run=False)
        self.assertEqual(C.run_cli(args, out=out, now=BASE + 3600), C.EXIT_OK)
        doc = json.loads(out.getvalue())
        self.assertEqual((doc["count"], doc["events"][0]["entry_id"]), (1, "c1"))
        usage = Namespace(action="backfill", paths=[], state_dir=state, lane=None, session=None,
                          limit=10, days=90, dry_run=False)
        self.assertEqual(C.run_cli(usage, out=io.StringIO()), C.EXIT_USAGE)


class RosterIntegrationTests(unittest.TestCase):
    """The roster carries K-1 and K-2 from the store. Runs on a copy of the fixture tree."""

    @classmethod
    def setUpClass(cls) -> None:
        require_fixtures()
        cls.tmp = tempfile.mkdtemp(prefix="zetyy-roster-")
        cls.root = os.path.join(cls.tmp, "root")
        shutil.copytree(FIXTURE_ROOT, cls.root)
        as_of = dt.datetime.fromisoformat(AS_OF.replace("Z", "+00:00")).timestamp()
        base = as_of - 5 * 3600
        sid = "01fa0000-0000-7000-8000-00000000beef"

        def compacted_rec(entry: str, at: float, before: int, reason: str) -> dict:
            return {"v": 1, "kind": "compacted", "source": "live", "session_id": sid, "entry_id": entry,
                    "ts": iso(at), "lane": "beta-worker", "pane": "w1B:p1", "reason": reason,
                    "tokens_before": before, "window": WINDOW, "model": "codex-lb/gpt-6.1-terra",
                    "from_hook": True,
                    "summarizer": {"model": "codex-lb/gpt-6.3-astra", "thinking": "medium", "source": "configured"}}

        # One lane compacting three times in a row, with almost no regrowth between folds.
        write_lines(os.path.join(cls.root, "behold", "compactions", sid + ".jsonl"), [
            compacted_rec("t1", base, 268_000, "threshold"), retained("t1", 150_000, sid=sid),
            compacted_rec("t2", base + 120, 160_000, "threshold"), retained("t2", 155_000, sid=sid),
            compacted_rec("t3", base + 840, 162_000, "manual"), retained("t3", 158_000, sid=sid),
        ])

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_k1_reports_the_newest_two_and_flags_the_thrash(self) -> None:
        value = lane_by_key(roster_json(root=self.root), "w1B:p1")["fields"]["K-1"]
        self.assertEqual(value["state"], "present")
        summary = value["value"]
        self.assertEqual(summary["count"], 3)
        self.assertEqual([e["entry_id"] for e in summary["shown"]], ["t3", "t2"])
        self.assertEqual(summary["shown"][0]["interval_since_previous_s"], 720.0)
        self.assertTrue(summary["shown"][0]["back_to_back"])
        self.assertTrue(summary["back_to_back"])
        self.assertTrue(summary["thrash"])

    def test_a_lane_without_records_is_absent_not_zero(self) -> None:
        k1 = lane_by_key(roster_json(root=self.root), "w1A:p1")["fields"]["K-1"]
        self.assertEqual(k1["state"], "absent")
        self.assertIsNone(k1["value"])

    def test_without_a_validated_session_an_unmatched_lane_is_unknown_not_absent(self) -> None:
        k1 = lane_by_key(roster_json("--fields", "key,K-1", root=self.root), "w1A:p1")["fields"]["K-1"]
        self.assertEqual(k1["state"], "unknown")
        self.assertIn("P-4", k1["reason"])

    def test_k2_is_opt_in_and_full_when_named(self) -> None:
        default = lane_by_key(roster_json(root=self.root), "w1B:p1")["fields"]["K-2"]
        self.assertEqual(default["state"], "absent")
        self.assertIn("opt-in", default["reason"])
        full = roster_json("--fields", "key,K-2", root=self.root)
        k2 = lane_by_key(full, "w1B:p1")["fields"]["K-2"]
        self.assertEqual(k2["state"], "present")
        self.assertEqual([e["entry_id"] for e in k2["value"]["events"]], ["t3", "t2", "t1"])


def lane_by_key(doc: dict, key: str) -> dict:
    return next(lane for lane in doc["lanes"] if lane["key"] == key)


if __name__ == "__main__":
    unittest.main()
