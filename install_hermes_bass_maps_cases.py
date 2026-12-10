"""Install or check a commit-pinned, independent Hermes Maps case consumer."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from hermes_file_lock import acquire_file_lock, release_file_lock
from install_hermes_google_audit import (APP_FILES as AUDIT_FILES, LEGACY_APP_FILES, check_app,
                                        committed_files, digest, installed_files)


LAUNCHER = 'bass_maps_cases_daily.py'
CONSUMER_FILES = ('bass_maps_cases.py', 'github_owner_app.py', 'hermes_bass_maps_cases.py', 'location_review.py',
                  'request_pages_release.py', 'venue_owner_intent.py', 'venue_owner_transport.py', 'venue_review_cases.py')
FILES = (*AUDIT_FILES, *CONSUMER_FILES)

LEGACY_BOOTSTRAP = '''
def entry():
    if Path(sys.executable).resolve() != Path(python).resolve():
        raise ValueError('wrong_interpreter')
    if not sys.flags.isolated:
        allowed = {'SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE', 'COMSPEC', 'PATH', 'PATHEXT', 'TEMP', 'TMP', 'TMPDIR',
                   'USERPROFILE', 'HOME', 'APPDATA', 'LOCALAPPDATA', 'PROGRAMDATA', 'LANG', 'LC_ALL',
                   'HERMES_CRON_JOB_ID', 'HERMES_CRON_EXECUTION_ID'}
        env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
        os.execve(python, [python, '-I', '-B', __file__], env)
    if (job == 'unbound' or os.environ.get('HERMES_CRON_JOB_ID') != job
            or not re.fullmatch('[0-9a-f]{32}', os.environ.get('HERMES_CRON_EXECUTION_ID', ''))):
        raise ValueError('native_consumer_scheduler_context_required')
    state, app, audit = Path(state_dir), Path(app_dir), Path(audit_state)
    if (state.resolve() != state or not state.is_dir() or app.resolve() != app or not app.is_dir()
            or {path.name for path in app.iterdir()} != set(hashes)):
        raise ValueError('invalid_consumer_installation')
    for name, expected in hashes.items():
        path = app / name
        if path.is_symlink() or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError('consumer_payload_hash_mismatch')
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(app))
    from hermes_bass_maps_cases import scheduled
    return scheduled(audit, state, Path(home), app_id, Path(key_file),
                     Path(packages) if packages else None, Path(repo))


try:
    raise SystemExit(entry())
except (OSError, ValueError, ImportError) as error:
    reason = str(error) if type(error) is ValueError and re.fullmatch('[a-z_]{1,70}', str(error)) else type(error).__name__
    print(json.dumps({'state': 'blocked', 'phase': 'launcher', 'reason': reason}))
    raise SystemExit(1)
'''.lstrip()


PREVIOUS_BOOTSTRAP = LEGACY_BOOTSTRAP.replace(
    "[python, '-I', '-B', __file__]", "[python, '-I', '-B', __file__, *sys.argv[1:]]"
).replace(
    "    if (job == 'unbound' or",
    """    authorized = None
    if sys.argv[1:]:
        if (job == 'unbound' or len(sys.argv) != 3 or sys.argv[1] != '--apply-rechecks-now'
                or not re.fullmatch('[0-9a-f]{64}', sys.argv[2])
                or os.environ.get('HERMES_CRON_JOB_ID') or os.environ.get('HERMES_CRON_EXECUTION_ID')):
            raise ValueError('invalid_on_demand_consumer_arguments')
        authorized = sys.argv[2]
    elif (job == 'unbound' or"""
).replace(' else None, Path(repo))', ' else None, Path(repo), authorized=authorized)')


BOOTSTRAP = PREVIOUS_BOOTSTRAP.replace(
    "        os.execve(python, [python, '-I', '-B', __file__, *sys.argv[1:]], env)",
    """        argv = [python, '-I', '-B', __file__, *sys.argv[1:]]
        if os.name == 'nt':
            import subprocess
            return subprocess.run(argv, env=env, check=False).returncode
        os.execve(python, argv, env)"""
)


def launcher_bytes(app, files, python, audit, state, home, app_id, key_path, packages, repo, job, *,
                   legacy=False, bootstrap=BOOTSTRAP):
    values = dict(app_dir=str(app), hashes={name: digest(files[name]) for name in sorted(files)},
                  python=str(python), audit_state=str(audit), state_dir=str(state), home=str(home), app_id=app_id,
                  key_file=str(key_path), packages=str(packages) if packages else None, repo=str(repo), job=job)
    return ('import hashlib, json, os, re, sys\nfrom pathlib import Path\n' +
            ''.join(f'{name} = {value!r}\n' for name, value in values.items()) + '\n' +
            (LEGACY_BOOTSTRAP if legacy else bootstrap)).encode('utf-8')


def install(repo, git, revision, python, audit, state, home, app_id, key, packages, job, *, check=False):
    repo, git, audit, state, home = (path.resolve() for path in (repo, git, audit, state, home))
    python = python.absolute()
    packages = packages.resolve() if packages else None
    if (not re.fullmatch(r'[0-9a-f]{40}', revision) or not re.fullmatch(r'[0-9a-f]{12}|unbound', job)
            or job == '1353548e1bb7' or not re.fullmatch(r'[1-9][0-9]{0,15}', app_id)):
        raise ValueError('Use the full implementation SHA, distinct scheduler ID and existing numeric App ID')
    if any(state.is_relative_to(root) or root.is_relative_to(state) for root in (repo, audit.parent)):
        raise ValueError('Use a dedicated case state directory outside the audit installation and worktree')
    if (not audit.is_dir() or audit.name != 'state'
            or json.loads((audit.parent / 'bass-google-audit-install.json').read_bytes()) != {
                'schema_version': 1, 'mode': 'bass-google-browser-audit'} or not python.is_file()):
        raise ValueError('Select the existing audit state and installed scheduler Python')
    if not key.is_absolute() or any(key.is_relative_to(root) for root in (audit.parent, state, repo, home / 'scripts')):
        raise ValueError('Pass the existing App key path outside the audit and consumer directories')
    files = committed_files(repo, git, revision, FILES)
    app = state / f'app-{revision}'
    launcher = home / 'scripts' / LAUNCHER
    expected = launcher_bytes(app, files, python, audit, state, home, app_id, key, packages, repo, job)
    if launcher.is_symlink():
        raise ValueError('The consumer launcher cannot be a symbolic link')
    if check:
        check_app(app, files)
        if launcher.read_bytes() != expected:
            raise ValueError('Consumer launcher differs from the pinned installation')
    else:
        lock = acquire_file_lock(state / 'consumer.lock')
        if lock is None:
            raise ValueError('Case consumer is running')
        try:
            if launcher.exists() and launcher.read_bytes() != expected:
                old = launcher.read_bytes()
                match = re.search(rb"^app_dir = '(.+app-([0-9a-f]{40}))'$", old, re.M)
                if not match:
                    raise ValueError('Existing consumer launcher is unverified')
                previous = match[2].decode('ascii')
                old_app = state / f'app-{previous}'
                if previous == revision:
                    old_files = files
                    check_app(old_app, old_files)
                else:
                    old_files = installed_files(repo, git, previous, old_app, FILES,
                                                (*LEGACY_APP_FILES, *CONSUMER_FILES), read=committed_files)
                if all(old != launcher_bytes(old_app, old_files, python, audit, state, home, app_id, key, packages,
                                             repo, accepted_job, bootstrap=bootstrap)
                       for accepted_job in (job, 'unbound')
                       for bootstrap in (BOOTSTRAP, PREVIOUS_BOOTSTRAP, LEGACY_BOOTSTRAP)):
                    raise ValueError('Existing consumer launcher does not match its committed bytes')
            with tempfile.TemporaryDirectory(prefix='install-cases-', dir=state) as temporary:
                staged = Path(temporary) / 'app'
                if not app.exists():
                    staged.mkdir()
                    for name, data in files.items():
                        (staged / name).write_bytes(data)
                    os.replace(staged, app)
                check_app(app, files)
            launcher.parent.mkdir(exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=launcher.parent, delete=False) as output:
                staged_launcher = Path(output.name)
                output.write(expected)
            try:
                os.replace(staged_launcher, launcher)
            finally:
                staged_launcher.unlink(missing_ok=True)
        finally:
            release_file_lock(lock)
    return {'implementation_commit': revision, 'launcher': str(launcher), 'launcher_sha256': digest(expected),
            'interpreter': str(python), 'scheduler_job_id': job}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--revision', required=True)
    parser.add_argument('--git', type=Path, default=shutil.which('git'))
    for flag in ('audit-state', 'state-dir', 'hermes-home', 'hermes-python', 'github-app-key-file'):
        parser.add_argument('--' + flag, required=True, type=Path)
    parser.add_argument('--github-app-id', required=True)
    parser.add_argument('--hermes-site-packages', type=Path)
    parser.add_argument('--job-id', required=True, help='Native job ID, or "unbound" to stage an inert launcher')
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    if not args.git:
        parser.error('Supply the existing Git executable with --git')
    try:
        print(json.dumps(install(Path(__file__).resolve().parent, args.git, args.revision, args.hermes_python,
                                 args.audit_state, args.state_dir, args.hermes_home, args.github_app_id,
                                 args.github_app_key_file, args.hermes_site_packages, args.job_id, check=args.check)))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f'Case consumer installation verification failed: {type(error).__name__}\n')
