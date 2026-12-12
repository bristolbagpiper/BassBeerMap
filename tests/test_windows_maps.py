import importlib.util
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid
import xml.etree.ElementTree as ET


SOURCE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('windows_maps', SOURCE / 'windows_maps.py')
maps = importlib.util.module_from_spec(spec)
spec.loader.exec_module(maps)


class WindowsMapsTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        for name in ('runs', 'alerts', 'slots'):
            (self.root / name).mkdir()

    def test_launcher_reads_literals_without_executing_and_rejects_changes(self):
        launcher = self.root / 'launcher.py'
        launcher.write_text("from pathlib import Path\nstate = Path('x')\nraise RuntimeError()\n",
                            encoding='ascii')
        self.assertEqual(maps.ast_constants(launcher, {'state'}), {'state': 'x'})
        for statement in ("state = Path(call())", "state = print('x')", "state = 'x'\nstate = 'y'"):
            with self.subTest(statement=statement):
                launcher.write_text(statement, encoding='ascii')
                with self.assertRaises(ValueError):
                    maps.ast_constants(launcher, {'state'})

    def test_slots_use_one_browser_claim_and_sixteen_consumer_slots(self):
        for hour, minute, browser, consumer in (
            (7, 39, None, None), (7, 40, '00', None), (8, 11, '00', None),
            (8, 12, '00', '00'), (8, 26, '00', '00'), (8, 27, '00', '01'),
            (11, 56, '00', '14'), (11, 57, '00', '15'), (23, 59, '00', '15'),
        ):
            for role, wanted in (('browser', browser), ('consumer', consumer)):
                self.assertEqual(maps.slot_for(role, datetime(2026, 12, 12, hour, minute)),
                                 '2026-12-12-' + wanted if wanted else None)

    def test_deadlines_do_not_forget_previous_day_at_midnight(self):
        local = datetime(2026, 12, 13, 0, 30).astimezone(timezone.utc)
        expected = datetime(2026, 12, 12, 11, 57).astimezone(timezone.utc)
        self.assertEqual(maps.last_due('consumer', local), ('2026-12-12-15', expected))

    def test_immutable_run_receipt_cannot_be_replaced(self):
        path = self.root / 'runs' / 'a.json'
        maps.immutable(path, {'ok': True})
        with self.assertRaises(FileExistsError):
            maps.immutable(path, {'ok': False})
        self.assertEqual(json.loads(path.read_bytes()), {'ok': True})
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_native_rejection_precedes_payload_import_and_state_access(self):
        with patch.object(maps.os, 'name', 'nt'), patch.object(maps.sys, 'flags', SimpleNamespace(
            isolated=1, no_site=1,
        )), patch.object(maps.sys, 'dont_write_bytecode', True), patch.dict(maps.os.environ), patch.object(
            maps, 'attest', side_effect=ValueError('native_task_context_required')
        ), patch.object(maps, 'sealed_config') as config:
            with self.assertRaisesRegex(ValueError, 'native_task_context_required'):
                maps.run_task('browser', 'production', '0' * 64)
            config.assert_not_called()

    def record(self, role, phase, state, ok, at, **details):
        native = str(uuid.uuid4())
        receipt = dict(provider='windows-task-scheduler', role=role, phase=phase, job_id=maps.ROLE[role][1],
                       instance=native, started_at=at.isoformat(), state=state, ok=ok, **details)
        path = self.root / 'runs' / (native + '.json')
        maps.immutable(path, receipt)
        return native, maps.sha(path.read_bytes())

    def test_health_catches_missing_slot_and_partial_browser(self):
        armed = datetime(2026, 12, 12, 7, 0).astimezone(timezone.utc)
        private = self.root / 'private.json'
        private.write_bytes(b'fixture')
        proof_hashes = dict((
            self.record('browser', 'rehearsal', 'diagnostic_verified', True, armed),
            self.record('consumer', 'rehearsal', 'retained_receipt_verified', True, armed),
        ))
        maps.immutable(self.root / 'armed.json',
                       {'armed_at': armed.isoformat(), 'proofs': proof_hashes,
                        'config': maps.sha(private.read_bytes())})
        now = datetime(2026, 12, 12, 8, 52).astimezone(timezone.utc)
        self.record('browser', 'production', 'partial', False, now)
        faults, _, _ = maps.monitor(self.root, now)
        self.assertEqual(faults, {'browser': 'partial', 'consumer': 'scheduled_outcome_missing'})
        self.record('consumer', 'production', 'complete', True, now)
        self.assertEqual(maps.monitor(self.root, now)[0], {'browser': 'partial'})
        deadline = now + timedelta(minutes=2)
        self.record('consumer', 'production', 'pending', True, now + timedelta(minutes=1),
                    pending_deadline=deadline.isoformat())
        self.assertEqual(maps.monitor(self.root, deadline)[0]['consumer'], 'consumer_pending_stale')
        self.record('consumer', 'production', 'complete', True, deadline)
        self.assertNotIn('consumer', maps.monitor(self.root, deadline)[0])
        private.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'armed_installation_changed'):
            maps.monitor(self.root, now)

    def test_browser_uses_existing_api_with_native_id_and_failures_propagate(self):
        fake = SimpleNamespace(audit=unittest.mock.Mock(return_value={'state': 'partial', 'reason': 'bad batch'}))
        native = uuid.uuid4()
        with patch.dict(sys.modules, {'hermes_google_audit': fake}):
            ok, outcome = maps.browser_run({'state': str(self.root)}, native)
        self.assertFalse(ok)
        self.assertEqual(outcome, {'state': 'partial', 'reason': 'worker_failed'})
        fake.audit.assert_called_once_with(self.root, maps.ROLE['browser'][0],
                                           scheduler=(maps.ROLE['browser'][1], native.hex))

    def test_consumer_rehearsal_only_reads_and_verifies_retained_receipt(self):
        digest = 'a' * 64
        (self.root / f'receipt-{digest}.json').write_bytes(maps.encode({
            'payload': {}, 'state': 'complete',
            'attempts': [{'run_id': 123, 'correlation': 'x', 'receipt': {'state': 'complete'}}],
        }))
        run = {'status': 'completed', 'conclusion': 'success'}
        actions = SimpleNamespace(run=unittest.mock.Mock(return_value=run))
        fake = SimpleNamespace(load_strict=json.loads, validate_payload=lambda payload: payload,
                               digest=lambda payload: digest, verify_receipt=lambda receipt, *args: receipt,
                               Actions=lambda: actions, verify_run=unittest.mock.Mock())
        with patch.dict(sys.modules, {'hermes_bass_maps_cases': fake}):
            ok, result = maps.consumer_proof({'state_dir': str(self.root), 'receipt': digest})
        self.assertTrue(ok)
        self.assertEqual(result['actions_run_id'], 123)
        actions.run.assert_called_once_with(123)
        fake.verify_run.assert_called_once_with(run, 'x', 123)

    def test_pending_deadline_and_preceding_attempt_failure_are_retained(self):
        file = self.root / f'receipt-{"a" * 64}.json'
        initial = datetime(2026, 12, 12, 8, 12, tzinfo=timezone.utc)
        deadline = initial + timedelta(hours=2)
        attempts = [{'started': initial.isoformat()}]

        def scheduled(*args):
            print(json.dumps({'state': 'pending', 'receipts': [
                {'error': None, 'state': 'pending', 'path': file.name, 'run_id': 123},
            ]}))
            return 0

        fake = SimpleNamespace(load_strict=json.loads, scheduled=scheduled, parse_utc=datetime.fromisoformat,
                               STALLED=timedelta(hours=2))
        cfg = dict(audit_state=str(self.root), state_dir=str(self.root), home=self.root, app_id=123,
                   key_file=self.root / 'unused-key.pem', packages=None, repo=self.root)
        with patch.dict(sys.modules, {'hermes_bass_maps_cases': fake}), patch.object(maps, 'utc_now') as now:
            file.write_bytes(maps.encode({'attempts': attempts}))
            now.return_value = deadline - timedelta(seconds=1)
            ok, result = maps.consumer_run(cfg)
            self.assertTrue(ok)
            self.assertEqual(result['pending_deadline'], deadline.isoformat())
            now.return_value = deadline
            ok, result = maps.consumer_run(cfg)
            self.assertFalse(ok)
            self.assertEqual(result['reason'], 'consumer_pending_stale')
            attempts[0]['terminal'] = 'failure'
            attempts.append({'started': (initial + timedelta(minutes=15)).isoformat()})
            file.write_bytes(maps.encode({'attempts': attempts}))
            ok, result = maps.consumer_run(cfg)
            self.assertFalse(ok)
            self.assertEqual(result['reason'], 'consumer_receipt_failed')
            self.assertEqual(result['pending_deadline'], deadline.isoformat())

    def test_revised_consumer_requires_exact_origin_main_and_ancestry(self):
        selected = '1' * 40
        installed = maps.ROLE['consumer'][0]
        git = self.root / 'git.exe'
        for revision, responses, reason in (
            ('main', [], 'full_consumer_revision_required'),
            (installed, [], 'consumer_revision_must_descend_from_installed_pin'),
            (selected, [(b'2' * 40) + b'\n'], 'consumer_revision_not_local_origin_main'),
            (selected, [selected.encode(), subprocess.CalledProcessError(1, 'merge-base')],
             'consumer_revision_must_descend_from_installed_pin'),
        ):
            with self.subTest(revision=revision, reason=reason), patch.object(
                maps, 'git_read', side_effect=responses
            ), patch.object(maps, 'verified_objects') as payload:
                with self.assertRaisesRegex(ValueError, reason):
                    maps.revised_consumer_objects(self.root, git, revision)
                payload.assert_not_called()
        with patch.object(maps, 'git_read', side_effect=[selected.encode(), b'']) as git_read, patch.object(
            maps, 'verified_objects'
        ) as payload:
            maps.revised_consumer_objects(self.root, git, selected)
        self.assertEqual(git_read.call_args_list, [
            unittest.mock.call(self.root, git, 'show-ref', '--verify', '--hash', 'refs/remotes/origin/main'),
            unittest.mock.call(self.root, git, 'merge-base', '--is-ancestor', installed, selected),
        ])
        payload.assert_called_once_with(self.root, git, 'consumer', None, revision=selected)

    def test_monitor_shim_fails_visibly_and_passes_through_worker_stdout(self):
        env = dict(os.environ, LOCALAPPDATA=str(self.root))
        command = [sys.executable, '-I', '-S', '-B', str(SOURCE / 'windows_maps_monitor.py')]
        missing = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(missing.returncode, 1)
        self.assertIn('could not run', missing.stderr)
        install = self.root / 'BassBeerMap-MapsScheduler-v1'
        install.mkdir()
        worker = install / 'windows_maps.py'
        worker.write_text("print('fixture notice')\n", encoding='ascii')
        passed = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual((passed.returncode, passed.stdout.strip(), passed.stderr), (0, 'fixture notice', ''))
        worker.write_text("raise SystemExit(7)\n", encoding='ascii')
        failed = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(failed.returncode, 7)
        self.assertIn('worker failed', failed.stderr)

    @unittest.skipUnless(os.name == 'nt', 'Stages a Windows installation into a disposable directory')
    def test_stage_seals_config_without_reading_the_key(self):
        home = self.root / 'fixture-hermes'
        destination = self.root / 'standalone'
        runtime = home / 'bass-audit-runtime-bf0203a794'
        browser_dir = home / maps.BROWSER_DIR
        consumer_dir = home / 'bass-maps-audit-cases'
        browser_python = home / 'hermes-agent/.venv/Scripts/python.exe'
        consumer_python = home / 'bass-owner-decisions/runtime/Scripts/python.exe'
        key = home / 'keys/key-that-does-not-exist.pem'
        git = self.root / 'git.exe'
        for file in (git, browser_python, consumer_python, runtime / 'tools/browser_tool.py',
                     runtime / 'tools/browser_tool_lifecycle.py'):
            file.parent.mkdir(exist_ok=True, parents=True)
            file.touch()
        browser_dir.mkdir(parents=True)
        browser_rev, browser_job = maps.ROLE['browser']
        consumer_rev, consumer_job = maps.ROLE['consumer']
        revision = '1' * 40

        def fixture_payload(pin):
            return {'fixture.py': b'import sys\n', 'implementation.json': maps.encode({'commit': pin})}

        browser_payload, consumer_payload = map(fixture_payload, (browser_rev, consumer_rev))
        browser = dict(state=browser_dir, revision=browser_rev, python=browser_python, runtime=runtime,
                       job_id=browser_job, hashes=maps.object_hashes(browser_payload))
        consumer = dict(app_dir=consumer_dir / ('app-' + consumer_rev), python=consumer_python,
                        hashes=maps.object_hashes(consumer_payload),
                        audit_state=browser_dir / 'state', state_dir=consumer_dir, home=home, app_id=123,
                        key_file=key, packages=None, repo=self.root / 'bass-automatic-maps-cases', job=consumer_job)
        for path, values in (
            (browser_dir / 'run-bass-google-audit.py', browser),
            (home / 'scripts/bass_maps_cases_daily.py', consumer),
        ):
            source = '\n'.join(f'{name} = {(str(val) if isinstance(val, Path) else val)!r}'
                               for name, val in values.items())
            path.write_text(source + '\nraise RuntimeError()\n', encoding='utf-8')
        options = SimpleNamespace(hermes_home=home, destination=destination, venue='v-fixture', receipt='a' * 64,
                                  browser_python=None, browser_runtime=None, repo=self.root, git=git,
                                  consumer_revision=None)
        with patch.object(maps, 'verified_objects', side_effect=[browser_payload, consumer_payload]), patch(
            'builtins.print'
        ):
            self.assertEqual(maps.stage(options), 0)
        cfg = maps.sealed_config(root=destination)
        self.assertEqual(cfg['consumer']['key_file'], str(key))
        self.assertFalse(key.exists())
        self.assertEqual(maps.checked_payload('browser', cfg['browser'], destination), destination / 'browser')
        self.assertEqual(cfg['consumer']['revision'], consumer_rev)

        options.consumer_revision = revision
        options.destination = self.root / 'revised'
        with patch.object(maps, 'verified_objects', side_effect=[
            browser_payload, ValueError('git_and_launcher_hashes_differ'),
        ]), patch('builtins.print'), patch.object(maps, 'revised_consumer_objects') as revised:
            with self.assertRaisesRegex(ValueError, 'git_and_launcher_hashes_differ'):
                maps.stage(options)
            revised.assert_not_called()
        revised_payload = fixture_payload(revision)
        with patch.object(maps, 'verified_objects', side_effect=[browser_payload, consumer_payload, revised_payload]
                          ) as verified, patch.object(maps, 'git_read', side_effect=[revision.encode(), b'',
                                                                                    revision.encode()]) as git_read:
            with patch('builtins.print'):
                self.assertEqual(maps.stage(options), 0)
        self.assertEqual(verified.call_args_list, [
            unittest.mock.call(self.root, git, 'browser', browser['hashes']),
            unittest.mock.call(self.root, git, 'consumer', consumer['hashes']),
            unittest.mock.call(self.root, git, 'consumer', None, revision=revision),
        ])
        self.assertEqual(git_read.call_count, 3)
        cfg = maps.sealed_config(root=options.destination)
        self.assertEqual(cfg['consumer']['revision'], revision)
        self.assertEqual(cfg['consumer']['hashes'], maps.object_hashes(revised_payload))
        self.assertEqual(cfg['browser']['revision'], browser_rev)

    @unittest.skipUnless(os.name == 'nt', 'Uses Windows PowerShell without registering tasks')
    def test_disabled_task_xml(self):
        ps = str(maps.system_powershell())
        script = self.root / 'windows_maps_task.ps1'
        check = subprocess.run(
            [ps, '-NoProfile', '-NonInteractive', '-Command',
             "[Security.Principal.WindowsIdentity]::GetCurrent().User.Value + ':' + [TimeZoneInfo]::Local.Id"],
            check=True, capture_output=True, text=True,
        )
        sid, zone = check.stdout.strip().split(':', 1)
        if zone != 'GMT Standard Time':
            self.skipTest('Task generator requires the Windows London time zone')
        code = {name: (SOURCE / name).read_bytes() for name in maps.CODE}
        for name, data in code.items():
            (self.root / name).write_bytes(data)
        config = {'version': 1, 'sid': sid, 'code': {name: maps.sha(data) for name, data in code.items()}}
        (self.root / 'private.json').write_bytes(maps.encode(config))
        ns = {'t': 'http://schemas.microsoft.com/windows/2004/02/mit/task'}
        for role in maps.ROLE:
            for phase in ('rehearsal', 'production'):
                result = subprocess.run([ps, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'RemoteSigned',
                                         '-File', str(script), '-Operation', 'Xml', '-Role', role, '-Phase', phase],
                                        check=True, capture_output=True, text=True)
                root = ET.fromstring(result.stdout)
                self.assertEqual(root.findtext('t:Settings/t:Enabled', namespaces=ns), 'false')
                self.assertEqual(root.findtext('t:Settings/t:MultipleInstancesPolicy', namespaces=ns), 'IgnoreNew')
                self.assertEqual(root.findtext('t:Principals/t:Principal/t:LogonType', namespaces=ns),
                                 'InteractiveToken')
                self.assertEqual(len(root.find('t:Triggers', ns)), 0 if phase == 'rehearsal' else 2)
                interval = root.findtext('t:Triggers/t:CalendarTrigger/t:Repetition/t:Interval', namespaces=ns)
                self.assertEqual(interval, 'PT15M' if (role, phase) == ('consumer', 'production') else None)


if __name__ == '__main__':
    unittest.main()
