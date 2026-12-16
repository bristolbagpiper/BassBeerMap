"""Stage and dispatch the standalone daily pin review from an attested Windows task."""

import argparse
import ast
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from http.client import HTTPException, IncompleteRead
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request
from uuid import UUID


ROOT = Path(__file__).resolve().parent
SCRIPT = 'windows_pin_review_task.ps1'
CONFIG = 'private.json'
TASK = 'BassBeerMap Pin Review'
GATES = ('.github/workflows/bass-pin-review.yml', '.github/workflows/venue-inbox.yml',
         'bass_pin_review_run.py', 'pin_review_clock.py', 'venue_inbox.py')
MAX_RESPONSE = 4_000_000


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(raw):
    return sha256(raw).hexdigest()


def plain(path):
    item = path.lstat()
    need(path.is_absolute() and not getattr(item, 'st_file_attributes', 0) & 0x400
         and path.resolve(strict=True) == path, 'nonlocal_or_linked_path')
    return path


def config_at(root, seal):
    raw = plain(root / CONFIG).read_bytes()
    need(sha(raw) == seal, 'wrong_configuration_seal')
    config = json.loads(raw)
    need(config['version'] == 1, 'wrong_configuration_version')
    files = config['files']
    need({p.name for p in root.iterdir()} == {*files, CONFIG, 'runs'}, 'unexpected_payload_files')
    need(plain(root / 'runs').is_dir(), 'invalid_receipt_directory')
    for name, digest in files.items():
        need(sha(plain(root / name).read_bytes()) == digest, 'payload_changed')
    return config


def stage(args):
    # Import repository helpers without loading any installed Maps payload.
    sys.path.insert(0, str(ROOT))
    from github_owner_app import app_id
    from windows_maps import git_read, system_powershell

    repo = plain(args.repo)
    source = plain(args.source)
    target = args.destination
    need(re.fullmatch(r'[0-9a-f]{40}', args.revision) is not None, 'full_git_commit_required')
    need(git_read(repo, args.git, 'rev-parse', args.revision + '^{commit}').decode().strip() == args.revision,
         'wrong_git_commit')
    names = set(git_read(repo, args.git, 'ls-tree', '--name-only', args.revision).decode('ascii').splitlines())
    files = {}
    pending = [Path(__file__).name, SCRIPT]
    while pending:
        name = pending.pop()
        if name in files:
            continue
        raw = git_read(repo, args.git, 'cat-file', 'blob', f'{args.revision}:{name}')
        files[name] = raw
        if name.endswith('.py'):
            for node in ast.walk(ast.parse(raw)):
                modules = ([node.module] if isinstance(node, ast.ImportFrom) else
                           [item.name for item in node.names] if isinstance(node, ast.Import) else [])
                pending.extend(module.split('.')[0] + '.py' for module in modules if module
                               and module.split('.')[0] + '.py' in names)
    need(files[Path(__file__).name] == Path(__file__).read_bytes(), 'run_the_pinned_stager')
    gates = {name: git_read(repo, args.git, 'rev-parse', f'{args.revision}:{name}').decode().strip() for name in GATES}
    source_config = json.loads(source.read_bytes())
    consumer = source_config['consumer']
    from pin_review_clock import REPO

    need(source_config['version'] == 1 and plain(Path(consumer['repo'])).is_dir(), 'wrong_source_configuration')
    paths = ('home', 'repo', 'key_file', 'python', 'audit_state', 'state_dir', 'packages')
    app = {name: consumer[name] for name in paths}
    app['app_id'] = consumer['app_id']
    app_id(app['app_id'])
    for name in paths:
        if name == 'packages' and app[name] is None:
            continue
        # The key stays a reference. Existing App validation checks it at runtime.
        path = Path(app[name])
        need(path.is_absolute() and not path.drive.startswith('\\') and ':' not in str(path)[2:],
             'source_paths_must_be_local')
    need(plain(Path(app['python'])).is_file() and Path(app['python']).name.lower() == 'python.exe',
         'wrong_runtime_executable')
    ps = system_powershell()
    sid = subprocess.check_output([str(ps), '-NoProfile', '-NonInteractive', '-Command',
                                   '[Security.Principal.WindowsIdentity]::GetCurrent().User.Value'],
                                  stderr=subprocess.DEVNULL, timeout=15).decode('ascii').strip()
    need(re.fullmatch(r'S-1-(?:\d+-)+\d+', sid) is not None and source_config['sid'] == sid,
         'wrong_source_user')
    base = target.parent
    need(not target.exists() and target.name == args.revision and not base.is_relative_to(repo)
         and not base.is_relative_to(source.parent) and not base.is_relative_to(Path(app['home'])),
         'use_an_independent_versioned_directory')
    plain(base.parent)
    if not base.exists():
        base.mkdir()
        subprocess.run([str(ps.parents[2] / 'icacls.exe'), str(base), '/inheritance:r',
                        '/grant:r', f'*{sid}:(OI)(CI)F'], capture_output=True, check=True, timeout=30)
    plain(base)
    # A reused ledger is intentional. Check its root ACL before writing private references.
    checked = subprocess.run([str(ps), '-NoProfile', '-NonInteractive', '-Command',
                              '$a=Get-Acl -LiteralPath $env:BASS_PIN_PRIVATE_ROOT; '
                              '$sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value; '
                              'if (!$a.AreAccessRulesProtected -or '
                              '$a.GetOwner([Security.Principal.SecurityIdentifier]).Value -ne $sid -or '
                              '@($a.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]) | '
                              'Where-Object { $_.IdentityReference.Value -ne $sid }).Count) { exit 1 }'],
                             env=dict(os.environ, BASS_PIN_PRIVATE_ROOT=str(base)),
                             capture_output=True, timeout=30)
    need(checked.returncode == 0, 'private_root_acl_required')
    revision = args.revision
    config = dict(version=1, revision=revision, sid=sid, app=app, gates=gates, repository=REPO,
                  files={name: sha(raw) for name, raw in files.items()})
    ledger = base / 'claims'
    ledger.mkdir(exist_ok=True)
    plain(ledger)
    raw = json.dumps(config, ensure_ascii=True, sort_keys=True).encode('ascii')
    seal = sha(raw)
    with TemporaryDirectory(dir=base, prefix='.pin-stage-') as scratch:
        prepared = Path(scratch) / 'version'
        prepared.mkdir()
        (prepared / 'runs').mkdir()
        for name, data in files.items():
            (prepared / name).write_bytes(data)
        (prepared / CONFIG).write_bytes(raw)
        config_at(prepared, seal)
        prepared.rename(target)
    print(json.dumps(dict(state='staged', revision=revision, seal=seal)))


class ReadbackUnavailable(ValueError):
    def __init__(self, reason, delay):
        super().__init__(reason)
        self.delay = delay


class DailyRunMismatch(ValueError):
    def __init__(self, fields, *, provisional):
        super().__init__('daily_run_readback_mismatch')
        self.fields = sorted(fields)
        self.provisional = provisional


class Actions:
    """Fixed repository, API version and endpoints. Only dispatch can send a body."""

    def __init__(self, token='', *, opener=None):
        from github_owner_app import API, open_exact
        from pin_review_clock import REPO, WORKFLOW_ID

        self.base = f'{API}/repos/{REPO}'
        self.workflow = f'/actions/workflows/{WORKFLOW_ID}'
        self.repo_url = f'https://github.com/{REPO}'
        self.token = token
        self.opener = opener or open_exact

    def _request(self, path, payload=None, *, timeout=15, readback=False):
        from venue_owner_intent import load_strict

        need(payload is None or (self.token and path == self.workflow + '/dispatches'), 'app_dispatch_required')
        headers = {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2026-03-10',
                   'User-Agent': 'BassBeerMap-pin-clock', 'Cache-Control': 'no-cache'}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        body = None
        if payload is not None:
            headers['Content-Type'] = 'application/json'
            body = json.dumps(payload).encode('ascii')
        url = self.base + path
        try:
            with self.opener(Request(url, data=body, headers=headers), timeout=timeout) as response:
                raw = response.read(MAX_RESPONSE + 1)
                need(response.status == 200 and response.geturl() == url and len(raw) <= MAX_RESPONSE,
                     'unexpected_actions_response')
        except (OSError, IncompleteRead) as error:
            reason = f'github_http_{error.code}' if isinstance(error, HTTPError) else 'github_read_interrupted'
            if readback and payload is None:
                from pin_review_reads import retry_delay

                if (delay := retry_delay(error, allow_not_found=True)) is not None:
                    raise ReadbackUnavailable(reason, delay) from None
            if isinstance(error, HTTPError):
                raise ValueError(reason) from None
            raise
        result = load_strict(raw)
        need(isinstance(result, dict), 'invalid_actions_response')
        return result

    def workflow_readback(self):
        from pin_review_clock import WORKFLOW_ID, WORKFLOW_NAME, WORKFLOW_PATH

        info = self._request(self.workflow)
        need((info['id'], info['name'], info['path'], info['state']) ==
             (WORKFLOW_ID, WORKFLOW_NAME, WORKFLOW_PATH, 'active'), 'wrong_active_workflow')

    def promoted(self, gates):
        ref = self._request('/git/ref/heads/main')
        head = ref['object']['sha']
        need(ref['ref'] == 'refs/heads/main' and ref['object']['type'] == 'commit'
             and re.fullmatch(r'[0-9a-f]{40}', head), 'wrong_main_ref')
        for name, digest in gates.items():
            item = self._request(f'/contents/{name}?ref={head}')
            need((item['type'], item['path'], item['sha']) == ('file', name, digest),
                 'pin_clock_gates_not_on_main')

    def runs(self, event, since):
        query = urlencode(dict(branch='main', event=event, created='>=' + since, per_page=100))
        result = self._request(f'{self.workflow}/runs?{query}')
        runs = result['workflow_runs']
        need(type(result['total_count']) is int and result['total_count'] == len(runs) <= 100,
             'incomplete_run_listing')
        return runs

    def dispatch(self, slot):
        result = self._request(self.workflow + '/dispatches',
                               dict(ref='main', inputs=dict(mode='daily', daily_slot=slot)))
        run_id = result.get('workflow_run_id')
        path = f'/actions/runs/{run_id}'
        need(type(run_id) is int and run_id > 0 and result.get('run_url') == self.base + path
             and result.get('html_url') == self.repo_url + path, 'unknown_dispatch_result')
        return run_id

    def run(self, run_id, slot, *, timeout=15):
        from pin_review_clock import APP_ACTOR, APP_LOGIN, REPO, WORKFLOW_ID, WORKFLOW_PATH, title_day

        need(type(run_id) is int and run_id > 0, 'invalid_run_id')
        run = self._request(f'/actions/runs/{run_id}', timeout=timeout, readback=True)
        pending, wrong = [], []

        def check(field, value, *expected):
            if value is None:
                pending.append(field)
            elif type(value) is not type(expected[0]) or value not in expected:
                wrong.append(field)

        for field, expected in dict(id=run_id, workflow_id=WORKFLOW_ID, head_branch='main',
                                    event='workflow_dispatch', run_attempt=1).items():
            check(field, run.get(field), expected)
        check('path', run.get('path'), WORKFLOW_PATH, WORKFLOW_PATH + '@refs/heads/main')
        if run.get('status') is None:
            pending.append('status')
        elif not isinstance(run['status'], str) or not run['status']:
            wrong.append('status')
        actor = dict(id=APP_ACTOR, login=APP_LOGIN, type='Bot')
        repo = dict(full_name=REPO)
        for field, expected in dict(actor=actor, triggering_actor=actor, repository=repo, head_repository=repo).items():
            value = run.get(field)
            if value is None:
                pending.append(field)
            elif not isinstance(value, dict):
                wrong.append(field)
            else:
                for key, item in expected.items():
                    check(f'{field}.{key}', value.get(key), item)

        title = run.get('display_title')
        # A placeholder can acquire the daily title later. A different daily slot or
        # an explicit non-daily mode already identifies different work.
        day = title_day(title)
        if day is not None:
            check('display_title', day, slot)
        elif title is None or (isinstance(title, str) and title.rsplit(' · ', 1)[-1] not in
                               {'dry-run', 'pilot', 'retrospective', 'repeat'}):
            pending.append('display_title')
        else:
            wrong.append('display_title')
        if wrong or pending:
            raise DailyRunMismatch(wrong + pending, provisional=not wrong)
        return run

    def review_job(self, run_id, *, timeout=15):
        result = self._request(f'/actions/runs/{run_id}/attempts/1/jobs?per_page=100', timeout=timeout, readback=True)
        jobs = result['jobs']
        reviews = [job for job in jobs if job.get('name') == 'review']
        need(result['total_count'] == len(jobs) and len(reviews) == 1, 'missing_daily_review_job')
        job = reviews[0]
        need(job.get('run_id') == run_id and type(job.get('id')) is int and job['id'] > 0
             and job.get('status') == 'completed'
             and job.get('conclusion') == 'success'
             and any(step.get('name') == 'Compare panels and record scoped reviews'
                     and step.get('status') == 'completed' and step.get('conclusion') == 'success'
                     for step in job['steps']), 'daily_review_job_not_successful')
        return job['id']


def auth(config):
    from github_owner_app import OwnerReplyApp, check_key_path, checked_site_packages
    from pin_review_clock import APP_ACTOR

    values = config['app']
    home = Path(values['home'])
    key = check_key_path(Path(values['key_file']), repo=Path(values['repo']), home=home,
                         state=Path(values['state_dir']))
    need(not key.is_relative_to(Path(values['audit_state']).parent.resolve())
         and not key.is_relative_to(ROOT.parent), 'key_must_be_outside_installations')
    packages = checked_site_packages(Path(values['packages']) if values['packages'] else None, home)
    app = OwnerReplyApp(values['app_id'], key, packages)
    need(app.readback()['github_actor_id'] == APP_ACTOR, 'wrong_app_actor')
    return app


def local_now():
    return datetime.now(timezone.utc).astimezone()


def legacy_runs(api, today):
    since = (date.fromisoformat(today) - timedelta(days=45)).isoformat()
    runs = api.runs('schedule', since)
    need(all(run.get('event') == 'schedule' and run.get('head_branch') == 'main'
             and run.get('status') == 'completed' for run in runs), 'legacy_schedule_still_active')
    def touches_today(run):
        stamps = [datetime.fromisoformat(run[name]) for name in ('created_at', 'run_started_at', 'updated_at')
                  if run.get(name)]
        need(stamps and all(stamp.tzinfo is not None for stamp in stamps), 'legacy_schedule_missing_timestamps')
        return any(today in (stamp.astimezone(timezone.utc).date().isoformat(), stamp.astimezone().date().isoformat())
                   for stamp in stamps)

    return [run for run in runs if touches_today(run)]


def observe(api, result, *, timeout, wait=sleep, clock=monotonic):
    deadline = clock() + timeout
    run_id = result['actions_run_id']
    retries = 0

    def read(fetch, *args):
        nonlocal retries
        while True:
            remaining = deadline - clock()
            need(timeout == 0 or remaining > 0, 'daily_actions_observation_timeout')
            try:
                return fetch(*args, timeout=15 if timeout == 0 else min(15, remaining))
            except (ReadbackUnavailable, DailyRunMismatch) as error:
                if isinstance(error, DailyRunMismatch):
                    result['mismatch_fields'] = error.fields
                    if not error.provisional:
                        raise
                delay = max(2 ** retries, getattr(error, 'delay', 0))
                if retries == 3 or timeout == 0 or clock() + delay >= deadline:
                    raise
                retries += 1
                wait(delay)

    while True:
        run = read(api.run, run_id, result['slot'])
        result.pop('mismatch_fields', None)
        result.update(state='awaiting_actions', actions_status=run['status'], conclusion=run.get('conclusion'))
        if run['status'] == 'completed':
            need(run.get('conclusion') == 'success', 'daily_actions_run_failed')
            job_id = read(api.review_job, run_id)
            need(timeout == 0 or clock() < deadline, 'daily_actions_observation_timeout')
            result.update(state='review_verified', review_job_id=job_id)
            return
        remaining = deadline - clock()
        need(remaining > 0, 'daily_actions_still_pending')
        wait(min(20, remaining))
        need(clock() < deadline, 'daily_actions_still_pending')


def execute(config, ledger, result, *, now=local_now, make_app=auth, actions=Actions, timeout=38 * 60):
    from hermes_file_lock import acquire_file_lock, release_file_lock
    from pin_review_clock import DAILY_TITLE, daily_slot
    from windows_maps import immutable

    slot = daily_slot(now())
    if slot is None:
        result['state'] = 'outside_daily_window'
        return
    result['slot'] = slot
    result['state'] = 'checking_daily_claim'
    claim = ledger / f'{slot}.claim.json'
    accepted = ledger / f'{slot}.run.json'
    lock_path = ledger / 'dispatch.lock'
    if lock_path.exists():
        plain(lock_path)
    lock = acquire_file_lock(lock_path)
    need(lock is not None, 'daily_claim_lock_busy')
    try:
        if claim.exists() or accepted.exists():
            need(accepted.is_file(), 'prior_post_outcome_unknown')
            result['actions_run_id'] = json.loads(plain(accepted).read_bytes())['actions_run_id']
            observe(actions(), result, timeout=timeout)
            return
        result['state'] = 'checking_app_installation'
        api = actions(make_app(config).installation_token())
        result['state'] = 'checking_promoted_workflow'
        api.workflow_readback()
        api.promoted(config['gates'])
        legacy = legacy_runs(api, slot)
        if legacy:
            result.update(state='legacy_schedule_present', legacy_run_ids=[item['id'] for item in legacy])
            return
        need(not any(run.get('display_title') == DAILY_TITLE + slot for run in api.runs('workflow_dispatch', slot)),
             'remote_daily_already_exists')
        need(daily_slot(now()) == slot, 'daily_window_closed_during_preflight')
        # Once durable, any failure between claim and ID readback is uncertain.
        immutable(claim, result)
        result['state'] = 'post_outcome_unknown'
        run_id = api.dispatch(slot)
        result.update(state='dispatch_accepted', actions_run_id=run_id)
        immutable(accepted, result)
        observe(api, result, timeout=timeout)
    finally:
        release_file_lock(lock)


def task(config, phase, seal):
    from windows_maps import immutable, system_powershell

    response = subprocess.run([str(system_powershell()), '-NoProfile', '-NonInteractive',
                               '-ExecutionPolicy', 'RemoteSigned', '-File', str(ROOT / SCRIPT),
                               '-Operation', 'Attest', '-Phase', phase, '-Seal', seal],
                              capture_output=True, timeout=45)
    need(response.returncode == 0, 'native_task_attestation_failed')
    native = UUID(response.stdout.decode('ascii').strip())
    need(native.int != 0, 'missing_native_instance')
    started = local_now()
    result = dict(task=TASK if phase == 'production' else TASK + ' Rehearsal', phase=phase,
                  instance=str(native), revision=config['revision'], seal=seal, started=started.isoformat())
    status = 1
    try:
        if phase == 'rehearsal':
            auth(config)  # GET-only App readback. The public workflow GET needs no token.
            Actions().workflow_readback()
            result['state'] = 'get_only_verified'
        else:
            execute(config, plain(ROOT.parent / 'claims'), result)
        status = 0
    except (OSError, ValueError, RuntimeError, HTTPException, TypeError, KeyError) as error:
        result['error'] = safe_error(error)
    finally:
        result.update(exit_code=status, finished=local_now().isoformat())
        immutable(plain(ROOT / 'runs') / f'{started.date()}-{native}.json', result)
    return status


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
    runner = commands.add_parser('task')
    runner.add_argument('phase', choices=('production', 'rehearsal'))
    for name in ('preflight', 'check'):
        commands.add_parser(name)
    commands.choices['check'].add_argument('slot', type=date.fromisoformat)
    for name in ('task', 'preflight', 'check'):
        commands.choices[name].add_argument('seal')
    args = parser.parse_args()
    try:
        if args.operation == 'stage':
            stage(args)
        else:
            config = config_at(ROOT, args.seal)
            sys.path.insert(0, str(ROOT))
            if args.operation == 'task':
                return task(config, args.phase, args.seal)
            if args.operation == 'preflight':
                auth(config)
                api = Actions()
                api.workflow_readback()
                api.promoted(config['gates'])
                legacy_runs(api, local_now().date().isoformat())
                print('ready_to_arm')
            elif args.operation == 'check':
                day = args.slot.isoformat()
                accepted = plain(ROOT.parent / 'claims' / f'{day}.run.json')
                result = json.loads(accepted.read_bytes())
                result.update(slot=day, checked=local_now().isoformat())
                try:
                    observe(Actions(), result, timeout=0)
                finally:
                    print(json.dumps(result))
    except (OSError, ValueError, RuntimeError, HTTPException, TypeError, KeyError, subprocess.SubprocessError) as error:
        print(safe_error(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
