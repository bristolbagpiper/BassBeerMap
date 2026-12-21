"""Offline tests through the sealed task entry and in-memory GitHub wire."""

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import github_owner_app as app
import windows_directory_clock as clock


REPO = Path(__file__).resolve().parents[1]
HEAD = 'a' * 40
REVISION = 'b' * 40
BOT = dict(id=clock.ACTOR, login=clock.LOGIN, type='Bot')
TOKEN = 'ghs_fixture-only'
APP_CLASS = app.OwnerReplyApp


@unittest.skipUnless(os.name == 'nt', 'Windows ACL inheritance')
class DirectoryStagingTests(unittest.TestCase):
    def test_private_stage_inherits_before_config_write_and_after_rename(self):
        from windows_maps import system_powershell

        ps = system_powershell()
        sid = subprocess.check_output(
            [str(ps), '-NoProfile', '-NonInteractive', '-Command',
             '[Security.Principal.WindowsIdentity]::GetCurrent().User.Value'],
            timeout=15).decode('ascii').strip()
        with TemporaryDirectory(dir=REPO) as scratch:
            base = Path(scratch).resolve() / 'BassBeerMap-DirectoryClock'
            base.mkdir()
            # Replace the DACL on this new fixture directory only. Changing
            # inheritance on its existing ACL can leave explicit foreign ACEs.
            fixture_acl = """
$ErrorActionPreference = 'Stop'
$path = $env:BASS_DIRECTORY_FIXTURE
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User
if ($sid.Value -cne $env:BASS_DIRECTORY_FIXTURE_SID) { throw 'Unexpected fixture user' }
$inherit = [Security.AccessControl.InheritanceFlags]::ContainerInherit -bor
    [Security.AccessControl.InheritanceFlags]::ObjectInherit
$full = [Security.AccessControl.FileSystemRights]::FullControl
$acl = [Security.AccessControl.DirectorySecurity]::new()
$acl.SetOwner($sid)
$acl.SetAccessRuleProtection($true, $false)
$acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
    $sid, $full, $inherit, 'None', 'Allow'))
Set-Acl -LiteralPath $path -AclObject $acl
$actual = Get-Acl -LiteralPath $path
$rules = @($actual.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
if (!$actual.AreAccessRulesProtected -or
    $actual.GetOwner([Security.Principal.SecurityIdentifier]).Value -cne $sid.Value -or
    $rules.Count -ne 1 -or $rules[0].IdentityReference.Value -cne $sid.Value -or
    $rules[0].IsInherited -or $rules[0].AccessControlType -ne 'Allow' -or
    $rules[0].FileSystemRights -ne $full -or $rules[0].InheritanceFlags -ne $inherit -or
    $rules[0].PropagationFlags -ne 'None') { throw 'Unexpected private fixture ACL' }
"""
            subprocess.run([str(ps), '-NoProfile', '-NonInteractive', '-Command', fixture_acl],
                           env=dict(os.environ, BASS_DIRECTORY_FIXTURE=str(base),
                                    BASS_DIRECTORY_FIXTURE_SID=sid),
                           check=True, timeout=30)
            target = base / REVISION
            raw = b'fixture config'
            checks = []
            native_check = clock.check_stage_acl

            def verified(ps, path, sid):
                native_check(ps, path, sid)
                checks.append((path, (path / clock.CONFIG).read_bytes()))

            with patch.object(clock, 'check_stage_acl', side_effect=verified):
                clock.publish_stage(ps, target, sid, {clock.ENTRY: b'fixture payload'}, raw)

            staging = checks[0][0]
            self.assertEqual(staging.parent, base)
            self.assertNotEqual(staging, target)
            self.assertEqual(checks, [(staging, b''), (staging, raw), (target, raw)])
            self.assertEqual(list(base.iterdir()), [target])


class Reply(io.BytesIO):
    def __init__(self, url, payload, status=200):
        super().__init__(json.dumps(payload).encode('ascii'))
        self.url, self.status = url, status

    def geturl(self):
        return self.url


class DirectoryTaskTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        temp = Path(stack.enter_context(TemporaryDirectory(dir=REPO))).resolve()
        base = temp / 'BassBeerMap-DirectoryClock'
        self.root = base / REVISION
        self.claims = base / 'claims'
        self.claims.mkdir(parents=True)
        (self.root / 'runs').mkdir(parents=True)
        self.config = dict(version=1, revision=REVISION, sid='S-1-5-21-1-2-3-1000',
                           app=dict(app_id='123456', home=str(temp), repo=str(REPO), packages=None,
                                    audit_state=str(temp / 'state' / 'audit.json'),
                                    state_dir=str(temp / 'state'), key_file=str(temp / 'unused.pem')),
                           gates=dict(pdf='c' * 40, validation='d' * 40), files={})
        for name in (clock.ENTRY, clock.SCRIPT, clock.NATIVE_HELPER):
            data = (REPO / name).read_bytes()
            (self.root / name).write_bytes(data)
            self.config['files'][name] = clock.digest(data)
        self.raw = json.dumps(self.config).encode('ascii')
        (self.root / clock.CONFIG).write_bytes(self.raw)
        self.seal = clock.digest(self.raw)
        self.now = datetime(2026, 12, 21, 7, tzinfo=timezone.utc)
        self.calls = []
        self.posts = []
        self.runs = {}
        self.legacy = []
        self.remote = []
        self.run_update = {}
        self.job_update = {}
        self.workflow_update = {}
        self.failed_step = None
        self.response_id = None
        self.uncertain = False
        self.blob_override = None
        self.app_permissions = app.PERMISSIONS.copy()
        self.native_ok = True
        self.offline = False
        stack.enter_context(patch.object(sys, 'path', sys.path[:]))
        stack.enter_context(patch.object(clock, 'ROOT', self.root))
        stack.enter_context(patch('windows_pin_review.ROOT', self.root))
        stack.enter_context(patch.object(clock, 'local_now', lambda: self.now))
        stack.enter_context(patch.object(clock.subprocess, 'run', self.attest))
        stack.enter_context(patch('windows_maps.system_powershell', return_value='fixture-powershell'))
        stack.enter_context(patch.object(app, 'check_key_path', side_effect=lambda path, **_: path))
        stack.enter_context(patch.object(app, 'open_exact', self.wire))
        stack.enter_context(patch.object(app, 'OwnerReplyApp', side_effect=lambda *args: APP_CLASS(
            *args, opener=self.wire, now=lambda: self.now.timestamp(), signer=lambda *_: 'fixture-jwt')))

    def attest(self, args, **kwargs):
        self.assertEqual(args[0:6], ['fixture-powershell', '-NoProfile', '-NonInteractive',
                                    '-ExecutionPolicy', 'RemoteSigned', '-File'])
        self.assertEqual(args[6:], [str(self.root / clock.SCRIPT), '-Operation', 'Attest',
                                   '-Job', self.slot, '-Phase', self.phase, '-Seal', self.seal])
        return subprocess.CompletedProcess(args, int(not self.native_ok),
                                           stdout=str(uuid4()).encode('ascii'))

    def wire(self, request, *, timeout):
        self.assertGreater(timeout, 0)
        target = urlsplit(request.full_url)
        self.assertEqual((target.scheme, target.netloc), ('https', 'api.github.com'))
        path = target.path
        method = request.get_method()
        self.calls.append((method, path))
        if self.offline:
            raise TimeoutError('fictional GitHub offline')
        owner = dict(id=app.OWNER_ID, login=app.OWNER, type='User')
        repo = dict(id=17, full_name=clock.REPOSITORY, name=app.REPO, owner=owner)
        token_endpoint = app.INSTALLATION + '/access_tokens'
        if path in (app.INSTALLATION, app.REPO_INSTALLATION, app.BOT, token_endpoint, '/installation/repositories'):
            payload, status = dict(BOT), 200
            if path in (app.INSTALLATION, app.REPO_INSTALLATION):
                payload = dict(id=app.INSTALLATION_ID, app_id=123456, app_slug=app.APP_SLUG,
                               account=owner, target_id=app.OWNER_ID, target_type='User',
                               suspended_at=None, repository_selection='selected', permissions=self.app_permissions)
            if path == '/installation/repositories':
                payload = dict(total_count=1, repositories=[repo])
                self.assertEqual(request.get_header('Authorization'), 'Bearer ' + TOKEN)
            if path == token_endpoint:
                self.assertEqual(method, 'POST')
                self.assertEqual(json.loads(request.data), dict(repositories=[app.REPO], permissions=app.PERMISSIONS))
                payload = dict(token=TOKEN, expires_at=(self.now + timedelta(hours=1)).isoformat(),
                               repository_selection='selected', permissions=app.PERMISSIONS, repositories=[repo])
                status = 201
            else:
                self.assertEqual(method, 'GET')
            return Reply(request.full_url, payload, status)

        prefix = '/repos/' + clock.REPOSITORY
        self.assertTrue(path.startswith(prefix + '/'))
        path = path.removeprefix(prefix)
        api = clock.Actions(self.slot)
        query = parse_qs(target.query)
        if method == 'POST':
            self.assertEqual(path, api.workflow + '/dispatches')
            self.assertEqual(request.get_header('Authorization'), 'Bearer ' + TOKEN)
            expected = {'ref': 'main'}
            if self.slot == 'pdf':
                expected['inputs'] = {'allow_reindex': 'false'}
            self.assertEqual(json.loads(request.data), expected)
            day = self.now.date().isoformat()
            self.assertTrue((self.claims / f'{self.slot}-{day}.claim.json').is_file())
            self.assertFalse((self.claims / f'{self.slot}-{day}.run.json').exists())
            self.posts.append(self.slot)
            run_id = 1000 + len(self.posts)
            self.runs[run_id] = dict(id=run_id, workflow_id=api.id, name=api.name, path=api.path,
                                     head_branch='main', head_sha=HEAD, event='workflow_dispatch', run_attempt=1,
                                     repository=repo, head_repository=repo, status='completed', conclusion='success',
                                     actor=BOT, triggering_actor=BOT, created_at=self.now.isoformat())
            if self.uncertain:
                raise TimeoutError('fictional dispatch response was lost')
            payload = dict(workflow_run_id=self.response_id or run_id,
                           run_url=f'{clock.BASE}/actions/runs/{run_id}',
                           html_url=f'{clock.WEB}/actions/runs/{run_id}')
        else:
            self.assertEqual(method, 'GET')
            self.assertIsNone(request.get_header('Authorization'))
            if path == api.workflow:
                payload = dict(id=api.id, name=api.name, path=api.path, state='active') | self.workflow_update
            elif path == '/git/ref/heads/main':
                payload = dict(ref='refs/heads/main', object=dict(sha=HEAD, type='commit'))
            elif path == '/contents/' + api.path:
                self.assertEqual(query, {'ref': [HEAD]})
                payload = dict(type='file', path=api.path, sha=self.blob_override or self.config['gates'][self.slot])
            elif path == api.workflow + '/runs':
                self.assertEqual(query['branch'], ['main'])
                runs = self.legacy if query['event'] == ['schedule'] else self.remote
                if 'status' in query:
                    runs = [run for run in runs if run['status'] in query['status']]
                payload = dict(total_count=len(runs), workflow_runs=runs)
            else:
                parts = path.split('/')
                self.assertEqual(parts[1:3], ['actions', 'runs'])
                run_id = int(parts[3])
                day = self.now.date().isoformat()
                self.assertTrue((self.claims / f'{self.slot}-{day}.run.json').is_file())
                if len(parts) == 4:
                    payload = self.runs[run_id] | self.run_update
                else:
                    self.assertEqual(parts[4:], ['attempts', '1', 'jobs'])
                    steps = [dict(name=name, status='completed',
                                  conclusion='skipped' if name == self.failed_step else 'success')
                             for name in api.steps]
                    job = dict(id=77, run_id=run_id, head_sha=HEAD, name=api.job, status='completed',
                               conclusion='success', steps=steps)
                    payload = dict(total_count=1, jobs=[job | self.job_update])
        return Reply(request.full_url, payload)

    def invoke(self, slot='pdf', phase='production', expected=0, *, operation='task'):
        self.slot, self.phase = slot, phase
        receipts = set((self.root / 'runs').glob(f'{slot}-*.json'))
        args = [clock.ENTRY, operation, slot]
        if operation == 'task':
            args.append(phase)
        with patch.object(sys, 'argv', [*args, self.seal]):
            self.assertEqual(clock.main(), expected)
        if operation == 'task' and self.native_ok:
            new_receipt, = set((self.root / 'runs').glob(f'{slot}-*.json')) - receipts
            record = json.loads(new_receipt.read_bytes())
            self.assertNotIn(TOKEN, json.dumps(record))
            self.assertNotIn('fixture-jwt', json.dumps(record))
            return record

    def listed(self, *, job='pdf', event='schedule', status='completed', day=None):
        api = clock.Actions(job)
        stamp = (day or self.now).isoformat()
        return dict(id=314, workflow_id=api.id, head_branch='main', path=api.path, event=event,
                    status=status, created_at=stamp, run_started_at=stamp, updated_at=stamp,
                    actor=BOT, triggering_actor=BOT)

    def test_00_both_native_entries_accept_once_with_independent_days_and_claims(self):
        for job in clock.JOBS:
            self.invoke(job, operation='preflight')
            first = self.invoke(job)
            self.assertEqual(first['state'], 'actions_verified')
            self.assertEqual(first['actions_job_id'], 77)
            self.assertEqual(first['actions_run_id'], self.invoke(job)['actions_run_id'])
        self.assertEqual(self.posts, ['pdf', 'validation'])
        self.assertEqual(len(list(self.claims.glob('*.run.json'))), 2)
        self.now += timedelta(days=1)
        self.assertEqual(self.invoke('validation')['state'], 'actions_verified')
        self.assertEqual(self.posts, ['pdf', 'validation', 'validation'])

    def test_cutover_suppresses_same_day_and_active_legacy_independently(self):
        self.legacy = [self.listed()]
        self.assertEqual(self.invoke()['state'], 'legacy_schedule_present')
        self.legacy = [self.listed(job='validation', status='queued', day=self.now - timedelta(days=46))]
        self.assertEqual(self.invoke('validation')['state'], 'legacy_schedule_present')
        self.legacy = []
        self.assertEqual(self.invoke()['state'], 'legacy_schedule_present')
        self.assertEqual(self.posts, [])

    def test_stale_completed_legacy_does_not_block(self):
        self.legacy = [self.listed(day=self.now - timedelta(days=2))]
        self.assertEqual(self.invoke()['state'], 'actions_verified')

    def test_calendar_windows_are_independent(self):
        self.now = self.now.replace(hour=6, minute=16)
        self.assertEqual(self.invoke()['state'], 'outside_daily_window')
        self.now += timedelta(minutes=1)
        self.assertEqual(self.invoke()['state'], 'actions_verified')
        self.assertEqual(self.invoke('validation')['state'], 'outside_daily_window')
        self.now += timedelta(minutes=30)
        self.assertEqual(self.invoke('validation')['state'], 'actions_verified')

    def test_new_seal_rechecks_old_accepted_run_without_posting(self):
        first = self.invoke()
        revision = 'e' * 40
        previous = self.root
        self.root = previous.parent / revision
        self.root.mkdir()
        (self.root / 'runs').mkdir()
        for name in self.config['files']:
            (self.root / name).write_bytes((previous / name).read_bytes())
        self.config['revision'] = revision
        raw = json.dumps(self.config).encode('ascii')
        self.seal = clock.digest(raw)
        (self.root / clock.CONFIG).write_bytes(raw)
        with patch.object(clock, 'ROOT', self.root):
            second = self.invoke()
        self.assertEqual(second['state'], 'actions_verified')
        self.assertEqual(second['actions_run_id'], first['actions_run_id'])
        self.assertEqual(self.posts, ['pdf'])

    def test_duplicate_remote_and_competing_lock_are_no_ops(self):
        from hermes_file_lock import acquire_file_lock, release_file_lock

        lock = acquire_file_lock(self.claims / 'pdf.lock')
        try:
            self.assertEqual(self.invoke()['state'], 'another_instance_owns_claim')
        finally:
            release_file_lock(lock)
        self.remote = [self.listed(event='workflow_dispatch')]
        self.assertEqual(self.invoke()['state'], 'remote_dispatch_present')
        self.assertEqual(self.posts, [])

    def test_unknown_post_is_never_repeated(self):
        self.uncertain = True
        self.assertEqual(self.invoke(expected=1)['state'], 'claim_before_post')
        self.assertEqual(self.invoke(expected=1)['error'], 'prior_post_outcome_unknown')
        self.assertEqual(self.posts, ['pdf'])

    def test_string_dispatch_id_is_unknown(self):
        self.response_id = '1001'
        self.assertEqual(self.invoke(expected=1)['error'], 'unknown_dispatch_result')
        self.assertEqual(self.invoke(expected=1)['error'], 'prior_post_outcome_unknown')
        self.assertEqual(self.posts, ['pdf'])

    def test_malformed_run_actor_and_receipt_are_rejected(self):
        self.run_update = dict(triggering_actor=BOT | {'id': str(clock.ACTOR)})
        self.assertEqual(self.invoke(expected=1)['error'], 'unexpected_run_identity')
        path = next(self.claims.glob('*.run.json'))
        record = json.loads(path.read_bytes())
        path.write_text(json.dumps(record | {'actions_run_id': str(record['actions_run_id'])}), encoding='ascii')
        self.assertEqual(self.invoke(expected=1)['error'], 'invalid_accepted_receipt')
        self.assertEqual(self.posts, ['pdf'])

    def test_wrong_job_and_failed_step_are_rejected(self):
        self.job_update = dict(name='another-job')
        self.assertEqual(self.invoke(expected=1)['error'], 'missing_expected_job')
        self.job_update = {}
        self.failed_step = clock.Actions('validation').steps[0]
        self.assertEqual(self.invoke('validation', expected=1)['error'], 'required_step_failed')

    def test_denies_unapproved_blob_workflow_permissions_and_native_owner(self):
        self.blob_override = 'e' * 40
        self.assertEqual(self.invoke(expected=1)['error'], 'workflow_blob_not_approved')
        self.blob_override = None
        self.workflow_update = dict(id=999)
        self.assertEqual(self.invoke(expected=1)['error'], 'wrong_active_workflow')
        self.workflow_update = {}
        self.app_permissions['contents'] = 'write'
        self.assertEqual(self.invoke(expected=1)['error'], 'AppInstallationError')
        self.native_ok = False
        previous = self.calls[:]
        self.invoke(expected=1)
        self.assertEqual(self.calls, previous)
        self.assertEqual(self.posts, [])
        with patch.object(sys, 'argv', [clock.ENTRY, 'task', 'another-job', 'production', self.seal]):
            with self.assertRaises(SystemExit) as rejected:
                clock.main()
        self.assertEqual(rejected.exception.code, 2)

    def test_rehearsal_is_get_only_and_does_not_require_promotion(self):
        self.blob_override = 'f' * 40
        for job in clock.JOBS:
            self.assertEqual(self.invoke(job, 'rehearsal')['state'], 'get_only_verified')
        self.assertTrue(self.calls)
        self.assertTrue(all(method == 'GET' for method, _ in self.calls))
        self.assertEqual(list(self.claims.iterdir()), [])
        self.offline = True
        self.assertEqual(self.invoke('validation', 'rehearsal', expected=1)['error'], 'AppInstallationError')
        self.assertTrue(all(method == 'GET' for method, _ in self.calls))

    def test_producer_contracts(self):
        for key, (_, name, file, job, _, _, steps) in clock.JOBS.items():
            workflow = (REPO / '.github/workflows' / file).read_text(encoding='utf-8')
            self.assertTrue(workflow.startswith(f'name: {name}\n'))
            self.assertIn(f'\n  {job}:\n', workflow)
            self.assertIn('\n  workflow_dispatch:', workflow)
            self.assertNotIn('\n  schedule:', workflow)
            for step in steps:
                self.assertIn(f'- name: {step}\n', workflow)
            if key == 'pdf':
                self.assertIn('paths: ["*.pdf"]', workflow)
                self.assertIn('timeout-minutes: 65', workflow)
                self.assertIn('uses: ./.github/workflows/bass-pin-review.yml', workflow)
            else:
                self.assertIn('run: python audit_map_health.py --integrity-only', workflow)


if __name__ == '__main__':
    unittest.main()
