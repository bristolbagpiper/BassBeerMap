"""Offline tests for the pinned Maps case consumer launcher."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
import venv

import install_hermes_bass_maps_cases as installer


REVISION = 'a' * 40
JOB = 'b' * 12
APPROVAL = 'c' * 64
PAYLOAD = b"""import json
import os
import sys

def scheduled(*args, authorized):
    print(json.dumps({
        'state': 'failed', 'argv': sys.argv[1:], 'authorized': authorized,
        'isolated': sys.flags.isolated, 'no_bytecode': sys.flags.dont_write_bytecode,
        'marker': os.environ.get('BASS_MAPS_LAUNCHER_TEST_MARKER'),
    }))
    print('consumer stderr', file=sys.stderr)
    return 7
"""


class LauncherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(prefix='maps launcher ')
        cls.addClassCleanup(temporary.cleanup)
        venv_dir = Path(temporary.name).resolve() / 'venv'
        venv.EnvBuilder(with_pip=False).create(venv_dir)
        executable = 'Scripts/python.exe' if os.name == 'nt' else 'bin/python'
        cls.python = venv_dir / executable

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='maps installation ')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.repo = root / 'repo'
        self.audit = root / 'audit' / 'state'
        self.home = root / 'hermes'
        self.state = root / 'consumer'
        self.key = root / 'unused-key.pem'
        self.audit.mkdir(parents=True)
        (self.audit.parent / 'bass-google-audit-install.json').write_text(
            json.dumps({'schema_version': 1, 'mode': 'bass-google-browser-audit'}),
            encoding='utf-8',
        )
        self.home.mkdir()
        self.state.mkdir()
        self.launcher = self.home / 'scripts' / installer.LAUNCHER
        self.files = dict.fromkeys(installer.FILES, b'')
        self.files['hermes_bass_maps_cases.py'] = PAYLOAD
        committed = mock.patch.object(installer, 'committed_files', return_value=self.files)
        committed.start()
        self.addCleanup(committed.stop)
        self.args = (self.repo, root / 'unused-git', REVISION, self.python, self.audit, self.state,
                     self.home, '123', self.key, None, JOB)

    def run_launcher(self, mode, *args):
        env = {key: value for key, value in os.environ.items()
               if key.upper() not in {'HERMES_CRON_JOB_ID', 'HERMES_CRON_EXECUTION_ID'}}
        env['BASS_MAPS_LAUNCHER_TEST_MARKER'] = 'present'
        return subprocess.run(
            [str(self.python), *mode, str(self.launcher), *args],
            env=env, capture_output=True, text=True, check=False, timeout=30,
        )

    def test_repeated_venv_launch_preserves_output_exit_status_and_arguments(self):
        installer.install(*self.args)
        for mode in ((), ('-I', '-B')):
            for attempt in range(3):
                with self.subTest(mode=mode, attempt=attempt):
                    blocked = self.run_launcher(mode)
                    self.assertEqual(blocked.returncode, 1, (blocked.stdout, blocked.stderr))
                    self.assertEqual(json.loads(blocked.stdout), {
                        'state': 'blocked', 'phase': 'launcher',
                        'reason': 'native_consumer_scheduler_context_required',
                    })
                    failed = self.run_launcher(mode, '--apply-rechecks-now', APPROVAL)
                    self.assertEqual(failed.returncode, 7, (failed.stdout, failed.stderr))
                    self.assertEqual(json.loads(failed.stdout), {
                        'state': 'failed', 'argv': ['--apply-rechecks-now', APPROVAL],
                        'authorized': APPROVAL, 'isolated': 1, 'no_bytecode': 1,
                        'marker': 'present' if mode else None,
                    })
                    self.assertEqual(failed.stderr.strip(), 'consumer stderr')

    def previous_bytes(self, bootstrap, job):
        return installer.launcher_bytes(
            self.state / f'app-{REVISION}', self.files, self.python, self.audit, self.state,
            self.home, '123', self.key, None, self.repo,
            job, bootstrap=bootstrap,
        )

    def test_upgrades_both_previous_installed_templates(self):
        installer.install(*self.args)
        for bootstrap in (installer.LEGACY_BOOTSTRAP, installer.PREVIOUS_BOOTSTRAP):
            for job in (JOB, 'unbound'):
                with self.subTest(legacy=bootstrap == installer.LEGACY_BOOTSTRAP, job=job):
                    self.launcher.write_bytes(self.previous_bytes(bootstrap, job))
                    with self.assertRaisesRegex(ValueError, 'differs from the pinned installation'):
                        installer.install(*self.args, check=True)
                    receipt = installer.install(*self.args)
                    verified = installer.install(*self.args, check=True)
                    self.assertEqual(verified, receipt)

    def test_rejects_corruption_of_either_previous_template(self):
        installer.install(*self.args)
        for bootstrap in (installer.LEGACY_BOOTSTRAP, installer.PREVIOUS_BOOTSTRAP):
            with self.subTest(legacy=bootstrap == installer.LEGACY_BOOTSTRAP):
                corrupted = self.previous_bytes(bootstrap, JOB) + b'\n# modified\n'
                self.launcher.write_bytes(corrupted)
                with self.assertRaisesRegex(ValueError, 'does not match its committed bytes'):
                    installer.install(*self.args)
                self.assertEqual(self.launcher.read_bytes(), corrupted)


if __name__ == '__main__':
    unittest.main()
