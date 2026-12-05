from pathlib import Path
import os
import socket
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = (ROOT / 'scripts/run-daily.sh').read_text()
SESSION = LAUNCHER[LAUNCHER.index('waydroid_session_is_running() {'):LAUNCHER.index('cleanup() {')]


class WaydroidSessionTests(unittest.TestCase):
    def run_session(self, root, *, running=True, stop='success', action=None):
        fake = root / 'waydroid'
        fake.write_text('''#!/bin/bash
if [[ "$1" == status ]]; then
    if [[ -f "$TEST_ROOT/running" ]]; then
        printf 'Session:\\tRUNNING\\nWayland display:\\t%s\\n' "$TEST_DISPLAY"
    else
        echo 'Session: STOPPED'
    fi
elif [[ "$1 $2" == 'session stop' ]]; then
    echo stop >> "$TEST_ROOT/calls"
    [[ "$TEST_STOP" != error ]] || exit 1
    [[ "$TEST_STOP" == stuck ]] || rm -f "$TEST_ROOT/running"
fi
''')
        fake.chmod(0o755)
        (root / 'var/run').mkdir(parents=True)
        if running:
            (root / 'running').touch()
        script = 'set -Eeuo pipefail\n' + SESSION + '''
info() { :; }
die() { echo "$*" >&2; exit 1; }
project_root="$TEST_ROOT"
session_started_by_launcher=false
''' + (action or '''
repair_stale_waydroid_session
printf 'owned=%s\n' "$session_started_by_launcher"
''')
        result = subprocess.run(['bash', '-c', script], env={
            **os.environ, 'PATH': str(root) + ':' + os.environ['PATH'],
            'TEST_ROOT': str(root), 'XDG_RUNTIME_DIR': str(root),
            'TEST_DISPLAY': 'gamescope-0', 'TEST_STOP': stop,
            # A valid caller display must not mask the broken session display.
            'WAYLAND_DISPLAY': 'unrelated-desktop',
        }, capture_output=True, text=True, timeout=10)
        calls = (root / 'calls').read_text() if (root / 'calls').exists() else ''
        return result, calls

    def test_dead_socket_is_reclaimed_but_live_session_is_preserved(self):
        for alive in (False, True):
            with self.subTest(alive=alive), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                with socket.socket(socket.AF_UNIX) as surface:
                    surface.bind(str(root / 'gamescope-0'))
                    if alive:
                        surface.listen()
                    else:
                        surface.close()  # Reproduce SIGKILL: socket file survives.
                    result, calls = self.run_session(root)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, '' if alive else 'stop\n')
                self.assertIn('owned=false' if alive else 'owned=true', result.stdout)

    def test_missing_surface_is_reclaimed(self):
        with tempfile.TemporaryDirectory() as tmp:
            result, calls = self.run_session(Path(tmp))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls, 'stop\n')
            self.assertIn('owned=true', result.stdout)

    def test_stopped_session_needs_no_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            result, calls = self.run_session(Path(tmp), running=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls, '')

    def test_readiness_timeout_adb_probe_cannot_pass_run_locks_to_its_server(self):
        prepare = LAUNCHER[LAUNCHER.index('prepare_waydroid_device() {'):
                           LAUNCHER.index('daily_log_has_game_offline() {')]
        cases = (
            ('', '', 'Waydroid did not become ready', None),
            ('192.168.240.112:5555', '', 'Waydroid did not become ready', ['devices']),
            ('192.168.240.112:5555', '192.168.240.112:5555\tunauthorized\n',
             'ADB is unauthorized', ['devices']),
        )
        for serial, adb_output, expected_error, expected_calls in cases:
            with self.subTest(serial=serial, unauthorized=bool(adb_output)), \
                 tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                adb = root / 'adb'
                adb.write_text('''#!/bin/bash
{
    echo "$*"
    for lock in "$TEST_ROOT"/var/run/{maa-daily,zootd}.lock; do
        if flock -n "$lock" true; then
            echo "unlocked $lock"
        fi
        for fd in /proc/self/fd/*; do
            if [[ "$fd" -ef "$lock" ]]; then
                echo "inherited $lock"
            fi
        done
    done
} >>"$TEST_ROOT/adb-calls"
printf '%b' "${TEST_ADB_OUTPUT:-}"
''')
                adb.chmod(0o755)
                result, _ = self.run_session(root, action=prepare + f'''
mkdir -p "$project_root/var/state/host"
exec 8>"$project_root/var/run/zootd.lock"
exec 9>"$project_root/var/run/maa-daily.lock"
flock -n 8
flock -n 9
waydroid_serial="{serial}"
export TEST_ADB_OUTPUT={adb_output!r}
import_desktop_environment() {{ :; }}
repair_stale_waydroid_session() {{ :; }}
wait_for_waydroid() {{ return 1; }}
prepare_waydroid_device
''')
                self.assertEqual(result.returncode, 1)
                self.assertIn(expected_error, result.stderr)
                adb_calls = root / 'adb-calls'
                if expected_calls is None:
                    self.assertFalse(adb_calls.exists())
                else:
                    self.assertEqual(adb_calls.read_text().splitlines(), expected_calls)

    def test_waydroid_session_stop_does_not_inherit_run_locks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / 'waydroid'
            (root / 'var/run').mkdir(parents=True)
            (root / 'running').touch()
            fake.write_text('''#!/bin/bash
{
    echo "$*"
    for lock in "$TEST_ROOT"/var/run/{maa-daily,zootd}.lock; do
        if flock -n "$lock" true; then
            echo "unlocked $lock"
        fi
        for fd in /proc/self/fd/*; do
            if [[ "$fd" -ef "$lock" ]]; then
                echo "inherited $lock"
            fi
        done
    done
} >>"$TEST_ROOT/waydroid-calls"
if [[ "$1" == status ]]; then
    if [[ -f "$TEST_ROOT/running" ]]; then
        printf 'Session:\\tRUNNING\\nWayland display:\\t%s\\n' "$TEST_DISPLAY"
    else
        echo 'Session: STOPPED'
    fi
elif [[ "$1 $2" == 'session stop' ]]; then
    rm -f "$TEST_ROOT/running"
fi
''')
            fake.chmod(0o755)
            script = 'set -Eeuo pipefail\n' + SESSION + '''
info() { :; }
die() { echo "$*" >&2; exit 1; }
project_root="$TEST_ROOT"
session_started_by_launcher=false
exec 8>"$project_root/var/run/zootd.lock"
exec 9>"$project_root/var/run/maa-daily.lock"
flock -n 8
flock -n 9
repair_stale_waydroid_session
'''
            result = subprocess.run(['bash', '-c', script], env={
                **os.environ, 'PATH': str(root) + ':' + os.environ['PATH'],
                'TEST_ROOT': str(root), 'XDG_RUNTIME_DIR': str(root),
                'TEST_DISPLAY': 'gamescope-0', 'WAYLAND_DISPLAY': 'unrelated-desktop',
            }, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                (root / 'waydroid-calls').read_text().splitlines(),
                ['status', 'status', 'session stop', 'status'],
            )

    def test_raw_run_closes_zootd_lock_fd_for_maa_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / 'bin'
            tools_dir = root / 'tools'
            bin_dir.mkdir(parents=True)
            tools_dir.mkdir(parents=True)
            zootd = bin_dir / 'zootd'
            zootd.write_bytes((ROOT / 'bin/zootd').read_bytes())
            zootd.chmod(0o755)

            lock_check = '''
lock="$TEST_ROOT/var/run/zootd.lock"
if flock -n "$lock" true; then
    echo "unlocked $lock" >>"$TEST_ROOT/fd-audit"
fi
for fd in /proc/self/fd/*; do
    if [[ "$fd" -ef "$lock" ]]; then
        echo "inherited $lock" >>"$TEST_ROOT/fd-audit"
    fi
done
'''
            fake_maa = bin_dir / 'zootd-maa'
            fake_maa.write_text('#!/bin/bash\necho "maa $*" >>"$TEST_ROOT/fd-audit"\n'
                                + lock_check + 'exit 7\n')
            fake_maa.chmod(0o755)

            fake_waydroid = tools_dir / 'waydroid'
            fake_waydroid.write_text('#!/bin/bash\necho "waydroid $*" >>"$TEST_ROOT/fd-audit"\n'
                                     + lock_check
                                     + 'if [[ "$1" == status ]]; then echo "Session: STOPPED"; fi\n')
            fake_waydroid.chmod(0o755)

            for name in ('adb', 'systemctl'):
                stub = tools_dir / name
                stub.write_text('#!/bin/bash\nexit 0\n')
                stub.chmod(0o755)

            with socket.socket(socket.AF_UNIX) as display:
                display.bind(str(root / 'wayland-test'))
                display.listen()
                result = subprocess.run(
                    [str(zootd), 'raw-run', 'daily', 'waydroid'],
                    env={
                        **os.environ,
                        'PATH': str(tools_dir) + ':' + os.environ['PATH'],
                        'TEST_ROOT': str(root),
                        'XDG_RUNTIME_DIR': str(root),
                        'WAYLAND_DISPLAY': 'wayland-test',
                    },
                    capture_output=True, text=True, timeout=10,
                )
            self.assertEqual(result.returncode, 1)
            self.assertIn('task failed with status 7', result.stderr)
            lines = (root / 'fd-audit').read_text().splitlines()
            self.assertEqual(lines[0], 'waydroid status')
            self.assertTrue(lines[1].startswith('maa --batch --log-file='), lines)
            self.assertEqual(lines[2:], ['waydroid session stop'])

    def test_failed_stop_blocks_replacement(self):
        for stop in ('error', 'stuck'):
            with self.subTest(stop=stop), tempfile.TemporaryDirectory() as tmp:
                result, calls = self.run_session(Path(tmp), stop=stop)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(calls, 'stop\n')
                self.assertNotIn('owned=', result.stdout)

    def test_busy_surface_owner_blocks_replacement(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # run_session creates the lock's parent directory.
            lock = root / 'held-lock'
            with lock.open('w') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                action = '''
ln "$TEST_ROOT/held-lock" "$project_root/var/run/waydroid-scaled-ui.lock"
sleep() { :; }
repair_stale_waydroid_session
echo unexpected-replacement
'''
                result, calls = self.run_session(root, action=action)
            self.assertEqual(result.returncode, 1)
            self.assertIn('has not released its lock', result.stderr)
            self.assertNotIn('unexpected-replacement', result.stdout)
            self.assertEqual(calls, 'stop\n')
