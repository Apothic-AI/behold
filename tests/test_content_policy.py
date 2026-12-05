"""The held set is derived from the transport's own policy, not kept beside it.

swarm-emdo inverted the source of truth. herdr owns a content policy, refuses terminal
text at its own content doors, and publishes the lists it enforces in
``herdr api snapshot`` under ``content_policy``. A Behold run derives its held set from
that publication, so the record layer and the transport cannot disagree.

That inversion has a direction that matters more than the happy path: a **published empty
policy unholds** what this component's constant held. Without that, "herdr no longer
withholds w2" would be unobservable here, and the constant would quietly remain the real
policy behind a document claiming otherwise. The tests below assert both directions, the
legacy fallback for a herdr too old to publish anything, and the fail-closed stop when
herdr says its own policy is unreadable.

Everything here is synthetic: a topology document written into a throwaway fixture tree.
Nothing reads a live, private or held pane.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

from tests.helpers import AS_OF, ROOT

sys.path.insert(0, ROOT)

from behold import cli, guard  # noqa: E402

HELD_BY_LEGACY = "w2"
ADMITTED_WORKSPACE = "w1A"
ADMITTED_PANE = "w1A:p1"


def topology(content_policy: dict | None = None) -> dict:
    """A two-workspace topology: one ordinary lane, and the workspace the legacy
    constant holds. `content_policy` is the block herdr would publish."""
    document: dict = {
        "protocol": 22,
        "workspaces": [
            {"workspace_id": ADMITTED_WORKSPACE, "label": "alpha", "number": 1,
             "tab_count": 1, "pane_count": 1},
            {"workspace_id": HELD_BY_LEGACY, "label": "reserved", "number": 2,
             "tab_count": 1, "pane_count": 1},
        ],
        "tabs": [
            {"tab_id": "w1A:t1", "workspace_id": ADMITTED_WORKSPACE, "label": "alpha-tab"},
            {"tab_id": "w2:t1", "workspace_id": HELD_BY_LEGACY, "label": "reserved-tab"},
        ],
        "panes": [
            {"pane_id": ADMITTED_PANE, "workspace_id": ADMITTED_WORKSPACE,
             "tab_id": "w1A:t1", "label": "alpha-pane"},
            {"pane_id": "w2:p1", "workspace_id": HELD_BY_LEGACY, "tab_id": "w2:t1",
             "label": "reserved-pane"},
        ],
        "agents": [
            {"pane_id": ADMITTED_PANE, "workspace_id": ADMITTED_WORKSPACE,
             "tab_id": "w1A:t1", "agent": "pi", "cwd": "/tmp/alpha", "name": "alpha"},
            {"pane_id": "w2:p1", "workspace_id": HELD_BY_LEGACY, "tab_id": "w2:t1",
             "agent": "pi", "cwd": "/tmp/reserved", "name": "reserved"},
        ],
    }
    if content_policy is not None:
        document["content_policy"] = content_policy
    return document


def published(*, workspaces: list[str], tabs: list[str] = (), panes: list[str] = (),
              source: str = "file:/home/x/.config/herdr/content-policy.json",
              load_error: str | None = None) -> dict:
    block: dict = {
        "withheld_workspaces": list(workspaces),
        "withheld_tabs": list(tabs),
        "withheld_panes": list(panes),
        "source": source,
    }
    if load_error is not None:
        block["load_error"] = load_error
    return block


class TestThePublishedPolicyIsTheSourceOfTruth(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self._tmp.name, "root")
        os.makedirs(os.path.join(self.root, "herdr"), exist_ok=True)
        self.addCleanup(self._tmp.cleanup)

    def run_roster(self, document: dict, extra: list[str] | None = None
                   ) -> tuple[int, dict | None, str, str]:
        """Run the roster over a synthetic topology; return (code, document, out, err)."""
        with open(os.path.join(self.root, "herdr", "snapshot.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(document, fh)
        argv = ["roster", "--root", self.root, "--as-of", AS_OF, "--cache", "off"]
        argv.extend(extra or [])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        parsed = json.loads(out.getvalue()) if code == 0 and out.getvalue().strip() else None
        return code, parsed, out.getvalue(), err.getvalue()

    def lane(self, document: dict, pane_id: str) -> dict:
        lanes = {lane["key"]: lane for lane in document["lanes"]}
        self.assertIn(pane_id, lanes)
        return lanes[pane_id]

    def test_a_published_policy_unholds_what_the_legacy_constant_held(self) -> None:
        """The inversion itself: herdr says nothing is held, so nothing is held.

        This is the assertion that would have caught a half-migration. If the constant
        were still a floor, the document would claim `used: herdr` while holding w2, and
        the two layers would disagree in the direction nobody would ever notice.
        """
        document = topology(published(workspaces=[]))
        code, doc, out, err = self.run_roster(document)
        self.assertEqual(code, 0, err or out)
        assert doc is not None
        source = doc["behold"]["privacy"]["policy_source"]
        self.assertEqual(source["used"], "herdr")
        self.assertEqual(source["herdr"], published(workspaces=[])["source"])
        self.assertEqual(doc["behold"]["privacy"]["rules"]["held_workspaces"], [])
        # the lane the legacy constant held is now an ordinary, readable lane
        held_lane = self.lane(doc, "w2:p1")
        self.assertTrue(any(field["state"] != "held" for field in held_lane["fields"].values()),
                        "w2 is still held although herdr published no holds")

    def test_a_published_hold_is_enforced_by_the_record_layer_too(self) -> None:
        """A hold this component never knew about is honoured, because herdr named it."""
        document = topology(published(workspaces=[ADMITTED_WORKSPACE]))
        code, doc, out, err = self.run_roster(document)
        self.assertEqual(code, 0, err or out)
        assert doc is not None
        self.assertEqual(doc["behold"]["privacy"]["rules"]["held_workspaces"],
                         [ADMITTED_WORKSPACE])
        admitted_after = self.lane(doc, ADMITTED_PANE)
        self.assertTrue(all(f["state"] == "held" for f in admitted_after["fields"].values()))
        # and the workspace the legacy constant used to hold is readable now
        self.assertTrue(any(f["state"] != "held" for f in self.lane(doc, "w2:p1")["fields"].values()))

    def test_a_herdr_that_publishes_no_policy_leaves_the_legacy_floor_and_says_so(self) -> None:
        code, doc, out, err = self.run_roster(topology())
        self.assertEqual(code, 0, err or out)
        assert doc is not None
        source = doc["behold"]["privacy"]["policy_source"]
        self.assertEqual(source["used"], "legacy-constant")
        self.assertIsNone(source["herdr"])
        self.assertEqual(doc["behold"]["privacy"]["rules"]["held_workspaces"], [HELD_BY_LEGACY])
        held_lane = self.lane(doc, "w2:p1")
        self.assertTrue(all(f["state"] == "held" for f in held_lane["fields"].values()))

    def test_an_unconfigured_transport_policy_keeps_this_components_floor(self) -> None:
        """herdr has the concept but no policy on this machine.

        Not "the operator released everything": public workspace ids restart at w1 per
        install, so herdr publishes no compiled-in list, and what `w2` names here is a
        decision about this machine. The document says the floor was used and names the
        path herdr reported, so a reader can see both facts.
        """
        block = published(workspaces=[], source="missing:/home/x/.config/herdr/content-policy.json")
        code, doc, out, err = self.run_roster(topology(block))
        self.assertEqual(code, 0, err or out)
        assert doc is not None
        source = doc["behold"]["privacy"]["policy_source"]
        self.assertEqual(source["used"], "legacy-constant")
        self.assertEqual(source["herdr"],
                         "missing:/home/x/.config/herdr/content-policy.json")
        self.assertEqual(doc["behold"]["privacy"]["rules"]["held_workspaces"], [HELD_BY_LEGACY])

    def test_an_explicit_deny_flag_survives_the_published_policy(self) -> None:
        """A command-line hold is the operator tightening the run; herdr cannot undo it."""
        document = topology(published(workspaces=[]))
        code, doc, out, err = self.run_roster(document, extra=["--deny-workspace", ADMITTED_WORKSPACE])
        self.assertEqual(code, 0, err or out)
        assert doc is not None
        self.assertEqual(doc["behold"]["privacy"]["rules"]["held_workspaces"],
                         [ADMITTED_WORKSPACE])
        self.assertEqual(doc["behold"]["privacy"]["policy_source"]["cli_overrides"]["workspaces"],
                         [ADMITTED_WORKSPACE])

    def test_an_unreadable_transport_policy_stops_the_run(self) -> None:
        """herdr refusing every read is not a fact to publish around: exit 3, loudly."""
        document = topology(published(workspaces=[], load_error="herdr says: parse error at line 1"))
        code, doc, out, err = self.run_roster(document)
        self.assertEqual(code, 3, f"expected a source error, got {code}: {err} {out[:400]}")
        self.assertIsNone(doc)
        self.assertIn("herdr-content-policy", err)
        self.assertIn("cannot be read", err)

    def test_a_malformed_published_list_is_refused_not_partially_used(self) -> None:
        document = topology({"withheld_workspaces": "w2", "withheld_tabs": [],
                             "withheld_panes": [], "source": "file:/home/x/policy.json"})
        code, doc, out, err = self.run_roster(document)
        self.assertEqual(code, 3, f"expected a source error, got {code}: {err}")
        self.assertIn("withheld_workspaces is not a list", err)


class TestThePolicyObject(unittest.TestCase):
    """The unit-level shape of the adoption, independent of a roster run."""

    def test_adoption_replaces_rather_than_unions(self) -> None:
        policy = guard.Policy()
        self.assertEqual(policy.held_source, guard.POLICY_SOURCE_LEGACY)
        policy.adopt_content_policy(published(workspaces=[], tabs=["wE:t19"]))
        self.assertEqual(policy.held_source, guard.POLICY_SOURCE_HERDR)
        self.assertEqual(policy.denied_workspaces, frozenset())
        self.assertEqual(policy.denied_tabs, frozenset({"wE:t19"}))

    def test_adoption_is_idempotent_and_keeps_cli_overrides(self) -> None:
        policy = guard.Policy(extra_workspaces=frozenset({"w1K"}))
        block = published(workspaces=["w2"])
        policy.adopt_content_policy(block)
        policy.adopt_content_policy(block)
        self.assertEqual(policy.denied_workspaces, frozenset({"w1K", "w2"}))

    def test_adoption_after_the_legacy_floor_does_not_leave_the_floor_behind(self) -> None:
        policy = guard.Policy()
        policy.adopt_content_policy(None)
        self.assertEqual(policy.denied_workspaces, guard.DENIED_WORKSPACES)

    def test_the_receipt_publishes_the_source_with_the_sets(self) -> None:
        policy = guard.Policy()
        receipt = policy.receipt()
        self.assertEqual(receipt["policy_source"]["used"], guard.POLICY_SOURCE_LEGACY)
        self.assertEqual(receipt["policy_source"]["herdr"], None)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
