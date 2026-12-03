"""jj workspaces and git worktrees are different shapes; both must be reported as themselves.

The fleet now creates jj workspaces (`jw add`), which herdr surfaces as root workspaces.
They publish ``jj_bookmark``/``jj_change``/``jj_status`` metadata and — when not colocated —
no ``worktree`` record at all. A plain git worktree in a colocated repo publishes no jj
tokens and is invisible to jj, so the two shapes must not be conflated in either direction.

These tests pin three things: the workspace inventory describes each shape from the
snapshot's own records, the lane repo fields do not call a jj workspace a missing git
worktree, and a git worktree still reads exactly as it did.
"""

from __future__ import annotations

import json
import sys
import unittest

from tests.helpers import (AS_OF, ROOT, field, lanes, require_fixtures, roster,
                           roster_json)

sys.path.insert(0, ROOT)

from behold import cache as cache_mod  # noqa: E402
from behold import guard, util  # noqa: E402
from behold.sources import repo  # noqa: E402
from tests.test_cache import _map_for  # noqa: E402


class TestWorkspaceInventory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        require_fixtures()
        cls.doc = roster_json()
        cls.block = cls.doc["workspaces"]
        cls.by = {entry["key"]: entry for entry in cls.block["entries"]}

    def test_counts_account_for_every_workspace_and_a_held_one_contributes_nothing(self):
        self.assertEqual(self.block["emitted"], len(self.block["entries"]))
        self.assertEqual(self.block["total"],
                         self.block["emitted"] + self.block["held"] + self.block["skipped"])
        self.assertGreaterEqual(self.block["held"], 1)
        # w2 is held: no entry, and no trace of its label or a path in the block.
        self.assertNotIn("w2", self.by)
        blob = json.dumps(self.block)
        self.assertNotIn("held-workspace", blob)
        for held in self.doc["behold"]["privacy"]["rules"]["held_workspaces"]:
            self.assertNotIn(f'"{held}"', blob)

    def test_a_jj_workspace_is_described_by_its_own_tokens(self):
        shape = self.by["w1G"]["fields"]["W-2"]
        self.assertEqual(shape["state"], "present")
        self.assertEqual(shape["value"]["kind"], "jj_workspace")
        self.assertIsNone(shape["value"]["git"])
        self.assertEqual(shape["value"]["jj"]["jj_bookmark"], "master:: @n")
        self.assertEqual(shape["value"]["jj"]["jj_change"], "@nuvwxyzabc")
        self.assertEqual(shape["value"]["jj"]["jj_status"], "*1")

    def test_a_colocated_workspace_keeps_both_identities_not_a_silent_pick(self):
        shape = self.by["w1I"]["fields"]["W-2"]
        self.assertEqual(shape["value"]["kind"], "jj_colocated")
        self.assertIsNotNone(shape["value"]["jj"])
        self.assertIsNotNone(shape["value"]["git"])
        self.assertIn("different objects", shape["note"])

    def test_a_linked_git_worktree_is_not_called_a_jj_workspace(self):
        shape = self.by["w1J"]["fields"]["W-2"]
        self.assertEqual(shape["value"]["kind"], "git_worktree")
        self.assertIsNone(shape["value"]["jj"])
        self.assertTrue(shape["value"]["git"]["is_linked_worktree"])
        self.assertIn("not a jj workspace", shape["note"])

    def test_an_agentless_jj_workspace_is_visible_and_not_called_idle(self):
        entry = self.by["w1K"]
        coverage = entry["fields"]["W-3"]["value"]
        self.assertEqual(coverage["agent_panes"], 0)
        self.assertEqual(coverage["emitted_lanes"], 0)
        self.assertIn("no agent pane", entry["fields"]["W-3"]["note"])
        status = entry["fields"]["W-4"]
        self.assertEqual(status["value"], "unknown")
        self.assertIn("not a liveness claim", status["note"])
        # a workspace with no agent has no lane, which is *why* the lane roster is silent
        self.assertNotIn("w1K:p1", lanes(self.doc))

    def test_a_workspace_with_no_published_vcs_identity_is_absent_not_guessed(self):
        shape = self.by["w1H"]["fields"]["W-2"]
        self.assertEqual(shape["state"], "absent")
        self.assertIn("neither", shape["reason"])

    def test_a_non_linked_checkout_is_a_git_checkout(self):
        shape = self.by["w1A"]["fields"]["W-2"]
        self.assertEqual(shape["value"]["kind"], "git_checkout")


class TestLaneRepoFields(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        require_fixtures()
        cls.by = lanes(roster_json())

    def test_a_jj_lane_reports_the_published_change_and_status(self):
        r5 = field(self.by["w1G:p1"], "R-5")
        self.assertEqual(r5["state"], "present")
        self.assertTrue(r5["value"]["jj_workspace"])
        self.assertEqual(r5["value"]["jj_bookmark"], "master:: @n")
        self.assertEqual(r5["value"]["jj_change"], "@nuvwxyzabc")
        self.assertEqual(r5["value"]["jj_status"], "*1")
        self.assertIn("snapshot tokens", r5["value"]["workspace_source"])
        self.assertIn("no jj process is run", r5["note"])

    def test_a_jj_lane_does_not_report_a_missing_git_worktree(self):
        r2 = field(self.by["w1G:p1"], "R-2")
        self.assertEqual(r2["state"], "absent")
        self.assertIn("jj workspace", r2["reason"])
        self.assertNotIn("no git adapter", r2["reason"])

    def test_a_git_worktree_lane_reads_exactly_as_before(self):
        r2 = field(self.by["w1A:p1"], "R-2")
        self.assertEqual(r2["state"], "unknown")
        self.assertEqual(r2["reason"], "repo-adapter-not-isolated")
        self.assertIn("alpha", r2["note"])
        self.assertIn("git rev-parse cross-check", r2["note"])
        r5 = field(self.by["w1A:p1"], "R-5")
        self.assertEqual(r5["state"], "absent")
        self.assertIsNone(r5["value"])


class TestWorkspaceShapeUnit(unittest.TestCase):
    def test_tokens_alone_make_a_jj_workspace(self):
        shape = repo.workspace_shape({"tokens": {"jj_change": "@x"}})
        self.assertEqual(shape.kind, repo.JJ_WORKSPACE)
        self.assertTrue(shape.has_jj)

    def test_a_worktree_alone_stays_git(self):
        shape = repo.workspace_shape(
            {"worktree": {"repo_name": "r", "is_linked_worktree": True}})
        self.assertEqual(shape.kind, repo.GIT_WORKTREE)
        self.assertFalse(shape.has_jj)

    def test_both_records_mean_colocated(self):
        shape = repo.workspace_shape(
            {"tokens": {"jj_bookmark": "b"}, "worktree": {"repo_name": "r"}})
        self.assertEqual(shape.kind, repo.JJ_COLOCATED)

    def test_an_expired_token_is_named_and_dropped_from_the_live_values(self):
        values, expired = repo.token_values(
            {"jj_change": {"value": "@x", "expires_at": "2026-01-01T00:00:00Z"}},
            as_of_epoch=util.parse_iso(AS_OF))
        self.assertEqual(values, {"jj_change": "@x"})
        self.assertEqual(expired, ["jj_change"])

    def test_unknown_token_keys_are_not_reported_as_jj_state(self):
        shape = repo.workspace_shape(
            {"tokens": {"summary": "free text", "jj_status": "2 changes"}})
        self.assertEqual(shape.jj, {"jj_status": "2 changes"})


class TestCacheKeepsJjTokens(unittest.TestCase):
    def test_jj_change_and_status_survive_sanitizing(self):
        document = {
            "protocol": 22,
            "workspaces": [{
                "workspace_id": "w1A",
                "tokens": {"jj_bookmark": "b", "jj_change": "@c", "jj_status": "*1",
                           "summary": "not a jj token"},
            }],
        }
        clean = cache_mod.sanitize_topology(document, policy=guard.Policy(),
                                            admission=_map_for(document))
        self.assertEqual(clean["workspaces"][0]["tokens"],
                         {"jj_bookmark": "b", "jj_change": "@c", "jj_status": "*1"})


class TestMarkdown(unittest.TestCase):
    def test_the_workspace_section_renders_each_shape(self):
        require_fixtures()
        code, out, err = roster("--markdown")
        self.assertEqual(code, 0, err[:400])
        self.assertIn("## workspaces", out)
        self.assertIn("jj_workspace", out)
        self.assertIn("git_worktree", out)
        self.assertNotIn("held-workspace", out)


if __name__ == "__main__":
    unittest.main()