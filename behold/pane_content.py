"""Visible pane content, and the content hash checkers compare across runs.

This module is an **interface for other checkers**, not a display nicety. A delta
pre-filter reads one hash per lane and skips the full pane read for a lane whose hash did
not move, so the value's only useful property is that **equal content means an equal
value**. Everything here is shaped by that contract.

What is hashed
--------------

The bytes ``herdr agent read <pane id> --source visible --format text`` prints: the pane
tail a reader actually sees in the viewport. Not a session transcript, not scrollback
beyond the viewport, and not a sanitised variant of the tail — the hash must describe the
content readers get, so a real output change must change it.

The input construction is fixed and framing-free:

1. ``\\r\\n`` and a bare ``\\r`` become ``\\n``;
2. ANSI escape sequences are removed (CSI, OSC, single-character ESC) — they are terminal
   state, not visible characters, and a colour change is not content;
3. trailing spaces and tabs are stripped from each line (invisible line padding);
4. the **repeat badge** on a notification line is normalised: the pi TUI renders the N-th
   repeat of an identical notification as ``… ×208``, and that counter was measured to
   increment on idle/done lanes with nothing else changing. On a line that begins with a
   notification glyph (``✕ ◇ ✓ ⚠``) the trailing `` ×<digits>`` becomes `` ×N``. A changed
   message still changes the hash; only the repeat count does not;
5. trailing blank lines are dropped (empty viewport rows are not content);
6. the result is encoded as UTF-8 and hashed with **SHA-256**.

Nothing about the lane, the pane id, the tick, a timestamp, a pid or a duration enters the
hash input. Two panes showing the same text hash the same, and the same text seen twice at
different moments hashes the same. That is the stability contract, and it is why the hash
is computed from content only: a framed digest (``pane + text``, ``tick + text``) would
change while nothing did and turn every delta filter built on it into a phantom-activity
generator.

The value format
----------------

A readable pane yields ``sha256:<64 lowercase hex characters>``.

An unreadable pane yields **no hash**: :data:`UNREADABLE_MARKER`, the literal string
``unreadable``, and a typed ``code`` saying why. The marker cannot collide with a real
hash because every real value begins with the fixed prefix ``sha256:`` and the marker does
not — and it is deliberately not the hash of the empty string (the hash of ``""`` *is* a
valid ``sha256:`` value, so a consumer could not tell "nothing was read" from "the pane
was empty"). A consumer must therefore compare hashes only when the state says one was
read; two ``unreadable`` results are *not* evidence that nothing changed.

Volatile content — what this module deliberately does **not** normalise
------------------------------------------------------------------------

A working lane's visible tail contains ticking clocks (``(39s)`` -> ``(2m0s)``), spinner
frames (``⠦`` -> ``⠋``), token counters and a live status line. Those are **real visible
changes** and this module leaves them in: normalising a clock would need a content
pattern, would equate two states a reader can tell apart, and would hide the transition a
delta filter exists to catch. A *working* lane is expected to move, and a working lane is
the one a checker wants to look at anyway.

The one volatile element measured on lanes that are **not** working is pi's own repeat
badge: six idle/done lanes carried ``✕ Mode definitions changed … again ×208`` and that
counter incremented while nothing else changed (measured 2026-12-04, 67 panes over 90 s:
4 ``working`` lanes changed real output, one idle lane started working, and one ``done``
lane changed only ``×3`` -> ``×4``). That badge is chrome, so it is normalised as
described above — the one deliberate content pattern in the hash. The stability contract
is about *identical content*, and without this normalisation two idle ticks are not
identical on those lanes.

Cost
----

One ``herdr agent read --source visible`` per lane per tick: herdr's own socket read of
the viewport, a few milliseconds (measured 3 ms per pane, ~4 KB), spawnless from this
process's point of view only in the sense that no new work is added to the checker's
model context. Behold already asks herdr for the topology once per run; this is the same
one-exact-argv, one-shot, no-shell spawn shape, with its own guard purpose. Nothing here
parses a full transcript.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Sequence

from . import guard, util

#: The hash algorithm, stated in every value's prefix so a consumer never has to guess.
ALGORITHM = "sha256"

#: Every readable value begins with this. The prefix is what makes the unreadable marker
#: impossible to confuse with a real digest.
HASH_PREFIX = f"{ALGORITHM}:"

#: The marker for "no hash could be read". It matches no real value: a real value always
#: starts with :data:`HASH_PREFIX`. It is never the hash of the empty string.
UNREADABLE_MARKER = "unreadable"

#: The exact command. One subcommand family: read a pane's visible text, as text.
PANE_READ_ARGS: tuple[str, ...] = ("agent", "read")

#: ``--source visible`` is the viewport a reader sees; ``recent`` would add scrollback and
#: make the hash describe more than the visible tail.
PANE_READ_SOURCE = "visible"

#: ``--format text`` keeps the read deterministic: the ANSI variant would put terminal
#: state into the content.
PANE_READ_FORMAT = "text"

#: The purpose string the guard permit must carry (a second read shape, same rules).
PURPOSE = "herdr-pane-content-read"

#: Seconds a pane read may take. Bounded: a hung herdr must not hang the daemon tick.
DEFAULT_TIMEOUT_S = 10.0

#: A pane id is a handle, not free text: it is composed into an argv. The pattern is the
#: one herdr publishes (``<workspace>:<pane>``, e.g. ``w17:p1``).
PANE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*:p[A-Za-z0-9][A-Za-z0-9_-]*$")

#: The pi TUI renders the N-th repeat of an identical notification with a trailing
#: " ×<digits>". Measured 2026-12-04: this is the only volatile element observed on lanes
#: that were not working. It is normalised only on lines that begin with a notification
#: glyph, so a changed message still changes the hash and a "×2" inside real output is left
#: alone.
NOTIFICATION_GLYPHS = "✕◇✓⚠"
REPEAT_BADGE = " ×N"
_REPEAT_BADGE_RE = re.compile(
    r"^([ \t]*[" + re.escape(NOTIFICATION_GLYPHS) + r"][^\n]*?) ×\d+$", re.MULTILINE)

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_ESC_RE = re.compile(r"\x1b[@-_]")

#: A runner is ``(argv, timeout_s) -> (returncode, stdout, stderr)``. Tests inject one;
#: the default runner spawns the real binary under a one-shot guard permit.
Runner = Callable[[Sequence[str], float], "tuple[int, str, str]"]


def normalize_visible(text: str) -> str:
    """The exact bytes a hash is taken over. Documented in the module docstring.

    Only invisible chrome is removed: terminal escapes, line-ending spelling, trailing
    line padding and empty viewport rows. Visible characters — including a ticking clock,
    a spinner frame or a token counter — are preserved, because they are real content.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _ANSI_OSC_RE.sub("", _ANSI_CSI_RE.sub("", text))
    text = _ANSI_ESC_RE.sub("", text)
    text = _REPEAT_BADGE_RE.sub(lambda m: m.group(1) + REPEAT_BADGE, text)
    lines = [line.rstrip(" \t") for line in text.split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def content_hash(text: str) -> str:
    """``sha256:<hex>`` over :func:`normalize_visible` of ``text``.

    The empty string has a hash like any other input; callers must **not** publish it for
    an unreadable pane. :func:`read_visible` is the function that makes that distinction.
    """
    digest = hashlib.sha256(normalize_visible(text).encode("utf-8")).hexdigest()
    return HASH_PREFIX + digest


@dataclass(frozen=True)
class PaneContent:
    """One pane-content read: the hash, or a typed reason there is none."""

    pane_id: str
    ok: bool
    digest: str | None = None
    code: str | None = None
    message: str | None = None
    bytes: int = 0
    normalized_bytes: int = 0
    duration_ms: float = 0.0
    observed_at: str | None = None
    #: Whether a child process was actually spawned for this read. ``False`` for a refused
    #: pane id or a missing binary: the guard receipt must say what ran, not what was asked.
    spawned: bool = False

    @property
    def marker(self) -> str:
        """What a consumer sees for this read: the hash, or ``unreadable``."""
        return self.digest if self.ok and self.digest else UNREADABLE_MARKER

    def evidence(self) -> dict[str, object]:
        """The daemon's per-lane evidence keys for this read.

        ``paneContentHash`` is the hash or ``None``; ``paneContentHashState`` is the
        vocabulary a consumer must branch on (``present``/``unknown``). Null is not a
        sentinel a filter may compare — two ``unknown`` ticks are not "unchanged".
        """
        out: dict[str, object] = {
            "paneContentHash": self.digest if self.ok else None,
            "paneContentHashState": "present" if self.ok else "unknown",
        }
        if not self.ok:
            out["paneContentHashMarker"] = UNREADABLE_MARKER
            out["paneContentHashReason"] = (
                f"{self.code}: {self.message}" if self.message else self.code)
        return out

    def to_dict(self) -> dict[str, object]:
        return {
            "pane": self.pane_id,
            "ok": self.ok,
            "algorithm": ALGORITHM,
            "hash": self.digest,
            "marker": self.marker,
            "code": self.code,
            "message": self.message,
            "bytes": self.bytes,
            "normalized_bytes": self.normalized_bytes,
            "duration_ms": round(self.duration_ms, 3),
            "observed_at": self.observed_at,
        }


def _default_runner(argv: Sequence[str], timeout_s: float) -> tuple[int, str, str]:
    """Run one pane read under a one-shot spawn permit for its exact argv."""
    permit = guard.permit_spawn(argv, purpose=PURPOSE)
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


def read_visible(
    pane_id: str,
    *,
    executable: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    runner: Runner | None = None,
    clock: Callable[[], float] = time.time,
) -> PaneContent:
    """Read one pane's visible text and hash it.

    Never raises for a real-world failure: an unreadable pane is a typed result with
    :data:`UNREADABLE_MARKER`, because a checker wants a per-lane value for every lane,
    not an exception that loses the rest of the tick.
    """
    observed_at = util.iso(clock())
    if not PANE_ID_RE.match(pane_id or ""):
        return PaneContent(
            pane_id=pane_id,
            ok=False,
            code="invalid-pane-id",
            message="a pane id must look like <workspace>:<pane>, e.g. w17:p1",
            observed_at=observed_at,
        )
    exe = executable
    if exe is None:
        from .sources import herdr_capture  # local import: keeps the module graph shallow

        exe = herdr_capture.resolve_executable()
    if not exe:
        return PaneContent(
            pane_id=pane_id,
            ok=False,
            code="herdr-not-found",
            message="the herdr binary is not on PATH; no pane content can be read",
            observed_at=observed_at,
        )
    argv = (os.path.abspath(exe), *PANE_READ_ARGS, pane_id,
            "--source", PANE_READ_SOURCE, "--format", PANE_READ_FORMAT)
    started = time.perf_counter()
    try:
        returncode, stdout, stderr = (runner or _default_runner)(argv, timeout_s)
    except subprocess.TimeoutExpired:
        return PaneContent(
            pane_id=pane_id,
            ok=False,
            spawned=True,
            code="herdr-timeout",
            message=f"herdr agent read did not finish within {timeout_s:g}s",
            duration_ms=(time.perf_counter() - started) * 1000.0,
            observed_at=observed_at,
        )
    except OSError as exc:
        return PaneContent(
            pane_id=pane_id,
            ok=False,
            spawned=True,
            code="herdr-spawn-failed",
            message=f"herdr could not be started: {exc.strerror or exc.__class__.__name__}",
            duration_ms=(time.perf_counter() - started) * 1000.0,
            observed_at=observed_at,
        )
    duration_ms = (time.perf_counter() - started) * 1000.0
    if returncode != 0:
        return PaneContent(
            pane_id=pane_id,
            ok=False,
            spawned=True,
            code=f"herdr-exit-{returncode}",
            message=_first_line(stderr) or f"herdr agent read exited {returncode}",
            duration_ms=duration_ms,
            observed_at=observed_at,
        )
    normalized = normalize_visible(stdout)
    if not normalized.strip():
        # An empty read is not content. Hashing "" would publish a real-looking digest
        # for a pane nobody could read, and a delta filter would read it as "unchanged".
        return PaneContent(
            pane_id=pane_id,
            ok=False,
            spawned=True,
            code="herdr-empty-content",
            message="herdr returned no visible content for this pane",
            bytes=len(stdout.encode("utf-8")),
            normalized_bytes=0,
            duration_ms=duration_ms,
            observed_at=observed_at,
        )
    return PaneContent(
        pane_id=pane_id,
        ok=True,
        spawned=True,
        digest=content_hash(stdout),
        bytes=len(stdout.encode("utf-8")),
        normalized_bytes=len(normalized.encode("utf-8")),
        duration_ms=duration_ms,
        observed_at=observed_at,
    )


def _first_line(text: str, limit: int = 200) -> str | None:
    """A bounded, single-line reason: herdr's own error text, never an unbounded blob."""
    if not text:
        return None
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    if not line:
        return None
    return line if len(line) <= limit else line[: limit - 1] + "…"
