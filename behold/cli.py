"""behold CLI — ``behold roster``.

Exit codes
----------
0   roster rendered
2   usage error (argparse; also an unknown flag such as ``--include-todo-subjects``, a
    malformed ``--filter``/``--sort``, and an invalid ``--fields``/``--summary`` spec)
3   source error (snapshot missing/unreadable/unsupported protocol, capture failed)
4   guard violation (a write or network attempt was refused)
5   ``--lane`` did not resolve to exactly one lane (no match, or an ambiguous name). The
    diagnostic names the selector and, for an ambiguity, the candidate pane ids. An empty
    ``lanes: []`` is never returned for a selector that matched nothing.

The guard is installed for the whole run. There is no default live *discovery*: the roster
is built from one herdr snapshot plus the stores that already exist on disk, and the
snapshot is either captured directly (``herdr api snapshot``), read from a file
(``--snapshot FILE``) or read from a fixture tree (``--root DIR``).

A bare ``behold roster`` is the live run: it captures the topology from herdr and reads
the real stores. ``--snapshot FILE`` alone reads **one** file and nothing else from the
host. ``--root DIR`` reads a fixture tree.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Sequence

from . import cache as cache_mod
from . import field as F
from . import guard, identity, lane as lane_mod, pane_content, render, util, watch
from . import admission
from . import compactions
from . import workspaces as workspaces_mod
from .sources import Paths, SourceError, fleet_state, herdr, herdr_capture, pi_state, pil_roles, mode_composed

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_SOURCE = 3
EXIT_GUARD = 4
EXIT_NO_MATCH = 5

#: How the cache participates in a run.
CACHE_MODES = ("auto", "on", "off")

#: Run modes. ``fixture`` is a tree, ``snapshot`` is one file, ``live`` is the real stores.
RUN_MODES = ("fixture", "snapshot", "live")

#: A topology read from a file is called stale once it is older than this. The file's
#: mtime is weak provenance, so the roster says "stale" rather than "current".
TOPOLOGY_STALE_S = 300.0

#: Environment override for :data:`behold.cache.DERIVATION_LOCK_WAIT_S`.
DERIVATION_LOCK_WAIT_ENV = "BEHOLD_DERIVATION_LOCK_WAIT_S"


def _resolve_derivation_lock_wait_s(explicit: float | None) -> float:
    """The singleflight wait bound: explicit argument, else env, else the default.

    An unparseable or negative value falls back to the named default rather
    than failing a roster over a tuning knob.
    """
    if explicit is not None:
        return max(0.0, float(explicit))
    raw = os.environ.get(DERIVATION_LOCK_WAIT_ENV)
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return cache_mod.DERIVATION_LOCK_WAIT_S
        if value >= 0:
            return value
    return cache_mod.DERIVATION_LOCK_WAIT_S


#: Lanes built concurrently. Each lane's mode-drift check spawns a `node` one-liner whose
#: ~450 ms is almost entirely TypeScript strip + script parse, so the roster's cost used to
#: be the SUM of those waits — 29 lanes measured ~30 s of `select.poll` in cProfile
#: (swarm-6hd). The lanes are independent, so the cost is a MAX instead. One worker is the
#: safe floor: BEHOLD_BUILD_WORKERS=1 restores the old sequential path exactly.
DEFAULT_BUILD_WORKERS = 12
BUILD_WORKERS_ENV = "BEHOLD_BUILD_WORKERS"


def build_workers(count: int) -> int:
    """How many lanes to build at once, clamped to what there is to do."""
    raw = os.environ.get(BUILD_WORKERS_ENV)
    try:
        wanted = int(raw) if raw else DEFAULT_BUILD_WORKERS
    except ValueError:
        # A bad value is not worth failing a roster over; the default is the safe reading.
        wanted = DEFAULT_BUILD_WORKERS
    return max(1, min(max(1, wanted), max(1, count)))


def composed_specs(agents: Sequence[Any], ctx: Any) -> list[tuple[str, str, str | None, str | None]]:
    """Every (cwd, key) the roster will ask the composition digests for.

    Best-effort by design: a lane whose identity cannot be resolved here is simply not
    warmed and pays its subprocess during the build, as it always did. A miss costs time,
    never a verdict, so this must never raise into the roster.
    """
    specs: list[tuple[str, str]] = []
    for agent in agents:
        try:
            pane_id = agent.get("pane_id") if isinstance(agent.get("pane_id"), str) else None
            tab_id = agent.get("tab_id") if isinstance(agent.get("tab_id"), str) else None
            name, _ = herdr.pane_name(agent, ctx.snapshot.pane(pane_id), ctx.snapshot.tab(tab_id))
            ident = identity.resolve(
                agent,
                policy=ctx.policy,
                pil=ctx.pil,
                proc_root=ctx.paths.proc_root,
                loader=ctx.load_session,
                leaf_hint=ctx.leaf_hint,
                name_hint=name,
                read_sessions=ctx.read_sessions,
            )
            view = ident.session
            mode = view.mode_state() if view is not None else None
            if not mode or mode.get("customType") != "pi-mode-state.v3":
                continue
            state = mode.get("state") or {}
            cwd = view.header_cwd
            for key, recorded in (state.get("fingerprints") or {}).items():
                if not isinstance(recorded, dict):
                    continue
                path, digest = recorded.get("path"), recorded.get("digest")
                specs.append((cwd, key, path if isinstance(path, str) else None,
                              digest if isinstance(digest, str) else None))
        except Exception:  # an unresolvable lane is a cache miss, never an error
            continue
    return specs


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="behold",
        description="Read-only, derive-on-demand fleet roster (P1+P2 foundation).",
    )
    parser.add_argument("--version", action="version", version=f"behold {render.VERSION}")
    sub = parser.add_subparsers(dest="command")

    roster = sub.add_parser("roster", help="derive the roster and print it")
    roster.add_argument("--snapshot", help="herdr snapshot JSON (fixture or captured)")
    roster.add_argument("--herdr", action="store_true",
                        help="capture the live topology with `herdr api snapshot` "
                             "(the default when neither --snapshot nor --root is given)")
    roster.add_argument("--root", help="data root containing herdr/, proc/, pil/, instances/, state/")
    roster.add_argument("--live", action="store_true",
                        help="use the real store paths (the default for a bare run)")
    roster.add_argument("--cache", choices=CACHE_MODES, default="auto",
                        help="cache: auto (live runs only), on (always), off (never)")
    roster.add_argument("--cache-db",
                        help="cache database path (default: $BEHOLD_CACHE_DB or "
                             "~/.local/state/behold/behold.db)")
    roster.add_argument("--markdown", action="store_true", help="render Markdown instead of JSON")
    roster.add_argument("--json", action="store_true",
                        help="render JSON. This is the default; the flag exists so callers "
                             "state their format instead of guessing. Mutually exclusive "
                             "with --markdown")
    roster.add_argument("--full", action="store_true", help="with --markdown: every field for every lane")
    roster.add_argument("--lane", metavar="PANE_ID|NAME",
                        help="one lane, by pane id (w17:p1) or by lane/agent name "
                             "(yellowstone-leader). No match and an ambiguous name are "
                             "exit 5 with a diagnostic, never an empty lane list")
    roster.add_argument("--fields", metavar="SPEC",
                        help="project each lane to exactly these lane keys and field ids, "
                             "comma-separated (e.g. 'key,handles,H-5'; 'H-*' selects every "
                             "H field). Everything not listed is omitted, never nulled")
    roster.add_argument("--summary", action="store_true",
                        help="project to the documented supervision preset (see "
                             "behold.projection in the output and README.md); a selection, "
                             "not a complete roster")
    roster.add_argument("--filter", action="append", default=[], metavar="KEY=OP",
                        help="repeatable, e.g. --filter 'H-5.value.status=working'")
    roster.add_argument("--sort", action="append", default=[], metavar="KEY[:desc]",
                        help="repeatable; default lane key")
    roster.add_argument("--proc-root", help="explicit /proc tree to read (default: disabled; host /proc is not read)")

    roster.add_argument("--as-of", help="evaluate ages at this ISO timestamp instead of now (single-run only)")
    roster.add_argument("--watch", action="store_true", help="re-derive on input change (bounded)")
    roster.add_argument("--watch-iterations", type=int, default=2)
    roster.add_argument("--watch-interval", type=float, default=0.5)
    roster.add_argument("--watch-max-seconds", type=float, default=30.0)
    roster.add_argument("--events-file", help="herdr events file to watch (snapshot fields only)")
    roster.add_argument("--verbose", action="store_true", help="include per-source timings in stderr")
    # Deny lists are fixed by the decision; the flags exist so a test can *tighten* them.
    roster.add_argument("--deny-workspace", action="append", default=[],
                        help="additional held workspace id (never removes a default)")
    roster.add_argument("--deny-pane", action="append", default=[],
                        help="additional reserved pane id (never removes a default)")

    comp = sub.add_parser(
        "compactions",
        help="the lane compaction history: list it, backfill it from session logs, or prune it",
        description="List the recorded compactions (default), backfill a Pi session log into the "
                    "store, or prune sessions older than the retention window. Output is JSON.")
    comp.add_argument("action", nargs="?", default="list", choices=("list", "backfill", "prune"))
    comp.add_argument("paths", nargs="*", help="backfill: Pi session .jsonl files")
    comp.add_argument("--state-dir", help="behold state directory (default: $XDG_STATE_HOME/behold, "
                                          "or ~/.local/state/behold)")
    comp.add_argument("--lane", help="list: one lane by name or pane id; backfill: the lane name to record")
    comp.add_argument("--session", help="list: one Pi session id")
    comp.add_argument("--limit", type=int, default=compactions.VIEW_CAP, help="list: newest events to print")
    comp.add_argument("--days", type=int, default=compactions.RETENTION_DAYS,
                      help="prune: retention window in days")
    comp.add_argument("--dry-run", action="store_true", help="prune: report what would be removed")
    daemon = sub.add_parser(
        "daemon",
        help="publish lane liveness continuously (the one Behold process that writes)",
        description="Publish ~/.local/state/behold/liveness.json every tick."
                    " The roster never needs this process; --once is a single pass.")
    daemon.add_argument("--once", action="store_true",
                        help="run one tick, publish, print the snapshot, exit")
    daemon.add_argument("--interval", type=float,
                        help="seconds between ticks (default 30)")
    daemon.add_argument("--snapshot",
                        help="herdr snapshot JSON to read instead of a live capture")
    daemon.add_argument("--root",
                        help="fixture data root (herdr/, proc/, state/)")
    daemon.add_argument("--output",
                        help="snapshot path (default $BEHOLD_LIVENESS_PATH or "
                             "~/.local/state/behold/liveness.json)")
    daemon.add_argument("--proc-root", help="explicit /proc tree to read")
    daemon.add_argument("--stuck-after", type=float,
                        help="quiet seconds before a working lane is stuck (default 3600)")
    daemon.add_argument("--working-window", type=float,
                        help="activity inside this window means working (default 300)")
    daemon.add_argument("--cpu-epsilon", type=float,
                        help="CPU seconds over the 60s reference window that count as "
                             "work (default 0.5)")
    daemon.add_argument("--deny-workspace", action="append", default=[],
                        help="additional held workspace id (never removes a default)")
    daemon.add_argument("--deny-pane", action="append", default=[],
                        help="additional reserved pane id (never removes a default)")
    return parser


def _run_mode(args: argparse.Namespace) -> str:
    """Which kind of run this is. The bare command is a live run."""
    if args.root:
        return "fixture"
    if args.live or not args.snapshot:
        return "live"
    return "snapshot"


def _cache_mode(args: argparse.Namespace, mode: str) -> str:
    """Resolve ``--cache auto`` against the run mode.

    ``auto`` opens the cache for a live run only: an offline run (a fixture tree, or one
    snapshot file) must not touch the operator's cache unless the operator asks for it.
    """
    if args.cache in ("on", "off"):
        return args.cache
    return "on" if mode == "live" else "off"


def _cache_path(args: argparse.Namespace) -> str:
    if args.cache_db:
        return os.path.abspath(os.path.expanduser(args.cache_db))
    return cache_mod.default_db_path()


def _paths_from_args(args: argparse.Namespace) -> Paths:
    mode = _run_mode(args)
    if mode == "fixture":
        paths = Paths.for_root(args.root)
        if args.proc_root:
            paths.proc_root = args.proc_root
        return paths
    if mode == "live":
        paths = Paths.for_live()
        if args.snapshot:
            paths.snapshot = args.snapshot
        if args.proc_root:
            paths.proc_root = args.proc_root
        return paths
    # A snapshot-only run reads the snapshot and nothing from the host: no /proc, no pil
    # records, no agent dir. Host inputs are opt-in, and /proc is only read when a root or
    # --proc-root names it.
    paths = Paths(root=None)
    paths.snapshot = args.snapshot
    paths.proc_root = args.proc_root or ""
    return paths


class Runner:
    """One derivation run: snapshot + caches + lanes. Reusable by ``--watch``."""

    def __init__(self, args: argparse.Namespace, policy: guard.Policy, *,
                 snapshot: herdr.Snapshot | None = None,
                 capture: herdr_capture.CaptureResult | None = None,
                 clock: Callable[[], float] = time.time,
                 derivation_lock_wait_s: float | None = None):
        self.args = args
        self.policy = policy
        self.paths = _paths_from_args(args)
        self.mode = _run_mode(args)
        #: The wall clock this run reads. It is injected so that a watch can be driven
        #: by a synthetic one: the map's freshness and the topology's age are claims
        #: about time, and a test has to be able to move time.
        self.clock = clock
        # A watched document must age: with --watch the clock is live on every iteration, so
        # a fixed as_of is refused rather than silently frozen.
        self.as_of = util.parse_iso(args.as_of) if args.as_of else self.clock()
        self.as_of_iso = util.iso(self.as_of)
        #: The amount of the run this projection asks for. ``None`` is a full roster, which
        #: parses every session; a projection that names no session-derived field parses
        #: no session at all.
        self.projection = render.parse_projection(fields=args.fields, summary=args.summary)
        self.compactions_full = bool(getattr(args, "full", False)) or (
            self.projection is not None and "K-2" in self.projection.field_ids)
        self.read_sessions = self.projection is None or self.projection.needs_session
        #: Whether a projection excluded H-7 (a cost decision, not a field state: the
        #: projection itself omits the field; the reason only explains an H-7 that is
        #: asked for by a filter on a projected run).
        self.pane_content_projected_out = (
            self.projection is not None and "H-7" not in self.projection.field_ids)
        #: Which lanes ``--lane`` resolved to, for the Markdown single-lane sections.
        self.lane_selection: lane_mod.LaneSelection | None = None
        self.cache_mode = _cache_mode(args, self.mode)
        self.cache_requested = args.cache
        self.cache_path = _cache_path(args)
        self.cache: cache_mod.Cache | None = None
        #: The receipt of the capture this run's topology came from. A watch iteration
        #: that reuses a capture keeps the receipt: the capture happened, and the
        #: document should keep saying so.
        self.capture: herdr_capture.CaptureResult | None = capture
        self.cache_ingest: dict[str, Any] | None = None
        self.deny_file: str | None = None
        #: The admission map for this run: the deny ids plus the topology's pane->tab
        #: and pane->workspace mapping. It is published for the reporter and used by the
        #: ingester, so both refuse exactly the lanes the roster refuses.
        self.admission: admission.AdmissionMap | None = None
        #: Wait bound for the singleflight derivation lock.
        self._derivation_lock_wait_s = _resolve_derivation_lock_wait_s(
            derivation_lock_wait_s)
        #: The cross-process derivation lock for a live run, or ``None`` for an
        #: offline run (fixture tree / snapshot file / reused watch snapshot),
        #: which must not touch the operator cache directory just to lock.
        self.derivation_lock: cache_mod.DerivationLock | None = None
        #: Whether acquiring the lock waited behind another live derivation.
        self.singleflight_waited = False
        self._reused_cached_topology = False
        self._cached_topology_read: cache_mod.CacheRead | None = None
        if snapshot is None:
            self._acquire_derivation_lock()
        # The cache is opened before the snapshot is loaded: a capture writes its topology
        # into the cache, so the cache has to exist first.
        self._cache_open()
        try:
            self._finish_init(snapshot)
        except BaseException:
            # A half-built runner must not leak the flock: a failed capture or a
            # refused snapshot would otherwise wedge every follower until this
            # process exits.
            self._release_derivation_lock()
            raise

    def _finish_init(self, snapshot: herdr.Snapshot | None) -> None:
        if snapshot is not None:
            # A watch iteration reuses the snapshot the first runner captured: herdr is
            # asked once per run, not once per iteration. The snapshot keeps its own
            # observation, so reusing it is not observing it again: the map this
            # iteration publishes is stamped with the moment the topology was really
            # seen, and it ages from there.
            self.snapshot = snapshot
        elif self._reused_cached_topology:
            self.snapshot = self._snapshot_from_cache()
        else:
            self.snapshot = self._load_snapshot()
        # The holds come from the transport's own published content policy, not from this
        # component's constant (swarm-emdo). This runs BEFORE the admission map and the
        # cache's topology are built, so every refusal below is made with the same lists
        # herdr enforces; a snapshot that publishes none leaves the legacy floor in place
        # and the document records which of the two was used.
        self._adopt_content_policy()
        # The admission map is built BEFORE the topology is cached: the cached topology
        # is filtered by the policy's holds and the map's placement, so a held
        # workspace's, a reserved tab's or a reserved pane's metadata is never written.
        self.admission = self._build_admission()
        if not self._reused_cached_topology:
            # A reused topology is not re-stamped: its cached observation moment
            # stays the leader's, or the row would look freshly observed forever.
            self._cache_store_topology(self.snapshot.raw, self.snapshot.source)
        # Admission-gated pil access: no directory walk, one candidate file per admitted lane,
        # and a denied lane never reaches the open at all.
        self.pil = identity.PilAccess(self.paths.pil_dir or None, self.policy)
        # The fleet role records are a source of their own: a lane's role is never inferred
        # from its name, so it is either read here or reported absent/unknown.
        self.roles = pil_roles.RoleAccess(self.paths.roles_dir or None, self.policy)
        self.models = pi_state.model_catalog(
            [self.paths.models_registry, self.paths.models_store], self.policy)
        recent = str(self.paths.state_dir) + "/dagr/recent" if self.paths.state_dir else None
        self.dagr = fleet_state.load_dagr_runs(recent, self.policy)
        self.beads = fleet_state.load_beads(self.paths.beads_file, self.policy)

    # -- the singleflight derivation lock ------------------------------------------------

    def _acquire_derivation_lock(self) -> None:
        """Serialize live derivations fleet-wide (singleflight).

        Only a live run locks, and always — including ``--cache off``, which
        skips reading/writing the cache DB but must not bypass serialization
        (the Dec 16 overlap). Offline runs never reach here, so they never
        create the lock file in the operator cache directory.

        A follower that waited re-checks cache freshness once it holds the
        lock (:func:`behold.cache.fresh_cached_snapshot`): if the leader's
        topology row is fresh (age ``<= DEFAULT_FRESHNESS_S``) and this run's
        cache mode allows cache use, the follower reuses that topology
        instead of capturing again. ``--cache off`` never reads the cache.
        """
        if self.mode != "live":
            return
        lock = cache_mod.DerivationLock(
            cache_mod.derivation_lock_path(self.cache_path),
            wait_s=self._derivation_lock_wait_s)
        try:
            # Lock-file creation honours the same write scope as the cache family.
            with self._cache_scope():
                waited = lock.acquire()
        except cache_mod.DerivationLockTimeout as exc:
            raise SourceError(str(exc)) from exc
        self.derivation_lock = lock
        self.singleflight_waited = waited
        if waited and self.cache_mode != "off":
            fresh = cache_mod.fresh_cached_snapshot(self.cache_path, now=time.time())
            payload = fresh.value if fresh is not None else None
            if (isinstance(payload, dict) and payload.get("protocol") == 22
                    and all(isinstance(payload.get(k), list)
                            for k in ("workspaces", "tabs", "panes", "agents"))):
                self._reused_cached_topology = True
                self._cached_topology_read = fresh

    def _release_derivation_lock(self) -> None:
        lock = getattr(self, "derivation_lock", None)
        if lock is not None:
            lock.release()

    def _snapshot_from_cache(self) -> herdr.Snapshot:
        """The leader's cached topology, kept with the leader's observation moment."""
        read = self._cached_topology_read
        assert read is not None and isinstance(read.value, dict)
        snap = herdr.parse_document(read.value, "cache (singleflight reuse)", self.policy)
        epoch = read.observed_at_epoch or time.time()
        snap.observation = herdr.Observation(
            kind="cache_snapshot",
            at_epoch=epoch,
            at=read.observed_at or util.iso(epoch),
            source="cache_row",
            source_epoch=epoch)
        return snap

    # -- the snapshot -------------------------------------------------------------------

    def _load_snapshot(self) -> herdr.Snapshot:
        """The one snapshot the whole roster is built on.

        Three ways in, in this order: an explicit ``--herdr`` capture, a file
        (``--snapshot FILE`` or the fixture tree), or — when neither is given — a live
        capture from herdr.
        """
        if self.args.herdr:
            return self._capture_snapshot()
        if self.paths.snapshot:
            if not os.path.exists(self.paths.snapshot):
                raise SourceError(f"snapshot not found: {self.paths.snapshot}")
            snapshot = herdr.load(self.paths.snapshot, self.policy)
            snapshot.observation = self._file_observation()
            return snapshot
        return self._capture_snapshot()

    def _file_observation(self) -> herdr.Observation:
        """The observation of a topology that was **read from a file**.

        The file's mtime is when the topology was written, and it is the only moment a
        file can offer — anyone can set an mtime, so this provenance is weak, and the
        roster says so rather than calling the file current.

        The **observation** is the moment this run read the file: that is what the
        admission map is stamped with, because the map says "this placement was observed
        then". A watch iteration that reuses the file keeps the first read's moment.
        """
        mtime = os.path.getmtime(self.paths.snapshot) if self.paths.snapshot else None
        observed_at = self.clock()
        kind = "fixture_tree" if self.mode == "fixture" else "snapshot_file"
        return herdr.Observation(
            kind=kind,
            at_epoch=observed_at,
            at=util.iso(observed_at),
            source="file_mtime",
            source_epoch=mtime)

    # -- the transport's content policy -------------------------------------------------

    def _adopt_content_policy(self) -> None:
        """Take the content policy the snapshot published, or keep the legacy floor.

        An unreadable transport policy stops the run: herdr refuses every content read in
        that state, and a roster that carried on would publish a fleet state whose
        guardrail is down. Exit 3 (a source error) is the honest answer.
        """
        raw = self.snapshot.raw if isinstance(self.snapshot.raw, dict) else {}
        try:
            self.policy.adopt_content_policy(raw.get("content_policy"))
        except guard.ContentPolicyError as exc:
            raise SourceError(f"herdr-content-policy: {exc}") from exc

    def _capture_snapshot(self) -> herdr.Snapshot:
        """Capture the live topology with ``herdr api snapshot``.

        One child process, one exact argv, no shell, a bounded timeout. The document is
        parsed in memory: it is never written to a temporary file first.
        """
        result = herdr_capture.capture(clock=self.clock)
        self.capture = result
        if not result.ok:
            detail = f" ({result.stderr})" if result.stderr else ""
            raise SourceError(f"{result.error}: {result.message}{detail}")
        assert result.document is not None
        self.policy.record_spawn(herdr_capture.PURPOSE, " ".join(result.argv))
        # The captured document has no file behind it: the roster must not pretend there
        # is a snapshot path to re-read.
        self.paths.snapshot = None
        try:
            document, notes = herdr_capture.normalize_snapshot(result.document)
        except herdr_capture.SnapshotShapeError as exc:
            raise SourceError(f"herdr-unreadable-snapshot: {exc}") from exc
        result.notes = notes
        snapshot = herdr.parse_document(
            document, result.source, self.policy, bytes_=result.bytes)
        # The capture's own clock is the provenance: this process asked herdr, so the
        # moment it asked is the moment the topology was seen. A watch iteration that
        # reuses this snapshot keeps it — reusing a capture is not observing it again.
        snapshot.observation = herdr.Observation(
            kind="live_capture",
            at_epoch=result.captured_at_epoch,
            at=result.captured_at,
            source="capture_clock",
            source_epoch=result.captured_at_epoch)
        return snapshot

    # -- admission ---------------------------------------------------------------------

    def _build_admission(self) -> admission.AdmissionMap:
        """The admission map for this run, built from the topology and the deny policy.

        The topology contributes the pane->tab and pane->workspace mapping, so that the
        ingester can refuse a lane inside a reserved tab **before** it opens the lane's
        record -- the tab id never has to be read out of the record to be enforced.

        The map is stamped with the moment the topology was **observed**, not with the
        moment the map was written. That is the whole point: the map says "this
        placement was observed then", and a map that is re-stamped on every publication
        makes an old topology look fresh forever. A watch iteration that reuses a
        snapshot therefore publishes a map that ages from the capture, and once it is
        older than the map's lifetime the readers refuse it — which is the bound the
        map's own documentation promises.
        """
        panes: list[dict[str, Any]] = []
        for record in list(self.snapshot.panes) + list(self.snapshot.agents):
            if isinstance(record, dict):
                panes.append(record)
        observed = self.snapshot.observation
        moment = observed.at_epoch if observed.at_epoch is not None else self.clock()
        return admission.build_map(
            policy=self.policy,
            panes=panes,
            topology_revision=self._topology_revision(panes),
            captured_at_epoch=moment,
            captured_at=observed.at or util.iso(moment))

    def _topology_revision(self, panes: list[dict[str, Any]]) -> str:
        """A fingerprint of the topology this run read.

        The herdr snapshot carries no document-level revision, but every pane carries
        one. The fingerprint is over the handles and the per-pane revisions, so it
        changes when the topology changes -- which is what the admission map's freshness
        check needs.
        """
        parts = []
        for record in panes:
            parts.append("|".join(str(record.get(key) or "") for key in
                                   ("pane_id", "workspace_id", "tab_id", "revision")))
        digest = hashlib.sha256("\n".join(sorted(parts)).encode("utf-8")).hexdigest()
        return digest[:16]

    def topology_provenance(self) -> dict[str, Any]:
        """Where the topology came from, and how old it is.

        A live capture's provenance is the capture itself: this process made the call, so
        the moment it was made is known and cannot be forged. A snapshot **file** has
        only its mtime, which anyone can set, so its provenance is marked weak and the
        file can be stale -- and the roster says so rather than calling it current.

        A **reused** topology keeps the provenance it was read with. A watch iteration
        that reuses a capture reports that capture's kind, that capture's moment, and an
        age that **grows**: the topology was not seen again, and saying otherwise would
        be the same lie the map's freshness bound exists to prevent.
        """
        now = self.clock()
        observed = self.snapshot.observation
        source_epoch = observed.source_epoch
        if observed.kind == "unknown" or source_epoch is None:
            return {
                "kind": "unknown",
                "captured_at": None,
                "captured_at_source": None,
                "age_s": None,
                "stale": None,
                "protocol": self.snapshot.protocol,
                "source": self.snapshot.source,
                "note": "the topology's provenance is unknown",
            }
        age = max(0.0, now - float(source_epoch))
        stale = age > TOPOLOGY_STALE_S
        if observed.kind == "cache_snapshot":
            note = ("the topology was reused from the cache written by the live "
                    "derivation this run waited behind (singleflight reuse); its "
                    "age is the cached observation's age, not a new observation")
        elif observed.kind == "live_capture":
            note = ("the roster made this capture in this run: the moment is the "
                    "capture's own clock, not a file's mtime")
        else:
            note = ("the topology's age is the file's mtime: weak provenance, because "
                    "an mtime can be set by anyone. A stale file is reported as stale "
                    "rather than called current")
        return {
            "kind": observed.kind,
            "captured_at": observed.at,
            "captured_at_source": observed.source,
            "age_s": round(age, 3),
            "stale": stale,
            "stale_after_s": TOPOLOGY_STALE_S,
            "protocol": self.snapshot.protocol,
            "source": self.snapshot.source,
            "note": note,
        }

    # -- the cache ----------------------------------------------------------------------

    def _cache_scope(self) -> Any:
        """The narrow write scope for the cache file family."""
        path = self.cache_path
        deny = cache_mod.deny_file_path(path)
        return guard.cache_write_scope(
            [path, path + "-wal", path + "-shm", path + "-journal",
             deny,
             # The singleflight lock file beside the cache: created/opened under
             # this same scope, by live runs only (including --cache off).
             cache_mod.derivation_lock_path(path),
             # The admission map is published atomically: a temp file and a rename. The
             # temp file's name carries this process's pid, so the scope names it
             # exactly -- no pattern, no other file in the directory.
             f"{deny}.tmp.{os.getpid()}"],
            dirs=[os.path.dirname(path)] if os.path.dirname(path) else [])

    def _cache_open(self) -> None:
        if self.cache_mode == "off":
            return
        cache = cache_mod.Cache(self.cache_path)
        try:
            with self._cache_scope():
                cache.connect()
        except cache_mod.CacheError:
            # A cache written by another schema version is a hard error, not a warning:
            # the operator must know that what is on disk is not what this build expects.
            raise
        except Exception:
            cache.close()
            raise
        self.cache = cache

    def _cache_store_topology(self, document: dict[str, Any] | None, source: str) -> None:
        """Store the topology this run used.

        The row records where the topology came from — a live capture or a file — so a
        reader can tell a fresh capture from a snapshot taken out of band.

        The payload is **filtered before it is written**: the policy's holds and the
        admission map's placement decide what may be persisted, so the shared cache
        never holds the metadata of a lane the roster itself refuses. The roster's own
        output is derived from the full document, not from the cached one.
        """
        if self.cache is None or not isinstance(document, dict):
            return
        protocol = document.get("protocol")
        if not isinstance(protocol, int) or isinstance(protocol, bool):
            return
        observed = time.time()
        with self._cache_scope():
            self.cache.upsert_herdr_snapshot(
                protocol=protocol,
                seq=int(observed * 1000),
                observed_at=util.iso(observed) or "",
                observed_at_epoch=observed,
                payload=document,
                source=source,
                policy=self.policy,
                admission=self.admission)

    def ingest_cache(self) -> None:
        """Apply the pi extension's spool records to the cache.

        The deny policy is applied **before** each spool file is opened, so a held
        workspace's or a reserved pane's record is never read, let alone stored.
        """
        if self.cache is None:
            return
        inbox = cache_mod.inbox_dir_for(self.cache_path)
        with self._cache_scope():
            self.cache_ingest = self.cache.ingest_inbox(
                inbox, admission_map=self.admission, policy=self.policy)

    def publish_admission(self) -> None:
        """Publish the admission map for the reporter.

        The reporter cannot know Behold's deny list, so the roster publishes it beside
        the cache: the deny ids **and** the topology's pane->tab mapping. A reporter
        that honors the file never writes a record for a lane the roster would refuse;
        the ingest refuses such a record anyway, before opening it.
        """
        if self.cache is None or self.admission is None:
            return
        with self._cache_scope():
            self.deny_file = cache_mod.write_deny_file(self.cache_path, self.admission)

    def cache_summary(self) -> cache_mod.CacheSummary:
        # The cache freshness is judged against the real clock, not against --as-of: the
        # frozen clock of a fixture run says nothing about how old a cached value is.
        return cache_mod.summarize(
            self.cache, mode=self.cache_requested, enabled=self.cache is not None)

    def close(self) -> None:
        """Close the cache connection and release the derivation lock."""
        try:
            if self.cache is not None:
                self.cache.close()
                self.cache = None
        finally:
            self._release_derivation_lock()

    def pane_content_reader(self) -> tuple[Any, str]:
        """The H-7 reader for this run, or ``None`` and the reason there is none.

        Two conditions, both about honesty and cost: this must be a LIVE run whose
        topology was captured from the running herdr (a fixture root or a snapshot file
        has no pane behind the topology, so a hash there would describe the file), and a
        projection must not have excluded H-7. A full live roster reads it; ``--summary``
        does not.
        """
        if self.capture is None or self.mode != "live":
            return None, lane_mod.PANE_CONTENT_NOT_READ
        if self.pane_content_projected_out:
            return None, (f"{lane_mod.SKIPPED_BY_PROJECTION}: the requested projection "
                          "does not name H-7, so no pane tail was read")
        return self._read_pane_content, ""

    def _read_pane_content(self, pane_id: str) -> Any:
        """One pane read, recorded in the guard receipt when a child actually ran."""
        content = pane_content.read_visible(pane_id)
        if content.spawned:
            self.policy.record_spawn(pane_content.PURPOSE, pane_id)
        return content

    def context(self) -> lane_mod.Context:
        reader, pane_content_skip_reason = self.pane_content_reader()
        return lane_mod.Context(
            paths=self.paths,
            policy=self.policy,
            snapshot=self.snapshot,
            as_of=self.as_of,
            as_of_iso=self.as_of_iso,
            compactions_full=self.compactions_full,
            pil=self.pil,
            roles=self.roles,
            models=self.models,
            dagr=self.dagr,
            beads=self.beads,
            # The reporter cache, when it is enabled: the lane's P-11 joins against it.
            runtime_cache=self.cache,
            cache_freshness_s=cache_mod.DEFAULT_FRESHNESS_S,
            read_sessions=self.read_sessions,
            pane_content=reader,
            pane_content_skip_reason=pane_content_skip_reason,
        )

    def dependency_paths(self, built: list[Any]) -> list[str]:
        """Every store this derivation actually read, so watch can invalidate per source.

        V2 returned only the snapshot and session paths, so a profile/todos/settings/models/
        beads/cron/dagr-only change produced no new document. These are the same paths the
        adapters open, derived per lane from the admitted instance.
        """
        paths: list[str] = []
        if self.paths.snapshot:
            paths.append(self.paths.snapshot)
        if self.paths.beads_file:
            paths.append(self.paths.beads_file)
        if self.paths.models_store:
            paths.append(self.paths.models_store)
        if self.paths.models_registry:
            paths.append(self.paths.models_registry)
        if self.paths.state_dir:
            paths.append(os.path.join(self.paths.state_dir, "cron", "tasks.json"))
            paths.append(os.path.join(self.paths.state_dir, "dagr", "recent"))
        for built_lane in built:
            ident = built_lane.identity
            if ident is None or ident.session is None:
                continue
            paths.append(ident.session.path)
            if ident.pil and ident.pil.get("file"):
                paths.append(ident.pil["file"])
            if not ident.trusted:
                continue
            instance = pi_state.instance_from_agent_dir(
                ident.env.get("PI_CODING_AGENT_DIR"), self.paths.instances_dir)
            if instance and self.paths.instances_dir:
                base = os.path.join(self.paths.instances_dir, instance)
                paths.extend([
                    os.path.join(base, "pi-profile.json"),
                    os.path.join(base, "pi-profile-state.json"),
                    os.path.join(base, "pi-todo-state.json"),
                    os.path.join(base, "settings.json"),
                ])
            if self.paths.profiles_dir:
                for name in ("leader", "worker", "ask"):
                    paths.append(os.path.join(self.paths.profiles_dir, f"{name}.json"))
            if self.paths.global_mode_dir:
                paths.append(os.path.join(self.paths.global_mode_dir, "leader.json"))
                paths.append(os.path.join(self.paths.global_mode_dir, "worker.json"))
        # dedupe, keep order
        seen: set[str] = set()
        unique = []
        for path in paths:
            if path and path not in seen:
                seen.add(path)
                unique.append(path)
        return unique

    def lanes_and_inputs(self) -> tuple[list[dict[str, Any]], list[str], dict[str, str]]:
        started = time.perf_counter()
        ctx = self.context()
        agents = self.snapshot.agents
        if self.args.lane:
            # A selector answers with exactly one lane or not at all: a name that matched
            # nothing used to return an empty roster with a success exit, which reads as
            # "this fleet has no such lane".
            selection = lane_mod.select_agents(agents, self.snapshot, self.args.lane)
            self.lane_selection = selection
            agents = selection.agents
        # One `node` process per lane, ~0.5 s each of module load, so the roster's cost
        # used to be their SUM (29 lanes measured ~30 s of `select.poll` in cProfile,
        # swarm-6hd). Warm them concurrently, then build single-threaded: the build
        # touches the SQLite reporter cache, which must not cross a thread.
        warm_started = time.perf_counter()
        prewarm = mode_composed.prewarm(
            composed_specs(agents, ctx),
            permit=lambda cmd: guard.permit_spawn(cmd, purpose="mode-composed-digest"),
            workers=build_workers(len(agents)),
        )
        ctx.time("composed_prewarm", warm_started)
        self.composed_prewarm = prewarm
        built = [lane_mod.build_lane(agent, ctx) for agent in agents]
        lanes = [b.to_dict() for b in built]
        lanes = render.apply_filters(lanes, self.args.filter)
        lanes = render.apply_sort(lanes, self.args.sort)
        ctx.state_only_wall_ms = (time.perf_counter() - started) * 1000.0
        self.last_ctx = ctx
        inputs = self.dependency_paths(built)
        sessions: dict[str, str] = {}
        for b in built:
            if b.identity and b.identity.session:
                sessions[b.pane_id or ""] = b.identity.session.path
        return lanes, inputs, sessions

    def document(self, lanes: list[dict[str, Any]], ctx: lane_mod.Context) -> dict[str, Any]:
        # Role/global/profile aggregates are derived ONLY from lanes that were admitted and
        # whose ownership is verified. With none, the answer is a typed noaccess — never a
        # directory scan of every instance (which V2 did, reading held state).
        admitted_trusted = []
        for lane in lanes:
            ident = lane.get("identity") or {}
            if lane["admission"]["admitted"] and ident.get("trusted"):
                m3 = lane["fields"].get("M-3") or {}
                inst = (m3.get("value") or {}).get("instance") if isinstance(m3.get("value"), dict) else None
                if inst:
                    admitted_trusted.append(inst)
        trusted_instances = sorted(set(admitted_trusted))
        if trusted_instances:
            # Handles are derived from admitted+verified lanes FIRST; the reader is given that
            # list and constructs one path per name. It never lists the instances root, so a
            # held or foreign instance is never opened.
            global_profile = pi_state.global_profile_active(
                self.paths.instances_dir, trusted_instances, self.policy)
            global_profile["derived_from"] = {
                "lanes": "admitted+verified only",
                "instances": trusted_instances,
                "handle_source": "verified process agent-dir basename; no directory listing",
            }
            m4_state = global_profile.get("state", "present")
        else:
            # Two different reasons produce an empty set, and they are not the same fact.
            # A projection that names no session-derived field never parses a session, so no
            # identity is verified and no instance can be attributed -- that is the caller's
            # choice, not an access failure. Saying "noaccess" there would blame the machine
            # for the query, so the reason names the projection instead.
            if not self.read_sessions:
                m4_reason = (
                    f"{lane_mod.SKIPPED_BY_PROJECTION}: no session file was parsed (the "
                    f"projection names no session-derived field), so no lane's identity could "
                    f"be verified and no instance could be attributed; this is a projection "
                    f"effect, not an access denial")
            else:
                m4_reason = "noaccess: no admitted+trusted lane to attribute a global setting from"
            global_profile = {
                "activeProfile": None,
                "state": "unknown",
                "reason": m4_reason,
                "scope": "global_file",
            }
            m4_state = "unknown"
        global_block = {
            "M-4": {
                "key": "M-4",
                "state": m4_state,
                "class": "authoritative",
                "scope": "global_file",
                "value": global_profile,
                "note": ("pi-profile-state.json is ONE global file for the machine; it is never a "
                         "lane field, and it is only read when an admitted, verified lane "
                         "attributes it"),
                "privacy": 1,
            },
            "goal_config": fleet_state.goals_file(self.paths.agent_dir, self.policy),
            "beads_export": {"path": self.paths.beads_file,
                             "issues": len(self.beads)},
            "dagr_index": {"runs": len(self.dagr)},
        }
        generated = util.iso(time.time())
        workspace_block = workspaces_mod.build(
            ctx.snapshot, self.policy, lanes,
            as_of=ctx.as_of_iso, as_of_epoch=ctx.as_of)
        document = render.document(
            lanes=lanes,
            ctx=ctx,
            guard_receipt=self.policy.receipt(),
            diagnostics=ctx.diagnostics,
            generated_at=generated,
            filters=self.args.filter,
            sorts=self.args.sort or ["key"],
            global_block=global_block,
            wall_ms=getattr(ctx, "state_only_wall_ms", 0.0),
            cache=self.cache_summary().to_dict(),
            projection=self.projection,
            workspaces=workspace_block,
        )
        # How much session reading this run did, so a caller can see that a projection
        # skipped it rather than guess from the wall time.
        document["behold"]["session_reads"] = {
            "mode": "parsed" if self.read_sessions else "skipped_by_projection",
            "files_parsed": ctx.session_reads["parsed"],
            "loads_requested": ctx.session_reads["requested"],
            "deduped": ctx.session_reads["deduped"],
            "session_cache_evicted": ctx.session_reads.get("evicted", 0),
            "session_cache_retained_entries": ctx.session_reads.get(
                "retained_entries", 0),
            "note": ("one parse per distinct session file per run; a file named twice by one "
                     "lane (pin + lane record) or shared by two lanes is parsed once"
                     if self.read_sessions else
                     "no session file was parsed: the requested projection names no "
                     "session-derived field, so every session-derived field is unknown "
                     "with reason skipped_by_projection"),
        }
        if self.lane_selection is not None:
            document["behold"]["lane_selector"] = self.lane_selection.to_dict()
        if self.capture is not None:
            # The capture's own receipt: what ran, how long it took, and every note the
            # normalizer made about the document it was given.
            document["behold"]["capture"] = self.capture.to_dict()
        # The topology's provenance: where it came from, how old it is, and whether it
        # can be called current. A roster that reads a file is not reading "now".
        document["behold"]["topology"] = self.topology_provenance()
        if self.admission is not None:
            document["behold"]["admission"] = {
                "version": self.admission.version,
                "captured_at": self.admission.captured_at,
                "topology_revision": self.admission.topology_revision,
                "denied_workspaces": list(self.admission.denied_workspaces),
                "reserved_panes": list(self.admission.reserved_panes),
                "reserved_tabs": list(self.admission.reserved_tabs),
                "panes": len(self.admission.pane_tab),
                # The map's own age: the map is stamped with the moment the topology was
                # observed, so a watch iteration reports the age of the observation,
                # not the age of the republication.
                "age_s": round(self.admission.age_s(self.clock()), 3),
                "stale": self.admission.is_stale(self.clock()),
                "ingest": _published_ingest(self.cache_ingest),
            }
        return document


def _published_ingest(ingest: dict[str, Any] | None, *,
                      keep: int = render.PUBLISHED_REFUSALS) -> Any:
    """The ingest report as the *document* publishes it.

    The ingester keeps the whole refusal list, because a refusal is evidence and the
    receipts must be able to show it. The document is a different thing: on a busy spool
    that list is hundreds of long prose refusals (~90 KB on this machine), and it dominated
    a `--summary` document whose whole point is to be small. So the document carries the
    counts, the first few refusals verbatim, and an explicit `refused_omitted` — an
    omission that says how much it omitted, never a silently shorter list.
    """
    if not isinstance(ingest, dict):
        return ingest
    refused = ingest.get("refused")
    if not isinstance(refused, list) or len(refused) <= keep:
        return ingest
    published = dict(ingest)
    published["refused"] = refused[:keep]
    published["refused_total"] = len(refused)
    published["refused_omitted"] = len(refused) - keep
    return published


def _emit(text: str) -> None:
    """stdout only. The roster itself writes no file; the shell redirects if the operator
    wants one.

    The earlier ``--output`` flag was removed because a writable path inside the guarded
    process is a symlink/sibling-escape surface, and no in-process write is needed to produce
    the deliverable. The cache is the one file behold writes, and it is not a deliverable:
    it is Behold's own state, in Behold's own directory, and it can be deleted.
    """
    sys.stdout.write(text)
    if not text.endswith("\n"):
        sys.stdout.write("\n")


def _run_daemon(args: argparse.Namespace, *,
                clock: Callable[[], float] = time.time) -> int:
    """The one Behold process that runs continuously and writes a file.

    Everything the daemon reads is injected through :class:`behold.liveness.LivenessDaemon`,
    so the tests drive it with a fixture topology and a fixture ``/proc``. The roster is
    untouched: it never imports this path and never reads the published snapshot.
    """
    from . import liveness as liveness_mod

    if args.root:
        paths = Paths.for_root(args.root)
        if args.snapshot:
            paths.snapshot = args.snapshot
        if args.proc_root:
            paths.proc_root = args.proc_root
    elif args.snapshot:
        paths = Paths(root=None)
        paths.snapshot = args.snapshot
        paths.proc_root = args.proc_root or "/proc"
    else:
        paths = Paths.for_live()
        if args.proc_root:
            paths.proc_root = args.proc_root

    policy = guard.Policy(
        extra_workspaces=frozenset(args.deny_workspace),
        extra_panes=frozenset(args.deny_pane),
    )
    config = liveness_mod.config_for_args(
        output_path=args.output,
        interval_s=args.interval,
        stuck_after_s=args.stuck_after,
        working_window_s=args.working_window,
        cpu_epsilon_s=args.cpu_epsilon,
    )
    daemon = liveness_mod.LivenessDaemon(
        policy=policy, paths=paths, config=config, clock=clock)
    if not args.once:
        sys.stderr.write(
            f"behold daemon: publishing {config.output_path} every "
            f"{config.interval_s:g}s\n")
        sys.stderr.flush()
    try:
        document = daemon.run(once=args.once)
    except KeyboardInterrupt:
        return EXIT_OK
    except liveness_mod.LivenessError as exc:
        sys.stderr.write(f"behold daemon: {exc}\n")
        return EXIT_SOURCE
    except guard.DeniedRead as exc:
        sys.stderr.write(f"behold daemon: denied read: {exc}\n")
        return EXIT_GUARD
    except SourceError as exc:
        sys.stderr.write(f"behold daemon: {exc}\n")
        return EXIT_SOURCE
    if args.once:
        sys.stdout.write(json.dumps(document, indent=2, sort_keys=True) + "\n")
    return EXIT_OK


def main(argv: Sequence[str] | None = None, *,
         clock: Callable[[], float] = time.time) -> int:
    parser = build_parser()
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw:
        raw = ["roster"]
    elif raw[0] not in ("roster", "daemon", "compactions", "--version", "-h", "--help"):
        raw = ["roster", *raw]
    args = parser.parse_args(raw)
    if args.command == "compactions":
        return compactions.run_cli(args)
    if args.command == "daemon":
        return _run_daemon(args, clock=clock)
    if args.command in (None, "roster"):
        try:
            return _run_roster(args, clock=clock)
        except guard.ReadOnlyViolation as exc:
            sys.stderr.write(f"behold: read-only guard refused an action: {exc}\n")
            return EXIT_GUARD
        except guard.NetworkViolation as exc:
            sys.stderr.write(f"behold: network guard refused an action: {exc}\n")
            return EXIT_GUARD
        except lane_mod.LaneSelectorError as exc:
            # A selector that resolves to no lane, or to more than one, is answered with a
            # diagnostic and a non-zero exit. An empty lane list would be indistinguishable
            # from a fleet with no lanes.
            sys.stderr.write(f"behold: {exc.code}: {exc}\n")
            return EXIT_NO_MATCH
        except SourceError as exc:
            sys.stderr.write(f"behold: {exc}\n")
            return EXIT_SOURCE
        except guard.DeniedRead as exc:
            sys.stderr.write(f"behold: denied read: {exc}\n")
            return EXIT_GUARD
        except ValueError as exc:
            # A malformed --filter / --sort expression is a usage error, not a crash.
            sys.stderr.write(f"behold: {exc}\n")
            return EXIT_USAGE
    return EXIT_USAGE


class WatchDeriver:
    """The watch's per-iteration derivation.

    A fresh :class:`Runner` per iteration: every cached source (snapshot, models,
    settings, dagr index, beads export, runs, task files) is re-materialized, and the
    clock is read again, so both the data and the ages in the document are current.

    The **topology** is reused: herdr is asked once per run, not once per iteration.
    The reused snapshot keeps the observation it was read with, so the admission map
    this iteration publishes is stamped with the moment the topology was really seen.
    Re-using a capture is not observing it again, and the map must not pretend
    otherwise — otherwise a long-lived watch would keep an old topology looking fresh
    and the map's own 300-second bound would never apply.

    It is a class rather than a closure so that a test can drive the watch with a
    synthetic clock: the map's freshness and the topology's age are claims about time.
    """

    def __init__(self, args: argparse.Namespace, policy: guard.Policy,
                 runner: Runner, *, clock: Callable[[], float] = time.time):
        self.args = args
        self.policy = policy
        self.runner = runner
        self.clock = clock

    def __call__(self) -> tuple[dict[str, Any], list[str], dict[str, str]]:
        fresh = Runner(self.args, self.policy, snapshot=self.runner.snapshot,
                       capture=self.runner.capture, clock=self.clock)
        try:
            fresh.publish_admission()
            fresh.ingest_cache()
            lanes, inputs, sessions = fresh.lanes_and_inputs()
            ctx = fresh.last_ctx
            return fresh.document(lanes, ctx), inputs, sessions
        finally:
            fresh.close()


def _run_roster(args: argparse.Namespace, *,
                clock: Callable[[], float] = time.time) -> int:
    if args.markdown and args.json:
        sys.stderr.write(
            "behold: --json is the default format and --markdown replaces it; "
            "pass one of them\n")
        return EXIT_USAGE
    if args.watch and args.as_of:
        sys.stderr.write(
            "behold: --as-of is a single-run override and cannot be combined with --watch "
            "(a watched document must age)\n")
        return EXIT_USAGE
    if args.herdr and args.snapshot:
        sys.stderr.write(
            "behold: --herdr captures the live topology and --snapshot reads a file; "
            "they are mutually exclusive\n")
        return EXIT_USAGE
    policy = guard.Policy(
        extra_workspaces=frozenset(args.deny_workspace),
        extra_panes=frozenset(args.deny_pane),
    )
    with guard.enforce():
        runner = Runner(args, policy, clock=clock)
        try:
            return _run_roster_locked(args, policy, runner, clock=clock)
        finally:
            # Released on success, error and exception paths alike; close() is
            # idempotent, so the explicit closes in the body stay harmless.
            runner.close()
    return EXIT_OK


def _run_roster_locked(args: argparse.Namespace, policy: guard.Policy, runner: Runner, *,
                       clock: Callable[[], float] = time.time) -> int:
    # The body below keeps its former indentation: it is the former _run_roster
    # body, moved verbatim so the diff stays reviewable.
    if True:
        def _render(doc: dict[str, Any]) -> str:
            """Markdown for this run, honouring both the lane selector and the projection.

            The selector's resolved pane ids are read back from the document, so a watch
            iteration (which builds its own Runner) renders the same single lane.
            """
            selector = (doc["behold"].get("lane_selector") or {}).get("pane_ids")
            return render.to_markdown(doc, full=args.full, lane_keys=selector or None,
                                      projection=runner.projection)

        # The admission map is published BEFORE the ingest: the ingest refuses a
        # refused lane's record before opening it, and it needs the map that describes
        # this run's topology.
        runner.publish_admission()
        runner.ingest_cache()
        if not args.watch:
            lanes, _inputs, _sessions = runner.lanes_and_inputs()
            ctx = runner.last_ctx
            doc = runner.document(lanes, ctx)
            _emit(_render(doc)
                  if args.markdown else render.to_json(doc))
            runner.close()
            return EXIT_OK

        derive = WatchDeriver(args, policy, runner, clock=clock)

        def emit(doc: dict[str, Any], step: watch.WatchStep) -> None:
            doc["behold"]["watch"] = step.to_dict()
            text = _render(doc) if args.markdown else render.to_json(doc)
            _emit(text)

        steps = watch.run_watch(
            derive=derive,
            emit=emit,
            config=watch.WatchConfig(
                iterations=args.watch_iterations,
                interval_s=args.watch_interval,
                max_seconds=args.watch_max_seconds,
                events_file=args.events_file,
            ),
        )
        if args.verbose:
            for step in steps:
                sys.stderr.write(f"behold: watch {step.to_dict()}\n")
        runner.close()
        return EXIT_OK
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
