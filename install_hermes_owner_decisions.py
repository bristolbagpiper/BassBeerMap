"""Stage a pinned Hermes venue worker and print the native cron provisioning command."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path


LAUNCHER = 'bass_owner_decisions_daily.py'


def install(repo, revision, home, state, python, token, *, site_packages=None):
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise ValueError('Use the full reviewed commit SHA')
    if not python.is_file() or not (home / 'hermes-agent').is_dir() or not token.is_file():
        raise ValueError('Locate the installed Hermes Python, Hermes home and private dispatch credential first')
    if token.is_relative_to(home / 'scripts') or token.is_relative_to(repo):
        raise ValueError('Store the GitHub credential outside the source checkout and Hermes script directory')
    if site_packages is not None and (site_packages.name != 'site-packages' or not site_packages.is_dir()
                                     or not site_packages.is_relative_to(home)):
        raise ValueError('Use the installed Hermes site-packages directory under Hermes home')

    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), *args])

    if git('rev-parse', '--verify', revision + '^{commit}').decode().strip() != revision:
        raise ValueError('Revision is not the exact reviewed commit')
    sources = sorted(name for name in git('ls-tree', '--name-only', revision).decode().splitlines()
                     if re.fullmatch(r'[a-z][a-z_0-9]*\.py', name))
    if not {'hermes_owner_decisions.py', 'hermes_owner_interpreter.py', 'venue_owner_intent.py'} <= set(sources):
        raise ValueError('The pinned revision does not contain the venue worker')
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
                '--dispatch-token-file', str(token)]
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
    for flag in ('hermes-home', 'state-dir', 'hermes-python', 'dispatch-token-file'):
        parser.add_argument('--' + flag, type=Path, required=True)
    parser.add_argument('--hermes-site-packages', type=Path)
    args = parser.parse_args()
    # Resolving a venv executable symlink can point the scheduled job at the base runtime.
    python = args.hermes_python.absolute()
    packages = args.hermes_site_packages.resolve() if args.hermes_site_packages else None
    launcher = install(Path(__file__).resolve().parent, args.revision, args.hermes_home.resolve(),
                       args.state_dir.resolve(), python, args.dispatch_token_file.resolve(), site_packages=packages)
    print(json.dumps({'launcher': str(launcher), 'cron_args': ['cron', 'create', '20 6 * * *', '--name',
                      'BassBeerMap owner decisions', '--no-agent', '--script', LAUNCHER,
                      '--interpreter', str(python), '--deliver', 'local']}))


if __name__ == '__main__':
    main()
