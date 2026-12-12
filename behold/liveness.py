"""Lane liveness for the Behold daemon: one derivation, published as a snapshot.

Operator decision 2026-12-03 (~02:56 EST) overrides Behold's earlier no-daemon /
no-liveness rule. The *roster* stays read-only and derive-on-demand: ``behold roster``
never imports or needs this module. This module is the one part of Behold that runs
continuously, and it writes exactly one file: the published snapshot.

Signals, in the order they decide:

1. **Process liveness** — the pane's live foreground pid, read from herdr *now* and
   checked in ``/proc``. A pid from a record is never trusted; that is how a dead lane
   keeps looking alive.
2. **Session activity** — the pi session JSONL's last timestamped entry, parsed by
   :mod:`behold.session` (``load_tail`` feeds the same ``_compact`` parser as the
   roster; ``last_entry_ts()``, ``turn_span()`` and ``last_entry_kind()``). No second
   parser lives here.
3. **Worktree activity** — the newest mtime under the lane's checkout, bounded by
   depth, entry count and a deadline. ``.git`` and ``node_modules`` are never entered;
   generated stores (``target``, ``.venv``, caches) are skipped as well, because a
   deadlocked build can touch them without making progress. The path is
   ``worktree.checkout_path`` when herdr reports one; a jj workspace publishes no
   worktree record, so its path is the cwd of the workspace's panes (recorded as
   ``worktreePathSource`` in the published evidence).
4. **Process-tree CPU delta** between ticks, summed over the pane's foreground tree.

Screen/PTY output is **not** an input. The only screen-derived value read is herdr's own
``agent_status``, and only to decide whether a quiet lane is *claiming* to work (stuck)
or is genuinely idle. A spinner animating is the chrome that lied in the incident.

The long-tool-call trap is why signal 4 exists: pi records the assistant message that
starts a tool call and writes nothing until the tool returns, so a legitimate 10-minute
``go test`` looks exactly like a stall to session age alone. Its children burn CPU.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass, field as dc_field, replace
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import guard, lane_model, pane_content, rss, session, stall, util
from .sources import Paths, herdr, herdr_capture, repo

SCHEMA_VERSION = 1
SOURCE = "behold-daemon"
LIVENESS_FILENAME = "liveness.json"
DEFAULT_STATE_DIR = "~/.local/state/behold"

DEFAULT_INTERVAL_S = 30.0
DEFAULT_STUCK_AFTER_S = 3600.0
DEFAULT_WORKING_WINDOW_S = 300.0
DEFAULT_CPU_EPSILON_S = 0.5
DEFAULT_CPU_EPSILON_WINDOW_S = 60.0
DEFAULT_SUSTAINED_TICKS = 2
DEFAULT_TAIL_BYTES = 256 * 1024
DEFAULT_WORKTREE_MAX_DEPTH = 3
DEFAULT_WORKTREE_MAX_ENTRIES = 1500
DEFAULT_WORKTREE_DEADLINE_S = 0.05
DEFAULT_PROCESS_INFO_TIMEOUT_S = 5.0

#: Never entered by the worktree walk. ``.git`` and ``node_modules`` are the design's
#: exclusions; the rest are generated stores that a wedged build can touch without
#: producing work, and they are large enough to exhaust the entry budget on their own.
SKIP_DIR_NAMES = frozenset({
    ".git", "node_modules", "target", ".venv", "venv", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".cache", ".next", ".turbo",
})

try:  # Linux is the support target; the fallback keeps the module importable elsewhere.
    CLK_TCK = float(os.sysconf("SC_CLK_TCK"))
except (AttributeError, OSError, ValueError):  # pragma: no cover - non-Linux fallback
    CLK_TCK = 100.0


class LivenessError(Exception):
    """A liveness read failed in a way the snapshot can name."""


def _env_number(name: str, default: float, cast: Callable[[str], Any] = float) -> Any:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return cast(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    return int(_env_number(name, default, int))


def default_output_path() -> str:
    """The published snapshot path, with deployment overrides honoured."""
    override = os.environ.get("BEHOLD_LIVENESS_PATH")
    if override and override.strip():
        return os.path.abspath(os.path.expanduser(override))
    state = os.environ.get("BEHOLD_STATE_DIR")
    base = (os.path.abspath(os.path.expanduser(state)) if state and state.strip()
            else os.path.abspath(os.path.expanduser(DEFAULT_STATE_DIR)))
    return os.path.join(base, LIVENESS_FILENAME)


@dataclass(frozen=True)
class Thresholds:
    """Classification thresholds. Defaults are argued in DECISIONS.md."""

    #: All measured signals must be quiet at least this long before a lane can be stuck.
    stuck_after_s: float = DEFAULT_STUCK_AFTER_S
    #: Any activity this recent means working, no questions asked.
    working_window_s: float = DEFAULT_WORKING_WINDOW_S
    #: CPU seconds (absolute, over ``cpu_epsilon_window_s``) that count as work.
    cpu_epsilon_s: float = DEFAULT_CPU_EPSILON_S
    cpu_epsilon_window_s: float = DEFAULT_CPU_EPSILON_WINDOW_S
    #: Consecutive quiet ticks required before publishing ``stuck``.
    sustained_ticks: int = DEFAULT_SUSTAINED_TICKS

    @classmethod
    def from_env(cls) -> "Thresholds":
        return cls(
            stuck_after_s=_env_number("BEHOLD_STUCK_AFTER_S", DEFAULT_STUCK_AFTER_S),
            working_window_s=_env_number(
                "BEHOLD_WORKING_WINDOW_S", DEFAULT_WORKING_WINDOW_S),
            cpu_epsilon_s=_env_number("BEHOLD_CPU_EPSILON_S", DEFAULT_CPU_EPSILON_S),
            cpu_epsilon_window_s=_env_number(
                "BEHOLD_CPU_EPSILON_WINDOW_S", DEFAULT_CPU_EPSILON_WINDOW_S),
            sustained_ticks=_env_int("BEHOLD_SUSTAINED_TICKS", DEFAULT_SUSTAINED_TICKS),
        )

    def cpu_busy(self, delta_s: float | None, window_s: float | None) -> bool:
        if delta_s is None or not window_s or window_s <= 0:
            return False
        epsilon = self.cpu_epsilon_s * (window_s / self.cpu_epsilon_window_s)
        return delta_s > epsilon


@dataclass(frozen=True)
class DaemonConfig:
    output_path: str = dc_field(default_factory=default_output_path)
    interval_s: float = DEFAULT_INTERVAL_S
    tail_bytes: int = DEFAULT_TAIL_BYTES
    worktree_max_depth: int = DEFAULT_WORKTREE_MAX_DEPTH
    worktree_max_entries: int = DEFAULT_WORKTREE_MAX_ENTRIES
    worktree_deadline_s: float = DEFAULT_WORKTREE_DEADLINE_S
    process_info_timeout_s: float = DEFAULT_PROCESS_INFO_TIMEOUT_S
    #: One pane's visible-content read (the content hash). Bounded like every other herdr
    #: read: a hung pane read must not hold the whole tick.
    pane_read_timeout_s: float = pane_content.DEFAULT_TIMEOUT_S
    thresholds: Thresholds = dc_field(default_factory=Thresholds.from_env)

    @classmethod
    def from_env(cls, *, output_path: str | None = None,
                 interval_s: float | None = None) -> "DaemonConfig":
        return cls(
            output_path=(output_path or default_output_path()),
            interval_s=(interval_s if interval_s is not None else
                        _env_number("BEHOLD_DAEMON_INTERVAL_S", DEFAULT_INTERVAL_S)),
            tail_bytes=_env_int("BEHOLD_SESSION_TAIL_BYTES", DEFAULT_TAIL_BYTES),
            worktree_max_depth=_env_int(
                "BEHOLD_WORKTREE_MAX_DEPTH", DEFAULT_WORKTREE_MAX_DEPTH),
            worktree_max_entries=_env_int(
                "BEHOLD_WORKTREE_MAX_ENTRIES", DEFAULT_WORKTREE_MAX_ENTRIES),
            worktree_deadline_s=_env_number(
                "BEHOLD_WORKTREE_DEADLINE_S", DEFAULT_WORKTREE_DEADLINE_S),
            process_info_timeout_s=_env_number(
                "BEHOLD_PROCESS_INFO_TIMEOUT_S", DEFAULT_PROCESS_INFO_TIMEOUT_S),
            pane_read_timeout_s=_env_number(
                "BEHOLD_PANE_READ_TIMEOUT_S", pane_content.DEFAULT_TIMEOUT_S),
            thresholds=Thresholds.from_env(),
        )


# --- process info ----------------------------------------------------------------------


@dataclass(frozen=True)
class PaneProcess:
    """The live foreground process facts herdr reports for one pane."""

    pane_id: str
    pids: tuple[int, ...]
    group_id: int | None

    @property
    def pid(self) -> int | None:
        if self.group_id is not None and self.group_id in self.pids:
            return self.group_id
        return self.pids[0] if self.pids else None


def _default_process_info_runner(argv: Sequence[str], timeout_s: float) -> tuple[int, str, str]:
    permit = guard.permit_spawn(argv, purpose="herdr-pane-process-info")
    try:
        proc = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            shell=False,
            check=False,
            env=dict(os.environ),
        )
    finally:
        permit.revoke()
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def read_pane_process_info(
    pane_id: str,
    *,
    executable: str | None = None,
    timeout_s: float = DEFAULT_PROCESS_INFO_TIMEOUT_S,
    runner: Callable[[Sequence[str], float], tuple[int, str, str]] | None = None,
) -> PaneProcess:
    """Ask herdr for the pane's *live* foreground process, never a stored pid."""
    exe = executable if executable is not None else herdr_capture.resolve_executable()
    if not exe:
        raise LivenessError("herdr-not-found")
    argv = (os.path.abspath(exe), "pane", "process-info", "--pane", pane_id)
    try:
        returncode, stdout, _stderr = (runner or _default_process_info_runner)(
            argv, timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise LivenessError("herdr-timeout") from exc
    except OSError as exc:
        raise LivenessError(f"herdr-spawn-failed:{exc.__class__.__name__}") from exc
    if returncode != 0:
        raise LivenessError(f"herdr-exit-{returncode}")
    try:
        raw = json.loads(stdout)
    except ValueError as exc:
        raise LivenessError("herdr-invalid-json") from exc
    if not isinstance(raw, dict):
        raise LivenessError("herdr-invalid-json")
    payload = raw.get("result") if isinstance(raw.get("result"), dict) else raw
    info = payload.get("process_info") if isinstance(payload, dict) else None
    if not isinstance(info, dict):
        info = payload if isinstance(payload, dict) else {}
    processes = info.get("foreground_processes")
    pids: set[int] = set()
    if isinstance(processes, list):
        for process in processes:
            if isinstance(process, dict) and isinstance(process.get("pid"), int):
                pids.add(process["pid"])
    group = info.get("foreground_process_group_id")
    group_id = group if isinstance(group, int) else None
    return PaneProcess(pane_id=pane_id, pids=tuple(sorted(pids)), group_id=group_id)


# --- /proc -----------------------------------------------------------------------------


@dataclass(frozen=True)
class ProcRow:
    ppid: int
    cpu_ticks: int
    state: str


@dataclass
class ProcTable:
    rows: dict[int, ProcRow]
    children: dict[int, list[int]]

    @classmethod
    def scan(cls, proc_root: str = "/proc") -> "ProcTable":
        """One pass over /proc: ppid, state and cumulative CPU ticks per process."""
        rows: dict[int, ProcRow] = {}
        try:
            names = os.listdir(proc_root)
        except OSError:
            return cls({}, {})
        for name in names:
            if not name.isdigit():
                continue
            try:
                with open(os.path.join(proc_root, name, "stat"), "rb") as fh:
                    raw = fh.read().decode("utf-8", "replace")
            except OSError:
                continue
            close = raw.rfind(")")
            if close < 0:
                continue
            rest = raw[close + 2:].split()
            if len(rest) < 13:
                continue
            try:
                rows[int(name)] = ProcRow(
                    ppid=int(rest[1]),
                    cpu_ticks=int(rest[11]) + int(rest[12]),
                    state=rest[0],
                )
            except (IndexError, ValueError):
                continue
        children: dict[int, list[int]] = {}
        for pid, row in rows.items():
            children.setdefault(row.ppid, []).append(pid)
        return cls(rows, children)

    def alive(self, pid: int) -> bool:
        row = self.rows.get(pid)
        # A zombie still has a /proc entry but is not running; counting it alive is how
        # a dead lane keeps its spinner.
        return row is not None and row.state not in ("Z", "X", "x")

    def tree(self, roots: Iterable[int]) -> set[int]:
        seen: set[int] = set()
        stack = [pid for pid in roots if pid in self.rows]
        while stack:
            pid = stack.pop()
            if pid in seen:
                continue
            seen.add(pid)
            stack.extend(self.children.get(pid, ()))
        return seen

    def cpu_ticks(self, roots: Iterable[int]) -> int:
        return sum(self.rows[pid].cpu_ticks for pid in self.tree(roots))

    def cpu_seconds(self, roots: Iterable[int]) -> float:
        return self.cpu_ticks(roots) / CLK_TCK


# --- worktree --------------------------------------------------------------------------


@dataclass
class WorktreeScan:
    path: str
    newest_mtime: float | None = None
    entries: int = 0
    truncated: bool = False
    error: str | None = None


def scan_worktree(
    path: str,
    *,
    max_depth: int = DEFAULT_WORKTREE_MAX_DEPTH,
    max_entries: int = DEFAULT_WORKTREE_MAX_ENTRIES,
    deadline_s: float = DEFAULT_WORKTREE_DEADLINE_S,
) -> WorktreeScan:
    """The newest mtime under ``path``, with three hard bounds and no symlink following.

    The bounds are the point: one runaway glob on this machine already took load to
    35.8. A truncated scan reports ``truncated`` rather than pretending it saw the whole
    tree, and the caller still gets the newest mtime it did see.
    """
    path = os.path.abspath(os.path.expanduser(path))
    scan = WorktreeScan(path=path)
    try:
        scan.newest_mtime = os.stat(path, follow_symlinks=False).st_mtime
    except OSError as exc:
        scan.error = f"stat_unavailable:{exc.__class__.__name__}"
        return scan
    if not os.path.isdir(path):
        scan.error = "not_a_directory"
        return scan

    started = time.perf_counter()
    stack: list[tuple[str, int]] = [(path, 0)]
    while stack:
        if time.perf_counter() - started > deadline_s:
            scan.truncated = True
            break
        current, depth = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    scan.entries += 1
                    if scan.entries > max_entries:
                        scan.truncated = True
                        break
                    try:
                        stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if scan.newest_mtime is None or stat.st_mtime > scan.newest_mtime:
                        scan.newest_mtime = stat.st_mtime
                    if depth < max_depth and entry.is_dir(follow_symlinks=False):
                        if entry.name not in SKIP_DIR_NAMES:
                            stack.append((entry.path, depth + 1))
        except OSError:
            continue
        if scan.truncated:
            break
    return scan


# --- session activity ------------------------------------------------------------------


@dataclass
class SessionActivity:
    path: str
    stat_key: tuple[int, int, int] | None = None
    last_entry_ts: float | None = None
    last_entry_kind: str | None = None
    turn_started_ts: float | None = None
    chain_state: str | None = None
    tail_bytes: int = 0
    stall_entries: tuple[session.Entry, ...] = ()
    stall_window_covered: bool = True
    error: str | None = None


def _stat_key(path: str) -> tuple[int, int, int]:
    stat = os.stat(path)
    return (stat.st_ino, stat.st_size, stat.st_mtime_ns)


# --- classification --------------------------------------------------------------------


def classify(
    *,
    alive: bool | None,
    claims_work: bool,
    session_age_s: float | None,
    worktree_age_s: float | None,
    cpu_delta_s: float | None,
    cpu_window_s: float | None,
    quiet_ticks: int,
    thresholds: Thresholds,
) -> tuple[str, int, bool]:
    """Return ``(state, quiet_ticks, cpu_busy)``.

    Pure on purpose: the daemon's clock and the fleet's stores are the only inputs, so
    both directions of the regression test can drive this without a live process.
    """
    cpu_busy = thresholds.cpu_busy(cpu_delta_s, cpu_window_s)
    if alive is False:
        return "dead", 0, cpu_busy

    recent_session = (session_age_s is not None
                      and session_age_s < thresholds.working_window_s)
    recent_worktree = (worktree_age_s is not None
                       and worktree_age_s < thresholds.working_window_s)
    if recent_session or recent_worktree or cpu_busy:
        return "working", 0, cpu_busy

    if session_age_s is None and worktree_age_s is None and cpu_delta_s is None:
        return "unknown", 0, cpu_busy

    if not claims_work:
        return "idle", 0, cpu_busy

    # The lane claims work and nothing recent happened. It can only be stuck when every
    # *measured* signal has been quiet past the threshold and the CPU delta is available
    # and idle. Missing worktree is reported, not treated as quiet; missing CPU (the
    # first tick, or an unavailable process) keeps the lane at working so a quiet tool
    # call is never called a stall on one signal.
    if session_age_s is None or session_age_s < thresholds.stuck_after_s:
        return "working", 0, cpu_busy
    if worktree_age_s is not None and worktree_age_s < thresholds.stuck_after_s:
        return "working", 0, cpu_busy
    if cpu_busy or cpu_delta_s is None:
        return "working", 0, cpu_busy

    quiet_ticks += 1
    if quiet_ticks >= max(1, thresholds.sustained_ticks):
        return "stuck", quiet_ticks, cpu_busy
    return "working", quiet_ticks, cpu_busy


@dataclass
class _CpuSample:
    ticks: int
    at: float
    roots: tuple[int, ...]


@dataclass
class _LaneMemory:
    pid: int | None = None
    cpu: _CpuSample | None = None
    quiet_ticks: int = 0


# --- the daemon ------------------------------------------------------------------------


class LivenessDaemon:
    """One tick reads the fleet, one publish writes the snapshot.

    Every external input is injectable, so the regression tests drive the real
    classification and the real snapshot writer with a fixture snapshot, a fixture
    ``/proc`` and a synthetic clock.
    """

    def __init__(
        self,
        *,
        policy: guard.Policy,
        paths: Paths,
        config: DaemonConfig | None = None,
        snapshot_loader: Callable[[], herdr.Snapshot] | None = None,
        process_info_provider: Callable[[str], PaneProcess] | None = None,
        pane_content_provider: Callable[[str], pane_content.PaneContent] | None = None,
        lane_model_provider: Callable[[Sequence[int]], Mapping[str, Any]] | None = None,
        rss_provider: Callable[[Sequence[int]], Mapping[str, Any]] | None = None,
        stall_provider: Callable[[str, Sequence[session.Entry], float], Mapping[str, Any]] | None = None,
        lease_fact_provider: Callable[[str], Any] | None = None,
        clock: Callable[[], float] = time.time,
        herdr_executable: str | None = None,
    ) -> None:
        self.policy = policy
        self.paths = paths
        self.config = config or DaemonConfig.from_env()
        self.clock = clock
        self.herdr_executable = herdr_executable
        self._snapshot_loader = snapshot_loader
        self._process_info_provider = process_info_provider
        self._pane_content_provider = pane_content_provider
        self._lane_model_provider = lane_model_provider
        self._rss_provider = rss_provider
        self._stall_provider = stall_provider
        self._lease_fact_provider = lease_fact_provider
        # A tick whose topology came from a file has no live pane behind it: a hash taken
        # there would describe a fixture, not the lane, so the evidence says so instead.
        self._pane_content_live = (
            pane_content_provider is not None
            or (snapshot_loader is None and not paths.snapshot))
        self._sessions: dict[str, SessionActivity] = {}
        self._memory: dict[str, _LaneMemory] = {}

    # -- inputs -------------------------------------------------------------------------

    def _snapshot(self) -> herdr.Snapshot:
        if self._snapshot_loader is not None:
            return self._snapshot_loader()
        if self.paths.snapshot:
            return herdr.load(self.paths.snapshot, self.policy)
        result = herdr_capture.capture(
            executable=self.herdr_executable, clock=self.clock)
        if not result.ok:
            raise LivenessError(f"{result.error}:{result.message}")
        if result.document is None:  # pragma: no cover - capture() guarantees this on ok
            raise LivenessError("herdr-empty-document")
        try:
            document, _notes = herdr_capture.normalize_snapshot(result.document)
        except herdr_capture.SnapshotShapeError as exc:
            raise LivenessError(f"herdr-unreadable-snapshot:{exc}") from exc
        return herdr.parse_document(
            document, result.source, self.policy, bytes_=result.bytes)

    def _process_info(self, pane_id: str) -> PaneProcess:
        if self._process_info_provider is not None:
            return self._process_info_provider(pane_id)
        return read_pane_process_info(
            pane_id,
            executable=self.herdr_executable,
            timeout_s=self.config.process_info_timeout_s,
        )

    def _lane_model(self, roots: Sequence[int]) -> dict[str, Any]:
        """The lane's recorded provider / model / thinking / profile / mode (swarm-pcx1, swarm-k5vn).

        Evidence only: it never reaches :func:`classify`. The facts come from the pi child
        owning ``PI_CODING_AGENT_DIR`` and from that instance's ``settings.json``; profile
        and mode come from that same child's process env, and ``profileModeMismatch``
        applies the narrow worker/leader rule over them (see :mod:`behold.lane_model`). The settings file is
        why a lane can be alive and still have no measurable model — a deleted instance
        dir answers ``cannot-measure`` with the path rather than a provider guess.
        """
        pids = tuple(roots)
        if self._lane_model_provider is not None:
            return self._lane_model_provider(pids)
        return lane_model.read_lane_model(pids, proc_root=self._proc_root())

    def _rss(self, roots: Sequence[int]) -> dict[str, Any]:
        """The lane's own pi process RSS (swarm-u9vdg). Evidence only: it never
        reaches classify. The pid is the same selected pi child laneModel names
        (see behold.rss); unmeasurable is cannot-measure, never 0.
        """
        pids = tuple(roots)
        if self._rss_provider is not None:
            return self._rss_provider(pids)
        return rss.read_lane_rss(pids, proc_root=self._proc_root())

    def _lease_fact(self, pane_id: str) -> Any:
        """The injected bead-lease fact for one lane, or None.

        Injected facts only (swarm-wr2ec): the daemon spawns no ``bd`` per
        tick. A provider failure becomes an error fact, which
        :func:`behold.stall.derive_lease` renders cannot-measure, so a
        broken lease source never reads as a fresh lease.
        """
        if self._lease_fact_provider is None:
            return None
        try:
            return self._lease_fact_provider(pane_id)
        except Exception as exc:  # a consumer-supplied fact source must not kill the tick
            return {"bead": None, "error": f"{exc.__class__.__name__}: {exc}"}

    def _stall(self, pane_id: str, path: str, activity: SessionActivity,
               now: float) -> dict[str, Any]:
        """The lane's stall evidence (swarm-wr2ec). Evidence only: it never
        reaches classify. The entries are the same bounded tail
        ``_session_activity`` already read for sessionAgeSeconds this tick
        -- no second read, no full-file read. Unmeasurable is
        cannot-measure, never ok and never 0 (see behold.stall).
        """
        lease_fact = self._lease_fact(pane_id)
        if self._stall_provider is not None:
            block = dict(
                self._stall_provider(path, tuple(activity.stall_entries), now))
            block.setdefault("lease", stall.derive_lease(lease_fact, now))
            return block
        return stall.derive(
            activity.stall_entries, now,
            turn_started_ts=activity.turn_started_ts,
            window_covered=activity.stall_window_covered,
            lease_fact=lease_fact)

    def _proc_root(self) -> str:
        return self.paths.proc_root or "/proc"

    def _pane_content(self, pane_id: str) -> pane_content.PaneContent:
        """The pane's visible-content hash for this tick (swarm-5iz6).

        This is evidence a consumer can diff, **not** a liveness signal: it never reaches
        :func:`classify`. It is one bounded ``herdr agent read --source visible``, the
        same one-shot spawn shape as the process-info read, and it is only attempted when
        this tick actually has a live pane to read.
        """
        if self._pane_content_provider is not None:
            return self._pane_content_provider(pane_id)
        if not self._pane_content_live:
            return pane_content.PaneContent(
                pane_id=pane_id,
                ok=False,
                code="no-live-pane",
                message=("this tick read a snapshot file; there is no live pane to read "
                         "for a content hash"),
                observed_at=util.iso(self.clock()),
            )
        return pane_content.read_visible(
            pane_id,
            executable=self.herdr_executable,
            timeout_s=self.config.pane_read_timeout_s,
            clock=self.clock,
        )

    def _session_activity(self, path: str) -> SessionActivity:
        try:
            key = _stat_key(path)
        except OSError as exc:
            self._sessions.pop(path, None)
            return SessionActivity(
                path=path, error=f"stat_unavailable:{exc.__class__.__name__}")
        cached = self._sessions.get(path)
        if cached is not None and cached.stat_key == key:
            return cached
        try:
            view = session.load_tail(path, self.policy, max_bytes=self.config.tail_bytes)
            turn = view.turn_span() or {}
            started = (util.parse_iso(turn.get("start"))
                       if isinstance(turn.get("start"), str) else None)
            last_ts = view.last_entry_ts()
            last_kind = view.last_entry_kind()
            if last_ts is None and view.header_ts is not None:
                # A session file that contains only its header is still a real write,
                # and its header timestamp is the last one. Reporting the age as missing
                # would turn "created, never used" into "cannot measure".
                last_ts = view.header_ts
                last_kind = "session_header"
            # Stall derivation (swarm-wr2ec) consumes this same tail: it
            # is the only session read of the tick. The window flag says
            # whether the tail reaches back across the whole error
            # window, which is what makes a zero-success count a
            # measurement instead of an absence (see behold.stall).
            start_byte = 0
            for diagnostic in view.diagnostics:
                if diagnostic.startswith("tail_start_byte:"):
                    try:
                        start_byte = int(diagnostic.split(":", 1)[1])
                    except ValueError:
                        start_byte = 0
            earliest_ts = min(
                (entry.ts for entry in view.entries if entry.ts is not None),
                default=None)
            window_covered = start_byte == 0 or (
                earliest_ts is not None
                and earliest_ts <= self.clock() - stall.ERROR_WINDOW_S)
            activity = SessionActivity(
                path=path,
                stat_key=key,
                last_entry_ts=last_ts,
                last_entry_kind=last_kind,
                turn_started_ts=started,
                chain_state=view.chain_state,
                tail_bytes=view.bytes_read,
                stall_entries=tuple(view.entries),
                stall_window_covered=window_covered,
            )
        except guard.DeniedRead:
            raise
        except (OSError, ValueError) as exc:
            activity = SessionActivity(
                path=path, stat_key=key,
                error=f"read_unavailable:{exc.__class__.__name__}")
        self._sessions[path] = activity
        return activity

    # -- one lane -----------------------------------------------------------------------

    @staticmethod
    def _session_path(agent: Mapping[str, Any], pane: Mapping[str, Any]) -> str | None:
        for record in (agent, pane):
            pin = record.get("agent_session") if isinstance(record, dict) else None
            if (isinstance(pin, dict) and pin.get("kind") == "path"
                    and isinstance(pin.get("value"), str) and pin["value"].strip()):
                return pin["value"]
        return None

    @staticmethod
    def _workspace_paths(snapshot: herdr.Snapshot,
                         workspace_id: str | None) -> tuple[tuple[str, ...], str]:
        """The workspace path the activity signal scans, and where the path came from.

        A git workspace's path is the authoritative `worktree.checkout_path`. A jj
        workspace publishes jj tokens and **no** worktree record, so its working-copy root
        is taken from the cwd of the panes herdr reports for that workspace. The fallback
        is deliberately limited to a workspace that publishes jj tokens: for a git
        workspace a pane cwd could be a subdirectory, and would weaken the signal instead
        of restoring it. Nothing is invented when neither source exists.
        """
        workspace = snapshot.workspace(workspace_id)
        worktree = workspace.get("worktree") if isinstance(workspace.get("worktree"), dict) else None
        path = worktree.get("checkout_path") if isinstance(worktree, dict) else None
        if isinstance(path, str) and path.strip():
            return (os.path.abspath(os.path.expanduser(path)),), "worktree.checkout_path"
        if repo.jj_tokens(workspace):
            paths: dict[str, None] = {}
            for pane in snapshot.panes:
                if not isinstance(pane, dict) or pane.get("workspace_id") != workspace_id:
                    continue
                cwd = pane.get("cwd")
                if isinstance(cwd, str) and cwd.strip():
                    paths.setdefault(os.path.abspath(os.path.expanduser(cwd)), None)
                if len(paths) >= 4:
                    # jj-waltz opens one pane per workspace; a workspace with many panes is
                    # not worth four more bounded scans in one tick.
                    break
            if paths:
                return tuple(paths), "pane.cwd (jj workspace: no worktree record)"
        return (), ""

    def _lane(
        self,
        agent: Mapping[str, Any],
        snapshot: herdr.Snapshot,
        proc: ProcTable,
        worktree_cache: dict[str, WorktreeScan],
        now: float,
    ) -> dict[str, Any]:
        pane_id = str(agent["pane_id"])
        pane = snapshot.pane(pane_id)
        workspace_id = agent.get("workspace_id") or pane.get("workspace_id")
        tab_id = agent.get("tab_id") or pane.get("tab_id")
        status = agent.get("agent_status")
        if not isinstance(status, str):
            status = pane.get("agent_status") if isinstance(pane.get("agent_status"), str) else None

        evidence: dict[str, Any] = {
            "pane": pane_id,
            "workspaceId": workspace_id,
            "screenStatus": status,
        }
        missing: list[str] = []
        reasons: list[str] = []

        admitted, deny_reason = self.policy.admit_lane(workspace_id, pane_id, tab_id)
        if not admitted:
            evidence["admitted"] = False
            # A held lane's content is never read. The marker is explicit so a delta
            # filter can see the lane exists and that it was withheld, rather than
            # treating a missing key as "changed" or, worse, as "unchanged".
            evidence["paneContentHash"] = None
            evidence["paneContentHashState"] = "held"
            return self._entry(
                "unknown", now, evidence,
                [f"lane held by policy: {deny_reason}"],
                [f"admission: {deny_reason}"],
            )
        evidence["admitted"] = True

        content = self._pane_content(pane_id)
        evidence.update(content.evidence())
        if not content.ok:
            missing.append(f"paneContentHash: {content.code}")

        memory = self._memory.setdefault(pane_id, _LaneMemory())

        process: PaneProcess | None = None
        try:
            process = self._process_info(pane_id)
        except (LivenessError, guard.NotAllowed) as exc:
            missing.append(f"process: {exc}")

        roots = tuple(process.pids) if process else ()
        pid = process.pid if process else None
        if pid is not None:
            evidence["pid"] = pid

        # Per-lane provider / model / thinking / profile / mode (swarm-pcx1, swarm-k5vn).
        # Read from the lane's own pi instance and its selected child's env, over the
        # pids herdr reported for THIS tick, and published with an explicit measured /
        # cannot-measure state. It is never an input to classify.
        try:
            evidence["laneModel"] = self._lane_model(roots)
        except (LivenessError, guard.NotAllowed, OSError) as exc:
            evidence["laneModel"] = {
                "state": "cannot-measure",
                "pid": pid,
                "agentDir": None,
                "settingsPath": None,
                "provider": {"state": "cannot-measure", "value": None,
                             "reason": f"lane model read failed: {exc}"},
                "model": {"state": "cannot-measure", "value": None,
                          "reason": f"lane model read failed: {exc}"},
                "thinking": {"state": "cannot-measure", "value": None,
                             "reason": f"lane model read failed: {exc}",
                             "overrides": None, "overrideUsed": False,
                             "overridesState": "cannot-measure",
                             "overridesReason": f"lane model read failed: {exc}"},
                "profile": {"state": "cannot-measure", "value": None,
                            "reason": f"lane model read failed: {exc}"},
                "mode": {"state": "cannot-measure", "value": None,
                         "reason": f"lane model read failed: {exc}"},
                "profileModeMismatch": {"state": "cannot-measure",
                                        "reason": f"lane model read failed: {exc}"},
                "reason": f"lane model read failed: {exc}",
            }
            missing.append(f"laneModel: {exc}")

        # Per-lane resident memory (swarm-u9vdg, BEHOLD-RSS-ADDENDUM-20261211).
        # VmRSS of the lane's own pi process (the same selected child laneModel
        # names), published as evidence with ok/warn/alert. Never an input to
        # classify, and never 0 when unmeasurable.
        try:
            evidence["rss"] = self._rss(roots)
        except (LivenessError, guard.NotAllowed, OSError) as exc:
            evidence["rss"] = {
                "state": "cannot-measure",
                "pid": pid,
                "rssBytes": {"state": "cannot-measure", "value": None,
                             "reason": f"rss read failed: {exc}"},
                "rssFlag": {"state": "cannot-measure", "value": None,
                            "reason": f"rss read failed: {exc}"},
                "sessionAgeSeconds": {"state": "cannot-measure",
                                      "value": None,
                                      "reason": rss.SESSION_AGE_REASON},
                "reason": f"rss read failed: {exc}",
            }
            missing.append(f"rss: {exc}")

        alive: bool | None
        if process is not None and not roots:
            alive = False
            evidence["pidAlive"] = False
            missing.append("process: herdr reports no foreground process")
        elif roots:
            # pidAlive describes the pid named in evidence, not "some process in the
            # tree". A dead group leader with a live orphan is a dead lane, and these
            # two fields must never disagree.
            alive = pid is not None and proc.alive(pid)
            evidence["pidAlive"] = alive
        else:
            alive = None

        if memory.pid != pid:
            memory.quiet_ticks = 0
            memory.cpu = None
        memory.pid = pid

        cpu_delta: float | None = None
        cpu_window: float | None = None
        if roots:
            ticks = proc.cpu_ticks(roots)
            fingerprint = tuple(sorted(roots))
            previous = memory.cpu
            if previous is not None and previous.roots == fingerprint and now > previous.at:
                cpu_window = now - previous.at
                delta = (ticks - previous.ticks) / CLK_TCK
                if delta >= 0:
                    cpu_delta = delta
            memory.cpu = _CpuSample(ticks=ticks, at=now, roots=fingerprint)
        if cpu_delta is not None and cpu_window is not None:
            evidence["treeCpuDeltaSeconds"] = round(cpu_delta, 3)
            evidence["windowSeconds"] = round(cpu_window, 3)
        else:
            missing.append("cpuDelta: needs two ticks with the same foreground pids")

        session_path = self._session_path(agent, pane)
        session_age: float | None = None
        if session_path:
            evidence["sessionPath"] = session_path
            activity = self._session_activity(session_path)
            if activity.error:
                missing.append(f"session: {activity.error}")
            elif activity.last_entry_ts is None:
                missing.append("session: no timestamped entry in the tail")
            else:
                session_age = max(0.0, now - activity.last_entry_ts)
                evidence["sessionAgeSeconds"] = round(session_age, 3)
                evidence["lastEntryAt"] = util.iso(activity.last_entry_ts)
                if activity.last_entry_kind:
                    evidence["lastEntryKind"] = activity.last_entry_kind
                if activity.chain_state == session.CHAIN_TAIL:
                    evidence["sessionRead"] = (
                        f"tail:{activity.tail_bytes} bytes; terminal facts only")
            if activity.turn_started_ts is not None:
                evidence["turnStartedAt"] = util.iso(activity.turn_started_ts)
                evidence["turnAgeSeconds"] = round(
                    max(0.0, now - activity.turn_started_ts), 3)
        else:
            missing.append("session: no agent_session path")

        # Per-lane stall evidence from the session log (swarm-wr2ec):
        # last progress, recent provider errors, and the two stalled
        # arms, published beside rss. A provider retry loop keeps the
        # session fresh, so classify reads working while this block can
        # read stalled. Evidence only: never an input to classify, and
        # cannot-measure (never ok, never 0) when the session is absent
        # or unreadable. The lease cross-check is injected facts only.
        try:
            if not session_path:
                evidence["stall"] = stall.cannot_measure_block(
                    "no agent_session path for this lane: stall cannot "
                    "be measured from a session log",
                    lease_fact=self._lease_fact(pane_id), now=now)
            elif activity.error:
                evidence["stall"] = stall.cannot_measure_block(
                    f"session unreadable ({activity.error}): stall "
                    "cannot be measured",
                    lease_fact=self._lease_fact(pane_id), now=now)
            else:
                evidence["stall"] = self._stall(
                    pane_id, session_path, activity, now)
        except (LivenessError, guard.NotAllowed, OSError) as exc:
            evidence["stall"] = stall.cannot_measure_block(
                f"stall read failed: {exc}",
                lease_fact=self._lease_fact(pane_id), now=now)
            missing.append(f"stall: {exc}")

        worktree_paths, worktree_path_source = self._workspace_paths(snapshot, workspace_id)
        worktree_age: float | None = None
        if worktree_paths:
            evidence["worktreePaths"] = list(worktree_paths)
            evidence["worktreePathSource"] = worktree_path_source
            newest: float | None = None
            for path in worktree_paths:
                scan = worktree_cache.get(path)
                if scan is None:
                    scan = scan_worktree(
                        path,
                        max_depth=self.config.worktree_max_depth,
                        max_entries=self.config.worktree_max_entries,
                        deadline_s=self.config.worktree_deadline_s,
                    )
                    worktree_cache[path] = scan
                if scan.error:
                    missing.append(f"worktree: {path}: {scan.error}")
                elif scan.newest_mtime is not None:
                    newest = (scan.newest_mtime if newest is None
                              else max(newest, scan.newest_mtime))
            if newest is not None:
                worktree_age = max(0.0, now - newest)
                evidence["worktreeAgeSeconds"] = round(worktree_age, 3)
        else:
            missing.append("worktree: no workspace worktree path and no jj workspace pane cwd")

        # One conservative number for consumers that do not want to min() the ages
        # themselves: the smallest measured quiet age. It is a bound, not a verdict.
        quiet_ages = [age for age in (session_age, worktree_age) if age is not None]
        if quiet_ages:
            evidence["quietSeconds"] = round(min(quiet_ages), 3)

        claims_work = status == "working"
        state, memory.quiet_ticks, cpu_busy = classify(
            alive=alive,
            claims_work=claims_work,
            session_age_s=session_age,
            worktree_age_s=worktree_age,
            cpu_delta_s=cpu_delta,
            cpu_window_s=cpu_window,
            quiet_ticks=memory.quiet_ticks,
            thresholds=self.config.thresholds,
        )

        thresholds = self.config.thresholds
        if state == "dead":
            reasons.append(
                f"foreground pid {pid} is not alive" if pid is not None
                else "pane has no live foreground process")
        elif state == "stuck":
            reasons.append(f"screen says {status}")
            if session_age is not None:
                reasons.append(f"no session write for {int(session_age)}s")
            if worktree_age is not None:
                reasons.append(f"no worktree write for {int(worktree_age)}s")
            if cpu_delta is not None and cpu_window is not None:
                reasons.append(
                    f"tree cpu delta {cpu_delta:.3f}s over {cpu_window:.0f}s")
        elif state == "working":
            if session_age is not None and session_age < thresholds.working_window_s:
                reasons.append(f"session write {int(session_age)}s ago")
            if worktree_age is not None and worktree_age < thresholds.working_window_s:
                reasons.append(f"worktree write {int(worktree_age)}s ago")
            if cpu_busy and cpu_delta is not None and cpu_window is not None:
                reasons.append(
                    f"tree cpu delta {cpu_delta:.3f}s over {cpu_window:.0f}s")
            if not reasons:
                reasons.append(
                    "inside the stuck grace window; no measured signal is old enough yet")
        elif state == "idle":
            reasons.append(
                f"pane alive; no activity inside {int(thresholds.working_window_s)}s; "
                f"screen status {status or 'unknown'} does not claim working")
        else:
            reasons.append("cannot measure: " + ", ".join(missing))

        return self._entry(state, now, evidence, reasons, missing)

    @staticmethod
    def _entry(
        state: str,
        now: float,
        evidence: dict[str, Any],
        reasons: list[str],
        missing: list[str],
    ) -> dict[str, Any]:
        return {
            "state": state,
            "observedAt": util.iso(now),
            "evidence": evidence,
            "reasons": reasons,
            "missing": missing,
        }

    # -- tick / publish -----------------------------------------------------------------

    def tick(self) -> dict[str, Any]:
        now = self.clock()
        snapshot = self._snapshot()
        # The daemon's holds come from the transport's own published content policy, the
        # same way the roster's do: a lane herdr refuses to serve content for must not be
        # published as a measured lane. herdr is asked once per tick, so this follows
        # that one answer rather than keeping a second policy beside it.
        raw = snapshot.raw if isinstance(snapshot.raw, dict) else {}
        try:
            self.policy.adopt_content_policy(raw.get("content_policy"))
        except guard.ContentPolicyError as exc:
            raise LivenessError(f"herdr-content-policy:{exc}") from exc
        proc_root = self.paths.proc_root or "/proc"
        proc = ProcTable.scan(proc_root)
        worktree_cache: dict[str, WorktreeScan] = {}
        lanes: dict[str, dict[str, Any]] = {}
        for agent in snapshot.agents:
            if not isinstance(agent, dict):
                continue
            pane_id = agent.get("pane_id")
            if not isinstance(pane_id, str) or not pane_id:
                continue
            lanes[pane_id] = self._lane(agent, snapshot, proc, worktree_cache, now)
        return {
            "schemaVersion": SCHEMA_VERSION,
            "observedAt": util.iso(now),
            "source": SOURCE,
            "lanes": lanes,
        }

    def publish(self, document: Mapping[str, Any], path: str | None = None) -> str:
        """Atomically replace the snapshot: temp file in the same directory + rename."""
        target = os.path.abspath(os.path.expanduser(path or self.config.output_path))
        directory = os.path.dirname(target) or "."
        os.makedirs(directory, exist_ok=True)
        fd, temporary = tempfile.mkstemp(
            prefix=".liveness-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(document, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
        return target

    def run(self, *, once: bool = False,
            sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
        while True:
            document = self.tick()
            self.publish(document)
            if once:
                return document
            sleep(max(1.0, self.config.interval_s))


def config_for_args(
    *,
    output_path: str | None = None,
    interval_s: float | None = None,
    stuck_after_s: float | None = None,
    working_window_s: float | None = None,
    cpu_epsilon_s: float | None = None,
) -> DaemonConfig:
    """CLI overrides layered over the environment and the documented defaults."""
    config = DaemonConfig.from_env(output_path=output_path, interval_s=interval_s)
    thresholds = config.thresholds
    if stuck_after_s is not None:
        thresholds = replace(thresholds, stuck_after_s=stuck_after_s)
    if working_window_s is not None:
        thresholds = replace(thresholds, working_window_s=working_window_s)
    if cpu_epsilon_s is not None:
        thresholds = replace(thresholds, cpu_epsilon_s=cpu_epsilon_s)
    return replace(config, thresholds=thresholds)
