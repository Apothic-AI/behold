"""Workspace inventory: every admitted workspace, described as itself.

The roster is lane-per-pane, so a workspace whose pane runs no agent — a hibernated lane, a
jj workspace opened for a shell, the container a plugin left behind — used to appear only as
one number in ``behold.snapshot.workspaces``. This section is the workspace's own typed
record: identity, VCS shape, lane coverage and herdr's raw agent status.

Three rules hold here.

1. **Derived from the one snapshot read.** No second derivation, no filesystem walk, no
   child process. A workspace's jj/git identity is what ``workspaces[]`` publishes, never
   inferred from a lane's cwd or from a ``.git``/``.jj`` stat.
2. **No liveness claim.** ``W-4`` repeats herdr's status verbatim and says what it is. A
   workspace with no agent pane has no lane, and that absence is reported as coverage, not
   as idleness.
3. **Held is withheld.** A held workspace contributes no entry at all — no label, no path,
   no counts. The block's own ``held`` count says how many were omitted.
"""

from __future__ import annotations

from typing import Any

from . import field as F
from . import guard
from .sources import herdr, repo


def _identity(workspace: dict[str, Any], *, as_of: str) -> F.Field:
    label = workspace.get("label")
    value = {
        "label": label if isinstance(label, str) else None,
        "number": workspace.get("number") if isinstance(workspace.get("number"), int) else None,
        "focused": workspace.get("focused") if isinstance(workspace.get("focused"), bool) else None,
    }
    if not isinstance(label, str):
        return F.absent("W-1", "workspace has no label", source="snapshot workspaces[].label",
                        observed_at=as_of)
    return F.present("W-1", value, source="snapshot workspaces[].label/number/focused",
                     observed_at=as_of)


def _vcs(workspace: dict[str, Any], *, as_of: str, as_of_epoch: float) -> F.Field:
    shape = repo.workspace_shape(workspace)
    if shape.kind == repo.NO_VCS_REPORTED:
        return F.absent(
            "W-2", "herdr reports neither a git worktree nor jj tokens for this workspace",
            source="snapshot workspaces[].worktree + workspaces[].tokens (jj_*)",
            observed_at=as_of,
            note=("a jj workspace whose plugin has not published tokens is indistinguishable"
                  " from a non-VCS workspace in the snapshot; nothing here is inferred from a"
                  " stat or a child"))
    worktree = shape.git
    jj_values, expired = repo.token_values(shape.jj, as_of_epoch=as_of_epoch)
    jj: dict[str, Any] = dict(jj_values)
    if expired:
        jj["expired"] = expired
    value = {
        "kind": shape.kind,
        "jj": jj or None,
        "git": {
            "repo_name": worktree.get("repo_name"),
            "repo_root": worktree.get("repo_root"),
            "checkout_path": worktree.get("checkout_path"),
            "is_linked_worktree": worktree.get("is_linked_worktree"),
            "repo_key": worktree.get("repo_key"),
        } if worktree is not None else None,
    }
    notes = {
        repo.JJ_WORKSPACE: (
            "a jj workspace: jj tokens and no git worktree record. A plain git worktree in a"
            " colocated repo publishes no jj tokens and is not a jj workspace"),
        repo.JJ_COLOCATED: (
            "colocated: a jj workspace and a git worktree are both present and are different"
            " objects, not a disagreement"),
        repo.GIT_WORKTREE: (
            "a linked git worktree: herdr's git identity only. It publishes no jj tokens, so"
            " it is not a jj workspace even when its repo is colocated"),
        repo.GIT_CHECKOUT: (
            "a git checkout (not a linked worktree): herdr's git identity only. It publishes"
            " no jj tokens, so it is not a jj workspace"),
    }
    return F.derived(
        "W-2", value,
        method=("kind = jj_colocated when workspaces[].tokens has any of "
                "jj_bookmark/jj_change/jj_status AND workspaces[].worktree is present; "
                "jj_workspace when only the tokens are; git_worktree/git_checkout when only "
                "the worktree is (is_linked_worktree selects); none otherwise"),
        source="snapshot workspaces[].tokens (jj_*) + workspaces[].worktree",
        observed_at=as_of,
        note=notes.get(shape.kind))


def _coverage(workspace: dict[str, Any], *, agent_panes: int, emitted_lanes: int,
              as_of: str) -> F.Field:
    pane_count = workspace.get("pane_count") if isinstance(workspace.get("pane_count"), int) else None
    tab_count = workspace.get("tab_count") if isinstance(workspace.get("tab_count"), int) else None
    value = {
        "pane_count": pane_count,
        "tab_count": tab_count,
        "agent_panes": agent_panes,
        "emitted_lanes": emitted_lanes,
    }
    note = ("no agent pane has a lane, so the lane roster shows none of this workspace; this"
            " entry is where it is visible") if agent_panes == 0 else None
    return F.derived(
        "W-3", value,
        method=("agent_panes = |snapshot agents[] with this workspace_id|; emitted_lanes ="
                " |lane records for this workspace in this document, after"
                " --lane/--filter/--sort|; pane_count/tab_count are herdr's declared counts"),
        source="snapshot workspaces[].pane_count/tab_count + agents[] + this run's lanes",
        observed_at=as_of,
        note=note)


def _agent_status(workspace: dict[str, Any], *, agent_panes: int, as_of: str) -> F.Field:
    status = workspace.get("agent_status")
    note = ("herdr's terminal-derived workspace status, repeated verbatim. It is not a"
            " liveness claim and Behold does not re-derive it; a workspace with no agent pane"
            " has no agent for herdr to report on")
    if isinstance(status, str) and status in herdr.AGENT_STATUSES:
        return F.present("W-4", status, source="snapshot workspaces[].agent_status",
                         observed_at=as_of, note=note)
    reason = ("herdr reports no recognised agent_status"
              + (f"; agent_panes={agent_panes}" if agent_panes == 0 else ""))
    return F.absent("W-4", reason, source="snapshot workspaces[].agent_status",
                    observed_at=as_of, note=note)


def build(snapshot: herdr.Snapshot, policy: guard.Policy,
          lanes: list[dict[str, Any]], *, as_of: str, as_of_epoch: float) -> dict[str, Any]:
    """The ``workspaces`` block: counts plus one typed record per admitted workspace."""
    agents_by_workspace: dict[str, int] = {}
    for agent in snapshot.agents:
        workspace_id = agent.get("workspace_id") if isinstance(agent, dict) else None
        if isinstance(workspace_id, str):
            agents_by_workspace[workspace_id] = agents_by_workspace.get(workspace_id, 0) + 1
    lanes_by_workspace: dict[str, int] = {}
    for lane in lanes:
        workspace_id = (lane.get("handles") or {}).get("workspace_id")
        if isinstance(workspace_id, str):
            lanes_by_workspace[workspace_id] = lanes_by_workspace.get(workspace_id, 0) + 1

    entries: list[dict[str, Any]] = []
    held = skipped = 0
    for workspace in snapshot.workspaces:
        workspace_id = workspace.get("workspace_id")
        if not guard.is_workspace_id(workspace_id):
            # A record with no canonical id cannot be checked against the holds; fail closed.
            skipped += 1
            continue
        if workspace_id in policy.denied_workspaces:
            held += 1
            continue
        agent_panes = agents_by_workspace.get(workspace_id, 0)
        fields = {
            "W-1": _identity(workspace, as_of=as_of),
            "W-2": _vcs(workspace, as_of=as_of, as_of_epoch=as_of_epoch),
            "W-3": _coverage(workspace, agent_panes=agent_panes,
                             emitted_lanes=lanes_by_workspace.get(workspace_id, 0), as_of=as_of),
            "W-4": _agent_status(workspace, agent_panes=agent_panes, as_of=as_of),
        }
        entries.append({
            "key": workspace_id,
            "handles": {
                "workspace_id": workspace_id,
                "label": workspace.get("label") if isinstance(workspace.get("label"), str) else None,
                "number": workspace.get("number") if isinstance(workspace.get("number"), int) else None,
            },
            "fields": {key: value.to_dict() for key, value in fields.items()},
        })
    return {
        "total": len(snapshot.workspaces),
        "emitted": len(entries),
        "held": held,
        "skipped": skipped,
        "source": "snapshot workspaces[] (one read; no second derivation)",
        "projection": ("workspace entries are not projected by --fields/--summary;"
                       " W-3.emitted_lanes counts the lane records this document carries"
                       " (after --lane/--filter/--sort)"),
        "entries": entries,
    }