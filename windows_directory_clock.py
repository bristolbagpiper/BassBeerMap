"""Initiate existing directory workflows from native Windows tasks."""

import argparse
import ast
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic, sleep
from urllib.parse import urlencode
from urllib.request import Request
from uuid import UUID, uuid4


ROOT = Path(__file__).resolve().parent
ENTRY = 'windows_directory_clock.py'
SCRIPT = 'windows_directory_clock_task.ps1'
NATIVE_HELPER = 'windows_pin_review_task.ps1'
CONFIG = 'private.json'
REPOSITORY = 'bristolbagpiper/BassBeerMap'
BASE = 'https://api.github.com/repos/' + REPOSITORY
WEB = 'https://github.com/' + REPOSITORY
ACTOR = 366681427
LOGIN = 'bassbeermap-owner-replies[bot]'
TRADING_WORKFLOW_ID = 439779036
TRADING_NAME = 'Trading notice review'
TRADING_FILE = 'trading-notice-review.yml'
TRADING_TITLE = 'Trading notice review - daily '
TRADING_END = time(5, 53)
TRADING_GATES = ('trading_review_clock.py', ENTRY, 'venue_owner_workflow.py', 'trading_notice_workflow.mjs',
                 '.github/workflows/venue-inbox.yml', 'venue_inbox.py')
JOBS = {
    'pdf': (255002727, 'Update CSV From PDF', 'update-csv-from-pdf.yml', 'update-csv',
            '06:17', 160, ('Resolve latest PDF source', 'Download latest PDF from WordPress',
                           'Compare upstream PDF with the published source',
                           'Summarize import and publication states')),
    'validation': (373257574, 'Map validation', 'weekly-map-validation.yml', 'integrity',
                   '06:47', 35, ('Validate committed assets and read back the visitor-facing release',)),
    'trading': (TRADING_WORKFLOW_ID, TRADING_NAME, TRADING_FILE, 'review', '05:23', 12,
                ('Admit the original daily App dispatch',
                 'Recover missed replies and exact public readbacks',
                 'Check out production main again after scheduled Maps recovery',
                 'Verify the refreshed daily review code',
                 'Recover trading replies and deliver due reminders')),
}
DIRECTORY_PAIR = ('pdf', 'validation')
ACTIVE = ('queued', 'in_progress', 'requested', 'waiting', 'pending')
HEX40 = r'[0-9a-f]{40}'
HEX64 = r'[0-9a-f]{64}'
LIMIT = 4_000_000
STAGE_ACL_CHECK = """
$ErrorActionPreference = 'Stop'
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
if ($sid -cne $env:BASS_DIRECTORY_SID) { exit 1 }
$root = Get-Item -LiteralPath $env:BASS_DIRECTORY_STAGE -Force
$reparse = [IO.FileAttributes]::ReparsePoint
if (!$root.PSIsContainer -or ($root.Attributes -band $reparse)) { exit 1 }
$full = [Security.AccessControl.FileSystemRights]::FullControl
$inherit = [Security.AccessControl.InheritanceFlags]::ContainerInherit -bor
    [Security.AccessControl.InheritanceFlags]::ObjectInherit
foreach ($item in @($root) + @(Get-ChildItem -LiteralPath $root.FullName -Force)) {
    if ($item.Attributes -band $reparse) { exit 1 }
    $acl = Get-Acl -LiteralPath $item.FullName
    $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
    if ($acl.AreAccessRulesProtected -or
        $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -cne $sid -or
        @($rules | Where-Object { !$_.IsInherited -or $_.IdentityReference.Value -cne $sid -or
            $_.AccessControlType -ne 'Allow' }).Count) { exit 1 }
    $grant = @($rules | Where-Object { ($_.FileSystemRights -band $full) -eq $full -and
        $_.PropagationFlags -eq 'None' -and
        (!$item.PSIsContainer -or ($_.InheritanceFlags -band $inherit) -eq $inherit) })
    if (!$grant.Count) { exit 1 }
}
"""


def need(condition, code):
    if not condition:
        raise ValueError(code)


def digest(data):
    return sha256(data).hexdigest()


def plain(path):
    stat = path.lstat()
    need(path.is_absolute() and path.resolve(strict=True) == path
         and not getattr(stat, 'st_file_attributes', 0) & 0x400, 'nonlocal_or_linked_path')
    return path


def config_at(root, seal):
    raw = plain(root / CONFIG).read_bytes()
    need(digest(raw) == seal, 'configuration_seal_mismatch')
    config = json.loads(raw)
    files = config['files']
    need(config['version'] == 1 and root.name == config['revision']
         and root.parent.name == 'BassBeerMap-DirectoryClock'
         and re.fullmatch(HEX40, config['revision'])
         and set(config['gates']) in (set(DIRECTORY_PAIR), {'trading'})
         and all(re.fullmatch(HEX40, value) for value in config['gates'].values()),
         'invalid_directory_configuration')
    if 'trading' in config['gates']:
        validate_trading_gates(config['trading_files'])
    need({ENTRY, SCRIPT, NATIVE_HELPER} <= files.keys()
         and {item.name for item in plain(root).iterdir()} == {*files, CONFIG, 'runs'}
         and plain(root / 'runs').is_dir(), 'unexpected_payload_files')
    for name, expected in files.items():
        need(re.fullmatch(r'[a-z][a-z0-9_]*\.(py|ps1)', name)
             and digest(plain(root / name).read_bytes()) == expected, 'payload_changed')
    return config


def validate_trading_gates(gates):
    need(set(gates) == set(TRADING_GATES) and
         all(re.fullmatch(HEX40, value) for value in gates.values()), 'invalid_trading_code_gates')


def check_stage_acl(ps, path, sid):
    checked = subprocess.run([str(ps), '-NoProfile', '-NonInteractive', '-Command', STAGE_ACL_CHECK],
                             env=dict(os.environ, BASS_DIRECTORY_STAGE=str(plain(path)), BASS_DIRECTORY_SID=sid),
                             capture_output=True, timeout=30)
    need(checked.returncode == 0, 'private_stage_inheritance_required')


def publish_stage(ps, target, sid, files, raw):
    # Default-mode mkdir inherits the protected parent DACL. On Windows,
    # Python 3.14's tempfile mode 0700 sets a different protected DACL.
    prepared = target.parent / f'.directory-stage-{uuid4().hex}'
    prepared.mkdir()
    runs = prepared / 'runs'
    config = prepared / CONFIG
    created = []
    try:
        runs.mkdir()
        with config.open('xb'):
            created.append(config)
        check_stage_acl(ps, prepared, sid)
        for name, data in files.items():
            path = prepared / name
            with path.open('xb') as stream:
                created.append(path)
                stream.write(data)
        config.write_bytes(raw)
        check_stage_acl(ps, prepared, sid)
        plain(prepared).rename(target)
    except BaseException:
        plain(prepared)
        for path in created:
            path.unlink(missing_ok=True)
        if runs.exists():
            plain(runs).rmdir()
        prepared.rmdir()
        raise
    check_stage_acl(ps, target, sid)


def stage_gates(repo, git, revision, jobs):
    from windows_maps import git_read

    gates = {}
    for job in jobs:
        ref = f'{revision}:.github/workflows/{JOBS[job][2]}'
        raw = git_read(repo, git, 'cat-file', 'blob', ref)
        need(not re.search(rb'^  schedule\s*:', raw, re.M), 'stage_the_trigger_removal_commit')
        gates[job] = git_read(repo, git, 'rev-parse', ref).decode().strip()
    return gates


def stage(args):
    from github_owner_app import app_id
    from windows_maps import git_read, system_powershell

    repo, source = plain(args.repo), plain(args.source)
    revision, target = args.revision, args.destination
    need(re.fullmatch(HEX40, revision) and
         git_read(repo, args.git, 'rev-parse', revision + '^{commit}').decode().strip() == revision,
         'full_git_commit_required')
    names = set(git_read(repo, args.git, 'ls-tree', '--name-only', revision).decode('ascii').splitlines())
    files = {}
    pending = [ENTRY, SCRIPT, NATIVE_HELPER]
    while pending:
        name = pending.pop()
        if name in files:
            continue
        raw = git_read(repo, args.git, 'cat-file', 'blob', f'{revision}:{name}')
        files[name] = raw
        if name.endswith('.py'):
            for node in ast.walk(ast.parse(raw)):
                modules = ([node.module] if isinstance(node, ast.ImportFrom) else
                           [item.name for item in node.names] if isinstance(node, ast.Import) else [])
                pending.extend(module.split('.')[0] + '.py' for module in modules if module
                               and module.split('.')[0] + '.py' in names)
    need(files[ENTRY] == Path(__file__).read_bytes(), 'run_the_pinned_stager')
    jobs = ('trading',) if args.job == 'trading' else DIRECTORY_PAIR
    gates = stage_gates(repo, args.git, revision, jobs)

    source_config = json.loads(source.read_bytes())
    consumer = source_config['consumer']
    paths = ('home', 'repo', 'key_file', 'python', 'audit_state', 'state_dir', 'packages')
    app = {name: consumer[name] for name in paths}
    app['app_id'] = consumer['app_id']
    app_id(app['app_id'])
    for value in (app[name] for name in paths if name != 'packages' or app[name] is not None):
        path = Path(value)
        need(path.is_absolute() and not path.drive.startswith('\\') and ':' not in str(path)[2:],
             'source_paths_must_be_local')
    python = plain(Path(app['python']))
    need(python.is_file() and python.name.lower() == 'python.exe' and plain(Path(app['repo'])).is_dir(),
         'wrong_source_runtime')
    # The isolated entry disables automatic site loading. Maps can use the
    # existing venv packages when the source has no explicit package path.
    if app['packages'] is None and (packages := python.parent.parent / 'Lib' / 'site-packages').is_dir():
        need(plain(packages).is_relative_to(Path(app['home'])), 'invalid_source_packages')
        app['packages'] = str(packages)
    ps = system_powershell()
    sid = subprocess.check_output([str(ps), '-NoProfile', '-NonInteractive', '-Command',
                                   '[Security.Principal.WindowsIdentity]::GetCurrent().User.Value'],
                                  stderr=subprocess.DEVNULL, timeout=15).decode('ascii').strip()
    need(re.fullmatch(r'S-1-(?:\d+-)+\d+', sid) and source_config['version'] == 1
         and source_config['sid'] == sid, 'wrong_source_user')
    base = target.parent
    need(base.name == 'BassBeerMap-DirectoryClock' and base.parent == source.parent.parent
         and target.name == revision and not target.exists() and not base.is_relative_to(repo)
         and not base.is_relative_to(Path(app['home'])), 'use_the_private_versioned_sibling')
    plain(base.parent)
    if not base.exists():
        base.mkdir()
        subprocess.run([str(ps.parents[2] / 'icacls.exe'), str(base), '/inheritance:r',
                        '/grant:r', f'*{sid}:(OI)(CI)F'], capture_output=True, check=True, timeout=30)
    plain(base)
    ledger = base / 'claims'
    acl_check = (
        '$ErrorActionPreference="Stop"; '
        '$root=$env:BASS_DIRECTORY_ROOT; '
        '$sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value; '
        'foreach ($path in @($root,(Join-Path $root "claims"))) { '
        'if (!(Test-Path -LiteralPath $path)) { continue }; '
        '$a=Get-Acl -LiteralPath $path; '
        'if (($path -eq $root -and !$a.AreAccessRulesProtected) -or '
        '$a.GetOwner([Security.Principal.SecurityIdentifier]).Value -ne $sid -or '
        '@($a.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]) | '
        'Where-Object { $_.IdentityReference.Value -ne $sid }).Count) { exit 1 } }'
    )
    if ledger.exists():
        need(plain(ledger).is_dir(), 'invalid_claim_directory')
    checked = subprocess.run([str(ps), '-NoProfile', '-NonInteractive', '-Command', acl_check],
                             env=dict(os.environ, BASS_DIRECTORY_ROOT=str(base)),
                             capture_output=True, timeout=30)
    need(checked.returncode == 0, 'private_root_acl_required')
    ledger.mkdir(exist_ok=True)
    config = dict(version=1, revision=revision, sid=sid, app=app, gates=gates,
                  files={name: digest(raw) for name, raw in files.items()})
    if jobs == ('trading',):
        config['trading_files'] = {
            name: git_read(repo, args.git, 'rev-parse', f'{revision}:{name}').decode().strip()
            for name in TRADING_GATES
        }
        validate_trading_gates(config['trading_files'])
    raw = json.dumps(config, ensure_ascii=True, sort_keys=True).encode('ascii')
    seal = digest(raw)
    publish_stage(ps, target, sid, files, raw)
    config_at(target, seal)
    print(json.dumps(dict(state='staged', revision=revision, seal=seal)))


def positive(value):
    return type(value) is int and value > 0


def actor(value):
    return (type(value) is dict and positive(value.get('id')) and value['id'] == ACTOR
            and value.get('login') == LOGIN and value.get('type') == 'Bot')


def local_now():
    return datetime.now(timezone.utc).astimezone()


def timestamp(value):
    stamp = datetime.fromisoformat(value)
    need(stamp.utcoffset() is not None, 'missing_timestamp_offset')
    return stamp


def touches(stamp, day, zone=None):
    return day in (stamp.astimezone(zone).date(), stamp.astimezone(timezone.utc).date())


def json_response(response, expected_url):
    from venue_owner_intent import load_strict

    raw = response.read(LIMIT + 1)
    need(response.status == 200 and response.geturl() == expected_url and len(raw) <= LIMIT,
         'unexpected_actions_response')
    result = load_strict(raw)
    need(type(result) is dict, 'invalid_actions_response')
    return result


def headers():
    return {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2026-03-10',
            'User-Agent': 'BassBeerMap-directory-clock', 'Cache-Control': 'no-cache'}


class Actions:
    """Read-only access to the fixed repository and selected workflow."""

    def __init__(self, job, *, token=None, zone=None):
        self.key = job
        self.token = token
        self.zone = zone
        self.id, self.name, file, self.job, _, _, self.steps = JOBS[job]
        self.path = '.github/workflows/' + file
        self.workflow = f'/actions/workflows/{self.id}'

    def get(self, path, *, timeout=15):
        from github_owner_app import open_exact

        need(re.fullmatch(r'(?:/[A-Za-z0-9_.-]+)*(?:\?[A-Za-z0-9_=&%+.-]+)?', path)
             and not {'.', '..'}.intersection(path.partition('?')[0].split('/')),
             'invalid_actions_read_path')
        url = BASE + path
        request_headers = headers()
        if self.token:
            request_headers['Authorization'] = 'Bearer ' + self.token
        with open_exact(Request(url, headers=request_headers, method='GET'), timeout=timeout) as response:
            return json_response(response, url)

    def workflow_readback(self):
        info = self.get(self.workflow)
        need(positive(info['id']) and (info['id'], info['name'], info['path'], info['state']) ==
             (self.id, self.name, self.path, 'active'), 'wrong_active_workflow')

    def blob(self, head, expected, *, path=None):
        need(re.fullmatch(HEX40, head), 'invalid_head_sha')
        path = self.path if path is None else path
        item = self.get(f'/contents/{path}?ref={head}')
        need((item['type'], item['path'], item['sha']) == ('file', path, expected),
             'workflow_blob_not_approved')

    def trading_code(self, head, gates):
        validate_trading_gates(gates)
        for path, blob in gates.items():
            self.blob(head, blob, path=path)

    def promoted(self, expected, *, gates=None):
        ref = self.get('/git/ref/heads/main')
        need(ref['ref'] == 'refs/heads/main' and ref['object']['type'] == 'commit', 'wrong_main_ref')
        head = ref['object']['sha']
        self.blob(head, expected)
        if self.key == 'trading':
            repo = self.get('')
            need(repo['full_name'] == REPOSITORY and repo['default_branch'] == 'main', 'wrong_default_branch')
            branch = self.get('/branches/main')
            need(branch['name'] == 'main' and branch['protected'] is True
                 and branch['commit']['sha'] == head, 'unprotected_or_changed_main')
            self.trading_code(head, gates)

    def listing(self, event, **filters):
        if self.key == 'trading':
            return self.trading_listing(event, **filters)
        query = urlencode(dict(branch='main', event=event, per_page=100, **filters))
        result = self.get(f'{self.workflow}/runs?{query}')
        runs = result['workflow_runs']
        need(type(runs) is list and type(result['total_count']) is int
             and result['total_count'] == len(runs) <= 100, 'incomplete_run_listing')
        self.check_listing(runs, event)
        return runs

    def check_listing(self, runs, event):
        for run in runs:
            need(positive(run['id']) and positive(run['workflow_id']) and run['workflow_id'] == self.id
                 and run['event'] == event and run['head_branch'] == 'main'
                 and run['path'] in (self.path, self.path + '@refs/heads/main')
                 and run['status'] in (*ACTIVE, 'completed'), 'invalid_listed_run')

    def trading_listing(self, event, **filters):
        runs = []
        count = None
        for page in range(1, 11):
            query = urlencode(dict(branch='main', event=event, per_page=100, page=page, **filters))
            result = self.get(f'{self.workflow}/runs?{query}')
            batch, total = result['workflow_runs'], result['total_count']
            need(type(total) is int and 0 <= total < 1000 and (count is None or count == total)
                 and type(batch) is list and len(batch) == min(100, total - len(runs)),
                 'incomplete_run_listing')
            self.check_listing(batch, event)
            if status := filters.get('status'):
                need(all(run['status'] == status for run in batch), 'invalid_listed_run')
            count = total
            runs.extend(batch)
            if len(runs) == count:
                need(len({run['id'] for run in runs}) == count, 'incomplete_run_listing')
                return runs
        raise ValueError('incomplete_run_listing')

    def legacy(self, day):
        # Query active status without an age bound, and recent history for same-day
        # completion, including runs first queued before today's cutover.
        for status in ACTIVE:
            runs = self.listing('schedule', status=status)
            if runs:
                return runs
        since = (day - timedelta(days=45)).isoformat()
        result = []
        for run in self.listing('schedule', created='>=' + since):
            dates = [timestamp(run['created_at']), timestamp(run['updated_at'])]
            if run.get('run_started_at') is not None:
                dates.append(timestamp(run['run_started_at']))
            if run['status'] != 'completed' or any(touches(stamp, day, self.zone) for stamp in dates):
                result.append(run)
        return result

    def duplicates(self, day, *, exclude=None):
        if self.key == 'trading':
            def daily(runs):
                return [run for run in runs if run['id'] != exclude
                        and any(value.get('id') in (ACTOR, str(ACTOR)) or value.get('login') == LOGIN
                                for value in (run['actor'], run['triggering_actor']))
                        and run['display_title'].startswith(TRADING_TITLE)]

            for status in ACTIVE:
                if prior := daily(self.listing('workflow_dispatch', status=status)):
                    return prior
            since = (day - timedelta(days=1)).isoformat()
            return [run for run in daily(self.listing('workflow_dispatch', created='>=' + since))
                    if run['display_title'] == TRADING_TITLE + day.isoformat()
                    or touches(timestamp(run['created_at']), day, self.zone)
                    or touches(timestamp(run['updated_at']), day, self.zone)]
        since = (day - timedelta(days=1)).isoformat()
        return [run for run in self.listing('workflow_dispatch', created='>=' + since)
                if touches(timestamp(run['created_at']), day)
                and any(value.get('id') in (ACTOR, str(ACTOR)) or value.get('login') == LOGIN
                        for value in (run['actor'], run['triggering_actor']))]

    def run(self, record, *, timeout):
        run_id = record['actions_run_id']
        run = self.get(f'/actions/runs/{run_id}', timeout=timeout)
        started = timestamp(record['started'])
        created = timestamp(run['created_at'])
        need(positive(run['id']) and run['id'] == run_id
             and positive(run['workflow_id']) and run['workflow_id'] == self.id
             and positive(run['run_attempt']) and run['run_attempt'] == 1
             and run['event'] == 'workflow_dispatch' and run['head_branch'] == 'main'
             and run['path'] in (self.path, self.path + '@refs/heads/main')
             and (run['name'] == self.name
                  or self.key == 'trading' and run['name'] == TRADING_TITLE + record['slot'])
             and all(run[key]['full_name'] == REPOSITORY for key in ('repository', 'head_repository'))
             and all(actor(run[key]) for key in ('actor', 'triggering_actor'))
             and re.fullmatch(HEX40, run['head_sha'])
             and created.astimezone(started.tzinfo).date().isoformat() == record['slot']
             and created >= started - timedelta(minutes=2),
             'unexpected_run_identity')
        need(run['status'] in (*ACTIVE, 'completed')
             and (run['conclusion'] is None if run['status'] != 'completed'
                  else isinstance(run['conclusion'], str) and bool(run['conclusion'])),
             'unexpected_run_status')
        if self.key == 'trading':
            need(run['display_title'] == TRADING_TITLE + record['slot'], 'unexpected_trading_daily_title')
        return run

    def completed_job(self, run):
        run_id = run['id']
        result = self.get(f'/actions/runs/{run_id}/attempts/1/jobs?per_page=100')
        jobs = result['jobs']
        matched = [job for job in jobs if job['name'] == self.job]
        need(type(result['total_count']) is int and result['total_count'] == len(jobs) <= 100
             and len(matched) == 1, 'missing_expected_job')
        job = matched[0]
        if self.key == 'trading':
            skipped = {'maps-notice', 'maps-trading-overlap', 'reply-replay'}
            others = [other for other in jobs if other is not job]
            need(len({other['name'] for other in others}) == len(others)
                 and all(other['name'] in skipped and other['status'] == 'completed'
                         and other['conclusion'] == 'skipped' and other['run_id'] == run_id
                         and other['head_sha'] == run['head_sha'] for other in others),
                 'unexpected_daily_jobs')
        need(positive(job['id']) and positive(job['run_id']) and job['run_id'] == run_id
             and job['head_sha'] == run['head_sha']
             and job['status'] == 'completed' and job['conclusion'] == 'success', 'expected_job_failed')
        for name in self.steps:
            steps = [step for step in job['steps'] if step['name'] == name]
            need(len(steps) == 1 and steps[0]['status'] == 'completed'
                 and steps[0]['conclusion'] == 'success', 'required_step_failed')
        return job['id']


def observe(api, record, *, minutes):
    from pin_review_reads import retry_delay

    deadline = monotonic() + minutes * 60
    retries = 0
    checked_head = None
    while True:
        remaining = deadline - monotonic()
        need(not minutes or remaining > 0, 'actions_observation_timeout')
        try:
            run = api.run(record, timeout=min(15, remaining) if minutes else 15)
            if checked_head != run['head_sha']:
                api.blob(run['head_sha'], record['workflow_blob'])
                if api.key == 'trading':
                    api.trading_code(run['head_sha'], record['trading_files'])
                checked_head = run['head_sha']
            record.update(state='awaiting_actions', actions_status=run['status'], conclusion=run['conclusion'])
            if run['status'] == 'completed':
                need(run['conclusion'] == 'success', 'actions_run_failed')
                record.update(state='actions_verified', actions_job_id=api.completed_job(run))
                return
        except (OSError, HTTPException) as error:
            delay = retry_delay(error, allow_not_found=True)
            if not minutes or delay is None or retries == 3:
                raise
            retries += 1
            sleep(min(max(delay, 2 ** (retries - 1)), max(0, deadline - monotonic())))
            continue
        if not minutes:
            return
        sleep(min(120, max(0, deadline - monotonic())))


def read_claim(path, job, slot):
    from venue_owner_intent import load_strict

    value = load_strict(plain(path).read_bytes())
    need(type(value) is dict and value.get('job') == job and value.get('slot') == slot,
         'invalid_claim_identity')
    return value


def accepted(claim, receipt):
    need(claim.get('state') == 'claim_before_post' and receipt.get('state') == 'dispatch_accepted'
         and all(receipt.get(key) == claim.get(key) for key in
                 ('job', 'slot', 'task', 'phase', 'instance', 'started', 'revision', 'seal', 'workflow_blob'))
         and re.fullmatch(HEX40, receipt['workflow_blob']) and re.fullmatch(HEX40, receipt['revision'])
         and re.fullmatch(HEX64, receipt['seal']) and UUID(receipt['instance']).int != 0
         and timestamp(receipt['started']).date().isoformat() == receipt['slot']
         and receipt['phase'] == 'production' and positive(receipt.get('actions_run_id')),
         'invalid_accepted_receipt')
    if receipt['job'] == 'trading':
        need(receipt['trading_files'] == claim['trading_files'], 'invalid_accepted_receipt')
        validate_trading_gates(receipt['trading_files'])
    return receipt


def task(config, job, phase, seal):
    from github_owner_app import open_exact
    from hermes_file_lock import acquire_file_lock, release_file_lock
    from windows_maps import immutable, system_powershell
    from windows_pin_review import auth

    need(job in JOBS and phase in ('production', 'rehearsal'), 'unapproved_task_target')
    response = subprocess.run([str(system_powershell()), '-NoProfile', '-NonInteractive',
                               '-ExecutionPolicy', 'RemoteSigned', '-File', str(ROOT / SCRIPT),
                               '-Operation', 'Attest', '-Job', job, '-Phase', phase, '-Seal', seal],
                              capture_output=True, timeout=45)
    need(response.returncode == 0, 'native_task_attestation_failed')
    native = UUID(response.stdout.decode('ascii').strip())
    need(native.int != 0, 'missing_native_instance')
    started = local_now()
    day = started.date()
    slot = day.isoformat()
    task_name = 'BassBeerMap Directory ' + JOBS[job][1]
    result = dict(job=job, task=task_name + (' Rehearsal' if phase == 'rehearsal' else ''),
                  phase=phase, instance=str(native), revision=config['revision'],
                  seal=seal, started=started.isoformat(), slot=slot)
    api = Actions(job)
    due = time.fromisoformat(JOBS[job][4])

    def in_slot(now):
        return (now.date() == day and now.time() >= due
                and (job != 'trading' or now.time() < TRADING_END))

    def initiate(ledger):
        claim_path = ledger / f'{job}-{slot}.claim.json'
        run_path = ledger / f'{job}-{slot}.run.json'
        if claim_path.exists() or run_path.exists():
            claim = read_claim(claim_path, job, slot)
            if claim.get('state') in ('legacy_schedule_present', 'remote_dispatch_present'):
                need(not run_path.exists(), 'conflicting_claim_files')
                result.update(state=claim['state'], prior_run_ids=claim['prior_run_ids'])
                return
            need(run_path.is_file(), 'prior_post_outcome_unknown')
            saved = accepted(claim, read_claim(run_path, job, slot))
            observed = dict(saved)
            try:
                observe(api, observed, minutes=JOBS[job][5])
            finally:
                for name in ('state', 'actions_run_id', 'workflow_blob', 'actions_status',
                             'conclusion', 'actions_job_id'):
                    if name in observed:
                        result[name] = observed[name]
            return

        app = auth(config)
        if job == 'trading':
            api.token = app.installation_token()
        api.workflow_readback()
        gates = config.get('trading_files') if job == 'trading' else None
        api.promoted(config['gates'][job], gates=gates)
        token = api.token or app.installation_token()
        for state, find in (('remote_dispatch_present', api.duplicates), ('legacy_schedule_present', api.legacy)):
            prior = find(day)
            if prior:
                result.update(state=state, prior_run_ids=[run['id'] for run in prior])
                immutable(claim_path, result)
                return
        if not in_slot(local_now()):
            result.update(state='outside_daily_window')
            return
        result.update(state='claim_before_post', workflow_blob=config['gates'][job])
        if job == 'trading':
            result['trading_files'] = gates
        immutable(claim_path, result)
        # The sole workflow POST is inside the attested, locked production entry.
        # A failed or unrecognized response leaves the claim intact.
        body = {'ref': 'main'}
        if job == 'pdf':
            body['inputs'] = {'allow_reindex': 'false'}
        elif job == 'trading':
            body['inputs'] = {'daily_slot': slot}
        url = BASE + api.workflow + '/dispatches'
        request = Request(url, data=json.dumps(body).encode('ascii'),
                          headers=dict(headers(), Authorization='Bearer ' + token,
                                       **{'Content-Type': 'application/json'}), method='POST')
        with open_exact(request, timeout=15) as reply:
            response = json_response(reply, url)
        run_id = response.get('workflow_run_id')
        path = f'/actions/runs/{run_id}'
        need(positive(run_id) and response.get('run_url') == BASE + path
             and response.get('html_url') == WEB + path, 'unknown_dispatch_result')
        result.update(state='dispatch_accepted', actions_run_id=run_id)
        immutable(run_path, result)
        observe(api, result, minutes=JOBS[job][5])

    status = 1
    try:
        if phase == 'rehearsal':
            auth(config)
            api.workflow_readback()
            result.update(state='get_only_verified')
        elif in_slot(started):
            ledger = plain(ROOT.parent / 'claims')
            lock_path = ledger / f'{job}.lock'
            if lock_path.exists():
                plain(lock_path)
            lock = acquire_file_lock(lock_path)
            if lock is None:
                result.update(state='another_instance_owns_claim')
            else:
                try:
                    initiate(ledger)
                finally:
                    release_file_lock(lock)
        else:
            result.update(state='outside_daily_window')
        status = 0
    except ERRORS as error:
        result['error'] = safe_error(error)
    finally:
        result.update(exit_code=status, finished=local_now().isoformat())
        immutable(plain(ROOT / 'runs') / f'{job}-{slot}-{native}.json', result)
    return status


ERRORS = (OSError, ValueError, RuntimeError, HTTPException, TypeError, KeyError,
          AttributeError, subprocess.SubprocessError)


def safe_error(error):
    message = str(error)
    return message if isinstance(error, ValueError) and re.fullmatch(r'[a-z0-9_]{1,80}', message) else type(error).__name__


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='operation', required=True)
    stager = commands.add_parser('stage')
    for name in ('repo', 'git', 'source', 'destination'):
        stager.add_argument('--' + name, required=True, type=Path)
    stager.add_argument('--revision', required=True)
    stager.add_argument('--job', choices=('trading',),
                        help='stage just the trading task instead of the original PDF/validation pair')
    for name in ('task', 'preflight', 'check'):
        command = commands.add_parser(name)
        command.add_argument('job', choices=JOBS)
        if name == 'task':
            command.add_argument('phase', choices=('production', 'rehearsal'))
        if name == 'check':
            command.add_argument('slot', type=date.fromisoformat)
        command.add_argument('seal')
    args = parser.parse_args()
    try:
        if args.operation == 'stage':
            sys.path.insert(0, str(ROOT))
            stage(args)
            return 0
        config = config_at(ROOT, args.seal)
        need(args.job in config['gates'], 'job_not_in_sealed_install')
        sys.path.insert(0, str(ROOT))
        if args.operation == 'task':
            return task(config, args.job, args.phase, args.seal)
        api = Actions(args.job)
        if args.operation == 'preflight':
            from windows_pin_review import auth

            auth(config)
            api.workflow_readback()
            api.promoted(config['gates'][args.job], gates=config.get('trading_files'))
            print('ready_to_arm')
        else:
            slot = args.slot.isoformat()
            base = plain(ROOT.parent / 'claims') / f'{args.job}-{slot}'
            claim = read_claim(base.with_suffix('.claim.json'), args.job, slot)
            receipt = read_claim(base.with_suffix('.run.json'), args.job, slot)
            result = dict(accepted(claim, receipt), checked=local_now().isoformat())
            observe(api, result, minutes=0)
            print(json.dumps(result))
            return int(result['state'] != 'actions_verified')
    except ERRORS as error:
        print(safe_error(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
