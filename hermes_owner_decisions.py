"""Daily deterministic census and delivery for the Hermes venue interpreter."""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
from pathlib import Path

from directory_release import read_json
from hermes_file_lock import acquire_file_lock, release_file_lock
from venue_owner_intent import (body_hash, bound_case, check_payload, identity, latest_owner, original, provenance,
                               receipt_key, receipts)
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
        key = receipt_key(issue, reply)
        stages = receipts(comments)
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
        evidence = bound_case(issue, tag, cases, bundle, head)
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


def run(api, root, head, public, *, interpreter=None):
    results = []
    for number, status, work in collect(api, root, head, public):
        if work and interpreter:
            payload, prompt = work
            try:
                result = interpreter(prompt)
            except (OSError, ValueError, subprocess.SubprocessError):
                results.append({'issue': number, 'state': 'interpreter-unavailable'})
                continue
            payload['intent'] = result
            try:
                check_payload(payload)
            except (ValueError, TypeError):
                results.append({'issue': number, 'state': 'invalid-interpretation'})
                continue
            if api.head() != head:
                results.append({'issue': number, 'state': 'main-advanced'})
                break
            api.dispatch(payload)
            status = 'submitted'
        results.append({'issue': number, 'state': status})
    return results


def hermes_interpreter(home, python, prompt):
    clean_env = {key: os.environ[key] for key in ('SystemRoot', 'WINDIR', 'TEMP', 'TMP', 'LOCALAPPDATA',
                                                'APPDATA', 'USERPROFILE', 'LANG') if key in os.environ}
    clean_env['HERMES_HOME'] = str(home)
    with tempfile.TemporaryDirectory(prefix='bass-owner-infer-') as isolated:
        result = subprocess.run([str(python), '-I', '-B', str(Path(__file__).with_name('hermes_owner_interpreter.py'))],
                                env=clean_env, cwd=isolated, input=json.dumps(prompt), capture_output=True,
                                text=True, encoding='utf-8', timeout=100, check=False)
    if result.returncode != 0 or len(result.stdout) > 1000:
        raise ValueError('Hermes native tool-free inference did not complete')
    return json.loads(result.stdout)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true', help='Read live metadata and bytes without inference or dispatch')
    parser.add_argument('--hermes-home', type=Path)
    parser.add_argument('--hermes-python', type=Path)
    parser.add_argument('--state-dir', type=Path)
    parser.add_argument('--dispatch-token-file', type=Path)
    args = parser.parse_args(argv)
    if not args.dry_run and not all((args.hermes_home, args.hermes_python, args.state_dir, args.dispatch_token_file)):
        parser.error('The daily run needs Hermes home, Hermes Python, a state directory and the dispatch credential file')
    token = '' if args.dry_run else args.dispatch_token_file.read_text(encoding='utf-8').strip()
    if not args.dry_run and not token:
        parser.error('The dispatch credential file is empty')
    api = BassGitHub(token)
    lock = None if args.dry_run else acquire_file_lock(args.state_dir / 'daily.lock')
    if not args.dry_run and lock is None:
        return 0
    try:
        with tempfile.TemporaryDirectory(prefix='bass-owner-census-') as directory:
            root = Path(directory)
            head = api.head()
            public = remote_snapshot(head, root)
            interpreter = None if args.dry_run else lambda prompt: hermes_interpreter(
                args.hermes_home.resolve(), args.hermes_python.resolve(), prompt)
            cases = run(api, root, head, public, interpreter=interpreter)
            print(json.dumps({'main': head, 'exact_public_assets': public, 'cases': cases}))
            return int(any(case['state'] in ('interpreter-unavailable', 'invalid-interpretation') for case in cases))
    finally:
        if lock:
            release_file_lock(lock)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except urllib.error.URLError as error:
        sys.exit(f'BassBeerMap census or dispatch unavailable ({type(error).__name__})')
