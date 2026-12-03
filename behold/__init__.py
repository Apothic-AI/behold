"""behold — derive-on-demand fleet roster, plus one optional liveness daemon.

The roster (``behold roster``) writes no fleet store, opens no socket and reports
nothing back to herdr/pi; it is still read-only and derive-on-demand. The optional
daemon (``behold daemon``) is the operator's 2026-12-03 override of the earlier
no-daemon design: it runs continuously and publishes ONE JSON snapshot of lane
liveness, which herdr consumes. The roster never depends on that process and never
reads its file.

The safety mechanisms are ``guard.Policy`` (privacy deny-before-read) and
``guard.enforce()`` (a fail-closed CPython audit hook); the daemon writes only its own
snapshot path, atomically.
"""

from __future__ import annotations

__all__ = ["cli", "field", "guard", "identity", "lane", "liveness", "procfs", "render", "session", "util", "watch", "workspaces"]
__version__ = "0.2.0-ft67"
