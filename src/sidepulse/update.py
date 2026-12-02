from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import json
import re
import threading
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import __version__
from .providers import default_state_dir

# This fork updates from its own repository; sidepulse.io serves upstream's
# installer, which would replace the fork with inteliwear/sidepulse.
SETUP_URL = "https://raw.githubusercontent.com/rosebled/sidepulse/main/scripts/setup.sh"
GITHUB_API = 'https://api.github.com/repos/rosebled/sidepulse'
GITHUB_MAIN_URL = 'https://github.com/rosebled/sidepulse/commits/main/'
UPDATE_CHECK_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class BuildInfo:
    version: str
    revision: str
    built_at: str
    checkout: Path | None = None

    @classmethod
    def current(cls):
        try:
            from ._build_info import revision, built_at
        except ImportError:
            revision, built_at = '', ''
        revision = revision.removeprefix('g')
        if not re.fullmatch(r'[0-9a-f]{7,40}', revision):
            match = re.search(r'\bg([0-9a-f]{7,40})\b', __version__)
            revision = match.group(1) if match else ''
        root = Path(__file__).resolve().parents[2]
        return cls(__version__, revision, built_at, root if (root / '.git').exists() else None)

    def date_label(self):
        try:
            local = datetime.fromisoformat(self.built_at.replace('Z', '+00:00')).astimezone()
            return 'Built ' + local.strftime('%Y-%m-%d %H:%M %Z')
        except ValueError:
            return 'Build date unavailable'


def github_json(path):
    request = urllib.request.Request(GITHUB_API + path, headers={
        'Accept': 'application/vnd.github+json', 'User-Agent': 'SidePulse-update-check',
    })
    with urllib.request.urlopen(request, timeout=5) as response:
        body = response.read(1024 * 1024 + 1)
    if len(body) > 1024 * 1024:
        raise ValueError('GitHub response too large')
    return json.loads(body)


def check_github_main(build):
    """Check ancestry, so a local branch ahead of main is not called outdated."""
    latest = github_json('/git/ref/heads/main')['object']['sha']
    if not isinstance(latest, str) or not re.fullmatch(r'[0-9a-f]{40}', latest):
        raise ValueError('Invalid GitHub main revision')
    if not build.revision:
        raise ValueError('This build has no source revision')
    if latest.startswith(build.revision):
        return {'status': 'current', 'main_revision': latest}
    if build.checkout is not None:
        # Unpublished development commits cannot be compared by GitHub's API.
        result = subprocess.run(['git', 'merge-base', '--is-ancestor', latest, build.revision],
                                cwd=build.checkout, capture_output=True, timeout=5)
        if result.returncode in (0, 1):
            return {'status': 'current' if result.returncode == 0 else 'available',
                    'main_revision': latest}
        shallow = subprocess.run(['git', 'rev-parse', '--is-shallow-repository'],
                                 cwd=build.checkout, capture_output=True, text=True, timeout=5)
        local = subprocess.run(['git', 'cat-file', '-e', f'{build.revision}^{{commit}}'],
                               cwd=build.checkout, capture_output=True, timeout=5)
        if shallow.returncode == 0 and shallow.stdout.strip() == 'false' and local.returncode == 0:
            # A revision absent from complete local history cannot be included.
            return {'status': 'available', 'main_revision': latest}
    comparison = github_json(f'/compare/{build.revision}...{latest}?per_page=1')
    missing = comparison['ahead_by']  # main's commits absent from this build
    if type(missing) is not int or missing < 0:
        raise ValueError('Invalid GitHub comparison')
    return {'status': 'available' if missing else 'current', 'main_revision': latest}


class DailyUpdateCheck:
    """One background check per day, with results retained across restarts."""
    def __init__(self, build=None, path=None):
        self.build = build or BuildInfo.current()
        self.path = path or default_state_dir() / 'app-update.json'
        self.state = {'status': 'not_checked', 'checked_at': 0.0}
        self.in_flight = False
        self.thread = None
        try:
            saved = json.loads(self.path.read_text())
            if (saved.get('version'), saved.get('revision')) == (self.build.version, self.build.revision):
                if saved['status'] in {'current', 'available', 'unavailable'}:
                    float(saved['checked_at'])
                    self.state = saved
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass

    def check_if_due(self, now=None):
        now = time.time() if now is None else now
        elapsed = now - float(self.state['checked_at'])
        if self.in_flight or (self.state['status'] != 'not_checked' and 0 <= elapsed < UPDATE_CHECK_SECONDS):
            return
        self.in_flight = True
        self.state = {'status': 'checking', 'checked_at': now}
        self.thread = threading.Thread(target=self._check, args=(now,), name='sidepulse-update', daemon=True)
        self.thread.start()

    def _check(self, now):
        try:
            result = check_github_main(self.build)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            result = {'status': 'unavailable'}
        self.state = {**result, 'checked_at': now, 'version': self.build.version, 'revision': self.build.revision}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix('.tmp')
            temporary.write_text(json.dumps(self.state))
            temporary.replace(self.path)
        except OSError:
            pass
        finally:
            self.in_flight = False


def update_installation(*, dry_run: bool = False, headless: bool = False) -> int:
    installer_env = os.environ | {"SIDEPULSE_SETUP_NONINTERACTIVE": "1"} if headless else None
    runner = "env SIDEPULSE_SETUP_NONINTERACTIVE=1 bash" if headless else "bash"
    print(f"Updating with: curl -fsSL {SETUP_URL} | {runner}", flush=True)
    if dry_run:
        print("Would run the same installer as one-command setup, using its install path and environment overrides.")
        return 0
    try:
        # Download completely before executing: a failed or interrupted curl
        # must not run a partial installer or appear to succeed via a pipe.
        with tempfile.TemporaryDirectory(prefix="sidepulse-update-") as directory:
            script = Path(directory) / "setup.sh"
            subprocess.run(
                ["curl", "-fsSL", "-H", "Cache-Control: no-cache", SETUP_URL,
                 "-o", str(script)], check=True,
            )
            subprocess.run(["bash", str(script)], check=True, env=installer_env)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"SidePulse update failed: {exc}", file=sys.stderr)
        return 1
    return 0


# --- "Check for Updates" in the menu ----------------------------------------

INSTALL_SPEC_URL = 'git+https://github.com/rosebled/sidepulse.git'

MANUAL_IDLE = 'idle'
MANUAL_CHECKING = 'checking'
MANUAL_NONE = 'none'  # checked: nothing new
MANUAL_CHECK_FAILED = 'check_failed'
MANUAL_DOWNLOADING = 'downloading'
MANUAL_READY = 'ready'  # downloaded; clicking installs it
MANUAL_INSTALLING = 'installing'
MANUAL_INSTALL_FAILED = 'install_failed'


def manual_update_dir():
    return default_state_dir() / 'update'


def build_update_wheel(revision, directory):
    """Download and build ``revision`` of GitHub main into ``directory``; the wheel's path.

    Dependencies are left to the installer, which resolves them anyway.
    """
    building = directory.with_name(directory.name + '.partial')
    subprocess.run(['rm', '-rf', str(building)], check=False)
    building.mkdir(parents=True)
    subprocess.run(
        [sys.executable, '-m', 'pip', 'wheel', '--no-deps', '--quiet', '--wheel-dir', str(building),
         f'{INSTALL_SPEC_URL}@{revision}'],
        check=True, capture_output=True, timeout=15 * 60,
        env=os.environ | {'PIP_NO_INPUT': '1', 'GIT_TERMINAL_PROMPT': '0'},
    )
    wheels = list(building.glob('sidepulse-*.whl'))
    if len(wheels) != 1:
        raise ValueError('The build did not produce exactly one SidePulse wheel')
    subprocess.run(['rm', '-rf', str(directory)], check=False)
    building.rename(directory)
    return directory / wheels[0].name


INSTALL_STALE_SECONDS = 30 * 60


def start_detached_install(wheel, log, result):
    """Run ``sidepulse update`` with ``wheel`` outside this process.

    The installer stops the menu-bar app and its service, so it runs in its
    own session: stopping the app's launchd job must not stop the installer.
    It writes its exit status to ``result`` once done, in one step, so a
    reader never sees it half written.
    """
    log.parent.mkdir(parents=True, exist_ok=True)
    result.unlink(missing_ok=True)
    subprocess.Popen(
        ['/bin/sh', '-c',
         '"$0" -m sidepulse update --headless >"$1" 2>&1; echo $? >"$2.tmp" && mv -f "$2.tmp" "$2"',
         sys.executable, str(log), str(result)],
        env=os.environ | {'SIDEPULSE_INSTALL_SPEC': str(wheel)},
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True,
    )


class ManualUpdate:
    """The menu's "Check for Updates" row: check, download, then install on a click.

    ``state`` is read from the UI thread; checks and downloads run on a
    background thread. An install outlives this process: ``install-pending``
    marks one under way and ``install-result`` holds its exit status, so the
    app it restarts (or the old one, if it never stopped) picks up the outcome.
    """

    def __init__(self, build=None, directory=None, *, check=check_github_main,
                 build_wheel=build_update_wheel, start_install=start_detached_install,
                 clock=time.time):
        self.build = build or BuildInfo.current()
        self.directory = directory or manual_update_dir()
        self.check_main = check
        self.build_wheel = build_wheel
        self.start_install = start_install
        self.clock = clock
        self.state = MANUAL_IDLE
        self.wheel = None
        self.thread = None
        self.log = self.directory / 'install.log'
        self.result = self.directory / 'install-result'
        self.pending = self.directory / 'install-pending'
        # The menu closed while a check ran: its "nothing new" is not shown.
        self._dismissed = False
        self._lock = threading.Lock()
        self.poll()

    def poll(self):
        """Pick up an install's outcome; called while the row shows."""
        with self._lock:
            if self.state not in (MANUAL_IDLE, MANUAL_INSTALLING):
                return
            try:
                status = self.result.read_text().strip()
            except OSError:
                status = None
            if status is None:
                try:
                    age = self.clock() - self.pending.stat().st_mtime
                except OSError:
                    age = None
                if age is not None and age < INSTALL_STALE_SECONDS:
                    self.state = MANUAL_INSTALLING
                elif self.state == MANUAL_INSTALLING:
                    # The installer died without a word (a restart mid-install).
                    self.pending.unlink(missing_ok=True)
                    self.state = MANUAL_INSTALL_FAILED
                return
            self.pending.unlink(missing_ok=True)
            if status != '0':
                self.state = MANUAL_INSTALL_FAILED
                return
            self.result.unlink(missing_ok=True)
            self.state = MANUAL_IDLE
        self._remove_downloads()

    def _remove_downloads(self, keep=None):
        try:
            entries = list(self.directory.iterdir())
        except OSError:
            return
        for entry in entries:
            if entry.is_dir() and entry != keep:
                subprocess.run(['rm', '-rf', str(entry)], check=False)

    def check(self):
        """Start a check; False when one is already under way or an update waits."""
        with self._lock:
            if self.state not in (MANUAL_IDLE, MANUAL_NONE, MANUAL_CHECK_FAILED):
                return False
            self.state = MANUAL_CHECKING
            self._dismissed = False
        self.thread = threading.Thread(target=self._check, name='sidepulse-manual-update', daemon=True)
        self.thread.start()
        return True

    def _finish(self, state, wheel=None):
        with self._lock:
            if state in (MANUAL_NONE, MANUAL_CHECK_FAILED) and self._dismissed:
                state = MANUAL_IDLE
            self.wheel = wheel
            self.state = state

    def _check(self):
        try:
            result = self.check_main(self.build)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            self._finish(MANUAL_CHECK_FAILED)
            return
        revision = result.get('main_revision')
        if result.get('status') != 'available' or not isinstance(revision, str):
            self._finish(MANUAL_NONE)
            return
        with self._lock:
            self.state = MANUAL_DOWNLOADING
        target = self.directory / revision
        try:
            existing = list(target.glob('sidepulse-*.whl'))
            wheel = existing[0] if len(existing) == 1 else self.build_wheel(revision, target)
        except (OSError, ValueError, subprocess.SubprocessError):
            self._finish(MANUAL_CHECK_FAILED)
            return
        self._remove_downloads(keep=target)
        self._finish(MANUAL_READY, wheel)

    def install(self):
        """Run the installer with the downloaded update; False when none is ready."""
        with self._lock:
            if self.state != MANUAL_READY or self.wheel is None:
                return False
            self.state = MANUAL_INSTALLING
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                self.result.unlink(missing_ok=True)
                self.pending.write_text(str(self.wheel))
                self.start_install(self.wheel, self.log, self.result)
            except OSError:
                self.pending.unlink(missing_ok=True)
                self.state = MANUAL_INSTALL_FAILED
                return False
        return True

    def dismiss_failure(self):
        """The failed install was looked at: offer a fresh check."""
        with self._lock:
            if self.state != MANUAL_INSTALL_FAILED:
                return
            self.result.unlink(missing_ok=True)
            self.state = MANUAL_IDLE

    def menu_closed(self):
        """A result shown only while the menu stays open clears when it closes."""
        with self._lock:
            if self.state in (MANUAL_NONE, MANUAL_CHECK_FAILED):
                self.state = MANUAL_IDLE
            elif self.state in (MANUAL_CHECKING, MANUAL_DOWNLOADING):
                self._dismissed = True
