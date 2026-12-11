"""Per-lane provider / model / thinking: deterministic, no live fleet, no network.

Every arm here runs against temporary agent dirs and ``/proc`` fixtures. The mapping came
from the operator's measured field survey (swarm-pcx1, 2026-12-10), so these tests pin the
facts that survey produced rather than re-deriving them:

1. a string ``defaultModel`` (the qwen4 route);
2. an object ``defaultModel`` ``{"pi": ...}`` (the deepseek route) — one shape alone
   renders the other as ``?``;
3. a non-empty ``modelThinkingLevels`` publishes the override table and an override naming
   the lane's own model wins over ``defaultThinkingLevel``;
4. a deleted instance dir is ``cannot-measure`` **with the path**, never a provider guess;
5. a pi-profile wrapper does not carry ``PI_CODING_AGENT_DIR``, so the pi child is chosen;
6. two candidates that both carry it resolve by greatest ``/proc`` starttime;
7. a malformed settings file is ``cannot-measure``, not a crash;
8. no live process invents nothing;
9. profile/mode/profileModeMismatch from the SELECTED pi child's env (swarm-k5vn):
   worker+leader is the qwen4-clearing mismatch, custom profiles are never guessed
   at, and an absent PI_PROFILE is cannot-measure rather than inferred.

Two arms run end-to-end through :class:`behold.liveness.LivenessDaemon`, because the
evidence field is a *published* fact: a pure mapping that the daemon never publishes would
pass all of the above and still leave ``liveness.json`` without a single field.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

from tests.helpers import ROOT

sys.path.insert(0, ROOT)

from behold import guard, liveness  # noqa: E402
from behold.sources import Paths, herdr  # noqa: E402

try:
    from behold import lane_model  # noqa: E402
except ImportError:  # pragma: no cover - the pre-change tree has no such module
    lane_model = None

try:
    from behold import rss  # noqa: E402
except ImportError:  # pragma: no cover - the pre-change tree has no such module
    rss = None


def require_module() -> None:
    """The mapping arms need the module; say so rather than failing on ``None``.

    The import is guarded so that the two end-to-end arms can run against a tree where
    the module does not exist yet. That is what makes their red a measurement of the
    published evidence rather than a consequence of a missing import.
    """
    if lane_model is None:
        raise AssertionError(
            "behold.lane_model is absent from this tree: the mapping does not exist")


def require_rss() -> None:
    """The RSS arms need the reader module; say so rather than failing on ``None``."""
    if rss is None:
        raise AssertionError(
            "behold.rss is absent from this tree: the RSS mapping does not exist")


def _write_proc(root: str, pid: int, *, starttime: int, cpu_ticks: int = 0,
                env: dict[str, str] | None = None,
                statusline: str | None = None) -> None:
    """One fixture process: a ``stat`` with a real field-22 and an allowlisted ``environ``."""
    directory = os.path.join(root, str(pid))
    os.makedirs(directory, exist_ok=True)
    # `pid (comm) state ppid ...` — field 22 overall is rest[19] once the comm is split off.
    fields = ["0"] * 22
    fields[0] = "S"          # field 3: state
    fields[1] = "1"          # field 4: ppid
    fields[9] = str(cpu_ticks)
    fields[10] = "0"
    fields[19] = str(starttime)
    with open(os.path.join(directory, "stat"), "w", encoding="utf-8") as handle:
        handle.write(f"{pid} (fake) {' '.join(fields)}\n")
    blob = b"".join(f"{key}={value}".encode("utf-8") + b"\0"
                    for key, value in sorted((env or {}).items()))
    with open(os.path.join(directory, "environ"), "wb") as handle:
        handle.write(blob)
    if statusline is not None:
        with open(os.path.join(directory, "status"), "w", encoding="utf-8") as handle:
            handle.write(statusline)


class AgentDirFixture(unittest.TestCase):
    """A temporary instance directory and a ``/proc`` tree, both disposable."""

    LANES = {
        "qwen4": {
            "defaultProvider": "qwen4-quebec-3090",
            "defaultModel": "/data/models/Qwen4-35B-A3B-IQ3_XXS.gguf",
            "defaultThinkingLevel": "max",
        },
        "deepseek": {
            "defaultProvider": "subrouter-deepseek-flash",
            "defaultModel": {"pi": "deepseek-v4.1-flash-1017"},
            "defaultThinkingLevel": "max",
        },
    }

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="behold-lane-model-")
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.proc_root = os.path.join(self.root, "proc")
        os.makedirs(self.proc_root)
        self.n = 0

    def agent_dir(self, settings: object = None, *, raw: str | None = None,
                  name: str | None = None) -> str:
        """A live agent dir; ``raw`` writes the file verbatim so a fixture can be broken."""
        self.n += 1
        path = os.path.join(self.root, name or f"launch-T{self.n:03d}")
        os.makedirs(path, exist_ok=True)
        if raw is not None:
            with open(os.path.join(path, "settings.json"), "w", encoding="utf-8") as fh:
                fh.write(raw)
        elif settings is not None:
            with open(os.path.join(path, "settings.json"), "w", encoding="utf-8") as fh:
                json.dump(settings, fh)
        return path

    def candidate(self, pid: int, agent_dir: str | None = None, *,
                  starttime: int = 1000, mode: str | None = "worker",
                  profile: str | None = None) -> lane_model.Candidate:
        env = {"PI_ROOMS_NAME": f"lane-{pid}"}
        if mode is not None:
            env["PI_MODE"] = mode
        if profile is not None:
            env["PI_PROFILE"] = profile
        if agent_dir is not None:
            env["PI_CODING_AGENT_DIR"] = agent_dir
        return lane_model.Candidate(pid=pid, env=env, starttime=starttime)

    def snapshot(self) -> herdr.Snapshot:
        """One synthetic lane, so the daemon has a topology without a live herdr.

        Injected deliberately: a daemon with no snapshot loader falls through to a live
        ``herdr api snapshot`` capture, which the isolation guard refuses — and that
        refusal reads like a failure of the code under test.
        """
        agent = {"pane_id": "wT:p1", "workspace_id": "wT", "tab_id": "wT:t1",
                 "agent": "pi", "agent_status": "working"}
        return herdr.Snapshot(
            protocol=22, agents=[dict(agent)], panes=[dict(agent)],
            workspaces=[{"workspace_id": "wT"}], tabs=[{"tab_id": "wT:t1"}],
            source="lane-model-test-fixture", bytes=0, duration_ms=0.0)

    def block(self, pids, candidates, settings) -> dict:
        """The mapping with the settings read injected — the pure path, no disk reads."""
        agent_dir = candidates[0].agent_dir if candidates else None

        def provider(_agent_dir: str) -> dict:
            return {"fields": lane_model.settings_fields(settings),
                    "error": None, "path": os.path.join(agent_dir or "", "settings.json")}

        return lane_model.lane_model(pids, candidates=candidates,
                                     settings_provider=provider)


class Qwen4StringModelTests(AgentDirFixture):
    def test_a_string_default_model_is_published(self) -> None:  # ARM 1
        require_module()
        agent_dir = self.agent_dir(self.LANES["qwen4"])
        block = self.block((100,), [self.candidate(100, agent_dir)], self.LANES["qwen4"])
        self.assertEqual(block["state"], "measured")
        self.assertEqual(block["provider"]["value"], "qwen4-quebec-3090")
        self.assertEqual(block["model"]["value"],
                         "/data/models/Qwen4-35B-A3B-IQ3_XXS.gguf")
        self.assertEqual(block["model"]["state"], "measured")
        self.assertEqual(block["thinking"]["value"], "max")
        self.assertEqual(block["pid"], 100)
        self.assertEqual(block["agentDir"], agent_dir)
        self.assertEqual(block["settingsPath"],
                         os.path.join(agent_dir, "settings.json"))


class DeepseekObjectModelTests(AgentDirFixture):
    def test_an_object_default_model_is_published(self) -> None:  # ARM 2
        require_module()
        settings = self.LANES["deepseek"]
        agent_dir = self.agent_dir(settings)
        block = self.block((100,), [self.candidate(100, agent_dir)], settings)
        self.assertEqual(block["state"], "measured")
        self.assertEqual(block["model"]["state"], "measured")
        self.assertEqual(block["model"]["value"], "deepseek-v4.1-flash-1017")
        self.assertEqual(block["provider"]["value"], "subrouter-deepseek-flash")
        # The object shape must not be published as a repr: that is the `?` this replaced.
        self.assertNotIn("{'pi'", json.dumps(block))

    def test_an_object_without_the_pi_key_is_cannot_measure_not_a_repr(self) -> None:
        require_module()
        settings = {"defaultProvider": "x", "defaultModel": {"other": "m"},
                    "defaultThinkingLevel": "max"}
        agent_dir = self.agent_dir(settings)
        block = self.block((100,), [self.candidate(100, agent_dir)], settings)
        self.assertEqual(block["model"]["state"], "cannot-measure")
        self.assertIsNone(block["model"]["value"])
        self.assertIn("other", block["model"]["reason"])


class ThinkingOverrideTests(AgentDirFixture):
    def test_a_non_empty_override_table_is_published_and_wins(self) -> None:  # ARM 3
        require_module()
        settings = {
            "defaultProvider": "muse-code",
            "defaultModel": "muse-code/muse-ember-1.1",
            "defaultThinkingLevel": "medium",
            "modelThinkingLevels": {"muse-code/muse-ember-1.1": "max",
                                    "subrouter-grok/grok-4.7": "xhigh"},
        }
        agent_dir = self.agent_dir(settings)
        block = self.block((100,), [self.candidate(100, agent_dir)], settings)
        thinking = block["thinking"]
        self.assertEqual(thinking["overridesState"], "measured")
        self.assertEqual(sorted(thinking["overrides"]),
                         ["muse-code/muse-ember-1.1", "subrouter-grok/grok-4.7"])
        self.assertTrue(thinking["overrideUsed"])
        # The override beats the default: "max", not "medium".
        self.assertEqual(thinking["value"], "max")
        self.assertIn("overrides", thinking["reason"])
        self.assertIn("medium", thinking["reason"])

    def test_an_override_that_does_not_name_the_model_leaves_the_default(self) -> None:
        require_module()
        settings = {
            "defaultProvider": "p", "defaultModel": "p/m",
            "defaultThinkingLevel": "high",
            "modelThinkingLevels": {"other/m": "max"},
        }
        agent_dir = self.agent_dir(settings)
        thinking = self.block((100,), [self.candidate(100, agent_dir)],
                              settings)["thinking"]
        self.assertEqual(thinking["value"], "high")
        self.assertFalse(thinking["overrideUsed"])
        self.assertEqual(thinking["overridesState"], "measured")

    def test_the_rejected_thinking_spellings_are_named_in_the_module(self) -> None:
        require_module()
        # `thinkingLevel` and `thinking` are both ABSENT from Pi's file; reading either
        # produced a false "thinking missing" on a lane that had it set.
        self.assertEqual(lane_model.REJECTED_THINKING_KEYS, ("thinkingLevel", "thinking"))
        self.assertNotIn("thinkingLevel", lane_model.settings_fields(
            {"defaultProvider": "p", "defaultModel": "m"}))


class DeletedInstanceDirTests(AgentDirFixture):
    def test_a_deleted_instance_dir_is_cannot_measure_with_the_path(self) -> None:  # ARM 4
        require_module()
        live = self.agent_dir(self.LANES["qwen4"], name="launch-GONE")
        import shutil
        shutil.rmtree(live)
        self.assertFalse(os.path.isdir(live))

        block = lane_model.lane_model(
            (100,), candidates=[self.candidate(100, live)], settings_provider=None)

        self.assertEqual(block["state"], "cannot-measure")
        self.assertEqual(block["provider"]["state"], "cannot-measure")
        self.assertIsNone(block["provider"]["value"])      # never a provider guess
        self.assertIsNone(block["model"]["value"])
        self.assertIsNone(block["thinking"]["value"])
        self.assertIn(live, block["reason"])               # the path is published
        self.assertEqual(block["agentDir"], live)
        self.assertEqual(block["settingsPath"],
                         os.path.join(live, "settings.json"))


class PiChildSelectionTests(AgentDirFixture):
    def test_the_wrapper_is_not_the_pi_child(self) -> None:  # ARM 5
        require_module()
        agent_dir = self.agent_dir(self.LANES["qwen4"])
        wrapper = self.candidate(100, None, starttime=9000)      # pi-profile wrapper
        child = self.candidate(200, agent_dir, starttime=8000)   # pi child, older
        chosen = lane_model.select_agent_process([wrapper, child])
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.pid, child.pid)
        self.assertEqual(chosen.agent_dir, agent_dir)

        block = self.block((100, 200), [wrapper, child], self.LANES["qwen4"])
        self.assertEqual(block["pid"], 200)
        self.assertEqual(block["state"], "measured")

    def test_a_lane_with_no_pi_child_among_its_pids_is_cannot_measure(self) -> None:
        require_module()
        block = self.block((100, 101),
                           [self.candidate(100, None), self.candidate(101, None)],
                           self.LANES["qwen4"])
        self.assertEqual(block["state"], "cannot-measure")
        self.assertIsNone(block["provider"]["value"])
        self.assertIn("PI_CODING_AGENT_DIR", block["reason"])


class NewestStarttimeTests(AgentDirFixture):
    def test_two_owners_resolve_by_greatest_starttime(self) -> None:  # ARM 6
        require_module()
        agent_dir = self.agent_dir(self.LANES["qwen4"])
        older = self.candidate(300, agent_dir, starttime=1000)
        newer = self.candidate(400, agent_dir, starttime=2000)
        chosen = lane_model.select_agent_process([older, newer])
        self.assertEqual(chosen.pid, 400)

        # An unreadable starttime sorts below every readable one: absence is not youth.
        unreadable = self.candidate(500, agent_dir, starttime=None)
        self.assertEqual(lane_model.select_agent_process([older, unreadable]).pid, 300)

    def test_reversed_input_order_does_not_change_the_answer(self) -> None:
        require_module()
        agent_dir = self.agent_dir(self.LANES["qwen4"])
        older = self.candidate(300, agent_dir, starttime=1000)
        newer = self.candidate(400, agent_dir, starttime=2000)
        self.assertEqual(lane_model.select_agent_process([newer, older]).pid, 400)


class MalformedSettingsTests(AgentDirFixture):
    def test_a_malformed_settings_file_is_cannot_measure_not_a_crash(self) -> None:  # ARM 7
        require_module()
        broken = self.agent_dir(raw="{ this is not json ")
        block = lane_model.lane_model(
            (100,), candidates=[self.candidate(100, broken)], settings_provider=None)
        self.assertEqual(block["state"], "cannot-measure")
        self.assertEqual(block["provider"]["state"], "cannot-measure")
        self.assertIsNone(block["provider"]["value"])
        self.assertIn("settings_unreadable", block["reason"])

        not_an_object = self.agent_dir(raw="[1, 2, 3]")
        other = lane_model.lane_model(
            (100,), candidates=[self.candidate(100, not_an_object)],
            settings_provider=None)
        self.assertEqual(other["state"], "cannot-measure")
        self.assertIn("settings_not_an_object", other["reason"])

    def test_wrong_typed_fields_are_cannot_measure_per_field(self) -> None:
        require_module()
        settings = {"defaultProvider": 7, "defaultModel": ["a"],
                    "defaultThinkingLevel": None}
        fields = lane_model.settings_fields(settings)
        for name in ("provider", "model", "thinking"):
            self.assertEqual(fields[name]["state"], "cannot-measure")
            self.assertIsNone(fields[name]["value"])
            self.assertIsNotNone(fields[name]["reason"])

    def test_an_empty_file_does_not_raise(self) -> None:
        require_module()
        empty = self.agent_dir(raw="")
        block = lane_model.lane_model(
            (100,), candidates=[self.candidate(100, empty)], settings_provider=None)
        self.assertEqual(block["state"], "cannot-measure")


class NoProcessTests(AgentDirFixture):
    def test_no_live_process_invents_nothing(self) -> None:  # ARM 8
        require_module()
        block = lane_model.lane_model((), candidates=[], settings_provider=None)
        self.assertEqual(block["state"], "cannot-measure")
        self.assertIsNone(block["pid"])
        self.assertIsNone(block["agentDir"])
        self.assertIsNone(block["settingsPath"])
        for name in ("provider", "model", "thinking"):
            self.assertEqual(block[name]["state"], "cannot-measure")
            self.assertIsNone(block[name]["value"])
            self.assertIsNotNone(block[name]["reason"])
        self.assertIn("no live foreground process", block["reason"])
        # Nothing was read, so no path is published either: an absent read is not an
        # absent file.
        self.assertIn("no live foreground process", json.dumps(block))


class DaemonPublicationTests(AgentDirFixture):
    """The evidence must reach the published lane record, not only the mapping."""

    def _daemon(self, tmp_root: str, **kw) -> liveness.LivenessDaemon:
        paths = Paths(root=None)
        paths.snapshot = None
        paths.proc_root = self.proc_root
        config = liveness.DaemonConfig(
            output_path=os.path.join(tmp_root, "state", "liveness.json"),
            interval_s=30.0,
        )
        return liveness.LivenessDaemon(
            policy=guard.Policy(), paths=paths, config=config,
            snapshot_loader=self.snapshot,
            clock=lambda: 1_800_000_000.0, **kw)

    def test_an_injected_provider_is_handed_the_live_pids(self) -> None:
        seen: list[tuple[int, ...]] = []

        def provider(pids):
            seen.append(tuple(pids))
            return {"state": "measured", "pid": None, "agentDir": None,
                    "settingsPath": None,
                    "provider": {"state": "measured", "value": "qwen4-quebec-3090",
                                 "reason": None},
                    "model": {"state": "measured", "value": "m", "reason": None},
                    "thinking": {"state": "measured", "value": "max", "reason": None},
                    "reason": None}

        _write_proc(self.proc_root, 200, starttime=2000)
        _write_proc(self.proc_root, 100, starttime=1000)
        daemon = self._daemon(self.root,
                              process_info_provider=lambda pane: liveness.PaneProcess(
                                  pane_id=pane, pids=(100, 200), group_id=200),
                              lane_model_provider=provider)
        lane = daemon.tick()["lanes"]["wT:p1"]
        self.assertEqual(lane["evidence"]["laneModel"]["provider"]["value"],
                         "qwen4-quebec-3090")
        # The pids handed over are the ones herdr reported for this tick.
        self.assertEqual(seen, [(100, 200)])

    def test_the_default_read_selects_the_pi_child_from_a_fixture_proc(self) -> None:
        agent_dir = self.agent_dir(self.LANES["qwen4"])
        # 100 is the wrapper (no agent dir, NEWEST); 200 is the pi child (older).
        _write_proc(self.proc_root, 100, starttime=9000,
                    env={"PI_MODE": "worker", "PI_ROOMS_NAME": "lane-100"})
        _write_proc(self.proc_root, 200, starttime=8000,
                    env={"PI_MODE": "worker", "PI_ROOMS_NAME": "lane-200",
                         "PI_CODING_AGENT_DIR": agent_dir})
        daemon = self._daemon(self.root,
                              process_info_provider=lambda pane: liveness.PaneProcess(
                                  pane_id=pane, pids=(100, 200), group_id=100))
        lane = daemon.tick()["lanes"]["wT:p1"]
        model = lane["evidence"]["laneModel"]
        self.assertEqual(model["state"], "measured")
        self.assertEqual(model["pid"], 200,
                         "the pi child must win over a newer wrapper")
        self.assertEqual(model["provider"]["value"], "qwen4-quebec-3090")
        self.assertEqual(model["model"]["value"],
                         "/data/models/Qwen4-35B-A3B-IQ3_XXS.gguf")
        self.assertEqual(model["thinking"]["value"], "max")

    def test_the_daemon_publishes_profile_and_mismatch_in_evidence(self) -> None:
        agent_dir = self.agent_dir(self.LANES["qwen4"])
        _write_proc(self.proc_root, 100, starttime=9000,
                    env={"PI_MODE": "leader", "PI_PROFILE": "worker",
                         "PI_ROOMS_NAME": "lane-100"})
        _write_proc(self.proc_root, 200, starttime=8000,
                    env={"PI_MODE": "worker", "PI_PROFILE": "leader",
                         "PI_ROOMS_NAME": "lane-200",
                         "PI_CODING_AGENT_DIR": agent_dir})
        daemon = self._daemon(self.root,
                              process_info_provider=lambda pane: liveness.PaneProcess(
                                  pane_id=pane, pids=(100, 200), group_id=100))
        model = daemon.tick()["lanes"]["wT:p1"]["evidence"]["laneModel"]
        self.assertEqual(model["pid"], 200, "the pi child must win over a newer wrapper")
        self.assertEqual(model["profile"],
                         {"state": "measured", "value": "leader", "reason": None})
        self.assertEqual(model["mode"]["value"], "worker")
        self.assertEqual(model["profileModeMismatch"]["state"], "mismatch")
        self.assertIn("worker", model["profileModeMismatch"]["reason"])
        self.assertIn("leader", model["profileModeMismatch"]["reason"])

    def test_a_lane_model_failure_still_publishes_the_env_field_shape(self) -> None:
        def boom(pids):
            raise OSError("boom")
        daemon = self._daemon(self.root,
                              process_info_provider=lambda pane: liveness.PaneProcess(
                                  pane_id=pane, pids=(200,), group_id=200),
                              lane_model_provider=boom)
        model = daemon.tick()["lanes"]["wT:p1"]["evidence"]["laneModel"]
        for name in ("profile", "mode"):
            self.assertEqual(model[name]["state"], "cannot-measure")
            self.assertIsNone(model[name]["value"])
            self.assertIn("boom", model[name]["reason"])
        self.assertEqual(model["profileModeMismatch"]["state"], "cannot-measure")
        self.assertIn("boom", model["profileModeMismatch"]["reason"])
        json.dumps(model)  # the fallback shape stays JSON-serialisable end to end

    def test_a_deleted_instance_dir_is_published_as_cannot_measure(self) -> None:
        live = self.agent_dir(self.LANES["qwen4"], name="launch-DEAD")
        import shutil
        shutil.rmtree(live)
        _write_proc(self.proc_root, 200, starttime=8000,
                    env={"PI_ROOMS_NAME": "lane-200",
                         "PI_CODING_AGENT_DIR": live})
        daemon = self._daemon(self.root,
                              process_info_provider=lambda pane: liveness.PaneProcess(
                                  pane_id=pane, pids=(200,), group_id=200))
        model = daemon.tick()["lanes"]["wT:p1"]["evidence"]["laneModel"]
        self.assertEqual(model["state"], "cannot-measure")
        self.assertIn(live, model["reason"])
        self.assertIsNone(model["provider"]["value"])


class ProfileModeTests(AgentDirFixture):
    """PI_PROFILE / PI_MODE from the selected pi child's env, and the narrow rule."""

    def profile_block(self, mode, profile, pid: int = 100) -> dict:
        require_module()
        agent_dir = self.agent_dir(self.LANES["qwen4"])
        cand = self.candidate(pid, agent_dir, mode=mode, profile=profile)
        return self.block((pid,), [cand], self.LANES["qwen4"])

    def test_worker_mode_with_leader_profile_is_the_qwen4_mismatch(self) -> None:
        block = self.profile_block("worker", "leader")
        self.assertEqual(block["profile"],
                         {"state": "measured", "value": "leader", "reason": None})
        self.assertEqual(block["mode"],
                         {"state": "measured", "value": "worker", "reason": None})
        mismatch = block["profileModeMismatch"]
        self.assertEqual(mismatch["state"], "mismatch")
        self.assertIn("worker", mismatch["reason"])
        self.assertIn("leader", mismatch["reason"])
        self.assertIn("selected pi child", mismatch["reason"])

    def test_matched_pairs_are_matched(self) -> None:
        require_module()
        for mode, profile in (("worker", "worker"), ("worker", "worker-sysops"),
                              ("leader", "leader"), ("leader", "overlord"),
                              ("worker", "custom-profile")):
            with self.subTest(mode=mode, profile=profile):
                block = self.profile_block(mode, profile)
                self.assertEqual(block["profileModeMismatch"]["state"], "matched")
                self.assertIn("selected pi child", block["profileModeMismatch"]["reason"])

    def test_leader_mode_with_worker_profiles_is_a_mismatch(self) -> None:
        require_module()
        for profile in ("worker", "worker-qwen4-vast"):
            with self.subTest(profile=profile):
                block = self.profile_block("leader", profile)
                self.assertEqual(block["profileModeMismatch"]["state"], "mismatch")
                self.assertIn("leader", block["profileModeMismatch"]["reason"])
                self.assertIn(profile, block["profileModeMismatch"]["reason"])

    def test_absent_profile_is_cannot_measure_never_inferred(self) -> None:
        block = self.profile_block("worker", None)
        self.assertEqual(block["profile"]["state"], "cannot-measure")
        self.assertIsNone(block["profile"]["value"])
        self.assertIn("PI_PROFILE", block["profile"]["reason"])
        self.assertIn("selected pi child", block["profile"]["reason"])
        self.assertEqual(block["mode"]["value"], "worker")
        mismatch = block["profileModeMismatch"]
        self.assertEqual(mismatch["state"], "cannot-measure")
        self.assertIn("PI_PROFILE", mismatch["reason"])

    def test_absent_mode_is_cannot_measure(self) -> None:
        block = self.profile_block(None, "leader")
        self.assertEqual(block["mode"]["state"], "cannot-measure")
        self.assertIsNone(block["mode"]["value"])
        self.assertIn("PI_MODE", block["mode"]["reason"])
        self.assertEqual(block["profileModeMismatch"]["state"], "cannot-measure")

    def test_profile_comes_from_the_selected_child_not_the_wrapper(self) -> None:
        require_module()
        agent_dir = self.agent_dir(self.LANES["qwen4"])
        # The wrapper is NEWER and carries a mismatch-shaped env but no agent dir.
        wrapper = self.candidate(100, None, starttime=9000,
                                 mode="leader", profile="worker")
        child = self.candidate(200, agent_dir, starttime=8000,
                               mode="worker", profile="worker")
        block = self.block((100, 200), [wrapper, child], self.LANES["qwen4"])
        self.assertEqual(block["pid"], 200)
        self.assertEqual(block["profile"]["value"], "worker")
        self.assertEqual(block["mode"]["value"], "worker")
        self.assertEqual(block["profileModeMismatch"]["state"], "matched")

    def test_no_process_carries_the_env_fields_as_cannot_measure(self) -> None:
        require_module()
        block = lane_model.lane_model((), candidates=[], settings_provider=None)
        for name in ("profile", "mode"):
            self.assertEqual(block[name]["state"], "cannot-measure")
            self.assertIsNone(block[name]["value"])
            self.assertIsNotNone(block[name]["reason"])
        self.assertEqual(block["profileModeMismatch"]["state"], "cannot-measure")
        self.assertIsNotNone(block["profileModeMismatch"]["reason"])

    def test_a_deleted_instance_dir_still_reports_profile_from_the_env(self) -> None:
        require_module()
        import shutil
        live = self.agent_dir(self.LANES["qwen4"], name="launch-GONE")
        shutil.rmtree(live)
        cand = self.candidate(100, live, mode="worker", profile="leader")
        block = lane_model.lane_model((100,), candidates=[cand], settings_provider=None)
        # Settings are unmeasurable with the dir; the process env is not.
        self.assertEqual(block["provider"]["state"], "cannot-measure")
        self.assertEqual(block["profile"]["value"], "leader")
        self.assertEqual(block["profileModeMismatch"]["state"], "mismatch")


class SnapshotDocumentTests(AgentDirFixture):
    def test_the_published_document_carries_the_field_per_lane(self) -> None:
        agent_dir = self.agent_dir(self.LANES["deepseek"])
        _write_proc(self.proc_root, 200, starttime=8000,
                    env={"PI_ROOMS_NAME": "lane-200",
                         "PI_CODING_AGENT_DIR": agent_dir})
        _write_proc(self.proc_root, 100, starttime=9000,
                    env={"PI_ROOMS_NAME": "lane-100"})
        paths = Paths(root=None)
        paths.snapshot = None
        paths.proc_root = self.proc_root
        daemon = liveness.LivenessDaemon(
            policy=guard.Policy(), paths=paths,
            config=liveness.DaemonConfig(
                output_path=os.path.join(self.root, "state", "liveness.json")),
            snapshot_loader=self.snapshot,
            process_info_provider=lambda pane: liveness.PaneProcess(
                pane_id=pane, pids=(100, 200), group_id=200),
            clock=lambda: 1_800_000_000.0)
        document = daemon.tick()
        self.assertIn("laneModel", document["lanes"]["wT:p1"]["evidence"])
        # The snapshot stays a JSON document end to end: no non-serialisable value.
        text = json.dumps(document, sort_keys=True)
        self.assertIn("laneModel", text)
        self.assertIn("subrouter-deepseek-flash", text)


class RssMappingTests(AgentDirFixture):
    """Per-lane RSS from the selected pi child's own /proc status (swarm-u9vdg).

    The brief's hard rule: measured from the lane's own pi process, never inferred
    from agent_status, cwd, tab label or session file size. So the wrapper — newer,
    and the one herdr names as the group leader — must lose to the pi child owning
    PI_CODING_AGENT_DIR, exactly as lane_model selects it. An unmeasurable lane
    renders cannot-measure with value None, never 0.
    """

    def _candidate(self, pid, agent_dir=None, *, starttime=1000):
        require_rss()
        env = {"PI_ROOMS_NAME": f"lane-{pid}"}
        if agent_dir is not None:
            env["PI_CODING_AGENT_DIR"] = agent_dir
        return lane_model.Candidate(pid=pid, env=env, starttime=starttime)

    def _block(self, reads, candidates):
        require_rss()
        return rss.lane_rss([c.pid for c in candidates], candidates=candidates,
                            status_reader=lambda pid: reads.get(pid))

    def test_the_pi_child_rss_wins_over_a_newer_wrapper(self) -> None:  # RSS 1
        agent_dir = self.agent_dir(self.LANES["deepseek"])
        wrapper = self._candidate(100, starttime=9000)
        child = self._candidate(200, agent_dir, starttime=8000)
        block = self._block({100: 200_000_000, 200: 1_099_511_627_776}, [wrapper, child])
        self.assertEqual(block["pid"], 200)
        self.assertEqual(block["rssBytes"]["state"], "measured")
        self.assertEqual(block["rssBytes"]["value"], 1_099_511_627_776)
        self.assertEqual(block["rssFlag"]["state"], "alert")
        self.assertEqual(block["sessionAgeSeconds"]["state"], "cannot-measure")
        self.assertIsNone(block["sessionAgeSeconds"]["value"])

    def test_threshold_boundaries_are_named_constants(self) -> None:  # RSS 2
        require_rss()
        self.assertEqual(rss.RSS_WARN_BYTES, 800 * 1024 * 1024)
        self.assertEqual(rss.RSS_ALERT_BYTES, 1536 * 1024 * 1024)
        self.assertEqual(rss.rss_flag(800 * 1024 * 1024 - 1), "ok")
        self.assertEqual(rss.rss_flag(800 * 1024 * 1024), "warn")
        self.assertEqual(rss.rss_flag(1536 * 1024 * 1024 - 1), "warn")
        self.assertEqual(rss.rss_flag(1536 * 1024 * 1024), "alert")

    def test_a_missing_status_is_cannot_measure_never_zero(self) -> None:  # RSS 3
        agent_dir = self.agent_dir(self.LANES["deepseek"])
        block = self._block({}, [self._candidate(200, agent_dir)])
        self.assertEqual(block["rssBytes"]["state"], "cannot-measure")
        self.assertIsNone(block["rssBytes"]["value"])
        self.assertNotEqual(block["rssBytes"]["value"], 0)
        self.assertEqual(block["rssFlag"]["state"], "cannot-measure")

    def test_no_pi_child_is_cannot_measure(self) -> None:  # RSS 4
        block = self._block({100: 123_456_789}, [self._candidate(100)])
        self.assertEqual(block["rssBytes"]["state"], "cannot-measure")
        self.assertEqual(block["rssFlag"]["state"], "cannot-measure")
        self.assertIn("PI_CODING_AGENT_DIR", block["reason"])

    def test_no_live_process_is_cannot_measure(self) -> None:  # RSS 5
        require_rss()
        block = rss.lane_rss((), candidates=())
        self.assertEqual(block["state"], "cannot-measure")
        self.assertIn("no live foreground process", block["reason"])


class DaemonRssPublicationTests(AgentDirFixture):
    """The RSS evidence must reach the published lane record (swarm-u9vdg)."""

    def _daemon(self, tmp_root, **kw):
        paths = Paths(root=None)
        paths.snapshot = None
        paths.proc_root = self.proc_root
        config = liveness.DaemonConfig(
            output_path=os.path.join(tmp_root, "state", "liveness.json"),
            interval_s=30.0)
        return liveness.LivenessDaemon(
            policy=guard.Policy(), paths=paths, config=config,
            snapshot_loader=self.snapshot, clock=lambda: 1_800_000_000.0, **kw)

    def test_the_daemon_publishes_rss_for_the_selected_pi_child(self) -> None:
        agent_dir = self.agent_dir(self.LANES["deepseek"])
        _write_proc(self.proc_root, 100, starttime=9000,
                    env={"PI_ROOMS_NAME": "lane-100"},
                    statusline="Name:\twrapper\nVmRSS:\t  195312 kB\n")
        _write_proc(self.proc_root, 200, starttime=8000,
                    env={"PI_ROOMS_NAME": "lane-200",
                         "PI_CODING_AGENT_DIR": agent_dir},
                    statusline="Name:\tpi\nVmRSS:\t1073741 kB\n")
        daemon = self._daemon(
            self.root,
            process_info_provider=lambda pane: liveness.PaneProcess(
                pane_id=pane, pids=(100, 200), group_id=100))
        lane = daemon.tick()["lanes"]["wT:p1"]
        block = lane["evidence"]["rss"]
        self.assertEqual(block["pid"], 200, "the pi child must win over a newer wrapper")
        self.assertEqual(block["rssBytes"]["value"], 1073741 * 1024)
        self.assertEqual(block["rssFlag"]["state"], "warn")
        json.dumps(lane)

    def test_an_unreadable_status_is_published_cannot_measure(self) -> None:
        agent_dir = self.agent_dir(self.LANES["deepseek"])
        _write_proc(self.proc_root, 200, starttime=8000,
                    env={"PI_ROOMS_NAME": "lane-200",
                         "PI_CODING_AGENT_DIR": agent_dir})
        daemon = self._daemon(
            self.root,
            process_info_provider=lambda pane: liveness.PaneProcess(
                pane_id=pane, pids=(200,), group_id=200))
        block = daemon.tick()["lanes"]["wT:p1"]["evidence"]["rss"]
        self.assertEqual(block["rssBytes"]["state"], "cannot-measure")
        self.assertIsNone(block["rssBytes"]["value"])
        self.assertEqual(block["rssFlag"]["state"], "cannot-measure")

    def test_an_rss_failure_still_publishes_the_field_shape(self) -> None:
        def boom(pids):
            raise OSError("boom")
        daemon = self._daemon(
            self.root,
            process_info_provider=lambda pane: liveness.PaneProcess(
                pane_id=pane, pids=(200,), group_id=200),
            rss_provider=boom)
        block = daemon.tick()["lanes"]["wT:p1"]["evidence"]["rss"]
        self.assertEqual(block["rssBytes"]["state"], "cannot-measure")
        self.assertIsNone(block["rssBytes"]["value"])
        self.assertIn("boom", block["rssBytes"]["reason"])
        self.assertEqual(block["rssFlag"]["state"], "cannot-measure")
        json.dumps(block)



if __name__ == "__main__":  # pragma: no cover
    unittest.main()