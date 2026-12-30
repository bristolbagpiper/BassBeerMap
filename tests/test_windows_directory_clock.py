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
import trading_review_clock as trading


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


class DirectoryGateTests(unittest.TestCase):
    def test_trading_staging_checks_only_its_fixed_workflow_and_requires_cron_removal(self):
        from unittest.mock import call

        ref = f'{REVISION}:{trading.PATH}'
        with patch('windows_maps.git_read', return_value=b'on:\n  schedule:\n') as read:
            with self.assertRaisesRegex(ValueError, 'stage_the_trigger_removal_commit'):
                clock.stage_gates(REPO, 'fixture-git', REVISION, ('trading',))
            read.assert_called_once_with(REPO, 'fixture-git', 'cat-file', 'blob', ref)
        with patch('windows_maps.git_read', side_effect=[b'on:\n  workflow_dispatch:\n', b'c' * 40]) as read:
            self.assertEqual(clock.stage_gates(REPO, 'fixture-git', REVISION, ('trading',)), {'trading': 'c' * 40})
            self.assertEqual(read.call_args_list, [call(REPO, 'fixture-git', 'cat-file', 'blob', ref),
                                                  call(REPO, 'fixture-git', 'rev-parse', ref)])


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
        self.protected = True
        self.default_branch = 'main'
        self.other_jobs = []
        self.list_total = None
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
        self.assertTrue(path == prefix or path.startswith(prefix + '/'))
        path = path.removeprefix(prefix)
        api = clock.Actions(self.slot)
        query = parse_qs(target.query)
        if method == 'POST':
            self.assertEqual(path, api.workflow + '/dispatches')
            self.assertEqual(request.get_header('Authorization'), 'Bearer ' + TOKEN)
            expected = {'ref': 'main'}
            if self.slot == 'pdf':
                expected['inputs'] = {'allow_reindex': 'false'}
            elif self.slot == 'trading':
                expected['inputs'] = {'daily_slot': self.now.date().isoformat()}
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
            if self.slot == 'trading':
                self.runs[run_id]['display_title'] = trading.TITLE + day
            if self.uncertain:
                raise TimeoutError('fictional dispatch response was lost')
            payload = dict(workflow_run_id=self.response_id or run_id,
                           run_url=f'{clock.BASE}/actions/runs/{run_id}',
                           html_url=f'{clock.WEB}/actions/runs/{run_id}')
        else:
            self.assertEqual(method, 'GET')
            if self.slot != 'trading':
                self.assertIsNone(request.get_header('Authorization'))
            if path == api.workflow:
                payload = dict(id=api.id, name=api.name, path=api.path, state='active') | self.workflow_update
            elif path == '':
                payload = dict(repo, default_branch=self.default_branch)
            elif path == '/git/ref/heads/main':
                payload = dict(ref='refs/heads/main', object=dict(sha=HEAD, type='commit'))
            elif path == '/branches/main':
                payload = dict(name='main', protected=self.protected, commit={'sha': HEAD})
            elif path == '/contents/' + api.path:
                self.assertEqual(query, {'ref': [HEAD]})
                payload = dict(type='file', path=api.path, sha=self.blob_override or self.config['gates'][self.slot])
            elif path.startswith('/contents/'):
                file = path.removeprefix('/contents/')
                self.assertEqual(query, {'ref': [HEAD]})
                payload = dict(type='file', path=file, sha=self.config['trading_files'][file])
            elif path == api.workflow + '/runs':
                self.assertEqual(query['branch'], ['main'])
                runs = self.legacy if query['event'] == ['schedule'] else self.remote
                if 'status' in query:
                    runs = [run for run in runs if run['status'] in query['status']]
                offset = (int(query.get('page', ['1'])[0]) - 1) * 100
                payload = dict(total_count=len(runs) if self.list_total is None else self.list_total,
                               workflow_runs=runs[offset:offset + 100])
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
                    others = [dict(run_id=run_id, head_sha=HEAD, status='completed', **other)
                              for other in self.other_jobs]
                    payload = dict(total_count=1 + len(others), jobs=[job | self.job_update, *others])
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
                    actor=BOT, triggering_actor=BOT, display_title=api.name)

    def test_00_both_native_entries_accept_once_with_independent_days_and_claims(self):
        for job in clock.DIRECTORY_PAIR:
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
        for job in clock.DIRECTORY_PAIR:
            self.assertEqual(self.invoke(job, 'rehearsal')['state'], 'get_only_verified')
        self.assertTrue(self.calls)
        self.assertTrue(all(method == 'GET' for method, _ in self.calls))
        self.assertEqual(list(self.claims.iterdir()), [])
        self.offline = True
        self.assertEqual(self.invoke('validation', 'rehearsal', expected=1)['error'], 'AppInstallationError')
        self.assertTrue(all(method == 'GET' for method, _ in self.calls))

    def select_trading(self):
        self.config['gates'] = {'trading': 'c' * 40}
        self.config['trading_files'] = dict.fromkeys(clock.TRADING_GATES, 'd' * 40)
        raw = json.dumps(self.config).encode('ascii')
        (self.root / clock.CONFIG).write_bytes(raw)
        self.seal = clock.digest(raw)
        self.now = self.now.replace(hour=5, minute=23)

    def test_trading_rehearsal_and_production_entry_only_dispatch_exact_slot_once(self):
        self.select_trading()
        self.blob_override = 'f' * 40
        self.assertEqual(self.invoke('trading', 'rehearsal')['state'], 'get_only_verified')
        self.assertTrue(all(method == 'GET' for method, _ in self.calls))
        self.invoke('trading', expected=1, operation='preflight')
        self.blob_override = None
        self.invoke('trading', operation='preflight')
        self.invoke('pdf', expected=1, operation='preflight')
        self.other_jobs = [dict(name='reply-replay', conclusion='skipped')]
        self.run_update = dict(name=trading.TITLE + self.now.date().isoformat())
        self.now -= timedelta(minutes=1)
        self.assertEqual(self.invoke('trading')['state'], 'outside_daily_window')
        self.now += timedelta(minutes=1)
        first = self.invoke('trading')
        self.assertEqual(first['state'], 'actions_verified')
        self.assertEqual(first['actions_run_id'], self.invoke('trading')['actions_run_id'])
        self.now += timedelta(days=1, minutes=30)
        self.assertEqual(self.invoke('trading')['state'], 'outside_daily_window')
        self.assertEqual(self.posts, ['trading'])

    def test_trading_ignores_unrelated_dispatches_across_pages_but_blocks_legacy_and_active_daily(self):
        self.select_trading()
        ordinary = self.listed(job='trading', event='workflow_dispatch')
        self.remote = [dict(ordinary, id=index + 400) for index in range(130)]
        self.legacy = [self.listed(job='trading')]
        self.assertEqual(self.invoke('trading')['state'], 'legacy_schedule_present')
        self.now += timedelta(days=1)
        self.legacy[0] = self.listed(job='trading', status='queued', day=self.now - timedelta(days=46))
        self.assertEqual(self.invoke('trading')['state'], 'legacy_schedule_present')
        self.now += timedelta(days=1)
        self.legacy = []
        active = self.listed(job='trading', event='workflow_dispatch', status='in_progress',
                             day=self.now - timedelta(days=1))
        self.remote.append(dict(active, display_title=trading.TITLE + '2026-12-22'))
        self.assertEqual(self.invoke('trading')['state'], 'remote_dispatch_present')
        self.assertEqual(self.posts, [])
        self.now += timedelta(days=1)
        self.remote.pop()
        self.assertEqual(self.invoke('trading')['state'], 'actions_verified')

    def test_trading_duplicate_on_later_page_and_ambiguous_get_hold(self):
        self.select_trading()
        ordinary = self.listed(job='trading', event='workflow_dispatch')
        self.remote = [dict(ordinary, id=index + 400) for index in range(130)]
        self.remote.append(dict(ordinary, display_title=trading.TITLE + self.now.date().isoformat()))
        self.list_total = 1000
        self.assertEqual(self.invoke('trading', expected=1)['error'], 'incomplete_run_listing')
        self.assertEqual(list(self.claims.glob('*.json')), [])
        self.list_total = None
        self.assertEqual(self.invoke('trading')['state'], 'remote_dispatch_present')
        self.assertEqual(self.posts, [])

    def test_trading_rejects_unprotected_main_and_never_repeats_ambiguous_post(self):
        self.select_trading()
        self.default_branch = 'other'
        self.assertEqual(self.invoke('trading', expected=1)['error'], 'wrong_default_branch')
        self.default_branch = 'main'
        self.protected = False
        self.assertEqual(self.invoke('trading', expected=1)['error'], 'unprotected_or_changed_main')
        self.protected = True
        self.uncertain = True
        self.assertEqual(self.invoke('trading', expected=1)['state'], 'claim_before_post')
        self.assertEqual(self.invoke('trading', expected=1)['error'], 'prior_post_outcome_unknown')
        self.assertEqual(self.posts, ['trading'])

    def test_trading_rejects_another_slots_run_name_with_the_correct_display_title(self):
        self.select_trading()
        self.run_update = dict(name=trading.TITLE + (self.now.date() - timedelta(days=1)).isoformat())
        self.assertEqual(self.invoke('trading', expected=1)['error'], 'unexpected_run_identity')

    def test_trading_requires_exact_title_and_only_review_job_to_execute(self):
        self.select_trading()
        self.run_update = dict(display_title='Trading notice review')
        self.assertEqual(self.invoke('trading', expected=1)['error'], 'unexpected_trading_daily_title')
        self.run_update = {}
        self.other_jobs = [dict(name='reply-replay', conclusion='success')]
        self.assertEqual(self.invoke('trading', expected=1)['error'], 'unexpected_daily_jobs')
        self.other_jobs = []
        self.failed_step = clock.Actions('trading').steps[-1]
        self.assertEqual(self.invoke('trading', expected=1)['error'], 'required_step_failed')
        self.assertEqual(self.posts, ['trading'])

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
            elif key == 'validation':
                self.assertIn('run: python audit_map_health.py --integrity-only', workflow)
            else:
                self.assertIn("format('Trading notice review - daily {0}', inputs.daily_slot)", workflow)
                self.assertIn('github.ref_protected', workflow)


if __name__ == '__main__':
    unittest.main()
