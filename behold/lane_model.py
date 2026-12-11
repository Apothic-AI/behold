"""Per-lane provider / model / thinking, read from the lane's own pi instance.

Operator decision 2026-12-10 (swarm-pcx1): the ground truth is what Pi recorded on disk,
not a detection. The published ``liveness.json`` carried no provider, model or thinking
field at all, so every consumer inferred them from a lane's name or a screen line. This
module supplies the measured facts and nothing else.

The mapping, in the order it decides (each step is a measured fact, never a guess):

1. **Lane -> process.** A lane is several processes: the pi-profile wrapper, the pi child
   and the lane's tool subprocesses. Only the *pi child* carries ``PI_CODING_AGENT_DIR``,
   so "the first pid for that lane" yields ``?`` — that is exactly how a first table
   reported ``0 of 8 workers on qwen4`` while a direct read of the right pid said qwen4.
   Candidates are therefore filtered on owning ``PI_CODING_AGENT_DIR``, and among the
   owners the greatest ``/proc/<pid>/stat`` starttime wins (starttime is the kernel's, and
   it survives pid reuse). Identity is the process environment, never a cwd basename and
   never a tab label.
2. **Provider / model / thinking** come from ``$PI_CODING_AGENT_DIR/settings.json``:
   ``defaultProvider`` (a string), ``defaultModel`` — **a string on one route and an
   object ``{"pi": ...}`` on another, and both shapes must be handled or one renders as
   ``?``** — and ``defaultThinkingLevel``.
3. **The thinking key is ``defaultThinkingLevel``**, not ``thinkingLevel`` and not
   ``thinking``. Both of the latter are absent from the file, so reading either reports
   "thinking missing" on a lane that has it set. ``modelThinkingLevels`` is a per-model
   override table: when it is non-empty it is published, and when it names the lane's own
   model it wins over the default, because a table showing only the default is then wrong
   for that lane.
4. **A deleted instance dir is a real state.** A live process whose
   ``PI_CODING_AGENT_DIR`` no longer exists is running against a deleted instance: it is
   alive and its configuration is not measurable. The evidence reports ``cannot-measure``
   **with the path** — never a provider guess, and never "not qwen4". The process answers
   liveness; only the directory answers configuration.
5. **Profile and mode** come from the selected pi child's own process environment
   (``PI_PROFILE`` / ``PI_MODE``, both already allowlisted in :mod:`behold.procfs`) —
   never the wrapper, which is not selected, and never inferred from a lane name, a
   model or a settings file. ``profileModeMismatch`` is narrow by design: it is
   ``mismatch`` only for ``PI_MODE=worker`` with ``PI_PROFILE=leader``, or
   ``PI_MODE=leader`` with ``PI_PROFILE=worker`` or ``worker-*``; every other measured
   pair is ``matched`` (custom profile names and ``overlord`` included), and an
   absent or unreadable env value on either side is ``cannot-measure``. A lane whose
   instance dir was deleted still answers profile/mode from its process env: the
   process is measurable even when its settings file is not.

Everything here is evidence. Nothing reaches :func:`behold.liveness.classify`: the
classification stays pure and unchanged, and a lane whose model read fails is still a
lane whose session and worktree activity were measured.

Readers are injected, so the deterministic suite drives the real selection and the real
field extraction against temporary agent dirs and ``/proc`` fixtures — no live fleet, no
network.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from . import guard, procfs

#: The environment key that identifies the pi child. The pi-profile wrapper does not carry
#: it, so its absence — not its presence — is what selects.
AGENT_DIR_ENV = "PI_CODING_AGENT_DIR"

#: The file inside the agent dir that holds the lane's recorded model facts.
SETTINGS_FILENAME = "settings.json"

#: The keys that carry provider / model / thinking, and the override table.
PROVIDER_KEY = "defaultProvider"
MODEL_KEY = "defaultModel"
THINKING_KEY = "defaultThinkingLevel"
OVERRIDES_KEY = "modelThinkingLevels"

#: The two spellings that are NOT the thinking level. Recorded here so a later reader can
#: see that they were considered rather than overlooked: both are absent from Pi's own
#: settings file, and reading either produced a false "thinking missing".
REJECTED_THINKING_KEYS = ("thinkingLevel", "thinking")

MEASURED = "measured"
CANNOT_MEASURE = "cannot-measure"
MATCHED = "matched"
MISMATCH = "mismatch"

#: The env keys carrying the lane's profile and mode (swarm-k5vn). Both already sit in
#: :data:`behold.procfs.ENV_ALLOWLIST`; they are read only from the SELECTED pi child.
PROFILE_ENV = "PI_PROFILE"
MODE_ENV = "PI_MODE"

#: A string ``defaultModel`` and the key whose value a ``{"pi": ...}`` object carries.
MODEL_OBJECT_KEY = "pi"


@dataclass(frozen=True)
class Candidate:
    """One candidate process for a lane, as observed in ``/proc``.

    ``env`` is already allowlisted by :mod:`behold.procfs`, so it carries at most the
    seven keys there, and ``PI_CODING_AGENT_DIR`` among them.
    """

    pid: int
    env: Mapping[str, str]
    starttime: int | None

    @property
    def agent_dir(self) -> str | None:
        value = self.env.get(AGENT_DIR_ENV)
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    @property
    def owns_agent_dir(self) -> bool:
        return self.agent_dir is not None

    def _sort_key(self) -> tuple[int, int]:
        # A candidate whose starttime is unreadable sorts below every readable one: it is
        # not evidence of being newer, it is an absent measurement.
        return (0 if self.starttime is None else 1, self.starttime or 0)


def select_agent_process(candidates: Sequence[Candidate]) -> Candidate | None:
    """The pi child: the process that owns ``PI_CODING_AGENT_DIR``, newest first.

    Pure. Returns ``None`` when no candidate carries the key, which is a *measurement*
    ("no pi child among these pids"), not a lane without a model.
    """
    owners = [candidate for candidate in candidates if candidate.owns_agent_dir]
    if not owners:
        return None
    return max(owners, key=Candidate._sort_key)


def _model_value(raw: Any) -> dict[str, Any]:
    """Normalise a ``defaultModel`` value across both recorded shapes.

    ``"…gguf"`` (a string) and ``{"pi": "…"}`` (an object) are both what Pi has written
    in the field, so both must resolve. Anything else is ``cannot-measure`` with the
    shape named, rather than rendered as the repr of a dict.
    """
    if isinstance(raw, str) and raw.strip():
        return {"state": MEASURED, "value": raw.strip(),
                "reason": None, "shape": "string"}
    if isinstance(raw, dict):
        nested = raw.get(MODEL_OBJECT_KEY)
        if isinstance(nested, str) and nested.strip():
            return {"state": MEASURED, "value": nested.strip(),
                    "reason": None, "shape": "object"}
        # Only the `pi` key resolves. A single key with another name is an unexplained
        # schema, not a synonym: taking its value would be a guess about what the key
        # means, and a guess is what this module exists to avoid.
        keys = sorted(str(key) for key in raw)
        return {"state": CANNOT_MEASURE, "value": None, "shape": "object",
                "reason": f"{MODEL_KEY} is an object with no {MODEL_OBJECT_KEY!r} "
                          f"string; keys: {', '.join(keys) or 'none'}"}
    if raw is None:
        return {"state": CANNOT_MEASURE, "value": None, "shape": "absent",
                "reason": f"{MODEL_KEY} is absent from the settings file"}
    return {"state": CANNOT_MEASURE, "value": None,
            "shape": type(raw).__name__,
            "reason": f"{MODEL_KEY} has an unexpected shape "
                      f"({type(raw).__name__})"}


def _text_value(raw: Any, key: str) -> dict[str, Any]:
    """A single string field, with the state and reason carried beside the value."""
    if isinstance(raw, str) and raw.strip():
        return {"state": MEASURED, "value": raw.strip(), "reason": None}
    if raw is None:
        return {"state": CANNOT_MEASURE, "value": None,
                "reason": f"{key} is absent from the settings file"}
    return {"state": CANNOT_MEASURE, "value": None,
            "reason": f"{key} has an unexpected shape ({type(raw).__name__})"}


def _env_field(env: Mapping[str, str], key: str, pid: int) -> dict[str, Any]:
    """One env-derived field from the SELECTED pi child's environment.

    Absent and empty are both ``cannot-measure`` with the source named (the selected
    pi child, by pid): a missing ``PI_PROFILE`` is a fact about the measurement, never
    a licence to infer a profile from the lane's name or model.
    """
    raw = env.get(key)
    if isinstance(raw, str) and raw.strip():
        return {"state": MEASURED, "value": raw.strip(), "reason": None}
    if raw is None:
        return {"state": CANNOT_MEASURE, "value": None,
                "reason": f"{key} absent from selected pi child process env (pid {pid})"}
    return {"state": CANNOT_MEASURE, "value": None,
            "reason": f"{key} empty in selected pi child process env (pid {pid})"}


def _profile_mode_mismatch(profile: Mapping[str, Any], mode: Mapping[str, Any],
                           pid: int) -> dict[str, Any]:
    """The narrow mismatch rule (swarm-k5vn), stated in one place.

    ``mismatch`` is exactly: mode ``worker`` with profile ``leader``, or mode
    ``leader`` with profile ``worker`` or ``worker-*``. Every other measured pair is
    ``matched`` — custom profile names and ``overlord`` are not guessed at. If either
    side could not be measured the answer is ``cannot-measure`` with that side's
    reason carried through, never an inference.
    """
    source = f"selected pi child process env (pid {pid})"
    unmeasured = [(key, field) for key, field in
                  ((PROFILE_ENV, profile), (MODE_ENV, mode))
                  if field.get("state") != MEASURED]
    if unmeasured:
        detail = "; ".join(str(field.get("reason") or f"{key} cannot be measured")
                            for key, field in unmeasured)
        return {"state": CANNOT_MEASURE,
                "reason": f"profile/mode mismatch cannot be measured: {detail} "
                          f"(source would be {source})"}
    mode_value = str(mode["value"])
    profile_value = str(profile["value"])
    lowered_mode = mode_value.lower()
    lowered_profile = profile_value.lower()
    mismatch = ((lowered_mode == "worker" and lowered_profile == "leader")
                or (lowered_mode == "leader"
                    and (lowered_profile == "worker"
                         or lowered_profile.startswith("worker-"))))
    if mismatch:
        return {"state": MISMATCH,
                "reason": (f"profile/mode mismatch: PI_MODE={mode_value!r} with "
                           f"PI_PROFILE={profile_value!r} from {source}")}
    return {"state": MATCHED,
            "reason": (f"PI_MODE={mode_value!r} and PI_PROFILE={profile_value!r} from "
                       f"{source} do not match the worker/leader mismatch rule")}


def _env_fields(chosen: Candidate) -> dict[str, Any]:
    """profile / mode / profileModeMismatch from the selected pi child only."""
    profile = _env_field(chosen.env, PROFILE_ENV, chosen.pid)
    mode = _env_field(chosen.env, MODE_ENV, chosen.pid)
    return {"profile": profile, "mode": mode,
            "profileModeMismatch": _profile_mode_mismatch(profile, mode, chosen.pid)}


def _cannot_measure_env_fields(reason: str) -> dict[str, Any]:
    """The env-derived fields when no pi child was selected to read them from."""
    return {
        "profile": {"state": CANNOT_MEASURE, "value": None, "reason": reason},
        "mode": {"state": CANNOT_MEASURE, "value": None, "reason": reason},
        "profileModeMismatch": {"state": CANNOT_MEASURE, "reason": reason},
    }


def settings_fields(settings: Mapping[str, Any]) -> dict[str, Any]:
    """Extract provider / model / thinking from a parsed settings mapping.

    Pure, and never raises: a malformed mapping is reported per field, so one bad key
    cannot take the whole lane's evidence down.
    """
    provider = _text_value(settings.get(PROVIDER_KEY), PROVIDER_KEY)

    model = _model_value(settings.get(MODEL_KEY))
    model.pop("shape")  # the shape is internal detail; state/value/reason are published

    overrides_raw = settings.get(OVERRIDES_KEY)
    overrides: dict[str, Any] | None = None
    if isinstance(overrides_raw, dict) and overrides_raw:
        overrides = {str(key): value for key, value in overrides_raw.items()}

    default = _text_value(settings.get(THINKING_KEY), THINKING_KEY)
    thinking = dict(default)
    thinking["overrides"] = overrides
    thinking["overrideUsed"] = False
    if overrides is None:
        thinking["overridesState"] = (
            CANNOT_MEASURE if isinstance(overrides_raw, dict) and not overrides_raw
            else MEASURED)
        if isinstance(overrides_raw, dict) and not overrides_raw:
            thinking["overridesReason"] = f"{OVERRIDES_KEY} is empty; the default applies"
    else:
        thinking["overridesState"] = MEASURED
        thinking["overridesReason"] = (
            f"{OVERRIDES_KEY} is non-empty ({len(overrides)} entries); "
            "an override naming the lane's model wins over the default")
        # An override is keyed by model. Resolving one against a model that could not be
        # read would be a guess, so the default stands and the reason says why.
        model_name = model.get("value")
        if model_name is not None and model_name in overrides:
            override = overrides[model_name]
            if isinstance(override, str) and override.strip():
                thinking = dict(thinking)
                thinking["value"] = override.strip()
                thinking["state"] = MEASURED if default["state"] == MEASURED else MEASURED
                thinking["overrideUsed"] = True
                thinking["reason"] = (
                    f"{OVERRIDES_KEY}[{model_name!r}] = {override.strip()!r} overrides "
                    f"{THINKING_KEY} ({default.get('value')!r})")

    return {"provider": provider, "model": model, "thinking": thinking}


def _empty_fields(reason: str) -> dict[str, dict[str, Any]]:
    return {
        "provider": {"state": CANNOT_MEASURE, "value": None, "reason": reason},
        "model": {"state": CANNOT_MEASURE, "value": None, "reason": reason},
        "thinking": {"state": CANNOT_MEASURE, "value": None, "reason": reason,
                     "overrides": None, "overrideUsed": False,
                     "overridesState": CANNOT_MEASURE, "overridesReason": reason},
    }


def read_settings(agent_dir: str, *, policy: guard.Policy,
                  settings_reader: Callable[[str, guard.Policy], Any] | None = None) -> dict[str, Any]:
    """Read one agent dir's settings file and return ``{"fields": …, "error": …}``.

    A missing file, an unreadable file and a non-mapping document are three distinct
    reasons; all three are ``cannot-measure`` and none of them raises.
    """
    path = os.path.join(agent_dir, SETTINGS_FILENAME)
    reader = settings_reader or _default_settings_reader
    try:
        result = reader(path, policy)
    except (OSError, ValueError, guard.DeniedRead) as exc:
        return {"fields": _empty_fields(f"{SETTINGS_FILENAME} unreadable: "
                                        f"{exc.__class__.__name__}"),
                "error": "settings_unreadable", "path": path}
    if isinstance(result, dict):
        return {"fields": settings_fields(result), "error": None, "path": path}
    return {"fields": _empty_fields(f"{SETTINGS_FILENAME} is not a JSON object "
                                    f"(got {type(result).__name__})"),
            "error": "settings_not_an_object", "path": path}


def _default_settings_reader(path: str, policy: guard.Policy) -> Any:
    return guard.read_json(path, policy, "settings")


def lane_model(pids: Sequence[int], *, candidates: Sequence[Candidate],
               settings_provider: Callable[[str], dict[str, Any]] | None = None,
               ) -> dict[str, Any]:
    """Build the ``laneModel`` evidence block for one lane.

    Pure over its inputs: the ``/proc`` reads are already in ``candidates`` and the
    settings read is behind ``settings_provider``. Profile, mode and
    profileModeMismatch come from the selected pi child's env (see
    :func:`_profile_mode_mismatch` for the narrow rule). Returns a block whose ``state`` is
    either ``measured`` or ``cannot-measure``, with a ``reason`` on every unmeasured
    field, so no consumer can read a bare ``null`` as an answer.
    """
    block: dict[str, Any] = {
        "state": CANNOT_MEASURE,
        "pid": None,
        "agentDir": None,
        "settingsPath": None,
        "provider": {"state": CANNOT_MEASURE, "value": None, "reason": None},
        "model": {"state": CANNOT_MEASURE, "value": None, "reason": None},
        "thinking": {"state": CANNOT_MEASURE, "value": None, "reason": None,
                     "overrides": None, "overrideUsed": False,
                     "overridesState": CANNOT_MEASURE, "overridesReason": None},
        "profile": {"state": CANNOT_MEASURE, "value": None, "reason": None},
        "mode": {"state": CANNOT_MEASURE, "value": None, "reason": None},
        "profileModeMismatch": {"state": CANNOT_MEASURE, "reason": None},
        "reason": None,
    }

    if not pids:
        # Nothing was read, so nothing is invented: no provider, no guess, no zero.
        block.update(_empty_fields("no live foreground process for this lane"))
        block.update(_cannot_measure_env_fields(
            "no live foreground process for this lane"))
        block["reason"] = "no live foreground process for this lane"
        return block

    chosen = select_agent_process(candidates)
    if chosen is None:
        block["pid"] = list(pids)[0]
        block.update(_empty_fields(
            f"none of {len(pids)} candidate pid(s) carries {AGENT_DIR_ENV}: "
            "no pi child among them"))
        block.update(_cannot_measure_env_fields(
            f"no pi child selected: {AGENT_DIR_ENV} absent from all {len(pids)} "
            "candidate pid(s); profile/mode are read from the selected pi child "
            "only, never from the wrapper"))
        block["reason"] = (f"{AGENT_DIR_ENV} absent from all {len(pids)} candidate pid(s)")
        return block

    block["pid"] = chosen.pid
    # profile/mode come from the selected child's env, measured before any settings
    # read: a deleted instance dir makes settings unmeasurable, not the env.
    block.update(_env_fields(chosen))
    block["agentDir"] = chosen.agent_dir
    block["settingsPath"] = os.path.join(chosen.agent_dir, SETTINGS_FILENAME)

    # A live process against a deleted instance dir: alive, and unmeasurable. The path is
    # published so the reader can see which one is gone.
    if not os.path.isdir(chosen.agent_dir):
        block.update(_empty_fields(
            f"instance dir {chosen.agent_dir} does not exist: the lane is running "
            "against a deleted instance directory"))
        block["reason"] = f"instance dir missing: {chosen.agent_dir}"
        return block

    read = (settings_provider or _default_settings_provider)(chosen.agent_dir)
    block.update(read["fields"])
    block["settingsPath"] = read.get("path") or block["settingsPath"]
    if read["error"] is not None:
        block["state"] = CANNOT_MEASURE
        block["reason"] = f"{read['error']} at {block['settingsPath']}"
        return block

    measured = [field["state"] == MEASURED for field in
                (block["provider"], block["model"], block["thinking"])]
    if all(measured):
        block["state"] = MEASURED
        return block
    # A partially read settings file is not a failure of the whole block: the fields that
    # were read keep their values, and the block says which ones did not.
    block["state"] = MEASURED if any(measured) else CANNOT_MEASURE
    unmeasured = [name for name, field in
                  (("provider", block["provider"]), ("model", block["model"]),
                   ("thinking", block["thinking"]))
                  if field["state"] != MEASURED]
    block["reason"] = (f"partially measured; not measured: {', '.join(unmeasured)}")
    return block


def _default_settings_provider(agent_dir: str) -> dict[str, Any]:
    return read_settings(agent_dir, policy=guard.Policy())


def candidates_for_pids(pids: Sequence[int], *, proc_root: str = "/proc",
                        policy: guard.Policy | None = None) -> tuple[Candidate, ...]:
    """Read one ``/proc`` observation per candidate pid, allowlisted.

    A pid whose ``environ`` or ``stat`` cannot be read still becomes a candidate, with
    ``env={}`` and ``starttime=None``: an unreadable row is a measurement of its own, and
    dropping it would let a dead pid's neighbour be mistaken for the pi child.
    """
    from . import guard as guard_mod

    effective = policy if policy is not None else guard_mod.Policy()
    out: list[Candidate] = []
    for pid in pids:
        try:
            env = procfs.read_env(pid, effective, proc_root)
        except (guard.DeniedRead, OSError):
            env = {}
        try:
            info = procfs.read_stat(pid, effective, proc_root)
        except guard.DeniedRead:
            info = None
        out.append(Candidate(pid=pid, env=env,
                             starttime=info.starttime if info else None))
    return tuple(out)


def read_lane_model(pids: Sequence[int], *, proc_root: str = "/proc",
                    policy: guard.Policy | None = None) -> dict[str, Any]:
    """The default provider body: pids in, ``laneModel`` evidence out."""
    return lane_model(pids, candidates=candidates_for_pids(pids, proc_root=proc_root,
                                                           policy=policy))


#: Re-exported so a test can build the fixture mapping without importing procfs twice.
ENV_ALLOWLIST = procfs.ENV_ALLOWLIST