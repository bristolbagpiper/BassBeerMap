"""Offline staging, Task Scheduler worker and local health for the two Maps jobs."""

import argparse
import ast
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid


ROOT = Path(__file__).resolve().parent
ROLE = {
    'browser': ('4820abe65766a7dc6186fb49fccfb87f0f211294', '8f91e5f9b53b'),
    'consumer': ('eadbe2953957df37a4a7a2fc26a989df5aee5d0e', 'b3a04a05f37d'),
}
BROWSER_FILES = set('''
    audit_google_places.py bass_maps_recheck.py build_coordinate_verification.py
    build_place_review_queue.py coordinate_sources.py directory_release.py hermes_file_lock.py
    hermes_google_audit.py hermes_google_browser.py hermes_google_review.py hermes_google_runner.py
    install_hermes_google.py owner_location_review.py resolve_venue_coordinates.py
    resolve_venue_coordinates_from_fhrs.py validate_csv.py
'''.split())
CONSUMER_FILES = BROWSER_FILES | set('''
    bass_maps_cases.py github_owner_app.py hermes_bass_maps_cases.py location_review.py
    request_pages_release.py venue_owner_intent.py venue_owner_transport.py venue_review_cases.py
'''.split())
CODE = ('windows_maps.py', 'windows_maps_task.ps1')
BROWSER_DIR = Path('scripts/bass-december-google-audit')
ENVIRONMENT = set('''
    SYSTEMROOT WINDIR SYSTEMDRIVE COMSPEC PATH PATHEXT TEMP TMP TMPDIR USERPROFILE
    HOME APPDATA LOCALAPPDATA PROGRAMDATA PROGRAMFILES PROGRAMFILES(X86) PROGRAMW6432
    COMMONPROGRAMFILES COMMONPROGRAMFILES(X86) HOMEDRIVE HOMEPATH LANG LC_ALL
'''.split())
START = {'browser': 7 * 60 + 40, 'consumer': 8 * 60 + 12}
GRACE = {'browser': 55, 'consumer': 40}  # Minutes including missed-start delay.
ORIGIN_MAIN = 'refs/remotes/origin/main'
BROWSER_TIMEOUT = 25 * 60
BROWSER_BATCH = 45
BROWSER_INPUTS = ('directory-release.json', 'venue-registry.json')
BROWSER_STOP_REASON = 'browser_stopped_before_complete_result'
BROWSER_STOP_CODES = {
    'Google consent screen stayed open': 'google_consent_stayed_open',
    'Google consent controls were not visible': 'google_consent_controls_missing',
    'Google consent origin could not be verified': 'google_consent_origin_unverified',
    'Browser could not scroll the Google consent screen': 'google_consent_scroll_failed',
    'Browser could not refresh the Google consent snapshot': 'google_consent_snapshot_failed',
    'Browser could not select the Google consent option': 'google_consent_selection_failed',
    'Google presented an automated-traffic challenge': 'google_traffic_challenge',
    'Browser navigation failed': 'browser_navigation_failed',
    'Temporary browser navigation error persisted or the batch deadline prevented a retry':
        'browser_transient_navigation_or_deadline',
    'Browser could not read the page': 'browser_page_read_failed',
    'Browser could not take a page snapshot': 'browser_page_snapshot_failed',
    'Browser could not open the matching Google result': 'google_result_open_failed',
    'Browser returned an invalid page response': 'browser_invalid_page_response',
    'Browser batch deadline reached before all selected venues were attempted': 'browser_batch_deadline',
    'TimeoutError': 'browser_timeout',
    'ConnectionError': 'browser_connection_error',
    'OSError': 'browser_os_error',
    'RuntimeError': 'browser_runtime_error',
    'ValueError': 'browser_value_error',
    'TypeError': 'browser_type_error',
    'AttributeError': 'browser_attribute_error',
    'KeyError': 'browser_key_error',
}
BROWSER_STOP_UNKNOWN = 'browser_stop_unknown'
BROWSER_UNAVAILABLE_CODES = {
    'discovery': ('no_named_place',),
    'saved_cid': ('no_bound_link', 'insufficient_budget', 'destination_unverified',
                  'identity_unverified', 'marker_missing'),
}
BROWSER_JOB_PREFIX = 'Local\\BassBeerMap.Browser.'
BROWSER_BOOTSTRAP = ('import runpy, sys; '
                     'raise SystemExit(runpy.run_path(sys.argv[1])["browser_child"]())')


def require(condition, code):
    if not condition:
        raise ValueError(code)


def utc_now():
    return datetime.now(timezone.utc)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode('ascii')


def read(path, limit=1_000_000):
    require(path.is_file() and path.resolve(strict=True) == path, 'invalid_local_file')
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    require(len(raw) <= limit, 'local_file_too_large')
    return raw


def immutable(path, value):
    """Publish complete bytes atomically without replacing an existing receipt."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(encode(value))
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        if os.name == 'nt':
            temporary.rename(path)  # Windows rename fails if the destination exists.
        else:
            os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def sealed_config(seal=None, root=ROOT):
    raw = read(root / 'private.json')
    if seal is not None:
        require(sha(raw) == seal, 'configuration_seal_mismatch')
    config = json.loads(raw)
    require(config['version'] == 1 and set(config['code']) == set(CODE), 'wrong_config_version')
    for name in CODE:
        require(sha(read(root / name)) == config['code'][name], 'scheduler_code_changed')
    return config


def ast_constants(path, fields):
    """Read only top-level literals. Path('literal') is recognized as syntax."""
    values = {}
    for statement in ast.parse(read(path)).body:
        if not isinstance(statement, ast.Assign):
            continue
        for target in statement.targets:
            if not isinstance(target, ast.Name) or target.id not in fields:
                continue
            require(len(statement.targets) == 1 and target.id not in values, 'ambiguous_launcher_constant')
            value = statement.value
            if (target.id == 'state' and isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name) and value.func.id == 'Path'
                    and len(value.args) == 1 and not value.keywords):
                value = value.args[0]
            values[target.id] = ast.literal_eval(value)
    require(set(values) == fields, 'missing_launcher_constants')
    return values


def local_path(value):
    require(isinstance(value, str) and all(char not in value for char in '\r\n"\x00'),
            'invalid_local_path')
    path = Path(value)
    require(path.is_absolute() and not path.drive.startswith('\\\\') and ':' not in value[2:],
            'local_absolute_path_required')
    return path


def directory(path):
    require(path.is_dir() and path.resolve(strict=True) == path, 'invalid_local_directory')
    return path


def read_launchers(home, destination):
    browser_dir = home / BROWSER_DIR
    audit_state = browser_dir / 'state'
    consumer_dir = home / 'bass-maps-audit-cases'
    browser_rev, browser_job = ROLE['browser']
    consumer_rev, consumer_job = ROLE['consumer']
    browser = ast_constants(browser_dir / 'run-bass-google-audit.py',
                            {'state', 'revision', 'python', 'runtime', 'job_id', 'hashes'})
    consumer = ast_constants(home / 'scripts/bass_maps_cases_daily.py',
                             {'app_dir', 'python', 'hashes', 'audit_state', 'state_dir', 'home',
                              'app_id', 'key_file', 'packages', 'repo', 'job'})
    for got, want in (
        (browser['state'], browser_dir), (browser['python'], home / 'hermes-agent/.venv/Scripts/python.exe'),
        (browser['runtime'], home / 'bass-audit-runtime-bf0203a794'), (consumer['home'], home),
        (consumer['app_dir'], consumer_dir / f'app-{consumer_rev}'),
        (consumer['audit_state'], audit_state), (consumer['state_dir'], consumer_dir),
        (consumer['python'], home / 'bass-owner-decisions/runtime/Scripts/python.exe'),
    ):
        require(local_path(got) == want, 'canonical_launcher_path_changed')
    require(browser['revision'] == browser_rev and browser['job_id'] == browser_job
            and consumer['job'] == consumer_job and local_path(consumer['repo']).name == 'bass-automatic-maps-cases',
            'canonical_launcher_scope_changed')
    key_path = local_path(consumer['key_file'])
    require(not any(key_path.is_relative_to(path) for path in
                    (home / 'scripts', consumer_dir, Path(consumer['repo']), destination)),
            'key_path_outside_approved_scope')
    require(type(consumer['app_id']) in (str, int) and re.fullmatch(r'[1-9][0-9]{0,19}', str(consumer['app_id'])),
            'invalid_app_identifier')
    if consumer['packages'] is not None:
        packages = local_path(consumer['packages'])
        require(packages.name == 'site-packages' and packages.is_relative_to(home), 'invalid_crypto_packages_path')
        directory(packages)
    return browser, consumer


def git_read(repo, git, *args):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_NO_REPLACE_OBJECTS='1', GIT_NO_LAZY_FETCH='1',
               GIT_GRAFT_FILE=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT='0')
    return subprocess.run([str(git), '--no-pager', '-C', str(repo), *args], env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=30).stdout


def object_hashes(objects):
    return {name: sha(data) for name, data in objects.items()}


def verified_objects(repo, git, role, hashes, *, revision=None):
    files = BROWSER_FILES if role == 'browser' else CONSUMER_FILES
    if revision is None:
        revision = ROLE[role][0]
        require(isinstance(hashes, dict) and set(hashes) == files | {'implementation.json'},
                'wrong_canonical_payload_manifest')
    require(re.fullmatch(r'[0-9a-f]{40}', revision), 'full_commit_sha_required')
    commit = git_read(repo, git, 'cat-file', 'commit', revision)
    header = f'commit {len(commit)}\0'.encode('ascii')
    require(hashlib.sha1(header + commit).hexdigest() == revision,
            'pinned_commit_unavailable')
    objects = {}
    for entry in git_read(repo, git, 'ls-tree', '-z', revision, '--', *sorted(files)).split(b'\0')[:-1]:
        fields, name = entry.decode('ascii').split('\t')
        mode, kind, blob = fields.split()
        require(name in files and mode in ('100644', '100755') and kind == 'blob', 'invalid_git_blob')
        data = git_read(repo, git, 'cat-file', 'blob', blob)
        header = f'blob {len(data)}\0'.encode('ascii')
        require(hashlib.sha1(header + data).hexdigest() == blob, 'git_blob_identity_mismatch')
        compile(data, name, 'exec')
        objects[name] = data
    require(set(objects) == files, 'incomplete_pinned_payload')
    objects['implementation.json'] = (json.dumps({'commit': revision}) + '\n').encode('ascii')
    if hashes is not None:
        require(object_hashes(objects) == hashes, 'git_and_launcher_hashes_differ')
    return objects


def check_origin_main(repo, git, revision):
    try:
        origin = git_read(repo, git, 'show-ref', '--verify', '--hash', ORIGIN_MAIN).strip()
    except subprocess.CalledProcessError:
        raise ValueError('local_origin_main_unavailable') from None
    require(origin == revision.encode('ascii'), 'consumer_revision_not_local_origin_main')


def revised_consumer_objects(repo, git, revision):
    require(re.fullmatch(r'[0-9a-f]{40}', revision), 'full_consumer_revision_required')
    installed = ROLE['consumer'][0]
    require(revision != installed, 'consumer_revision_must_descend_from_installed_pin')
    check_origin_main(repo, git, revision)
    try:
        git_read(repo, git, 'merge-base', '--is-ancestor', installed, revision)
    except subprocess.CalledProcessError as error:
        code = ('consumer_revision_must_descend_from_installed_pin' if error.returncode == 1
                else 'consumer_revision_ancestry_unavailable')
        raise ValueError(code) from None
    return verified_objects(repo, git, 'consumer', None, revision=revision)


def check_browser_origin_main(repo, git, revision):
    try:
        origin = git_read(repo, git, 'show-ref', '--verify', '--hash', ORIGIN_MAIN).strip()
    except subprocess.CalledProcessError:
        raise ValueError('browser_local_origin_main_unavailable') from None
    require(origin == revision.encode('ascii'), 'browser_revision_not_local_origin_main')


def revised_browser_objects(repo, git, revision):
    require(re.fullmatch(r'[0-9a-f]{40}', revision), 'full_browser_revision_required')
    installed = ROLE['browser'][0]
    require(revision != installed, 'browser_revision_must_descend_from_installed_pin')
    check_browser_origin_main(repo, git, revision)
    try:
        git_read(repo, git, 'merge-base', '--is-ancestor', installed, revision)
    except subprocess.CalledProcessError as error:
        code = ('browser_revision_must_descend_from_installed_pin' if error.returncode == 1
                else 'browser_revision_ancestry_unavailable')
        raise ValueError(code) from None
    return verified_objects(repo, git, 'browser', None, revision=revision)


def system_powershell():
    buffer = ctypes.create_unicode_buffer(260)
    size = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
    require(0 < size < len(buffer), 'system_directory_unavailable')
    return Path(buffer.value) / 'WindowsPowerShell/v1.0/powershell.exe'


def stage(args):
    require((args.browser_repo is None) == (args.browser_revision is None), 'browser_repo_and_revision_required_together')
    home = directory(args.hermes_home.resolve(strict=True))
    destination = args.destination.absolute()
    require(not destination.exists() and not destination.is_relative_to(home), 'use_new_standalone_directory')
    directory(destination.parent)
    require(args.venue and len(args.venue) <= 120 and not any(ord(c) < 32 for c in args.venue),
            'invalid_rehearsal_venue')
    require(re.fullmatch(r'[0-9a-f]{64}', args.receipt), 'invalid_rehearsal_receipt_digest')
    browser, consumer = read_launchers(home, destination)
    browser_python = executable(args.browser_python or Path(browser['python']))
    consumer_python = executable(Path(consumer['python']))
    runtime = directory((args.browser_runtime or Path(browser['runtime'])).resolve(strict=True))
    for name in ('browser_tool.py', 'browser_tool_lifecycle.py'):
        require((runtime / 'tools' / name).is_file(), 'browser_runtime_unavailable')
    repo, git = directory(args.repo.resolve(strict=True)), executable(args.git)
    if args.browser_python:
        require(not browser_python.is_relative_to(runtime), 'separate_browser_runtime_and_python')
    payloads = {role: verified_objects(repo, git, role, source['hashes'])
                for role, source in (('browser', browser), ('consumer', consumer))}
    consumer_revision = args.consumer_revision or ROLE['consumer'][0]
    if args.consumer_revision is not None:
        payloads['consumer'] = revised_consumer_objects(repo, git, args.consumer_revision)
    browser_revision = ROLE['browser'][0]
    if args.browser_repo is not None:
        browser_repo = directory(args.browser_repo.resolve(strict=True))
        require(browser_repo != repo, 'separate_browser_repository_required')
        browser_revision = args.browser_revision
        payloads['browser'] = revised_browser_objects(browser_repo, git, browser_revision)
    sid = subprocess.check_output([
        str(system_powershell()), '-NoProfile', '-NonInteractive', '-Command',
        '[Security.Principal.WindowsIdentity]::GetCurrent().User.Value',
    ], stderr=subprocess.DEVNULL, timeout=15).decode('ascii').strip()
    require(re.fullmatch(r'S-1-(?:\d+-)+\d+', sid), 'current_user_sid_unavailable')
    scratch = Path(tempfile.mkdtemp(dir=destination.parent, prefix='.bass-maps-stage-'))
    try:
        subprocess.run([str(system_powershell().parents[2] / 'icacls.exe'), str(scratch), '/inheritance:r',
                        '/grant:r', f'*{sid}:(OI)(CI)F'], capture_output=True, check=True, timeout=30)
        code = {name: read(ROOT / name) for name in CODE}
        config = {
            'version': 1, 'sid': sid, 'code': {name: sha(data) for name, data in code.items()},
            'browser': {'python': str(browser_python), 'runtime': str(runtime),
                        'state': str(Path(browser['state']) / 'state'), 'revision': browser_revision,
                        'hashes': object_hashes(payloads['browser']),
                        'venue': args.venue},
            'consumer': {key: consumer[key] for key in
                         ('audit_state', 'state_dir', 'home', 'app_id', 'key_file', 'packages', 'repo')}
                        | {'python': str(consumer_python), 'receipt': args.receipt, 'revision': consumer_revision,
                           'hashes': object_hashes(payloads['consumer'])},
        }
        for name, data in code.items():
            (scratch / name).write_bytes(data)
            (scratch / name).chmod(0o444)
        for role, files in payloads.items():
            app = scratch / role
            app.mkdir()
            for name, data in files.items():
                (app / name).write_bytes(data)
                (app / name).chmod(0o444)
        for name in ('runs', 'slots', 'alerts'):
            (scratch / name).mkdir()
        if args.consumer_revision is not None:
            check_origin_main(repo, git, consumer_revision)
        if args.browser_repo is not None:
            check_browser_origin_main(browser_repo, git, browser_revision)
        immutable(scratch / 'private.json', config)
        (scratch / 'private.json').chmod(0o444)
        scratch.rename(destination)  # Windows rename refuses to replace another installation.
    finally:
        if scratch.exists():
            require(directory(scratch).parent == destination.parent and scratch.name.startswith('.bass-maps-stage-'),
                    'invalid_staging_cleanup_directory')
            for item in scratch.rglob('*'):
                if item.is_file():
                    item.chmod(0o600)
            shutil.rmtree(scratch)
    result = {'state': 'staged', 'seal': sha(encode(config)), 'consumer_revision': consumer_revision}
    if args.browser_repo is not None:
        result['browser_revision'] = browser_revision
    print(encode(result).decode().strip())
    return 0


def executable(path):
    path = local_path(str(path.absolute()))
    require(path.is_file() and path.resolve(strict=True) == path and path.suffix.lower() == '.exe',
            'invalid_local_executable')
    return path


def attest(role, phase, seal):
    command = [str(system_powershell()), '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'RemoteSigned', '-File',
               str(ROOT / CODE[1]), '-Operation', 'Attest', '-Role', role, '-Phase', phase, '-Seal', seal]
    result = subprocess.run(command, env=os.environ, capture_output=True, check=False, timeout=45)
    require(result.returncode == 0, 'native_task_context_required')
    native = uuid.UUID(result.stdout.decode('ascii').strip())
    require(native.int != 0, 'invalid_native_instance')
    return native


def slot_for(role, local_now):
    minute = 60 * local_now.hour + local_now.minute
    if minute < START[role]:
        return None
    slot = 0 if role == 'browser' else min((minute - START[role]) // 15, 15)
    return f'{local_now.date().isoformat()}-{slot:02}'


def last_due(role, utc_cutoff):
    local = utc_cutoff.astimezone()
    if 60 * local.hour + local.minute < START[role]:
        local -= timedelta(days=1)
        offset = 15 if role == 'consumer' else 0
    else:
        offset = int(slot_for(role, local)[-2:])
    minute = START[role] + offset * 15
    # Naive local wall time is converted for its own date, including a DST change.
    wall = local.replace(hour=minute // 60, minute=minute % 60, second=0, microsecond=0, tzinfo=None)
    return f'{local.date().isoformat()}-{offset:02}', wall.astimezone(timezone.utc)


def checked_payload(role, config, root=ROOT):
    app = directory(root / role)
    require({item.name for item in app.iterdir()} == set(config['hashes']), 'payload_inventory_changed')
    for name, value in config['hashes'].items():
        require(sha(read(app / name)) == value, 'payload_hash_mismatch')
    require(json.loads(read(app / 'implementation.json')) == {'commit': config['revision']},
            'payload_revision_mismatch')
    return app


def strict_json(raw):
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, 'duplicate_browser_json_key')
            result[key] = value
        return result

    def reject_constant(_):
        raise ValueError('invalid_browser_json_constant')

    return json.loads(raw.decode('utf-8'), object_pairs_hook=unique_pairs, parse_constant=reject_constant)


def browser_workspace(work, config, phase):
    if phase == 'rehearsal':
        parent, prefix = ROOT / 'runs', 'bass-maps-proof-'
    else:
        require(phase == 'production', 'invalid_browser_phase')
        parent, prefix = Path(config['state']), 'audit-work-'
    directory(work)
    require(work.parent == directory(parent) and re.fullmatch(prefix + r'[a-z0-9_]{8}', work.name),
            'invalid_browser_workspace')
    data = directory(work / 'data')
    require({path.name for path in work.iterdir()} == {'data', 'observations.json'}
            and {path.name for path in data.iterdir()} == set(BROWSER_INPUTS), 'unexpected_browser_workspace_inventory')
    fingerprints = {}
    for path in (work / 'observations.json', *(data / name for name in BROWSER_INPUTS)):
        info = path.stat(follow_symlinks=False)
        require(info.st_nlink == 1 and not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                'linked_browser_input')
        fingerprints[str(path.relative_to(work))] = sha(read(path, limit=24_000_000))
    return fingerprints


def browser_selection(config, phase, limit, venue_ids, priority_ids):
    require(type(limit) is int and isinstance(venue_ids, (tuple, list)) and isinstance(priority_ids, (tuple, list)),
            'invalid_browser_selection')
    if phase == 'rehearsal':
        require(limit == 1 and tuple(venue_ids) == (config['venue'],) and not priority_ids,
                'invalid_diagnostic_selection')
    else:
        require(phase == 'production' and limit == BROWSER_BATCH and not venue_ids
                and len(priority_ids) <= limit, 'invalid_scheduled_browser_selection')
    ids = [*venue_ids, *priority_ids]
    require(all(isinstance(item, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,120}', item) for item in ids)
            and len(set(ids)) == len(ids), 'invalid_browser_venues')


class BrowserJobLimits(ctypes.Structure):
    """Windows JOBOBJECT_EXTENDED_LIMIT_INFORMATION."""

    class Basic(ctypes.Structure):
        _fields_ = [
            ('process_time', ctypes.c_int64), ('job_time', ctypes.c_int64), ('flags', wintypes.DWORD),
            ('min_working_set', ctypes.c_size_t), ('max_working_set', ctypes.c_size_t),
            ('active_limit', wintypes.DWORD), ('affinity', ctypes.c_size_t),
            ('priority_class', wintypes.DWORD), ('scheduling_class', wintypes.DWORD),
        ]

    _fields_ = [
        ('basic', Basic), ('io_counters', ctypes.c_uint64 * 6), ('memory_limits', ctypes.c_size_t * 4),
    ]


class BrowserJobAccounting(ctypes.Structure):
    """Windows JOBOBJECT_BASIC_ACCOUNTING_INFORMATION."""

    _fields_ = [
        ('times', ctypes.c_int64 * 4), ('page_faults', wintypes.DWORD), ('total', wintypes.DWORD),
        ('active', wintypes.DWORD), ('terminated', wintypes.DWORD),
    ]


def browser_job_api():
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    signatures = {
        'CreateJobObjectW': (wintypes.HANDLE, ctypes.c_void_p, wintypes.LPCWSTR),
        'OpenJobObjectW': (wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR),
        'SetInformationJobObject': (wintypes.BOOL, wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD),
        'QueryInformationJobObject': (wintypes.BOOL, wintypes.HANDLE, ctypes.c_int,
                                      ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p),
        'AssignProcessToJobObject': (wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE),
        'TerminateJobObject': (wintypes.BOOL, wintypes.HANDLE, wintypes.UINT),
        'OpenProcess': (wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD),
        'WaitForSingleObject': (wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD),
        'GetCurrentProcess': (wintypes.HANDLE,),
        'CloseHandle': (wintypes.BOOL, wintypes.HANDLE),
    }
    for name, (result, *args) in signatures.items():
        function = getattr(api, name)
        function.restype, function.argtypes = result, args
    return api


def wait_for_browser_job(api, job):
    class ProcessList(ctypes.Structure):
        _fields_ = [
            ('assigned', wintypes.DWORD), ('count', wintypes.DWORD), ('pids', ctypes.c_size_t * 1024),
        ]

    members = ProcessList()
    require(api.QueryInformationJobObject(job, 3, ctypes.byref(members), ctypes.sizeof(members), None),
            'browser_child_job_members_unavailable')
    handles = []
    try:
        for pid in members.pids[:members.count]:
            process = api.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if process:
                handles.append(process)
            else:
                require(ctypes.get_last_error() == 87, 'browser_child_process_handle_unavailable')
        require(api.TerminateJobObject(job, 1), 'browser_child_job_stop_failed')
        deadline = time.monotonic() + 10
        for process in handles:
            remaining = max(0, int((deadline - time.monotonic()) * 1000))
            require(api.WaitForSingleObject(process, remaining) == 0, 'browser_child_process_drain_failed')
        accounting = BrowserJobAccounting()
        while True:
            require(api.QueryInformationJobObject(job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None),
                    'browser_child_job_readback_failed')
            if accounting.active == 0:
                return
            require(time.monotonic() < deadline, 'browser_child_job_drain_failed')
            time.sleep(0.05)
    finally:
        for process in handles:
            api.CloseHandle(process)


def cleanup_browser_home(work):
    require(os.name == 'nt' and work.is_absolute() and re.fullmatch(r'[A-Za-z]:', work.drive)
            and '..' not in work.parts, 'invalid_browser_cleanup_workspace')
    extended = Path('\\\\?\\' + str(work))
    # Windows can briefly hold a lease open even after the drained process signals.
    for delay in (0.05, 0.1, 0.2, 0.4, None):
        try:
            remove_browser_home_once(extended)
            return
        except OSError as error:
            if getattr(error, 'winerror', None) != 32 or delay is None:  # ERROR_SHARING_VIOLATION
                raise
            time.sleep(delay)


def remove_browser_home_once(extended):
    reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT
    for ancestor in (*reversed(extended.parents), extended):
        info = ancestor.lstat()
        require(stat.S_ISDIR(info.st_mode) and not info.st_file_attributes & reparse,
                'invalid_browser_cleanup_workspace')
    profile = extended / 'browser-home'
    try:
        info = profile.lstat()
    except FileNotFoundError:
        return
    require(stat.S_ISDIR(info.st_mode) and not info.st_file_attributes & reparse,
            'invalid_browser_home_directory')
    pending = [profile]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                require(not info.st_file_attributes & reparse, 'reparse_point_in_browser_home')
                if stat.S_ISDIR(info.st_mode):
                    pending.append(entry.path)
    shutil.rmtree(profile)


@contextmanager
def browser_job(work):
    api = browser_job_api()
    name = BROWSER_JOB_PREFIX + uuid.uuid4().hex
    ctypes.set_last_error(0)
    handle = api.CreateJobObjectW(None, name)
    require(handle, 'browser_child_job_unavailable')
    try:
        require(ctypes.get_last_error() != 183, 'browser_child_job_already_exists')
        limits = BrowserJobLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        require(api.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)),
                'browser_child_job_limits_failed')
        try:
            yield name
        finally:
            # The venv redirector waits on the real interpreter in normal runs.
            # Wait on process handles so workspace cleanup cannot race with termination.
            wait_for_browser_job(api, handle)
            cleanup_browser_home(work)
    finally:
        api.CloseHandle(handle)


def join_browser_job(name):
    require(isinstance(name, str) and re.fullmatch(re.escape(BROWSER_JOB_PREFIX) + r'[0-9a-f]{32}', name),
            'invalid_browser_child_job')
    api = browser_job_api()
    handle = api.OpenJobObjectW(0x0001, False, name)  # JOB_OBJECT_ASSIGN_PROCESS
    require(handle, 'browser_child_job_missing')
    try:
        require(api.AssignProcessToJobObject(handle, api.GetCurrentProcess()), 'browser_child_job_join_failed')
    finally:
        api.CloseHandle(handle)


def browser_child():
    """Internal stdin-only entry. Run the verified browser payload in the staged working directory."""
    require(os.name == 'nt' and sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode,
            'isolated_windows_browser_required')
    raw = sys.stdin.buffer.read(32_769)
    require(len(raw) <= 32_768, 'browser_request_too_large')
    request = strict_json(raw)
    require(isinstance(request, dict) and set(request) ==
            {'seal', 'phase', 'limit', 'venue_ids', 'priority_ids', 'inputs', 'job'}, 'invalid_browser_request')
    require(isinstance(request['seal'], str) and re.fullmatch(r'[0-9a-f]{64}', request['seal']),
            'invalid_browser_config_seal')
    join_browser_job(request['job'])
    config = sealed_config(request['seal'])['browser']
    require(Path(sys.executable) == Path(config['python']), 'wrong_browser_child_interpreter')
    phase = request['phase']
    browser_selection(config, phase, request['limit'], request['venue_ids'], request['priority_ids'])
    work = Path.cwd()
    require(browser_workspace(work, config, phase) == request['inputs'], 'browser_child_inputs_changed')
    app = checked_payload('browser', config)
    for key in set(os.environ):
        if key.upper() not in ENVIRONMENT:
            os.environ.pop(key, None)
    os.environ['HERMES_RUNTIME'] = str(directory(Path(config['runtime'])))
    sys.path.insert(0, str(app))
    packages = Path(config['python']).parent.parent / 'Lib/site-packages'
    if packages.is_dir():
        sys.path.append(str(directory(packages)))
    from hermes_google_runner import execute

    execute(work, limit=request['limit'], venue_ids=tuple(request['venue_ids']), fetch=False,
            priority_ids=tuple(request['priority_ids']))
    return 0


def browser_execution_receipt(path, config, started, finished):
    require(path.exists(), 'browser_child_receipt_missing')
    try:
        result = strict_json(read(path))
    except (UnicodeError, json.JSONDecodeError):
        raise ValueError('invalid_browser_child_receipt') from None
    require(isinstance(result, dict) and type(result.get('schema_version')) is int and result['schema_version'] == 1
            and result.get('provider') == 'hermes-browser' and result.get('implementation_commit') == config['revision']
            and result.get('state') in ('complete', 'blocked', 'failed')
            and isinstance(result.get('execution_id'), str) and re.fullmatch(r'[0-9a-f]{32}', result['execution_id']),
            'invalid_browser_child_receipt')
    from hermes_google_review import parse_utc

    require(started <= parse_utc(result.get('started_at')) <= parse_utc(result.get('finished_at')) <= finished,
            'stale_browser_child_receipt')
    return result


def isolated_browser_execute(work, *, limit, config, seal, phase, venue_ids=(), priority_ids=(), fetch=False):
    require(fetch is False, 'browser_child_fetch_forbidden')
    browser_selection(config, phase, limit, venue_ids, priority_ids)
    inputs = browser_workspace(work, config, phase)
    env = {key: value for key, value in os.environ.items() if key.upper() in ENVIRONMENT}
    env.update(TEMP=str(work), TMP=str(work), TMPDIR=str(work))
    command = [config['python'], '-I', '-S', '-B', '-c', BROWSER_BOOTSTRAP, str(ROOT / CODE[0])]
    started = utc_now()
    with tempfile.TemporaryFile(dir=ROOT / 'runs') as request_stream, browser_job(work) as job:
        request = encode({'seal': seal, 'phase': phase, 'limit': limit, 'venue_ids': venue_ids,
                          'priority_ids': priority_ids, 'inputs': inputs, 'job': job})
        request_stream.write(request)
        request_stream.seek(0)
        try:
            result = subprocess.run(command, stdin=request_stream, cwd=work, env=env, timeout=BROWSER_TIMEOUT,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        except subprocess.TimeoutExpired:
            raise ValueError('browser_child_timeout') from None
        require(result.returncode == 0, 'browser_child_failed')
    return browser_execution_receipt(work / 'last-run.json', config, started, utc_now())


def diagnostic(config, seal):
    import hermes_google_audit as audit

    before = audit.baseline()
    identity, bundle, registry = before
    venue = config['venue']
    with tempfile.TemporaryDirectory(prefix='bass-maps-proof-', dir=ROOT / 'runs') as scratch:
        work = Path(scratch)
        for name, payload in zip(audit.INPUT_FILES, (bundle, registry), strict=True):
            audit.atomic_json(work / 'data' / name, payload)
        audit.atomic_json(work / 'observations.json', audit.EMPTY)
        result = isolated_browser_execute(work, limit=1, venue_ids=(venue,), config=config, seal=seal,
                                          phase='rehearsal', fetch=False)
        require(result['state'] == 'complete' and result['implementation_commit'] == config['revision']
                and result['source_commit'] is None and result['release_id'] == identity['release_id'],
                'diagnostic_browser_execution_failed')
        _, _, additions = audit.verified_result(work, result, bundle, audit.EMPTY, now=utc_now())
        batch = result['batch']
        require(batch['selected'] == batch['attempted'] == batch['checked'] == 1
                and {row['venue_id'] for row in additions} == {venue}, 'diagnostic_single_venue_not_checked')
        require(audit.baseline() == before and all(
            audit.read_json(work / 'data' / name) == value
            for name, value in zip(audit.INPUT_FILES, (bundle, registry), strict=True)),
            'diagnostic_baseline_changed')
        return True, {'state': 'diagnostic_verified', 'batch': batch,
                      'browser_execution_id': result['execution_id'], 'release_id': identity['release_id'],
                      'observations_sha256': result['observations_sha256'], 'status_sha256': result['status_sha256']}


def consumer_proof(config):
    import hermes_bass_maps_cases as consumer

    key = config['receipt']
    raw = read(Path(config['state_dir']) / f'receipt-{key}.json')
    record = consumer.load_strict(raw)
    payload = consumer.validate_payload(record['payload'])
    require(consumer.digest(payload) == key and record['state'] == 'complete', 'no_completed_consumer_receipt')
    attempt = record['attempts'][-1]
    run_id, correlation = attempt['run_id'], attempt['correlation']
    receipt = consumer.verify_receipt(attempt['receipt'], payload, run_id, correlation)
    run = consumer.Actions().run(run_id)
    consumer.verify_run(run, correlation, run_id)
    require(run['status'] == 'completed' and run['conclusion'] == 'success' and receipt['state'] == 'complete',
            'consumer_receipt_not_successful')
    return True, {'state': 'retained_receipt_verified', 'actions_run_id': run_id, 'receipt_sha256': sha(raw)}


def safe_code(value):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z_]{1,80}', value) else 'worker_failed'


def browser_run(config, native, seal):
    import hermes_google_audit as audit

    stop = None

    def run_browser(work, **options):
        nonlocal stop
        stop = None
        try:
            execution = isolated_browser_execute(work, config=config, seal=seal, phase='production', **options)
        except ValueError as error:
            raise audit.AuditBlocked(safe_code(str(error))) from None
        if execution['state'] == 'blocked':
            detail = execution.get('detail')
            code = BROWSER_STOP_CODES.get(detail, BROWSER_STOP_UNKNOWN) if type(detail) is str else BROWSER_STOP_UNKNOWN
            stop = execution['execution_id'], code
        return execution

    diagnostics = []
    options = {'diagnostics': diagnostics} if config['revision'] != ROLE['browser'][0] else {}
    result = audit.audit(directory(Path(config['state'])), config['revision'],
                         scheduler=(ROLE['browser'][1], native.hex), runner=run_browser, **options)
    state = result['state']
    ok = state == 'complete' or (state == 'duplicate' and result.get('previous_state') == 'complete')
    details = {key: result[key] for key in ('batch', 'audit_id', 'browser_execution_id', 'previous_state')
               if key in result}
    if result.get('followup_error'):
        details['followup_error'] = safe_code(result['followup_error'])
        ok = False
    if 'reason' in result:
        details['reason'] = safe_code(result['reason'])
    if (stop is not None and state in ('partial', 'blocked') and result.get('browser_state') == 'blocked'
            and details.get('reason') == BROWSER_STOP_REASON and details.get('browser_execution_id') == stop[0]):
        details['browser_stop_code'] = stop[1]
    if diagnostics:
        details['venue_diagnostics'] = diagnostics
    return ok, dict(details, state=safe_code(state))


def consumer_run(config):
    import hermes_bass_maps_cases as consumer

    with redirect_stdout(StringIO()) as output:
        code = consumer.scheduled(directory(Path(config['audit_state'])), directory(Path(config['state_dir'])),
                                  Path(config['home']), config['app_id'], Path(config['key_file']),
                                  Path(config['packages']) if config['packages'] else None, Path(config['repo']),
                                  discrepancies_only=True)
    result = json.loads(output.getvalue())
    parts = result.get('receipts', [])
    failed = 0
    deadlines = []
    for part in parts:
        if part['error'] or part['state'] == 'attempts_exhausted':
            failed += 1
        elif part['state'] == 'pending':
            require(re.fullmatch(r'receipt-[0-9a-f]{64}\.json', part['path']), 'invalid_local_receipt_path')
            record = consumer.load_strict(read(Path(config['state_dir']) / part['path']))
            attempts = record['attempts']
            if not attempts or any(attempt.get('terminal') or attempt.get('receipt_error') for attempt in attempts):
                failed += 1
            if attempts:
                deadlines.append(consumer.parse_utc(attempts[0]['started']) + consumer.STALLED)
    state = result['state']
    details = {'state': safe_code(state), 'parts': len(parts), 'failed_parts': failed,
               'pending_parts': sum(part['state'] == 'pending' for part in parts),
               'attention': len(result.get('needs_attention', [])),
               'actions_run_ids': sorted({part['run_id'] for part in parts if type(part['run_id']) is int})}
    if 'audit_only' in result:
        details['audit_only_count'] = result['audit_only']['count']
    pending_deadline = min(deadlines) if deadlines else None
    if pending_deadline is not None:
        details['pending_deadline'] = pending_deadline.isoformat()
    if result.get('reason') or result.get('snapshot_error'):
        details['reason'] = safe_code(result.get('reason') or result['snapshot_error'])
    if failed:
        details.setdefault('reason', 'consumer_receipt_failed')
    if pending_deadline is not None and utc_now() >= pending_deadline:
        details.setdefault('reason', 'consumer_pending_stale')
    if state == 'pending' and not deadlines:
        details.setdefault('reason', 'consumer_pending_evidence_missing')
    if code or state not in ('complete', 'pending'):
        details.setdefault('reason', 'consumer_execution_failed')
    return 'reason' not in details, details


def run_task(role, phase, seal):
    require(os.name == 'nt' and sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode,
            'isolated_windows_task_runtime_required')
    for key in set(os.environ):
        if key.upper() not in ENVIRONMENT:
            os.environ.pop(key, None)
    native = attest(role, phase, seal)
    config = sealed_config(seal)[role]
    require(Path(sys.executable) == Path(config['python']), 'wrong_task_interpreter')
    started = utc_now()
    base = {'v': 1, 'provider': 'windows-task-scheduler', 'role': role, 'phase': phase,
            'job_id': ROLE[role][1], 'instance': str(native), 'started_at': started.isoformat(),
            'implementation_commit': config['revision']}
    run_path = ROOT / 'runs' / f'{native}.json'
    immutable(run_path.with_suffix('.started'), base)
    ok = False
    try:
        if phase == 'production':
            read_arm(ROOT)
            slot = slot_for(role, started.astimezone())
            if slot is None:
                ok, outcome = True, {'state': 'outside_today_schedule'}
            else:
                base['slot'] = slot
                if role == 'consumer':
                    try:
                        immutable(ROOT / 'slots' / f'{slot}.json', base)
                    except FileExistsError:
                        ok, outcome = True, {'state': 'slot_already_attempted'}
        if not ok:
            app = checked_payload(role, config)
            sys.path.insert(0, str(app))
            packages = Path(config['python']).parent.parent / 'Lib/site-packages'
            if role == 'consumer' and packages.is_dir():
                sys.path.append(str(directory(packages)))
            with open(os.devnull, 'w', encoding='utf-8') as sink, redirect_stdout(sink), redirect_stderr(sink):
                if role == 'browser':
                    ok, outcome = diagnostic(config, seal) if phase == 'rehearsal' else browser_run(config, native, seal)
                else:
                    ok, outcome = consumer_proof(config) if phase == 'rehearsal' else consumer_run(config)
    except Exception as error:
        outcome = {'state': 'failed', 'reason': safe_code(str(error) if type(error) is ValueError
                                                         else type(error).__name__)}
    immutable(run_path, dict(base, finished_at=utc_now().isoformat(), ok=ok, **outcome))
    return int(not ok)


def records(root=ROOT):
    items = []
    for path in (root / 'runs').glob('*.json'):
        value = json.loads(read(path))
        require(value['provider'] == 'windows-task-scheduler' and path.stem == str(uuid.UUID(value['instance']))
                and value['job_id'] == ROLE[value['role']][1], 'invalid_scheduler_receipt')
        items.append(value)
    return sorted(items, key=lambda item: item['started_at'])


def proofs(items=None):
    items = records() if items is None else items
    return all(any(item['role'] == role and item['phase'] == 'rehearsal' and item['ok'] and item['state'] == state
                   for item in items) for role, state in
               (('browser', 'diagnostic_verified'), ('consumer', 'retained_receipt_verified')))


def read_arm(root):
    arm = json.loads(read(root / 'armed.json'))
    require(arm['config'] == sha(read(root / 'private.json')), 'armed_installation_changed')
    proof_records = []
    for instance, digest in arm['proofs'].items():
        raw = read(root / 'runs' / f'{uuid.UUID(instance)}.json')
        require(sha(raw) == digest, 'rehearsal_receipt_changed')
        proof_records.append(json.loads(raw))
    require(proofs(proof_records), 'rehearsals_required')
    return datetime.fromisoformat(arm['armed_at'])


def monitor(root, now):
    armed = read_arm(root)
    items = records(root)
    faults = {}
    for role in ROLE:
        runs = [item for item in items if item['role'] == role and item['phase'] == 'production'
                and item['state'] not in ('outside_today_schedule', 'slot_already_attempted')]
        latest = runs[-1] if runs else None
        latest_ok = next((item for item in reversed(runs) if item['ok']), None)
        if latest and not latest['ok']:
            faults[role] = latest.get('reason', latest['state'])
        if latest and role == 'consumer' and latest.get('pending_deadline'):
            if now >= datetime.fromisoformat(latest['pending_deadline']):
                faults.setdefault(role, 'consumer_pending_stale')
        due_by = now - timedelta(minutes=GRACE[role])
        if due_by < armed:
            continue
        expected, due = last_due(role, due_by)
        actual = slot_for(role, datetime.fromisoformat(latest_ok['started_at']).astimezone()) if latest_ok else None
        if due >= armed and (not actual or expected > actual):
            faults.setdefault(role, 'scheduled_outcome_missing')
    return faults, items, armed


def unavailable_notice(record):
    batch = record.get('batch')
    count = batch.get('unavailable') if isinstance(batch, dict) else None
    if type(count) is not int or not 0 < count <= BROWSER_BATCH:
        return 'venues_unavailable'
    diagnostics = record.get('venue_diagnostics')
    codes = {}
    seen = set()
    if isinstance(diagnostics, list) and len(diagnostics) <= BROWSER_BATCH:
        for reason in diagnostics:
            if not isinstance(reason, dict):
                continue
            venue, stage, code = (reason.get(key) for key in ('venue_id', 'stage', 'code'))
            if (all(type(value) is str for value in (venue, stage, code)) and venue not in seen
                    and code in BROWSER_UNAVAILABLE_CODES.get(stage, ()) and len(seen) < count):
                seen.add(venue)
                codes[code] = codes.get(code, 0) + 1
    if len(seen) < count:
        codes['unknown'] = count - len(seen)
    summary = ', '.join(f'{code}={number}' for code, number in sorted(codes.items()))
    return f'venues_unavailable ({count} unavailable, {summary})'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    install = sub.add_parser('stage')
    for name in ('repo', 'git', 'hermes-home', 'destination', 'browser-python', 'browser-runtime', 'browser-repo'):
        install.add_argument('--' + name, type=Path, required=not name.startswith('browser-'))
    install.add_argument('--venue', required=True)
    install.add_argument('--receipt', required=True)
    install.add_argument('--consumer-revision', metavar='FULL_SHA')
    install.add_argument('--browser-revision', metavar='FULL_SHA')
    worker = sub.add_parser('task')
    worker.add_argument('role', choices=ROLE)
    worker.add_argument('phase', choices=('production', 'rehearsal'))
    worker.add_argument('seal')
    for name in ('proofs', 'arm', 'health', 'notify-once'):
        sub.add_parser(name)
    args = parser.parse_args()
    try:
        if args.command == 'stage':
            return stage(args)
        if args.command == 'task':
            return run_task(args.role, args.phase, args.seal)
        sealed_config()
        if args.command in ('proofs', 'arm'):
            items = records()
            require(proofs(items), 'rehearsals_required')
            if args.command == 'arm':
                rehearsal = {item['role']: item for item in items if item['phase'] == 'rehearsal' and item['ok']}
                digests = {item['instance']: sha(read(ROOT / 'runs' / f"{item['instance']}.json"))
                           for item in rehearsal.values()}
                try:
                    immutable(ROOT / 'armed.json', {'armed_at': utc_now().isoformat(),
                                                   'config': sha(read(ROOT / 'private.json')), 'proofs': digests})
                except FileExistsError:
                    read_arm(ROOT)
            print(encode([item for item in items if item['phase'] == 'rehearsal']).decode().strip())
            return 0
        if not (ROOT / 'armed.json').exists():
            if args.command == 'health':
                print('{"state":"unarmed"}')
                return 0
            raise ValueError('scheduler_health_not_armed')
        faults, items, armed = monitor(ROOT, utc_now())
        if args.command == 'notify-once':
            notices = {}
            for role, fault in faults.items():
                if role == 'browser' and fault in (BROWSER_STOP_REASON, 'venues_unavailable'):
                    latest = next(item for item in reversed(items)
                                  if item['role'] == role and item['phase'] == 'production'
                                  and item['state'] not in ('outside_today_schedule', 'slot_already_attempted'))
                    if fault == 'venues_unavailable':
                        fault = unavailable_notice(latest)
                    else:
                        code = latest.get('browser_stop_code')
                        if (latest['state'] in ('partial', 'blocked')
                                and (code == BROWSER_STOP_UNKNOWN or code in BROWSER_STOP_CODES.values())):
                            fault = f'{fault} ({code})'
                previous = next((item['instance'] for item in reversed(items)
                                 if item['role'] == role and item['phase'] == 'production' and item['ok']
                                 and item['state'] not in ('outside_today_schedule', 'slot_already_attempted')),
                                armed.isoformat())
                try:
                    immutable(ROOT / 'alerts' / f'{role}-{sha(previous.encode())}.json',
                              {'fault': fault, 'at': utc_now().isoformat()})
                except FileExistsError:
                    continue
                notices[role] = fault
            if notices:
                print('BassBeerMap Windows scheduler fault ' + encode(notices).decode().strip())
            return 0
        print(encode({'state': 'fault' if faults else 'healthy', 'faults': faults}).decode().strip())
        return int(bool(faults))
    except Exception as error:
        reason = safe_code(str(error) if type(error) is ValueError else type(error).__name__)
        if args.command == 'notify-once':
            print(f'BassBeerMap Windows scheduler monitor failed ({reason}).', file=sys.stderr)
            return 1
        print(encode({'state': 'blocked', 'reason': reason}).decode().strip())
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
