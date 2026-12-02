"""Application revision checks, daily persistence and offline behavior."""
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from sidepulse import update
from sidepulse.update import BuildInfo, DailyUpdateCheck, ManualUpdate, UPDATE_CHECK_SECONDS, check_github_main


@pytest.fixture
def history(tmp_path):
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=tmp_path, text=True).strip()
    git('init', '-b', 'main')
    git('config', 'user.name', 'SidePulse Test')
    git('config', 'user.email', 'test@example.invalid')
    git('commit', '--allow-empty', '-m', 'base')
    base = git('rev-parse', 'HEAD')
    git('checkout', '-b', 'app')
    git('commit', '--allow-empty', '-m', 'local app work')
    local = git('rev-parse', 'HEAD')
    git('checkout', 'main')
    git('commit', '--allow-empty', '-m', 'new main work')
    main = git('rev-parse', 'HEAD')
    git('checkout', 'app')
    return BuildInfo('1.0.dev1', local, '2026-10-30T06:30:00Z', tmp_path), base, main


@pytest.mark.parametrize('revision,expected', [('base', 'current'), ('main', 'available'), ('unknown', 'available')])
def test_unpublished_branch_uses_ancestry_instead_of_hash_inequality(history, revision, expected):
    build, base, main = history
    latest = {'base': base, 'main': main, 'unknown': 'f' * 40}[revision]
    with patch('sidepulse.update.github_json', return_value={'object': {'sha': latest}}) as fetch:
        assert check_github_main(build)['status'] == expected
        fetch.assert_called_once()  # Local unpublished commits need no GitHub comparison.


@pytest.mark.parametrize('missing,expected', [(0, 'current'), (3, 'available')])
def test_packaged_build_compares_commits_absent_from_the_build(missing, expected):
    build = BuildInfo('1.0', 'a' * 40, '')
    with patch('sidepulse.update.github_json', side_effect=[
        {'object': {'sha': 'b' * 40}}, {'ahead_by': missing},
    ]):
        assert check_github_main(build)['status'] == expected


def test_daily_result_survives_restart_and_rechecks_after_24_hours(tmp_path):
    build = BuildInfo('1.0', 'a' * 40, '')
    path = tmp_path / 'app-update.json'
    with patch('sidepulse.update.check_github_main', return_value={'status': 'current'}) as check:
        first = DailyUpdateCheck(build, path)
        first.check_if_due(now=100)
        first.thread.join(2)
        assert not first.thread.is_alive()
        second = DailyUpdateCheck(build, path)
        for at in (100, 101, 100 + UPDATE_CHECK_SECONDS - 1):
            second.check_if_due(now=at)
        check.assert_called_once()
        second.check_if_due(now=100 + UPDATE_CHECK_SECONDS)
        second.thread.join(2)
        assert check.call_count == 2


def test_offline_check_is_not_up_to_date_and_does_not_retry_each_tick(tmp_path):
    build = BuildInfo('1.0', 'a' * 40, '')
    with patch('sidepulse.update.check_github_main', side_effect=OSError('offline')) as check:
        checker = DailyUpdateCheck(build, tmp_path / 'cache.json')
        checker.check_if_due(now=100)
        checker.thread.join(2)
        assert checker.state['status'] == 'unavailable'
        checker.check_if_due(now=101)
        restarted = DailyUpdateCheck(build, checker.path)
        restarted.check_if_due(now=200)
        check.assert_called_once()


def test_different_build_does_not_reuse_up_to_date_result(tmp_path):
    path = tmp_path / 'cache.json'
    path.write_text(json.dumps({'version': '1.0', 'revision': 'a' * 40,
                                'status': 'current', 'checked_at': 100}))
    checker = DailyUpdateCheck(BuildInfo('2.0', 'b' * 40, ''), path)
    assert checker.state['status'] == 'not_checked'


def test_invalid_github_reply_does_not_claim_current():
    with patch('sidepulse.update.github_json', return_value={'object': {'sha': 'invalid'}}):
        with pytest.raises(ValueError):
            check_github_main(BuildInfo('1.0', 'a' * 40, ''))


def test_build_date_is_the_recorded_timestamp_not_today():
    from datetime import datetime
    recorded = '2026-10-24T12:30:00+00:00'
    expected = datetime.fromisoformat(recorded).astimezone().strftime('%Y-%m-%d %H:%M %Z')
    assert BuildInfo('1.0', '', recorded).date_label() == 'Built ' + expected
    assert BuildInfo('1.0', '', '').date_label() == 'Build date unavailable'


def manual(tmp_path, check_result, *, build_wheel=None):
    calls = {'built': [], 'installed': []}

    def check(_build):
        if isinstance(check_result, Exception):
            raise check_result
        return check_result

    def build(revision, directory):
        calls['built'].append(revision)
        directory.mkdir(parents=True)
        wheel = directory / 'sidepulse-2.0-py3-none-any.whl'
        wheel.write_text('wheel')
        return wheel

    updates = ManualUpdate(BuildInfo('1.0', 'a' * 40, ''), tmp_path, check=check,
                           build_wheel=build_wheel or build,
                           start_install=lambda *args: calls['installed'].append(args))
    return updates, calls


def run_check(updates):
    assert updates.check()
    updates.thread.join(2)
    assert not updates.thread.is_alive()


def test_check_with_nothing_new_shows_until_the_menu_closes(tmp_path):
    updates, calls = manual(tmp_path, {'status': 'current', 'main_revision': 'b' * 40})
    run_check(updates)
    assert updates.state == update.MANUAL_NONE and calls['built'] == []
    updates.menu_closed()
    assert updates.state == update.MANUAL_IDLE


def test_offline_check_reports_failure_until_the_menu_closes(tmp_path):
    updates, _ = manual(tmp_path, OSError('offline'))
    run_check(updates)
    assert updates.state == update.MANUAL_CHECK_FAILED
    updates.menu_closed()
    assert updates.state == update.MANUAL_IDLE


def test_found_update_is_downloaded_then_installed_on_click(tmp_path):
    updates, calls = manual(tmp_path, {'status': 'available', 'main_revision': 'b' * 40})
    (tmp_path / 'c').mkdir()  # an older download is cleared
    run_check(updates)
    assert updates.state == update.MANUAL_READY
    assert calls['built'] == ['b' * 40]
    assert not (tmp_path / 'c').exists()
    updates.menu_closed()
    assert updates.state == update.MANUAL_READY  # stays ready across menus
    assert not updates.check()
    assert updates.install()
    assert updates.state == update.MANUAL_INSTALLING
    assert calls['installed'] == [(updates.wheel, updates.log, updates.result)]
    assert not updates.install()


def test_a_finished_download_is_reused(tmp_path):
    updates, calls = manual(tmp_path, {'status': 'available', 'main_revision': 'b' * 40})
    run_check(updates)
    again, again_calls = manual(tmp_path, {'status': 'available', 'main_revision': 'b' * 40})
    run_check(again)
    assert again.state == update.MANUAL_READY and again_calls['built'] == []


def test_failed_download_reports_a_failed_check(tmp_path):
    def broken(_revision, _directory):
        raise update.subprocess.CalledProcessError(1, 'pip')
    updates, _ = manual(tmp_path, {'status': 'available', 'main_revision': 'b' * 40}, build_wheel=broken)
    run_check(updates)
    assert updates.state == update.MANUAL_CHECK_FAILED


def test_last_install_result_is_read_after_the_restart(tmp_path):
    (tmp_path / 'install-result').write_text('1\n')
    updates, _ = manual(tmp_path, {'status': 'current'})
    assert updates.state == update.MANUAL_INSTALL_FAILED
    assert not updates.check()  # the failure shows until its log is looked at
    updates.dismiss_failure()
    assert updates.state == update.MANUAL_IDLE and not (tmp_path / 'install-result').exists()
    (tmp_path / 'install-result').write_text('0\n')
    (tmp_path / 'install-pending').write_text('w')
    (tmp_path / 'b').mkdir()
    updates, _ = manual(tmp_path, {'status': 'current'})
    assert updates.state == update.MANUAL_IDLE
    assert not any(tmp_path.iterdir())


def test_an_install_that_fails_before_stopping_the_app_is_reported(tmp_path):
    updates, calls = manual(tmp_path, {'status': 'available', 'main_revision': 'b' * 40})
    run_check(updates)
    assert updates.install()
    assert (tmp_path / 'install-pending').exists()
    updates.poll()
    assert updates.state == update.MANUAL_INSTALLING
    (tmp_path / 'install-result').write_text('1\n')  # e.g. offline while fetching setup.sh
    updates.poll()
    assert updates.state == update.MANUAL_INSTALL_FAILED
    assert not (tmp_path / 'install-pending').exists()


def test_an_app_started_mid_install_waits_for_the_result(tmp_path):
    # The installer starts the new app before it writes its exit status.
    (tmp_path / 'install-pending').write_text('w')
    updates, _ = manual(tmp_path, {'status': 'current'})
    assert updates.state == update.MANUAL_INSTALLING
    (tmp_path / 'install-result').write_text('0\n')
    updates.poll()
    assert updates.state == update.MANUAL_IDLE
    assert not (tmp_path / 'install-pending').exists() and not (tmp_path / 'install-result').exists()


def test_an_install_that_never_reports_fails_after_a_while(tmp_path):
    now = [2_000_000_000.0]
    (tmp_path / 'install-pending').write_text('w')
    updates = ManualUpdate(BuildInfo('1.0', 'a' * 40, ''), tmp_path, clock=lambda: now[0])
    assert updates.state == update.MANUAL_IDLE  # far older than the stale limit
    import os
    os.utime(tmp_path / 'install-pending', (now[0], now[0]))
    updates.poll()
    assert updates.state == update.MANUAL_INSTALLING
    now[0] += update.INSTALL_STALE_SECONDS + 1
    updates.poll()
    assert updates.state == update.MANUAL_INSTALL_FAILED


def test_a_result_reached_after_the_menu_closed_is_not_shown(tmp_path):
    import threading
    release = threading.Event()

    def slow_check(_build):
        release.wait(2)
        return {'status': 'current'}

    updates = ManualUpdate(BuildInfo('1.0', 'a' * 40, ''), tmp_path, check=slow_check)
    assert updates.check()
    updates.menu_closed()
    release.set()
    updates.thread.join(2)
    assert updates.state == update.MANUAL_IDLE


def test_detached_install_runs_the_updater_with_the_downloaded_wheel(tmp_path):
    with patch('sidepulse.update.subprocess.Popen') as popen:
        update.start_detached_install(tmp_path / 'w.whl', tmp_path / 'install.log', tmp_path / 'install-result')
    args, kwargs = popen.call_args
    assert kwargs['start_new_session'] is True
    assert kwargs['env']['SIDEPULSE_INSTALL_SPEC'] == str(tmp_path / 'w.whl')
    assert '-m sidepulse update --headless' in args[0][2]
