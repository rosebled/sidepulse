"""Sessions run in a temp folder are scripted test runs; a setting hides them."""
from datetime import datetime, timezone

import pytest

from sidepulse.collector import LiveAgentMonitor
from sidepulse.models import HookEvent
from sidepulse.origin import is_temp_path
from sidepulse.settings import AgentMonitorSettings, load_settings, save_settings


@pytest.mark.parametrize("path", [
    "/tmp/oc_test",
    "/private/tmp",
    "/var/tmp/x",
    "/private/var/folders/22/4f3zxc654392ht_79_92yn2m0000gn/T/opencode/verify.Exjjd5",
    "/var/folders/22/4f3zxc/T",
    "C:\\Users\\Cole\\AppData\\Local\\Temp\\run",
    "C:/Windows/Temp/x",
])
def test_temp_folders(path):
    assert is_temp_path(path)


@pytest.mark.parametrize("path", [
    None,
    "",
    "/Users/cole/Projects/Sidepulse",
    "/Users/cole/.t3/scratch/abc",
    "/Users/cole/tmp/project",
    "/var/folders/22/4f3zxc/C/x",  # macOS caches, not temp
    "/home/cole/projects/tmp",
    "/Users/windows/temp",
    "/home/windows/temp/project",
    "tmp/project",
    "var/tmp/foo",
])
def test_other_folders(path):
    assert not is_temp_path(path)


def record(session, cwd, event="UserPromptSubmit"):
    return HookEvent(
        provider="opencode",
        logged_at=datetime.now(timezone.utc),
        event_name=event,
        raw={"hook_event_name": event, "session_id": session, "cwd": cwd, "prompt": "Reply with GO-OK"},
        session_id=session,
        cwd=cwd,
    )


def test_live_monitor_hides_temp_sessions_while_the_setting_is_on():
    monitor = LiveAgentMonitor(recover_on_init=False)
    monitor.hide_temp_sessions = True
    monitor.ingest_record(record("ses_temp", "/private/tmp/oc_test"))
    monitor.ingest_record(record("ses_work", "/Users/cole/Projects/Sidepulse"))

    def shown():
        snapshot = monitor.snapshot()
        return {status.session_id for status in (*snapshot.statuses, *snapshot.stale_statuses)}

    assert shown() == {"ses_work"}
    monitor.hide_temp_sessions = False
    assert shown() == {"ses_temp", "ses_work"}  # turning it off brings them back


def test_setting_defaults_on_and_round_trips(tmp_path):
    path = tmp_path / "settings.json"
    assert AgentMonitorSettings().hide_temp_sessions is True
    assert load_settings(path).hide_temp_sessions is True
    save_settings(AgentMonitorSettings().with_hide_temp_sessions(False), path)
    assert load_settings(path).hide_temp_sessions is False


def test_the_service_applies_the_setting():
    from sidepulse.daemon_sessions import DaemonSessions
    sessions = DaemonSessions.__new__(DaemonSessions)
    sessions.monitor = LiveAgentMonitor(recover_on_init=False)
    sessions.monitor.recovery_sources = ()
    sessions.schedule_recovery = lambda: None
    settings = AgentMonitorSettings()
    import sidepulse.daemon_sessions as ds
    original = ds.default_sources
    ds.default_sources = lambda _settings: ()
    try:
        sessions.apply_settings(settings)
        assert sessions.monitor.hide_temp_sessions is True
        sessions.apply_settings(settings.with_hide_temp_sessions(False))
        assert sessions.monitor.hide_temp_sessions is False
    finally:
        ds.default_sources = original


def test_a_hidden_local_row_settles_without_the_animation():
    from types import SimpleNamespace
    from sidepulse.daemon_sessions import DaemonSessions
    sessions = DaemonSessions.__new__(DaemonSessions)
    animations = []
    sessions.on_settled = lambda apply: animations.append(1) or apply()
    sessions.changed = lambda: None
    settled = []
    sessions.monitor = SimpleNamespace(
        hide_temp_sessions=True,
        statuses_by_key={"a": SimpleNamespace(cwd="/private/tmp/oc_test"),
                         "b": SimpleNamespace(cwd="/Users/cole/Projects/x"),
                         "moved": SimpleNamespace(cwd="/Users/cole/Projects/x")},
        settle_waiting_session=lambda row, _at: settled.append(row.agent_id) or True,
        # A thread moved to another machine leaves its row here hidden too.
        t3_delegates=SimpleNamespace(is_moved_copy=lambda status, _target: status is sessions.monitor.statuses_by_key["moved"]),
    )
    now = datetime.now(timezone.utc)
    sessions.settle(SimpleNamespace(agent_id="a", t3_thread_id="t"), now)
    assert settled == ["a"] and animations == []
    sessions.settle(SimpleNamespace(agent_id="b", t3_thread_id="t"), now)
    assert settled == ["a", "b"] and animations == [1]
    sessions.settle(SimpleNamespace(agent_id="moved", t3_thread_id="t"), now)
    assert settled == ["a", "b", "moved"] and animations == [1]
