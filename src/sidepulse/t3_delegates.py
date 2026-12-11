"""Spot hook rows from T3 Code subagents running on this Mac.

A ``delegate_task`` child runs as an ordinary agent process, so its hooks look
like any other T3-hosted session. T3's own state database knows better: the
thread is a subagent (``lineage.relationshipToParent``) when delegated on the
same machine, or carries ``delegatedFrom`` when another machine sent it. This
mirrors T3's ``isDelegatedAppThread``. Threads an agent opened on request with
``t3_thread_launch`` have neither, so they still show.

The database is T3's internal projection, read-only; if its shape changes,
nothing is hidden.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .models import HookEvent
from .origin import T3CODE_THREAD_KEY, is_relayed_origin, is_t3code_origin

T3_STATE_DB = Path.home() / ".t3" / "userdata" / "statev2.sqlite"
# A session T3 hasn't recorded yet (its first hook can beat the projection) is
# looked up again after this long.
T3_UNKNOWN_RECHECK_SECONDS = 5.0
# Thread titles change (T3 names a thread after its first turn, and the user
# can rename it), so a looked-up title is read again after this long.
T3_TITLE_RECHECK_SECONDS = 30.0
# Titles T3 uses before it has named a thread.
T3_PLACEHOLDER_TITLES = frozenset({"", "new thread"})

_THREAD_BY_ID = "SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ?"
# A thread moved here from another machine starts with T3's "continue" message,
# which names the thread it came from; that copy on the other machine stays,
# finished and read-only.
_MOVED_HERE_SOURCES = (
    "SELECT json_extract(m.payload_json, '$.linkedSender.environmentId'),"
    " json_extract(m.payload_json, '$.linkedSender.threadId')"
    " FROM orchestration_v2_projection_threads t"
    " JOIN orchestration_v2_projection_messages m ON m.message_id = t.thread_id || ':continue'"
    " WHERE t.thread_id GLOB 'thread:import:*'"
)
# A thread moved from here to another machine is marked departed; its agent
# session here is left behind.
_MOVED_AWAY_SESSIONS = (
    "SELECT json_extract(p.payload_json, '$.nativeThreadRef.nativeId')"
    " FROM orchestration_v2_projection_threads t"
    " JOIN orchestration_v2_projection_provider_threads p ON p.thread_id = t.thread_id"
    " WHERE instr(t.payload_json, '\"departed\"') > 0"
    " AND json_extract(t.payload_json, '$.handoff.state') IS 'departed'"
)
_PROJECT_TITLE = "SELECT title FROM projection_projects WHERE project_id = ? AND deleted_at IS NULL"
_THREAD_BY_NATIVE_SESSION = (
    "SELECT t.payload_json FROM orchestration_v2_projection_provider_threads p"
    " JOIN orchestration_v2_projection_threads t ON t.thread_id = p.thread_id"
    " WHERE json_extract(p.payload_json, '$.nativeThreadRef.nativeId') = ?"
    " ORDER BY p.updated_at DESC LIMIT 1"
)


def is_delegated_thread(payload: dict[str, Any]) -> bool:
    lineage = payload.get("lineage")
    subagent = isinstance(lineage, dict) and lineage.get("relationshipToParent") == "subagent"
    return subagent or payload.get("delegatedFrom") is not None


class T3DelegateLookup:
    def __init__(
        self,
        state_db: Path | None = None,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.state_db = state_db or T3_STATE_DB
        self.monotonic = monotonic
        self.known: dict[str, bool] = {}
        self.unknown_checked_at: dict[str, float] = {}
        self.titles: dict[str, tuple[float, tuple[str | None, str | None]]] = {}
        # Sessions T3 runs for its own jobs (naming a thread) keep their prompt
        # as their name, which is how SidePulse knows to hide them.
        self.internal_sessions: set[str] = set()
        self.moved_checked_at: float | None = None
        self.moved_lock = threading.Lock()
        # (threads moved here: their source (environment, thread); native
        # session ids of threads moved away), replaced together.
        self.moved: tuple[frozenset[tuple[str, str]], frozenset[str]] = (frozenset(), frozenset())
        self.payloads: dict[tuple[str | None, str | None], tuple[float, dict[str, Any] | None]] = {}

    def is_delegate(self, record: HookEvent) -> bool:
        """Whether ``record`` comes from a T3 subagent on this Mac."""
        thread_id = record.raw.get(T3CODE_THREAD_KEY)
        thread_id = thread_id if isinstance(thread_id, str) and thread_id else None
        # Records replayed from Codex's rollout transcripts leave ``origin``
        # empty; the hook's own annotation is still in the payload.
        origin = record.origin or record.raw.get("agent_origin")
        return self.is_delegate_session(
            record.provider, origin if isinstance(origin, str) else None, record.session_id, thread_id,
        )

    def is_delegate_session(
        self, provider: str, origin: str | None, session_id: str | None, thread_id: str | None = None,
    ) -> bool:
        """Whether that session, hosted by T3 on this Mac, is a subagent."""
        if not thread_id and not session_id:
            return False
        key = f"{provider}:{session_id or thread_id}"
        if self.known.get(key):
            # Known from an earlier record, whatever this one says about its host.
            return True
        if not is_t3code_origin(origin) or is_relayed_origin(origin):
            return False
        if key in self.known:
            return self.known[key]
        now = self.monotonic()
        checked_at = self.unknown_checked_at.get(key)
        if checked_at is not None and now - checked_at < T3_UNKNOWN_RECHECK_SECONDS:
            return False
        payload = self._recent_payload(thread_id, session_id)
        if payload is None:
            self.unknown_checked_at[key] = now
            return False
        self.unknown_checked_at.pop(key, None)
        self.known[key] = is_delegated_thread(payload)
        return self.known[key]

    def thread_title(self, record: HookEvent, *, internal_prompt: bool = False) -> tuple[str | None, str | None]:
        """T3's thread title and project name for a local T3-hosted hook ``record``.

        Local sessions are otherwise named after their first prompt and folder,
        which for a thread moved here from another machine are T3's handoff
        message and its worktree's folder (``main``).
        """
        origin = record.origin or record.raw.get("agent_origin")
        origin = origin if isinstance(origin, str) else None
        if not is_t3code_origin(origin) or is_relayed_origin(origin):
            return None, None
        thread_id = record.raw.get(T3CODE_THREAD_KEY)
        thread_id = thread_id if isinstance(thread_id, str) and thread_id else None
        if not thread_id and not record.session_id:
            return None, None
        key = f"{record.provider}:{record.session_id}:{thread_id}"
        if internal_prompt or key in self.internal_sessions:
            self.internal_sessions.add(key)
            return None, None
        now = self.monotonic()
        cached = self.titles.get(key)
        if cached is not None and now - cached[0] < T3_TITLE_RECHECK_SECONDS:
            return cached[1]
        payload = self._recent_payload(thread_id, record.session_id)
        title = payload.get("title") if payload else None
        title = title.strip() if isinstance(title, str) else None
        if title and title.lower() in T3_PLACEHOLDER_TITLES:
            title = None
        project_id = payload.get("projectId") if payload else None
        project = self._project_title(project_id) if isinstance(project_id, str) and project_id else None
        if payload is None:
            # T3 may not have recorded the thread yet: look again soon.
            self.titles[key] = (now - T3_TITLE_RECHECK_SECONDS + T3_UNKNOWN_RECHECK_SECONDS, (None, None))
        else:
            self.titles[key] = (now, (title or None, project))
        return title or None, project

    def is_moved_copy(self, status: Any, link_target: tuple[str, str] | None) -> bool:
        """Whether a row is the copy left behind when its T3 thread moved machines.

        ``link_target`` is the (environment, thread) of a linked machine's T3 row.
        """
        self._refresh_moved()
        moved_here, moved_away = self.moved
        if link_target is not None:
            return link_target in moved_here
        origin = status.origin
        return (
            bool(status.session_id)
            and status.session_id in moved_away
            and is_t3code_origin(origin)
            and not is_relayed_origin(origin)
        )

    def _refresh_moved(self) -> None:
        # Snapshots run on several threads; one reads the database while the
        # others wait for its answer rather than use an older one.
        with self.moved_lock:
            now = self.monotonic()
            if self.moved_checked_at is not None and now - self.moved_checked_at < T3_TITLE_RECHECK_SECONDS:
                return
            if not self.state_db.exists():
                self.moved_checked_at = now
                return
            try:
                connection = sqlite3.connect(f"file:{self.state_db}?mode=ro", uri=True, timeout=0.5)
                try:
                    here = connection.execute(_MOVED_HERE_SOURCES).fetchall()
                    away = connection.execute(_MOVED_AWAY_SESSIONS).fetchall()
                finally:
                    connection.close()
            except sqlite3.Error:
                # Keep what was known and try again soon (T3 may be writing).
                self.moved_checked_at = now - T3_TITLE_RECHECK_SECONDS + T3_UNKNOWN_RECHECK_SECONDS
                return
            self.moved = (
                frozenset((env, thread) for env, thread in here if isinstance(env, str) and isinstance(thread, str)),
                frozenset(row[0] for row in away if isinstance(row[0], str) and row[0]),
            )
            self.moved_checked_at = now

    def _recent_payload(self, thread_id: str | None, session_id: str | None) -> dict[str, Any] | None:
        """``_thread_payload``, shared with the delegate check on the same record."""
        now = self.monotonic()
        cached = self.payloads.get((thread_id, session_id))
        if cached is not None and now - cached[0] < T3_UNKNOWN_RECHECK_SECONDS:
            return cached[1]
        payload = self._thread_payload(thread_id, session_id)
        self.payloads[(thread_id, session_id)] = (now, payload)
        return payload

    def _project_title(self, project_id: str) -> str | None:
        try:
            connection = sqlite3.connect(f"file:{self.state_db}?mode=ro", uri=True, timeout=0.5)
            try:
                row = connection.execute(_PROJECT_TITLE, (project_id,)).fetchone()
            finally:
                connection.close()
        except sqlite3.Error:
            return None
        title = row[0].strip() if row and isinstance(row[0], str) else None
        return title or None

    def _thread_payload(self, thread_id: str | None, session_id: str | None) -> dict[str, Any] | None:
        if not self.state_db.exists():
            return None
        try:
            connection = sqlite3.connect(f"file:{self.state_db}?mode=ro", uri=True, timeout=0.5)
            try:
                row = None
                if thread_id:
                    row = connection.execute(_THREAD_BY_ID, (thread_id,)).fetchone()
                if row is None and session_id:
                    row = connection.execute(_THREAD_BY_NATIVE_SESSION, (session_id,)).fetchone()
            finally:
                connection.close()
            payload = json.loads(row[0]) if row else None
        except (sqlite3.Error, ValueError, TypeError):
            return None
        return payload if isinstance(payload, dict) else None
