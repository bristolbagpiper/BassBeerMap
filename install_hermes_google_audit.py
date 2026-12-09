"""Stage and verify a read-only BassBeerMap launcher for a distinct Hermes job."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from hermes_file_lock import acquire_file_lock, release_file_lock


LAUNCHER = 'run-bass-google-audit.py'
MARKER = 'bass-google-audit-install.json'
INSTALL_KIND = {'schema_version': 1, 'mode': 'bass-google-browser-audit'}
PUBLISHER_JOB = '1353548e1bb7'
LEGACY_APP_FILES = (
    'audit_google_places.py',
    'build_coordinate_verification.py',
    'build_place_review_queue.py',
    'coordinate_sources.py',
    'directory_release.py',
    'hermes_file_lock.py',
    'hermes_google_audit.py',
    'hermes_google_browser.py',
    'hermes_google_review.py',
    'hermes_google_runner.py',
    'install_hermes_google.py',  # The pinned runner imports its legacy guard on module load.
    'owner_location_review.py',
    'resolve_venue_coordinates.py',
    'resolve_venue_coordinates_from_fhrs.py',
    'validate_csv.py',
)
APP_FILES = (*LEGACY_APP_FILES, 'bass_maps_recheck.py')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def committed_files(repo, git, revision, filenames=APP_FILES):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_NO_REPLACE_OBJECTS='1', GIT_NO_LAZY_FETCH='1',
               GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0')

    def read_git(*arguments):
        return subprocess.check_output([str(git), '-C', str(repo), *arguments], env=env,
                                       stderr=subprocess.PIPE, timeout=30)

    if read_git('rev-parse', '--verify', revision + '^{commit}').strip().decode('ascii') != revision:
        raise ValueError('Use the full implementation commit SHA')
    files = {}
    entries = read_git('ls-tree', '-z', revision, '--', *filenames).rstrip(b'\0').split(b'\0')
    for entry in entries:
        fields, filename = entry.decode('ascii').split('\t')
        mode, kind, blob = fields.split()
        if mode not in ('100644', '100755') or kind != 'blob' or filename not in filenames:
            raise ValueError('Audit payload must consist of tracked regular files')
        files[filename] = read_git('cat-file', 'blob', blob)
        compile(files[filename], filename, 'exec')
    if set(files) != set(filenames):
        raise ValueError('Commit does not contain all pinned audit files')
    files['implementation.json'] = (json.dumps({'commit': revision}, sort_keys=True) + '\n').encode('ascii')
    return files


BOOTSTRAP = '''
def entry():
    app = state / ('app-' + revision)
    if Path(sys.executable).resolve() != Path(python):
        raise ValueError('wrong_legacy_interpreter')
    if (app.is_symlink() or app.resolve() != app or not app.is_dir()
            or {path.name for path in app.iterdir()} != set(hashes)):
        raise ValueError('invalid_installed_payload')
    for name, expected in hashes.items():
        path = app / name
        if path.is_symlink() or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError('installed_payload_hash_mismatch')
    if not (Path(runtime) / 'tools/browser_tool.py').is_file():
        raise ValueError('legacy_browser_runtime_unavailable')
    data = state / 'state'
    if data.resolve() != data or not data.is_dir():
        raise ValueError('invalid_audit_state_directory')
    allowed = {'PATH', 'PATHEXT', 'SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE', 'COMSPEC',
               'TEMP', 'TMP', 'TMPDIR', 'USERPROFILE', 'HOME', 'APPDATA', 'LOCALAPPDATA',
               'PROGRAMDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)', 'PROGRAMW6432',
               'HOMEDRIVE', 'HOMEPATH', 'LANG', 'LC_ALL',
               'HERMES_CRON_JOB_ID', 'HERMES_CRON_EXECUTION_ID'}
    for key in set(os.environ):
        if key.upper() not in allowed:
            os.environ.pop(key, None)
    os.environ['HERMES_RUNTIME'] = runtime
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(app))
    from hermes_google_audit import main
    return main(data, revision, job_id)


try:
    raise SystemExit(entry())
except (OSError, ValueError, ImportError) as error:
    reason = str(error) if type(error) is ValueError and re.fullmatch(r'[a-z_]{1,64}', str(error)) else type(error).__name__
    print(json.dumps({'schema_version': 1, 'state': 'blocked', 'phase': 'launcher', 'reason': reason}))
    raise SystemExit(1)
'''.lstrip()


def launcher_bytes(state, revision, files, python, runtime, job_id):
    hashes = {name: digest(files[name]) for name in sorted(files)}
    return ('"""BassBeerMap local browser audit launcher."""\n'
            'import hashlib\nimport json\nimport os\nfrom pathlib import Path\nimport re\nimport sys\n\n'
            f'state = Path({str(state)!r})\nrevision = {revision!r}\npython = {str(python)!r}\n'
            f'runtime = {str(runtime)!r}\njob_id = {job_id!r}\nhashes = {hashes!r}\n\n'
            + BOOTSTRAP).encode('utf-8')


def check_app(app, files):
    if (app.resolve() != app or not app.is_dir() or {path.name for path in app.iterdir()} != set(files)
            or any((app / name).is_symlink() or (app / name).read_bytes() != data for name, data in files.items())):
        raise ValueError('Installed audit payload differs from committed bytes')


def installed_files(repo, git, revision, app, current, legacy, *, read=committed_files):
    for names in (current, legacy):
        if {path.name for path in app.iterdir()} == set(names) | {'implementation.json'}:
            files = read(repo, git, revision, names)
            check_app(app, files)
            return files
    raise ValueError('Unrecognized installed payload inventory')


def install(repo, git, revision, state, python, runtime, job_id, *, check=False):
    repo, git, state, python, runtime = (path.resolve() for path in (repo, git, state, python, runtime))
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise ValueError('Use the full implementation commit SHA')
    if not re.fullmatch(r'[0-9a-f]{12}', job_id) or job_id == PUBLISHER_JOB:
        raise ValueError('A distinct native audit job ID is required')
    if state == repo or repo in state.parents or state in repo.parents:
        raise ValueError('Use a dedicated state directory outside the source worktree')
    if not python.is_file() or any(not (runtime / 'tools' / name).is_file() for name in
                                    ('browser_tool.py', 'browser_tool_lifecycle.py')):
        raise ValueError('Select the existing legacy Hermes Python and browser runtime')
    files = committed_files(repo, git, revision)
    launcher = state / LAUNCHER
    expected = launcher_bytes(state, revision, files, python, runtime, job_id)
    app = state / ('app-' + revision)
    marker = state / MARKER
    marker_bytes = (json.dumps(INSTALL_KIND, sort_keys=True) + '\n').encode('ascii')
    data = state / 'state'
    if check or marker.exists():
        if marker.is_symlink() or marker.read_bytes() != marker_bytes or data.resolve() != data or not data.is_dir():
            raise ValueError('Existing state is not a dedicated audit installation')
    else:
        if state.exists() and any(state.iterdir()):
            raise ValueError('Use a new empty state directory for the audit installation')
        data.mkdir(parents=True)
        marker.write_bytes(marker_bytes)

    if check:
        check_app(app, files)
        if launcher.is_symlink() or launcher.read_bytes() != expected:
            raise ValueError('Installed launcher differs from its verified script')
    else:
        lock = acquire_file_lock(data / 'audit.lock')
        if lock is None:
            raise ValueError('The audit is running')
        try:
            if launcher.is_symlink():
                raise ValueError('Installed launcher cannot be a symbolic link')
            if launcher.exists() and launcher.read_bytes() != expected:
                # Keep existing state only when the previous launcher can also be proven against Git objects.
                old = launcher.read_bytes()
                match = re.search(rb"^revision = '([0-9a-f]{40})'$", old, re.MULTILINE)
                if not match:
                    raise ValueError('Existing launcher differs from its verified script')
                previous = match[1].decode('ascii')
                old_files = installed_files(repo, git, previous, state / ('app-' + previous),
                                            APP_FILES, LEGACY_APP_FILES, read=committed_files)
                if old != launcher_bytes(state, previous, old_files, python, runtime, job_id):
                    raise ValueError('Existing launcher differs from its verified script')
            with tempfile.TemporaryDirectory(prefix='install-audit-', dir=state) as temporary:
                staged = Path(temporary)
                if not app.exists():
                    (staged / 'app').mkdir()
                    for name, content in files.items():
                        (staged / 'app' / name).write_bytes(content)
                    os.replace(staged / 'app', app)
                check_app(app, files)
                if not launcher.exists() or launcher.read_bytes() != expected:
                    (staged / LAUNCHER).write_bytes(expected)
                    os.replace(staged / LAUNCHER, launcher)
                if launcher.read_bytes() != expected:
                    raise ValueError('Installed launcher verification failed')
        finally:
            release_file_lock(lock)
    return {'mode': INSTALL_KIND['mode'], 'implementation_commit': revision, 'launcher': str(launcher),
            'launcher_sha256': digest(expected), 'interpreter': str(python), 'scheduler_job_id': job_id}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--revision', required=True)
    parser.add_argument('--state-dir', required=True, type=Path)
    parser.add_argument('--runtime', required=True, type=Path, help='Existing legacy hermes-agent runtime directory')
    parser.add_argument('--job-id', required=True, help='ID reserved for the replacement job')
    parser.add_argument('--git', default=shutil.which('git'), type=Path)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    if not args.git:
        parser.error('Provide the installed Git executable with --git')
    try:
        print(json.dumps(install(Path(__file__).resolve().parent, args.git, args.revision, args.state_dir,
                                 Path(sys.executable), args.runtime, args.job_id, check=args.check)))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f'Audit installation verification failed: {error}\n')
