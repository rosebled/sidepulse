"""A Codex shell approval answered in Codex moves its row back to work."""
import json
import sqlite3
import time

import pytest

from sidepulse.codex_approvals import CodexApprovalTracker
from sidepulse.collector import LiveAgentMonitor
from sidepulse.models import AgentMode
from sidepulse.providers import parse_log_line

SESSION = "approval-session"
KEY = f"codex:session:{SESSION}"
TARGET = "codex_core::session::handlers"


def decision_body(call, turn="turn-1", decision="approved"):
    return f'op=ExecApproval {{ id: "{call}", turn_id: Some("{turn}"), decision: {decision} }}'


@pytest.fixture
def codex_home(tmp_path):
    with sqlite3.connect(tmp_path / "logs_2.sqlite") as db:
        db.execute(
            "CREATE TABLE logs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, "
            "ts_nanos INTEGER NOT NULL, level TEXT NOT NULL, target TEXT NOT NULL, "
            "feedback_log_body TEXT, thread_id TEXT)"
        )
    return tmp_path


def log(home, body, *, thread=SESSION, target=TARGET, at=None):
    at = time.time() + 1 if at is None else at
    with sqlite3.connect(home / "logs_2.sqlite") as db:
        db.execute(
            "INSERT INTO logs (ts, ts_nanos, level, target, feedback_log_body, thread_id) "
            "VALUES (?, ?, 'INFO', ?, ?, ?)",
            (int(at), int(at % 1 * 1e9), target, body, thread),
        )


@pytest.fixture
def monitor(codex_home):
    monitor = LiveAgentMonitor(sources=(), recovery_sources=(), latest_state_path=None, recover_on_init=False)
    monitor.codex_approvals = CodexApprovalTracker(codex_home)
    return monitor


def emit(monitor, event, *, call="call-1", command="pytest", turn="turn-1", **fields):
    line = {
        "hook_event_name": event, "session_id": SESSION, "turn_id": turn, "cwd": "/tmp/project",
        "tool_name": "Bash", "tool_input": {"command": command}, **fields,
    }
    if event != "PermissionRequest":
        line["tool_use_id"] = call
    monitor.ingest_record(parse_log_line("codex", json.dumps(line)))
    return monitor.statuses_by_key[KEY]


def test_approved_command_runs_until_its_result(monitor, codex_home):
    emit(monitor, "PreToolUse")
    assert emit(monitor, "PermissionRequest").mode == AgentMode.WAITING_FOR_INPUT
    assert monitor.resolve_codex_approvals() is False
    log(codex_home, decision_body("call-1"))
    assert monitor.resolve_codex_approvals() is True
    assert monitor.statuses_by_key[KEY].mode == AgentMode.TOOL_RUNNING
    assert not monitor.codex_approval_waits and not monitor.pending_permissions_by_key
    assert emit(monitor, "PostToolUse").mode != AgentMode.WAITING_FOR_INPUT


def test_denied_command_goes_back_to_working(monitor, codex_home):
    emit(monitor, "PreToolUse")
    emit(monitor, "PermissionRequest")
    log(codex_home, decision_body("call-1", decision="denied"))
    assert monitor.resolve_codex_approvals() is True
    assert monitor.statuses_by_key[KEY].mode == AgentMode.WORKING


@pytest.mark.parametrize("body, kwargs", [
    (decision_body("other-call"), {}),
    (decision_body("call-1", turn="turn-2"), {}),
    (decision_body("call-1"), {"thread": "other-session"}),
    (decision_body("call-1"), {"target": "codex_core::other"}),
    (decision_body("call-1"), {"at": time.time() - 3600}),
    ('op=ExecApproval { something new }', {}),
])
def test_other_decisions_leave_the_wait(monitor, codex_home, body, kwargs):
    emit(monitor, "PreToolUse")
    emit(monitor, "PermissionRequest")
    log(codex_home, body, **kwargs)
    assert monitor.resolve_codex_approvals() is False
    assert monitor.statuses_by_key[KEY].mode == AgentMode.WAITING_FOR_INPUT


def test_ambiguous_identical_commands_are_not_guessed(monitor, codex_home):
    emit(monitor, "PreToolUse", call="call-1")
    emit(monitor, "PreToolUse", call="call-2")
    emit(monitor, "PermissionRequest")
    log(codex_home, decision_body("call-1"))
    assert not monitor.codex_approval_waits
    assert monitor.resolve_codex_approvals() is False


def test_newer_hook_wins_over_the_log(monitor, codex_home):
    emit(monitor, "PreToolUse")
    emit(monitor, "PermissionRequest")
    emit(monitor, "PreToolUse", call="call-2", command="ls")
    emit(monitor, "PermissionRequest", command="ls")
    log(codex_home, decision_body("call-1"))
    # The decision is for the first prompt; the row now waits on the second.
    assert monitor.resolve_codex_approvals() is False
    assert monitor.statuses_by_key[KEY].mode == AgentMode.WAITING_FOR_INPUT


def test_missing_codex_logs_change_nothing(monitor, tmp_path):
    monitor.codex_approvals = CodexApprovalTracker(tmp_path / "absent")
    emit(monitor, "PreToolUse")
    emit(monitor, "PermissionRequest")
    assert monitor.resolve_codex_approvals() is False
    assert monitor.statuses_by_key[KEY].mode == AgentMode.WAITING_FOR_INPUT


def test_retry_after_a_denial_is_still_matched(monitor, codex_home):
    emit(monitor, "PreToolUse", call="call-1")
    emit(monitor, "PermissionRequest", message="Approve shell command?")
    log(codex_home, decision_body("call-1", decision="denied"))
    assert monitor.resolve_codex_approvals() is True
    resolved = monitor.statuses_by_key[KEY]
    assert resolved.message is None and resolved.tool_name is None
    emit(monitor, "PreToolUse", call="call-2")
    emit(monitor, "PermissionRequest")
    log(codex_home, decision_body("call-2"))
    assert monitor.resolve_codex_approvals() is True
    assert monitor.statuses_by_key[KEY].mode == AgentMode.TOOL_RUNNING
