"""Per-lane resident memory (RSS), read from the lane's own pi process.

Operator decision 2026-12-11 (swarm-u9vdg, BEHOLD-RSS-ADDENDUM-20261211): behold
tracked profile/mode/provider/model/liveness but not memory, so a lane holding
~1 GB was invisible during laptop memory pressure. This module supplies the one
measured fact: VmRSS from /proc/<pid>/status of the lane's own pi process.

The mapping, in the order it decides (each step is a measured fact, never a guess):

1. Lane -> process. The same selection behold.lane_model uses (swarm-pcx1):
   among the pids herdr reported for this tick, the pi child owning
   PI_CODING_AGENT_DIR with the greatest /proc starttime. The wrapper does
   not carry that key, so it can never be measured as the lane -- its RSS is the
   wrapper's, not the lane's. Never a cwd basename, never a tab label, never
   agent_status, never a session file size.
2. RSS is VmRSS in that pid's /proc/<pid>/status, converted from kB to
   bytes. A missing status file or a status with no VmRSS line (what the
   kernel shows for a kernel thread) is cannot-measure -- never 0: zero would
   read as "this lane uses no memory", which is a false claim, not an absence.
3. Flag is a pure function of the measured bytes against two named constants:
   warn at RSS_WARN_BYTES (800 MiB) and alert at RSS_ALERT_BYTES
   (1536 MiB, the bead's "1.5GB" read as 1.5 GiB). Below warn the flag is ok.
4. Session age is not derived here. Process-start age would need a second
   clock derivation (starttime + btime + uptime) this tranche does not perform;
   the daemon already publishes sessionAgeSeconds / quietSeconds at the
   evidence top level. The block says cannot-measure rather than duplicating
   another age under a second name.

Everything here is evidence. Nothing reaches behold.liveness.classify:
the classification stays pure and unchanged, exactly as laneModel does.

Readers are injected, so the deterministic suite drives the real selection and
the real threshold rule against /proc fixtures -- no live fleet, no network.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Sequence

from . import guard, lane_model

#: The measured / cannot-measure vocabulary, shared with behold.lane_model
#: so a consumer branches on one spelling.
MEASURED = lane_model.MEASURED
CANNOT_MEASURE = lane_model.CANNOT_MEASURE

#: Flag thresholds, named once and tested at their boundaries (swarm-u9vdg).
#: 800 MiB is the bead's warn suggestion; 1536 MiB is its "1.5GB" alert read as
#: 1.5 GiB. Both are MiB-exact so a boundary test states bytes, not approximations.
RSS_WARN_BYTES = 800 * 1024 * 1024
RSS_ALERT_BYTES = 1536 * 1024 * 1024

#: The flag values published in rssFlag.state.
FLAG_OK = "ok"
FLAG_WARN = "warn"
FLAG_ALERT = "alert"

#: Why sessionAgeSeconds is cannot-measure inside this block. Stated once so
#: every arm carries the same reason instead of four paraphrases.
SESSION_AGE_REASON = (
    "process start age is not derived in this tranche; the daemon publishes "
    "sessionAgeSeconds/quietSeconds at the evidence top level")


def rss_flag(rss_bytes: int | None) -> str:
    """The flag for a measured RSS, pure. None (unmeasured) is cannot-measure."""
    if rss_bytes is None:
        return CANNOT_MEASURE
    if rss_bytes >= RSS_ALERT_BYTES:
        return FLAG_ALERT
    if rss_bytes >= RSS_WARN_BYTES:
        return FLAG_WARN
    return FLAG_OK


def parse_vm_rss_kib(status_text: str) -> int | None:
    """VmRSS from a /proc/<pid>/status body, in bytes. None if absent.

    The line is "VmRSS:" followed by the value in kB. Anything that does not
    parse to a non-negative integer in kB is absent, not zero.
    """
    for line in status_text.splitlines():
        if not line.startswith("VmRSS:"):
            continue
        parts = line.split()
        if len(parts) < 2:
            return None
        try:
            kib = int(parts[1])
        except ValueError:
            return None
        return kib * 1024 if kib >= 0 else None
    return None


def read_status_rss(pid: int, *, proc_root: str = "/proc",
                    policy: guard.Policy | None = None) -> int | None:
    """One pid's VmRSS in bytes, or None when its status cannot be read."""
    effective = policy if policy is not None else guard.Policy()
    path = os.path.join(proc_root, str(pid), "status")
    try:
        text = guard.read_text(path, effective, "proc-status")
    except (OSError, guard.DeniedRead):
        return None
    return parse_vm_rss_kib(text)


def _cannot(reason: str, pid: int | None) -> dict[str, Any]:
    return {
        "state": CANNOT_MEASURE,
        "pid": pid,
        "rssBytes": {"state": CANNOT_MEASURE, "value": None, "reason": reason},
        "rssFlag": {"state": CANNOT_MEASURE, "value": None, "reason": reason},
        "sessionAgeSeconds": {"state": CANNOT_MEASURE, "value": None,
                              "reason": SESSION_AGE_REASON},
        "reason": reason,
    }


def lane_rss(pids: Sequence[int], *, candidates: Sequence[lane_model.Candidate],
             proc_root: str = "/proc", policy: guard.Policy | None = None,
             status_reader: Callable[[int], int | None] | None = None,
             ) -> dict[str, Any]:
    """Build the rss evidence block for one lane. Pure over its inputs.

    Selection is behold.lane_model.select_agent_process -- the identical
    rule laneModel uses, so the two blocks always name the same pid for a
    lane. status_reader defaults to a real /proc status read.
    """
    age = {"state": CANNOT_MEASURE, "value": None, "reason": SESSION_AGE_REASON}
    if not pids:
        return _cannot("no live foreground process for this lane", None)

    chosen = lane_model.select_agent_process(candidates)
    if chosen is None:
        return _cannot(
            lane_model.AGENT_DIR_ENV + " absent from all " + str(len(pids)) +
            " candidate pid(s): no pi child among them", list(pids)[0])

    reader = status_reader or (
        lambda pid: read_status_rss(pid, proc_root=proc_root, policy=policy))
    value = reader(chosen.pid)
    if value is None:
        return _cannot(
            "VmRSS unreadable for selected pi child (pid " + str(chosen.pid) +
            "): " + proc_root + "/" + str(chosen.pid) +
            "/status missing or without a VmRSS line",
            chosen.pid)

    flag = rss_flag(value)
    return {
        "state": MEASURED,
        "pid": chosen.pid,
        "rssBytes": {"state": MEASURED, "value": value, "reason": None},
        "rssFlag": {"state": flag, "value": flag,
                    "reason": ("rss " + str(value) + " bytes vs warn " +
                               str(RSS_WARN_BYTES) + " / alert " +
                               str(RSS_ALERT_BYTES))},
        "sessionAgeSeconds": age,
        "reason": None,
    }


def read_lane_rss(pids: Sequence[int], *, proc_root: str = "/proc",
                  policy: guard.Policy | None = None) -> dict[str, Any]:
    """The default provider body: pids in, rss evidence out."""
    candidates = lane_model.candidates_for_pids(pids, proc_root=proc_root,
                                                policy=policy)
    return lane_rss(pids, candidates=candidates, proc_root=proc_root,
                    policy=policy)
