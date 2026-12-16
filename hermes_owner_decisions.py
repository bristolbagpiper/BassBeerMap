"""Daily deterministic census and delivery for the Hermes venue interpreter."""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
from pathlib import Path
from types import SimpleNamespace

from directory_release import read_json
from github_owner_app import AppInstallationError, OwnerReplyApp, app_id, check_key_path, checked_site_packages, open_exact
from hermes_file_lock import acquire_file_lock, release_file_lock
from hermes_owner_interpreter import InterpreterFailure, check_maps_intent
from venue_owner_intent import (body_hash, bound_case, check_payload, editorial_command, google_approval, identity,
                               latest_owner, load_strict, original, provenance, receipt_key, receipts)
from venue_owner_transport import BassGitHub, remote_snapshot
from venue_review_cases import load_cases


def collect(api, root, head, public):
    _, cases = load_cases(root)
    registry = read_json(root / 'venue-registry.json')
    bundle = read_json(root / 'directory-release.json')
    candidates = [(issue, tag) for issue in api.pages(query='state=open&') if (tag := identity(issue))]
    identities = [tag[:2] for _, tag in candidates]
    for issue, tag in candidates:
        number = issue['number']
        if identities.count(tag[:2]) != 1:
            yield number, 'duplicate-case', None
            continue
        comments = list(api.pages(f'/{number}/comments'))
        reply = latest_owner(issue, comments)
        if not original(reply) or (api.token and not api.unedited(reply)):
            yield number, 'no-immutable-original', None
            continue
        if tag[0] == 'trading' and editorial_command(reply['body'], tag[2]['notice']):
            yield number, 'trading-js-reply', None
            continue
        key = receipt_key(issue, reply)
        stages = receipts(comments)
        if tag[0] != 'trading' and google_approval(registry['venues'].get(tag[1], {}), reply):
            yield number, 'public' if public and ('public', key) in stages else 'awaiting-readback', None
            continue
        if ('public', key) in stages or (('staged', key) in stages and provenance(registry, bundle, tag, reply)):
            yield number, 'public' if public else 'awaiting-readback', None
            continue
        if provenance(registry, bundle, tag, reply):
            yield number, 'already-live' if public else 'awaiting-readback', None
            continue
        if ('question', key) in stages:
            # The GitHub schedule owns recovery of reserved or unsent mail.
            yield number, 'awaiting-owner', None
            continue
        evidence = bound_case(issue, tag, cases, bundle)
        if not evidence or not public:
            yield number, 'stale-case' if not evidence else 'awaiting-readback', None
            continue
        place = bundle['locations'].get(tag[1])
        if not place:
            yield number, 'stale-case', None
            continue
        payload = dict(v=1, issue=number, comment=reply['id'], hash=body_hash(reply['body']), head=head, evidence=evidence)
        prompt = {'kind': tag[0], 'current_postcode': registry['venues'][tag[1]]['listing']['postcode'],
                  'owner_reply': reply['body']}
        yield number, 'ready', (payload, prompt)
    from bass_maps_interpretation import jobs

    yield from jobs(SimpleNamespace(api=api, head=head, bundle=bundle, registry=registry), public)


def run(api, root, head, public, *, interpreter=None):
    results = []
    for number, status, work in collect(api, root, head, public):
        if work and interpreter:
            payload, prompt = work
            maps = prompt is None or prompt['kind'] in ('maps-named', 'maps-pair')
            reason = None
            if prompt is not None:
                try:
                    payload['intent'] = interpreter(prompt)
                except InterpreterFailure as error:
                    if not maps:
                        results.append({'issue': number, 'state': 'interpreter-unavailable', 'diagnostic': error.details})
                        continue
                    reason = 'invalid' if error.details.get('reason') == 'invalid-model-output' else 'unavailable'
                except (OSError, ValueError, subprocess.SubprocessError):
                    if not maps:
                        results.append({'issue': number, 'state': 'interpreter-unavailable'})
                        continue
                    reason = 'unavailable'
                if maps and reason is None:
                    try:
                        check_maps_intent(payload['intent'], model=True)
                    except ValueError:
                        reason = 'invalid'
            if reason:
                payload['intent'] = {'action': 'maps-ai-hold', 'reason': reason}
            try:
                check_payload(payload)
            except (ValueError, TypeError):
                results.append({'issue': number, 'state': 'invalid-interpretation'})
                continue
            if api.head() != head:
                results.append({'issue': number, 'state': 'main-advanced'})
                break
            api.dispatch(payload)
            status = f'interpretation-{reason}-submitted' if reason else 'submitted'
        results.append({'issue': number, 'state': status})
    return results


def hermes_interpreter(home, python, prompt, *, site_packages=None, preflight=False):
    clean_env = {key: os.environ[key] for key in ('SystemRoot', 'WINDIR', 'TEMP', 'TMP', 'LOCALAPPDATA',
                                                'APPDATA', 'USERPROFILE', 'LANG') if key in os.environ}
    clean_env['HERMES_HOME'] = str(home)
    # Keep a venv's executable path. Resolving its symlink can launch the base Python without its packages.
    arguments = [str(python.absolute()), '-I', '-B']
    if site_packages is not None:
        arguments.append('-S')
    arguments.append(str(Path(__file__).with_name('hermes_owner_interpreter.py')))
    if site_packages is not None:
        arguments.extend(('--site-packages', str(site_packages.absolute())))
    if preflight:
        arguments.append('--preflight')
    try:
        with tempfile.TemporaryDirectory(prefix='bass-owner-infer-') as isolated:
            result = subprocess.run(arguments, env=clean_env, cwd=isolated, input=json.dumps(prompt),
                                    capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=85, check=False)
    except FileNotFoundError:
        raise InterpreterFailure('launch', 'python-not-found') from None
    except PermissionError:
        raise InterpreterFailure('launch', 'runtime-files-inaccessible') from None
    except subprocess.TimeoutExpired:
        raise InterpreterFailure('launch', 'timeout') from None
    except OSError:
        raise InterpreterFailure('launch', 'unexpected-runtime-error') from None
    if result.returncode:
        raise InterpreterFailure.from_child(result.stderr, result.returncode)
    try:
        value = load_strict(result.stdout) if len(result.stdout) <= 1000 else None
    except ValueError:
        value = None
    if type(value) is not dict:
        raise InterpreterFailure('response', 'invalid-model-output')
    return value


def interpreter_check(home, python, site_packages, *, preflight=False):
    prompt = {'kind': 'pdf-postcode', 'current_postcode': 'DE1 2TQ',
              'owner_reply': 'Please correct the directory postcode for this test venue to DE1 2DG. '
                             'Keep its existing map pin exactly where it is.'}
    expected = {'stage': 'imports', 'ready': True} if preflight else {'action': 'postcode', 'postcode': 'DE1 2DG'}
    try:
        result = hermes_interpreter(home, python, prompt, site_packages=site_packages, preflight=preflight)
        if result != expected:
            raise InterpreterFailure('response', 'unexpected-decision')
    except InterpreterFailure as error:
        print(json.dumps({'state': 'failed', **error.details}))
        return 1
    print(json.dumps(result))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--dry-run', action='store_true', help='Read live metadata and bytes without inference or dispatch')
    modes.add_argument('--interpreter-smoke', action='store_true', help='Classify one synthetic reply without GitHub access')
    modes.add_argument('--interpreter-preflight', action='store_true', help='Check runtime imports without sign-in or inference')
    modes.add_argument('--github-app-readback', action='store_true', help='Verify the approved installation with authenticated GETs only')
    parser.add_argument('--hermes-home', type=Path)
    parser.add_argument('--hermes-python', type=Path)
    parser.add_argument('--hermes-site-packages', type=Path, help='Pinned Hermes packages for a standalone scheduler Python')
    parser.add_argument('--state-dir', type=Path)
    parser.add_argument('--github-app-id')
    parser.add_argument('--github-app-key-file', type=Path)
    parser.add_argument('--dispatch-token-file', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.dispatch_token_file is not None:
        parser.error('The static dispatch token input was retired. Use the dedicated GitHub App.')
    github_args = (args.github_app_id, args.github_app_key_file)
    if args.interpreter_smoke or args.interpreter_preflight:
        if not args.hermes_home or not args.hermes_python or any(github_args) or args.state_dir:
            parser.error('Interpreter checks need Hermes home and Python, with no dispatch credential or state directory')
        return interpreter_check(args.hermes_home.absolute(), args.hermes_python, args.hermes_site_packages,
                                 preflight=args.interpreter_preflight)
    provider = None
    if args.dry_run:
        if any(github_args):
            parser.error('The public census takes no GitHub App arguments. Use --github-app-readback for authenticated checks.')
    else:
        if not args.hermes_home or not all(github_args):
            parser.error('Supply Hermes home, the App ID and its private key file path')
        if not args.github_app_readback and not all((args.hermes_python, args.state_dir)):
            parser.error('The daily run needs Hermes Python and a state directory')
        try:
            app_id(args.github_app_id)
        except ValueError as error:
            parser.error(str(error))
        try:
            key_file = check_key_path(args.github_app_key_file, repo=Path(__file__).resolve().parent,
                                      home=args.hermes_home, state=args.state_dir)
            packages = checked_site_packages(args.hermes_site_packages, args.hermes_home)
            provider = OwnerReplyApp(args.github_app_id, key_file, packages)
            if args.github_app_readback:
                print(json.dumps(provider.readback()))
                return 0
        except AppInstallationError as error:
            print(json.dumps({'state': 'failed', 'diagnostic': str(error)}))
            return 1
    lock = None if args.dry_run else acquire_file_lock(args.state_dir / 'daily.lock')
    if not args.dry_run and lock is None:
        return 0
    api = None
    try:
        api = BassGitHub(provider.installation_token(), opener=open_exact) if provider else BassGitHub()
        with tempfile.TemporaryDirectory(prefix='bass-owner-census-') as directory:
            root = Path(directory)
            head = api.head()
            public = remote_snapshot(head, root)
            interpreter = None if args.dry_run else lambda prompt: hermes_interpreter(
                args.hermes_home.absolute(), args.hermes_python, prompt, site_packages=args.hermes_site_packages)
            cases = run(api, root, head, public, interpreter=interpreter)
            print(json.dumps({'main': head, 'exact_public_assets': public, 'cases': cases}))
            return int(any(case['state'] in ('interpreter-unavailable', 'invalid-interpretation',
                                             'interpretation-unavailable-submitted',
                                             'interpretation-invalid-submitted') for case in cases))
    except AppInstallationError as error:
        print(json.dumps({'state': 'failed', 'diagnostic': str(error)}))
        return 1
    finally:
        if api is not None:
            api.token = ''
        if lock:
            release_file_lock(lock)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except urllib.error.URLError as error:
        sys.exit(f'BassBeerMap census or dispatch unavailable ({type(error).__name__})')
