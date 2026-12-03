"""Repo detection only. **V3 removed the git and jj adapters.**

V2 shipped `git`/`jj` behind opt-in flags and disclosed that a child is not covered by the
in-process guard. The independent review then showed the decisive case: with repository
`core.fsmonitor` pointing at a helper, the *exact* allowed
`git --no-optional-locks status --porcelain=v2 --branch` still executed that helper and
wrote a file. An exact argv is not containment, and the parent audit hook cannot constrain a
child. Opt-in flags are not independent authorization for arbitrary repository helper writes.

So the capability is gone rather than merely disclosed. What remains is a pure `stat`-based
detection of `.git`/`.jj` presence (no child, no config, no hook) plus typed unknowns for
every repo-derived field, with the reason `repo-adapter-not-isolated`. When a separately
reviewed isolated execution boundary exists, the adapter can return; until then the honest
answer is "unavailable", not a number produced by an unconfined child.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field as dc_field
from typing import Any

from .. import guard

#: Every repo-derived field carries this reason in V3.
NOT_ISOLATED = guard.REPO_ADAPTER_NOT_ISOLATED

#: The workspace-level tokens herdr's jj plugins publish through workspace metadata.
#: They are *published state*, not a live jj read: no jj process is run to obtain them.
JJ_TOKEN_KEYS: tuple[str, ...] = ("jj_bookmark", "jj_change", "jj_status")


@dataclass
class RepoDetection:
    cwd: str | None
    has_git: bool
    has_jj: bool

    @property
    def kind(self) -> str:
        if self.has_git and self.has_jj:
            return "git+jj"
        if self.has_git:
            return "git"
        if self.has_jj:
            return "jj"
        return "none"

    def to_dict(self) -> dict[str, Any]:
        return {"cwd": self.cwd, "has_git": self.has_git, "has_jj": self.has_jj,
                "kind": self.kind}


def detect(cwd: str | None) -> RepoDetection:
    """Presence probe only: two `os.path.exists` calls, no child process, no config read."""
    if not cwd:
        return RepoDetection(cwd=None, has_git=False, has_jj=False)
    return RepoDetection(
        cwd=cwd,
        has_git=os.path.exists(os.path.join(cwd, ".git")),
        has_jj=os.path.exists(os.path.join(cwd, ".jj")),
    )


def detect_repo(cwd: str | None) -> str:
    """Compatibility shim for callers that only need the kind string."""
    return detect(cwd).kind


#: Workspace VCS shapes. A jj workspace and a git worktree are different objects; a
#: colocated workspace is **both**, so the shape names both halves instead of picking one.
JJ_WORKSPACE = "jj_workspace"
JJ_COLOCATED = "jj_colocated"
GIT_WORKTREE = "git_worktree"
GIT_CHECKOUT = "git_checkout"
NO_VCS_REPORTED = "none"


def jj_tokens(workspace: Mapping[str, Any] | None) -> dict[str, Any]:
    """The jj tokens a workspace published, verbatim, in a stable order.

    Values are strings in herdr protocol 22; the ``{value, expires_at}`` shape is kept
    because the snapshot adapter tolerated it and a token can be expired rather than gone.
    An unrecognised value type is dropped rather than stringified.
    """
    if not isinstance(workspace, Mapping):
        return {}
    tokens = workspace.get("tokens")
    if not isinstance(tokens, Mapping):
        return {}
    kept: dict[str, Any] = {}
    for key in JJ_TOKEN_KEYS:
        value = tokens.get(key)
        if isinstance(value, (str, Mapping)):
            kept[key] = value
    return kept


def token_parts(token: Any) -> tuple[str | None, str | None]:
    """Split a token into ``(value, expires_at)``; both are ``None`` when absent."""
    if isinstance(token, str):
        return token, None
    if isinstance(token, Mapping):
        value = token.get("value") if isinstance(token.get("value"), str) else None
        expires = token.get("expires_at") or token.get("expiresAt")
        return value, expires if isinstance(expires, str) else None
    return None, None


def token_values(tokens: Mapping[str, Any], *, as_of_epoch: float) -> tuple[dict[str, str], list[str]]:
    """Unwrap tokens and name the ones whose TTL had already passed at ``as_of_epoch``.

    A token whose value is not a string is dropped rather than stringified; a token with
    no expiry is live. This is the one implementation of token freshness: the lane field
    and the workspace inventory both use it.
    """
    from .. import util

    values: dict[str, str] = {}
    expired: list[str] = []
    for key, token in tokens.items():
        value, expires = token_parts(token)
        if value is not None:
            values[key] = value
        if expires is not None:
            ts = util.parse_iso(expires)
            if ts is not None and ts < as_of_epoch:
                expired.append(key)
    return values, expired


@dataclass(frozen=True)
class WorkspaceVcs:
    """The workspace's VCS identity, derived from the snapshot only.

    ``jj`` is non-empty when the workspace published jj tokens; ``git`` is the herdr
    worktree record when herdr reported one. Either can be present without the other, and
    both together mean a colocated jj workspace (``jj workspace add --colocate`` writes a
    Git worktree alongside the jj workspace). A plain git worktree in a colocated repo
    publishes no jj tokens and stays a git worktree only: jj does not track it.
    """

    kind: str
    jj: dict[str, Any] = dc_field(default_factory=dict)
    git: dict[str, Any] | None = None

    @property
    def has_jj(self) -> bool:
        return bool(self.jj)

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "jj": dict(self.jj) or None, "git": self.git}


def workspace_shape(workspace: Mapping[str, Any] | None) -> WorkspaceVcs:
    """Classify one ``workspaces[]`` record by the identity it actually publishes.

    Pure: two lookups on the record, no stat, no child. The jj tokens are the workspace's
    own published jj state; the worktree record is herdr's git identity. Neither is
    inferred from the other, and neither is inferred from the lane's cwd.
    """
    jj = jj_tokens(workspace)
    worktree = workspace.get("worktree") if isinstance(workspace, Mapping) else None
    git = dict(worktree) if isinstance(worktree, Mapping) else None
    if jj and git is not None:
        return WorkspaceVcs(JJ_COLOCATED, jj, git)
    if jj:
        return WorkspaceVcs(JJ_WORKSPACE, jj, None)
    if git is not None:
        linked = git.get("is_linked_worktree") is True
        return WorkspaceVcs(GIT_WORKTREE if linked else GIT_CHECKOUT, {}, git)
    return WorkspaceVcs(NO_VCS_REPORTED, {}, None)


def unavailable(field: str) -> dict[str, Any]:
    """The one shape a repo-derived field may take in V3."""
    return {
        "field": field,
        "available": False,
        "reason": NOT_ISOLATED,
        "detail": ("the git/jj adapter was removed: a child process is not confined by the "
                   "in-process read-only guard, and repository config can make even an exact "
                   "read-only argv execute a helper writer"),
    }
