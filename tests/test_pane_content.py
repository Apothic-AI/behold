"""The pane-content hash: the contract other checkers depend on (swarm-5iz6).

Three properties, tested as contracts rather than as implementation details:

* **stability** — identical visible content hashes identically, whatever the moment, the
  pane id or the process. A hash that moves when nothing moved would make every delta
  filter report phantom activity forever, so this is the property the whole feature is
  for;
* **sensitivity** — one visible character of real output changes it;
* **unreadable is its own value** — no hash, a typed reason, and never the hash of the
  empty string that a reader could mistake for "nothing changed".

The volatile-content case is pinned as a design decision, not a happy accident: a ticking
clock, a spinner frame and a token counter are *visible content*, so they are preserved
and they move the hash. See :mod:`behold.pane_content` for why normalising them was
rejected.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest

from tests.helpers import FIXTURE_ROOT, ROOT, require_fixtures, roster_json
from tests.test_liveness import LaneFixture

sys.path.insert(0, ROOT)

from behold import field as F  # noqa: E402
from behold import guard, identity, lane as lane_mod, liveness, pane_content  # noqa: E402
from behold.sources import Paths, herdr  # noqa: E402

TAIL = (
    "● Done(2 tool calls · 1 thought)\n"
    "\n"
    " The bead's premise was refuted with measurement. Merging.\n"
    "\n"
    "╭──────────────────────────╮\n"
    "│ Fleet check (Muse, 16:00) │\n"
    "╰──────────────────────────╯\n"
    "↑1834M ↓12M R2594M CH32.9% mode:leader rooms: yellowstone-leader\n"
)


def _reader(text: str, *, code: int = 0, stderr: str = ""):
    """An injected runner: records the argv it was given, returns fixed content."""
    seen: list[tuple[str, ...]] = []

    def runner(argv, timeout_s):
        seen.append(tuple(argv))
        return code, text, stderr

    return runner, seen


class HashContract(unittest.TestCase):
    def test_identical_content_hashes_identically(self) -> None:
        self.assertEqual(pane_content.content_hash(TAIL), pane_content.content_hash(TAIL))

    def test_one_visible_character_changes_the_hash(self) -> None:
        near = TAIL.replace("refuted", "refutek")
        self.assertNotEqual(pane_content.content_hash(TAIL),
                            pane_content.content_hash(near))

    def test_a_single_trailing_character_of_real_text_changes_the_hash(self) -> None:
        self.assertNotEqual(pane_content.content_hash(TAIL),
                            pane_content.content_hash(TAIL + "!"))

    def test_the_value_states_its_algorithm(self) -> None:
        digest = pane_content.content_hash(TAIL)
        self.assertTrue(digest.startswith("sha256:"))
        self.assertEqual(len(digest), len("sha256:") + 64)
        self.assertEqual(digest, digest.lower())

    def test_invisible_chrome_does_not_churn_it(self) -> None:
        """Line endings, line padding and terminal escapes are not visible content."""
        variants = [
            TAIL.replace("\n", "\r\n"),
            "\n".join(line + "   \t" for line in TAIL.split("\n")),
            TAIL.replace("● Done", "\x1b[1m● Done\x1b[0m"),
            TAIL + "\n\n\n",
        ]
        for variant in variants:
            self.assertEqual(pane_content.content_hash(TAIL),
                             pane_content.content_hash(variant), repr(variant[:40]))

    def test_no_timestamp_pane_or_tick_enters_the_input(self) -> None:
        """The same text read on two panes at two moments is the same value."""
        runner_a, seen_a = _reader(TAIL)
        runner_b, seen_b = _reader(TAIL)
        first = pane_content.read_visible("w1A:p1", executable="/usr/bin/herdr",
                                          runner=runner_a, clock=lambda: 1000.0)
        second = pane_content.read_visible("w17:p9", executable="/usr/bin/herdr",
                                           runner=runner_b, clock=lambda: 9999.0)
        self.assertEqual(first.digest, second.digest)
        self.assertNotEqual(first.observed_at, second.observed_at)
        self.assertIn("w1A:p1", seen_a[0])
        self.assertIn("w17:p9", seen_b[0])

    def test_the_read_is_the_exact_documented_argv(self) -> None:
        runner, seen = _reader(TAIL)
        pane_content.read_visible("w1A:p1", executable="/usr/bin/herdr", runner=runner)
        self.assertEqual(seen[0], ("/usr/bin/herdr", "agent", "read", "w1A:p1",
                                   "--source", "visible", "--format", "text"))


class VolatileContent(unittest.TestCase):
    """What the design does about a ticking tail: it keeps it, and says so."""

    def test_a_ticking_clock_is_a_visible_change_and_is_not_normalised(self) -> None:
        """
        A working lane's tail carries `(1m55s)` -> `(2m0s)` and a spinner frame. Those are
        visible changes, so the hash moves. Normalising a clock would need a content
        pattern, would equate two states a reader can distinguish, and would hide the
        very transition a delta filter exists to catch. The measured live consequence is
        in the module docstring: idle/done lanes hold their hash, working lanes move it.
        """
        before = TAIL + "▶ b1jxlzr02: run the suite (1m55s)\n" + " ⠴ Working\n"
        after = TAIL + "▶ b1jxlzr02: run the suite (2m0s)\n" + " ⠸ Working\n"
        self.assertNotEqual(pane_content.content_hash(before),
                            pane_content.content_hash(after))
        # Not normalised: the clock text is still what is hashed.
        self.assertIn("(1m55s)", pane_content.normalize_visible(before))

    def test_the_pi_repeat_badge_is_normalised_but_its_message_is_not(self) -> None:
        """The one volatile element measured on a lane that is NOT working (2026-12-04).

        Six idle/done lanes carried `✕ Mode definitions changed … again ×N` and the counter
        incremented with nothing else changing. The repeat count is chrome; the message is
        content, so a changed message must still change the hash.
        """
        before = "✕ Mode definitions changed after confirmation; preview and confirm the selection again ×207"
        after = "✕ Mode definitions changed after confirmation; preview and confirm the selection again ×208"
        self.assertEqual(pane_content.content_hash(before),
                         pane_content.content_hash(after))
        self.assertIn("×N", pane_content.normalize_visible(before))
        other = "✕ Mode definitions changed after confirmation; preview and confirm it again ×207"
        self.assertNotEqual(pane_content.content_hash(before),
                            pane_content.content_hash(other))

    def test_an_xn_inside_real_output_is_not_normalised(self) -> None:
        """The badge rule is anchored to notification lines, not to the character."""
        self.assertNotEqual(pane_content.content_hash("scaling ×2 in output\n"),
                            pane_content.content_hash("scaling ×3 in output\n"))
        # a notification glyph mid-line does not make the line a notification
        self.assertNotEqual(pane_content.content_hash("note: ✕ retried ×2\n"),
                            pane_content.content_hash("note: ✕ retried ×3\n"))

    def test_a_token_counter_move_is_a_visible_change(self) -> None:
        before = TAIL.replace("↑1834M", "↑1835M")
        self.assertNotEqual(pane_content.content_hash(TAIL),
                            pane_content.content_hash(before))


class UnreadableIsItsOwnValue(unittest.TestCase):
    def test_a_failed_read_is_the_marker_not_a_hash(self) -> None:
        runner, _ = _reader("", code=1, stderr="agent_not_found: no agent\n")
        content = pane_content.read_visible("w1A:p1", executable="/usr/bin/herdr",
                                            runner=runner)
        self.assertFalse(content.ok)
        self.assertIsNone(content.digest)
        self.assertEqual(content.marker, pane_content.UNREADABLE_MARKER)
        self.assertEqual(content.code, "herdr-exit-1")
        self.assertIn("agent_not_found", content.message or "")

    def test_the_marker_cannot_collide_with_a_real_hash(self) -> None:
        self.assertFalse(pane_content.UNREADABLE_MARKER.startswith(
            pane_content.HASH_PREFIX))
        self.assertNotIn(pane_content.UNREADABLE_MARKER, pane_content.content_hash(""))

    def test_empty_content_is_unreadable_not_the_hash_of_the_empty_string(self) -> None:
        """The whole reason the marker exists: 'nothing was read' != 'the pane was empty'."""
        for empty in ("", "   \n\t\n"):
            runner, _ = _reader(empty)
            content = pane_content.read_visible("w1A:p1", executable="/usr/bin/herdr",
                                                runner=runner)
            self.assertFalse(content.ok, repr(empty))
            self.assertEqual(content.code, "herdr-empty-content")
            self.assertIsNone(content.digest)
            self.assertNotEqual(content.marker, pane_content.content_hash(""))

    def test_a_timeout_and_a_missing_binary_are_typed(self) -> None:
        def timed_out(argv, timeout_s):
            raise subprocess.TimeoutExpired(cmd=list(argv), timeout=timeout_s)

        timed = pane_content.read_visible("w1A:p1", executable="/usr/bin/herdr",
                                          runner=timed_out, timeout_s=0.01)
        self.assertEqual(timed.code, "herdr-timeout")
        self.assertIsNone(timed.digest)

        missing = pane_content.read_visible("w1A:p1", executable=None,
                                            runner=lambda a, t: (0, TAIL, ""))
        # There is no herdr on the isolated PATH of the suite: the read is typed, not a
        # fabricated hash. (On a host with herdr this branch resolves the binary instead.)
        if missing.code == "herdr-not-found":
            self.assertIsNone(missing.digest)
        else:
            self.assertTrue(missing.ok)

    def test_a_malformed_pane_id_is_refused_before_any_spawn(self) -> None:
        seen: list[tuple[str, ...]] = []

        def runner(argv, timeout_s):  # pragma: no cover - must never run
            seen.append(tuple(argv))
            return 0, TAIL, ""

        content = pane_content.read_visible("--version", executable="/usr/bin/herdr",
                                            runner=runner)
        self.assertEqual(content.code, "invalid-pane-id")
        self.assertEqual(seen, [])
        self.assertFalse(content.spawned)

    def test_two_unreadable_ticks_are_not_evidence_of_no_change(self) -> None:
        """The state, not the value, is what a delta filter must branch on."""
        runner, _ = _reader("", code=1)
        content = pane_content.read_visible("w1A:p1", executable="/usr/bin/herdr",
                                            runner=runner)
        evidence = content.evidence()
        self.assertIsNone(evidence["paneContentHash"])
        self.assertEqual(evidence["paneContentHashState"], "unknown")
        self.assertEqual(evidence["paneContentHashMarker"], "unreadable")
        self.assertIn("herdr-exit-1", evidence["paneContentHashReason"])


class DaemonEvidence(unittest.TestCase):
    """The published snapshot's per-lane evidence (liveness.json, schemaVersion 1)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="behold-pane-hash-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = LaneFixture(self._tmp.name)

    def _content(self, text: str) -> pane_content.PaneContent:
        return pane_content.PaneContent(pane_id="wT:p1", ok=True,
                                       digest=pane_content.content_hash(text),
                                       bytes=len(text), normalized_bytes=len(text))

    def _content_provider(self, pane_id: str) -> pane_content.PaneContent:
        return self._content("same tail")

    def test_the_evidence_carries_the_hash_and_its_state(self) -> None:
        lane = self.fx.daemon(pane_content_provider=self._content_provider).tick()[
            "lanes"]["wT:p1"]
        evidence = lane["evidence"]
        self.assertEqual(evidence["paneContentHashState"], "present")
        self.assertEqual(evidence["paneContentHash"], pane_content.content_hash("same tail"))
        self.assertTrue(evidence["paneContentHash"].startswith("sha256:"))
        self.assertNotIn("paneContentHash", lane["missing"])

    def test_an_unreadable_pane_publishes_no_hash_and_names_the_reason(self) -> None:
        def provider(pane_id: str) -> pane_content.PaneContent:
            return pane_content.PaneContent(
                pane_id=pane_id, ok=False, code="herdr-exit-1",
                message="agent_not_found")

        lane = self.fx.daemon(pane_content_provider=provider).tick()["lanes"]["wT:p1"]
        evidence = lane["evidence"]
        self.assertIsNone(evidence["paneContentHash"])
        self.assertEqual(evidence["paneContentHashState"], "unknown")
        self.assertEqual(evidence["paneContentHashMarker"], "unreadable")
        self.assertIn("paneContentHash: herdr-exit-1", lane["missing"])

    def test_a_held_lane_is_never_read(self) -> None:
        read: list[str] = []

        def provider(pane_id: str) -> pane_content.PaneContent:
            read.append(pane_id)
            return self._content("held tail")

        # w2 is the held workspace of this component's compatibility floor: a snapshot
        # that publishes no content policy leaves that floor in place (swarm-emdo), so
        # this is the real denial path, not a mutated policy object.
        snapshot = self.fx.snapshot()
        for record in (snapshot.agents[0], snapshot.panes[0]):
            record.update({"pane_id": "w2:p1", "workspace_id": "w2", "tab_id": "w2:t1"})
        snapshot.workspaces[0]["workspace_id"] = "w2"
        daemon = self.fx.daemon(pane_content_provider=provider,
                                snapshot_override=lambda: snapshot)
        lane = daemon.tick()["lanes"]["w2:p1"]
        self.assertEqual(read, [], "a held lane's pane content was read")
        self.assertIsNone(lane["evidence"]["paneContentHash"])
        self.assertEqual(lane["evidence"]["paneContentHashState"], "held")
        self.assertFalse(lane["evidence"]["admitted"])

    def test_a_hash_does_not_change_the_liveness_verdict(self) -> None:
        """The hash is evidence a consumer diffs; it is not a liveness input."""
        plain = self.fx.daemon(pane_content_provider=lambda p: pane_content.PaneContent(
            pane_id=p, ok=False, code="probe", message="none")).tick()["lanes"]["wT:p1"]
        hashed = self.fx.daemon(pane_content_provider=self._content_provider).tick()[
            "lanes"]["wT:p1"]
        self.assertEqual(plain["state"], hashed["state"])

    def test_two_ticks_over_identical_content_publish_one_value(self) -> None:
        """The stability contract, through the real tick, not around it."""
        daemon = self.fx.daemon(pane_content_provider=self._content_provider)
        first = daemon.tick()["lanes"]["wT:p1"]["evidence"]["paneContentHash"]
        self.fx.advance(30.0)
        second = daemon.tick()["lanes"]["wT:p1"]["evidence"]["paneContentHash"]
        self.assertEqual(first, second)

    def test_two_ticks_over_changed_content_publish_two_values(self) -> None:
        texts = iter(["first output", "second output"])
        daemon = self.fx.daemon(
            pane_content_provider=lambda p: self._content(next(texts)))
        first = daemon.tick()["lanes"]["wT:p1"]["evidence"]["paneContentHash"]
        self.fx.advance(30.0)
        second = daemon.tick()["lanes"]["wT:p1"]["evidence"]["paneContentHash"]
        self.assertNotEqual(first, second)

    def test_a_snapshot_fed_tick_says_there_is_no_live_pane(self) -> None:
        """A fixture run has no pane behind it: the evidence says so, never a hash."""
        lane = self.fx.daemon().tick()["lanes"]["wT:p1"]
        self.assertIsNone(lane["evidence"]["paneContentHash"])
        self.assertEqual(lane["evidence"]["paneContentHashState"], "unknown")
        self.assertIn("paneContentHash: no-live-pane", lane["missing"])


class RosterField(unittest.TestCase):
    """H-7 in the roster, where checkers read it."""

    def _context(self, snapshot, provider) -> lane_mod.Context:
        policy = guard.Policy()
        paths = Paths.for_root(FIXTURE_ROOT)
        return lane_mod.Context(
            paths=paths, policy=policy, snapshot=snapshot,
            as_of=1793000000.0, as_of_iso="2026-11-11T03:00:00Z",
            pil=identity.PilAccess(paths.pil_dir, policy),
            read_sessions=False,
            pane_content=provider,
        )

    def test_h7_carries_the_hash_with_its_method(self) -> None:
        require_fixtures()
        policy = guard.Policy()
        snapshot = herdr.load(os.path.join(FIXTURE_ROOT, "herdr", "snapshot.json"), policy)
        agent = [a for a in snapshot.agents if a["pane_id"] == "w1A:p1"][0]
        seen: list[str] = []

        def provider(pane_id: str) -> pane_content.PaneContent:
            seen.append(pane_id)
            return pane_content.PaneContent(pane_id=pane_id, ok=True,
                                            digest=pane_content.content_hash(TAIL),
                                            observed_at="2026-11-11T03:00:00Z")

        built = lane_mod.build_lane(agent, self._context(snapshot, provider))
        self.assertEqual(seen, ["w1A:p1"])
        field = built.fields["H-7"]
        self.assertEqual(field.state, F.PRESENT)
        self.assertEqual(field.klass, F.DERIVED)
        self.assertEqual(field.value, pane_content.content_hash(TAIL))
        self.assertIn("sha256 over the normalised visible tail", field.method or "")
        self.assertEqual(field.privacy, 0)

    def test_h7_is_unknown_when_no_reader_was_supplied(self) -> None:
        require_fixtures()
        policy = guard.Policy()
        snapshot = herdr.load(os.path.join(FIXTURE_ROOT, "herdr", "snapshot.json"), policy)
        agent = [a for a in snapshot.agents if a["pane_id"] == "w1A:p1"][0]
        built = lane_mod.build_lane(agent, self._context(snapshot, None))
        field = built.fields["H-7"]
        self.assertEqual(field.state, F.UNKNOWN)
        self.assertIsNone(field.value)
        self.assertIn("snapshot file", field.reason or "")

    def test_h7_is_unknown_on_a_fixture_roster_run(self) -> None:
        require_fixtures()
        doc = roster_json("--fields", "key,H-7")
        item = [lane for lane in doc["lanes"] if lane["key"] == "w1A:p1"][0]
        field = item["fields"]["H-7"]
        self.assertEqual(field["state"], "unknown")
        self.assertIsNone(field["value"])
        self.assertIn("snapshot file", field["reason"])

    def test_a_held_lane_withholds_h7(self) -> None:
        require_fixtures()
        policy = guard.Policy()
        snapshot = herdr.load(os.path.join(FIXTURE_ROOT, "herdr", "snapshot.json"), policy)
        held = [a for a in snapshot.agents if a["workspace_id"] == "w2"]
        if not held:
            self.skipTest("the fixture tree has no held-workspace lane")
        read: list[str] = []

        def provider(pane_id: str) -> pane_content.PaneContent:  # pragma: no cover
            read.append(pane_id)
            return pane_content.PaneContent(pane_id=pane_id, ok=True, digest="sha256:x")

        built = lane_mod.build_lane(held[0], self._context(snapshot, provider))
        self.assertFalse(built.admitted)
        self.assertEqual(read, [])
        self.assertEqual(built.fields["H-7"].state, F.HELD)
        self.assertIsNone(built.fields["H-7"].value)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
