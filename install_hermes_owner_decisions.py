"""Stage a pinned Hermes venue worker and print the native cron provisioning command."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from github_owner_app import AppInstallationError, app_id, check_key_path, checked_site_packages


LAUNCHER = 'bass_owner_decisions_daily.py'


def check_scheduler_crypto(python, site_packages):
    script = ('import sys\n'
              'if len(sys.argv) > 1: sys.path.insert(0, sys.argv[1])\n'
              'from cryptography.hazmat.primitives import hashes, serialization\n'
              'from cryptography.hazmat.primitives.asymmetric import padding, rsa\n'
              'assert serialization.load_pem_private_key and rsa.RSAPrivateKey and padding.PKCS1v15 and hashes.SHA256\n')
    arguments = [str(python), '-I', '-B']
    if site_packages is not None:
        arguments.append('-S')
    arguments.extend(('-c', script))
    if site_packages is not None:
        arguments.append(str(site_packages))
    runtime_env = {name: os.environ[name] for name in ('SystemRoot', 'WINDIR', 'TEMP', 'TMP', 'LOCALAPPDATA',
                                                       'APPDATA', 'USERPROFILE') if name in os.environ}
    try:
        check = subprocess.run(arguments, env=runtime_env, capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        raise AppInstallationError('The scheduler Python preflight could not run') from None
    if check.returncode:
        raise AppInstallationError('The scheduler Python cannot load the cryptography RSA dependency')


def install(repo, revision, home, state, python, identifier, key_file, *, site_packages=None):
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise ValueError('Use the full reviewed commit SHA')
    if not python.is_file() or not (home / 'hermes-agent').is_dir():
        raise ValueError('Locate the installed Hermes Python and Hermes home first')
    app_id(identifier)
    key_file = check_key_path(key_file, repo=repo, home=home, state=state)
    site_packages = checked_site_packages(site_packages, home)

    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), *args])

    if git('rev-parse', '--verify', revision + '^{commit}').decode().strip() != revision:
        raise ValueError('Revision is not the exact reviewed commit')
    sources = sorted(name for name in git('ls-tree', '--name-only', revision).decode().splitlines()
                     if re.fullmatch(r'[a-z][a-z_0-9]*\.py', name))
    if not {'hermes_owner_decisions.py', 'hermes_owner_interpreter.py', 'venue_owner_intent.py', 'github_owner_app.py'} <= set(sources):
        raise ValueError('The pinned revision does not contain the App-backed venue worker')
    check_scheduler_crypto(python, site_packages)
    state.mkdir(parents=True, exist_ok=True)
    app = state / ('app-' + revision)
    with tempfile.TemporaryDirectory(prefix='install-', dir=state) as directory:
        staged = Path(directory) / 'app'
        staged.mkdir()
        hashes = {}
        for name in sources:
            payload = git('show', f'{revision}:{name}')
            compile(payload, name, 'exec')
            (staged / name).write_bytes(payload)
            hashes[name] = hashlib.sha256(payload).hexdigest()
        if app.exists():
            if set(hashes) != {path.name for path in app.glob('*.py')} or any(
                    hashlib.sha256((app / name).read_bytes()).hexdigest() != digest for name, digest in hashes.items()):
                raise ValueError('Existing installation differs from its exact revision')
        else:
            os.replace(staged, app)
        args = ['--hermes-home', str(home), '--hermes-python', str(python), '--state-dir', str(state),
                '--github-app-id', identifier, '--github-app-key-file', str(key_file)]
        if site_packages is not None:
            args.extend(('--hermes-site-packages', str(site_packages)))
        body = ('import hashlib, sys\nfrom pathlib import Path\n'
                f'app = Path({str(app)!r})\nexpected = {hashes!r}\n'
                'if set(expected) != {item.name for item in app.glob("*.py")} or any(\n'
                '    hashlib.sha256((app / name).read_bytes()).hexdigest() != digest\n'
                '    for name, digest in expected.items()):\n'
                '    raise SystemExit("BassBeerMap owner worker differs from its installed revision")\n'
                'sys.dont_write_bytecode = True\nsys.path.insert(0, str(app))\n'
                'from hermes_owner_decisions import main\n'
                f'raise SystemExit(main({args!r}))\n')
        launcher = home / 'scripts' / LAUNCHER
        launcher.parent.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=launcher.parent, delete=False) as handle:
            handle.write(body)
            staged_launcher = Path(handle.name)
        try:
            os.replace(staged_launcher, launcher)
        finally:
            staged_launcher.unlink(missing_ok=True)
    return launcher


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--revision', required=True)
    for flag in ('hermes-home', 'state-dir', 'hermes-python', 'github-app-key-file'):
        parser.add_argument('--' + flag, type=Path, required=True)
    parser.add_argument('--github-app-id', required=True)
    parser.add_argument('--hermes-site-packages', type=Path)
    args = parser.parse_args()
    # Resolving a venv executable symlink can point the scheduled job at the base runtime.
    python = args.hermes_python.absolute()
    try:
        launcher = install(Path(__file__).resolve().parent, args.revision, args.hermes_home.resolve(),
                           args.state_dir.resolve(), python, args.github_app_id, args.github_app_key_file,
                           site_packages=args.hermes_site_packages)
    except (AppInstallationError, ValueError) as error:
        parser.exit(1, f'{error}\n')
    print(json.dumps({'launcher': str(launcher), 'cron_args': ['cron', 'create', '20 6 * * *', '--name',
                      'BassBeerMap owner decisions', '--no-agent', '--script', LAUNCHER,
                      '--interpreter', str(python), '--deliver', 'local']}))


if __name__ == '__main__':
    main()
