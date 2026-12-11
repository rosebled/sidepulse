"""Notice when a Codex shell approval prompt is answered.

Codex sends PermissionRequest without a call id and has no hook for the
user's decision, so an approved command's row would stay Waiting until the
command ends. Match the request to an unambiguous PreToolUse call, then read
that call's decision from Codex's local runtime log. The log is not a stable
Codex API: an unknown format, a missing database or any doubt leaves the row
to the ordinary hooks, and nothing here may clear a different wait.

Ported from upstream's fix (inteliwear/sidepulse 43d01f2) onto the fork's
daemon monitor.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .models import HookEvent

DECISION = re.compile(
    r'op=ExecApproval \{ id: "([^"\n]+)", turn_id: Some\("([^"\n]+)"\), '
    r'decision: (approved|approved_for_session|denied|abort) \}'
)
MAX_TRACKED_CALLS = 4096


@dataclass(frozen=True)
class ApprovalWait:
    """A row waiting on one known Codex call's approval."""

    session_id: str
    turn_id: str
    call_id: str
    since_ms: int


def codex_home() -> Path:
    return Path(os.getenv("CODEX_SQLITE_HOME") or os.getenv("CODEX_HOME") or Path.home() / ".codex")


def command_identity(record: HookEvent) -> tuple[str, str, str] | None:
    """(session, turn, command hash) for a Codex Bash hook record."""
    raw = record.raw
    if record.provider != "codex" or raw.get("tool_name") != "Bash":
        return None
    tool_input = raw.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    turn = raw.get("turn_id") or record.turn_id
    if not (isinstance(command, str) and isinstance(turn, str) and turn and record.session_id):
        return None
    return record.session_id, turn, hashlib.sha256(command.encode()).hexdigest()


class CodexApprovalTracker:
    def __init__(self, home: Path | None = None) -> None:
        self.home = home
        # (session, turn, command hash) -> call ids started and not yet ended.
        self.calls: OrderedDict[tuple[str, str, str], dict[str, None]] = OrderedDict()

    def observe(self, record: HookEvent) -> ApprovalWait | None:
        """Track ``record``; for a PermissionRequest, the call it asks about."""
        identity = command_identity(record)
        if identity is None:
            return None
        call = record.raw.get("tool_use_id")
        if record.event_name == "PreToolUse" and isinstance(call, str) and call:
            calls = self.calls.setdefault(identity, {})
            calls[call] = None
            self.calls.move_to_end(identity)
            while len(self.calls) > MAX_TRACKED_CALLS:
                self.calls.popitem(last=False)
        elif record.event_name in {"PostToolUse", "PostToolUseFailure", "PermissionDenied"} and isinstance(call, str):
            self.forget(identity, call)
        elif record.event_name == "PermissionRequest":
            candidates = list(self.calls.get(identity, ()))
            if len(candidates) == 1:
                session, turn, _ = identity
                return ApprovalWait(session, turn, candidates[0], int(record.logged_at.timestamp() * 1000))
        return None

    def forget(self, identity: tuple[str, str, str], call: str) -> None:
        """Drop an answered call, so a retry of the same command is not ambiguous."""
        calls = self.calls.get(identity)
        if calls is not None:
            calls.pop(call, None)
            if not calls:
                del self.calls[identity]

    def resolved(self, wait: ApprovalWait) -> None:
        for identity in [key for key, calls in self.calls.items()
                         if key[:2] == (wait.session_id, wait.turn_id) and wait.call_id in calls]:
            self.forget(identity, wait.call_id)

    def decisions(self, waits: dict[str, ApprovalWait]) -> dict[str, bool]:
        """Each answered wait's key mapped to whether the command was approved."""
        if not waits:
            return {}
        found: dict[str, bool] = {}
        try:
            databases = list((self.home or codex_home()).glob("logs_*.sqlite"))
            if not databases:
                return {}
            path = max(databases, key=lambda path: path.stat().st_mtime_ns)
            uri = path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as db:
                db.execute("PRAGMA query_only=ON")
                for key, wait in waits.items():
                    records = db.execute(
                        "SELECT ts, ts_nanos, feedback_log_body FROM logs "
                        "WHERE thread_id = ? AND ts >= ? AND target = ? "
                        "AND feedback_log_body LIKE ? ORDER BY ts DESC, ts_nanos DESC, id DESC LIMIT 256",
                        (wait.session_id, wait.since_ms // 1000, "codex_core::session::handlers",
                         "%op=ExecApproval {%"),
                    )
                    for seconds, nanos, body in records:
                        match = DECISION.search(body or "")
                        if (not match or match.group(1, 2) != (wait.call_id, wait.turn_id)
                                or seconds * 1000 + nanos // 1_000_000 < wait.since_ms):
                            continue
                        found[key] = match.group(3).startswith("approved")
                        break
        except (OSError, sqlite3.Error):
            return found
        return found
