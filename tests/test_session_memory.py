"""Bounded-memory roster session loading (swarm-xvaqz, MEMCAP-20261212).

The roster used to parse every lane session by reading the whole file into
memory (util.read_jsonl: bytes, then text, then a line list, then every raw
dict), then retain every lane SessionView in Context.session_cache for the
whole run. Measured on vici 2026-12-12: a live roster peaked above 1 GiB PSS
(operator measured 2.25 GB), the fleet session files totalled about 990 MiB
and the largest single file was 657 MiB. These tests pin the two bounds that
replace it: a streaming parse that never holds the raw file, and an
LRU-bounded per-run session cache. Derived field values are unchanged.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from tests.helpers import ROOT

sys.path.insert(0, ROOT)

from behold import guard, lane as lane_mod, session, util  # noqa: E402

HEADER = {"type": "session", "version": 3, "id": "11111111-1111-4111-8111-111111111111",
          "timestamp": "2026-11-11T02:00:00Z", "cwd": "/tmp/project"}


def _write(tmp: str, lines: list, name: str, *, trailing: bool = False) -> str:
    path = os.path.join(tmp, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines))
        if trailing:
            fh.write("\n")
    return path


def _msg(eid: str, parent, role: str = "assistant", text: str = "hello") -> dict:
    return {"type": "message", "id": eid, "parentId": parent,
            "timestamp": "2026-11-11T02:01:00Z",
            "message": {"role": role, "content": [{"type": "text", "text": text}],
                        "timestamp": 1793000000000}}


def _session(tmp: str, name: str, count: int, *, text: str = "hello") -> str:
    lines = [HEADER]
    parent = None
    for i in range(count):
        lines.append(_msg(f"e{i}", parent, text=text))
        parent = f"e{i}"
    return _write(tmp, lines, name)


class StreamingLoadTests(unittest.TestCase):
    """session.load streams: the whole-file reader is not on the roster path."""

    def test_load_never_calls_whole_file_reader(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _session(tmp, "s.jsonl", 3)
            with mock.patch.object(util, "read_jsonl",
                                   side_effect=AssertionError("whole-file read on roster path")):
                view = session.load(path, guard.Policy())
            self.assertEqual([e.id for e in view.chain], ["e0", "e1", "e2"])
            self.assertEqual(view.chain_state, session.CHAIN_OK)

    def test_streaming_preserves_counts_and_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, [HEADER, _msg("a", None, role="user"), "not json",
                                _msg("b", "a"), _msg("c", "b", role="user")], "s.jsonl")
            view = session.load(path, guard.Policy())
            self.assertEqual([e.id for e in view.entries], ["a", "b", "c"])
            self.assertEqual(view.malformed, 1)
            self.assertEqual(view.duplicate_ids, 0)
            self.assertFalse(view.partial_tail)
            self.assertEqual(view.lines, 5)
            self.assertEqual(view.bytes_read, os.path.getsize(path))
            self.assertEqual(view.leaf_id, "c")

    def test_partial_final_line_is_dropped_not_malformed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, [HEADER, _msg("a", None, role="user"),
                                "{\"type\":\"message\",\"id\":\"z\""], "s.jsonl")
            view = session.load(path, guard.Policy())
            self.assertTrue(view.partial_tail)
            self.assertEqual(view.malformed, 0)
            self.assertEqual([e.id for e in view.entries], ["a"])
            self.assertEqual(view.leaf_id, "a")
            self.assertIn("partial_final_line_ignored", view.diagnostics)

    def test_duplicate_ids_are_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, [HEADER, _msg("dup", None), _msg("dup", None),
                                _msg("b", "dup")], "s.jsonl")
            view = session.load(path, guard.Policy())
            self.assertEqual(view.duplicate_ids, 1)
            self.assertEqual(len(view.entries), 3)

    def test_compact_view_does_not_retain_message_text(self):
        sentinel = "SENTINEL_BIG_TEXT" * 64
        with tempfile.TemporaryDirectory() as tmp:
            path = _session(tmp, "s.jsonl", 4, text=sentinel)
            view = session.load(path, guard.Policy())
            self.assertTrue(all(e.has_text for e in view.entries))
            rendered = json.dumps([vars(e) for e in view.entries], default=str)
            self.assertNotIn(sentinel, rendered)

    def test_read_jsonl_compat_api_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _session(tmp, "s.jsonl", 2)
            result = util.read_jsonl(path, guard.Policy(), "session")
            self.assertEqual(len(result.entries), 3)
            self.assertEqual(result.bytes_read, os.path.getsize(path))
            self.assertEqual(result.lines, 3)


class SessionCacheBoundTests(unittest.TestCase):
    """The per-run session cache is bounded: files and retained entries."""

    def _context(self, *, max_files: int, max_entries: int) -> lane_mod.Context:
        return lane_mod.Context(
            paths=None, policy=guard.Policy(), snapshot=None,
            as_of=0.0, as_of_iso="", pil=None,
            session_cache_max_files=max_files,
            session_cache_max_entries=max_entries)

    def test_cache_evicts_least_recently_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [_session(tmp, f"s{i}.jsonl", 2) for i in range(4)]
            ctx = self._context(max_files=2, max_entries=1000000)
            for path in paths[:3]:
                ctx.load_session(path, guard.Policy())
            self.assertEqual(set(ctx.session_cache),
                             {util.realpath(paths[1]), util.realpath(paths[2])})
            self.assertEqual(ctx.session_reads["evicted"], 1)
            self.assertEqual(ctx.session_reads["parsed"], 3)
            ctx.load_session(paths[1], guard.Policy())
            self.assertEqual(ctx.session_reads["deduped"], 1)
            self.assertEqual(ctx.session_reads["parsed"], 3)
            ctx.load_session(paths[3], guard.Policy())
            self.assertEqual(set(ctx.session_cache),
                             {util.realpath(paths[1]), util.realpath(paths[3])})
            self.assertEqual(ctx.session_reads["evicted"], 2)

    def test_oversized_view_is_returned_not_retained(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _session(tmp, "big.jsonl", 3)
            ctx = self._context(max_files=8, max_entries=2)
            view = ctx.load_session(path, guard.Policy())
            self.assertEqual(len(view.entries), 3)
            self.assertEqual(len(ctx.session_cache), 0)
            self.assertEqual(ctx.session_reads["retained_entries"], 0)

    def test_default_bounds_are_named_constants(self):
        self.assertEqual(lane_mod.SESSION_CACHE_MAX_FILES, 8)
        self.assertEqual(lane_mod.SESSION_CACHE_MAX_ENTRIES, 250000)


if __name__ == "__main__":
    unittest.main()
