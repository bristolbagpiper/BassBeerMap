"""Offline issue delivery and reconciliation checks."""

import copy
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from zipfile import ZipFile

from bass_maps_case_intake import API_ISSUES, ISSUES, Intake, event_payload
from bass_maps_cases import (APP_ACTOR, APP_LOGIN, IDENTITY, RECEIPT_VERSION, REPO, TRADING, case_key, digest,
                             encode, payloads, project, sha256, signatures, snapshot, validate_payload)
from hermes_bass_maps_cases import API, DISPATCH, RECEIPT, RUN_NAME, WORKFLOW, Actions, consume, reconcile, verify_receipt
from hermes_google_review import build_status
from install_hermes_bass_maps_cases import install
from venue_review_cases import BOT, VenueIssues


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 9, 11, tzinfo=timezone.utc)
OWNER = {'login': 'bristolbagpiper', 'id': 85064083, 'type': 'User'}
STRANGER = {'login': 'someone', 'id': 100, 'type': 'User'}
ACTOR = {'login': APP_LOGIN, 'id': APP_ACTOR, 'type': 'Bot'}
CHARLES = 'v-5b7a8e74-1d57-5edf-a58b-f3445daf1ea1'


class MemoryIssues:
    pages = VenueIssues.pages

    def __init__(self, head, *, compare=None):
        self.commit, self.issues, self.comments, self.writes, self.reads = head, {}, [], [], []
        self.compare, self.drop = compare, False

    def head(self):
        return self.commit

    def json(self, path):
        if self.compare is None:
            raise AssertionError('A comparison requires a read-only lineage provider')
        self.reads.append(path)
        return self.compare(path)

    def seed(self, number, body='', user=OWNER, state='open'):
        issue = dict(number=number, id=100_000 + number, body=body, user=user, state=state, html_url=f'{ISSUES}/{number}')
        self.issues[number] = issue
        return issue

    def add_comment(self, number, body, user=OWNER):
        comment_id = len(self.comments) + 1
        item = dict(id=comment_id, body=body, user=user, issue_url=f'{API_ISSUES}/{number}',
                    html_url=f'{ISSUES}/{number}#issuecomment-{comment_id}')
        self.comments.append(item)
        return item

    def request(self, method, endpoint, payload=None):
        if method == 'GET':
            self.reads.append(endpoint)
            route, _, query = endpoint.partition('?')
            if not query:
                return copy.deepcopy(self.issues[int(route.lstrip('/'))])
            if not route:
                values = list(self.issues.values())
            else:
                values = self.comments if route == '/comments' else [
                    item for item in self.comments if item['issue_url'] == API_ISSUES + route.removesuffix('/comments')]
            page = int(query.partition('page=100&page=')[2])
            return copy.deepcopy(values[100 * (page - 1):100 * page])
        self.writes.append((method, endpoint))
        if method != 'POST':
            raise AssertionError('Unexpected issue mutation')
        if endpoint:
            return copy.deepcopy(self.add_comment(int(endpoint.split('/')[1]), payload['body'], BOT))
        created = self.seed(max(self.issues, default=0) + 1, payload['body'], BOT)
        if self.drop:
            self.drop = False
            raise OSError('Connection lost after accepting create')
        return copy.deepcopy(created)


def public_at(root=ROOT):
    bundle, registry = (json.loads((root / name).read_bytes()) for name in ('directory-release.json', 'venue-registry.json'))
    return (dict(source_commit='a' * 40, release_id=bundle['release_id'],
                 directory_edition=bundle['metadata']['directory_month_year']), bundle, registry)


def run(api, payload, public, send=lambda _: 'accepted'):
    receipt = {'cases': []}
    Intake(api, payload, public, send=send).run(receipt)
    return receipt


def build_projection(public, *, ids, now=NOW):
    identity, bundle, registry = public
    rows = {row['venue_id']: row for row in bundle['rows']}
    observations = []
    for number, (identifier, category) in enumerate(ids, 1):
        binding = signatures(rows[identifier], bundle['locations'][identifier])
        checked = (now - timedelta(minutes=number)).isoformat()
        url = ('https://www.google.com/maps/search?q=Review' if category == 'ambiguous' else
               'https://www.google.com/maps/place/Example/@51.5,-0.1,20z/data=!1s0x23:0x489!3d51.5!4d-0.1')
        observations.append(dict(schema_version=1, provider='hermes-browser', venue_id=identifier, **binding,
                                 attempted_at=checked, checked_at=checked, category=category, result_url=url, source_url=''))
    observations = {'schema_version': 1, 'observations': observations}
    batch = dict(selected=len(ids), attempted=len(ids), checked=len(ids),
                 ambiguous=sum(category == 'ambiguous' for _, category in ids), unavailable=0)
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        for name, content in (('directory-release.json', bundle), ('venue-registry.json', registry)):
            (root / name).write_bytes(encode(content).encode())
        status = build_status(root, observations, now=now, batch=batch)
    status.update(provider='hermes-browser', run_id='b' * 32, run_attempt=1, batch=batch, run_url='',
                  source_execution_finished_at=now.isoformat())
    current = dict(identity, started_at=(now - timedelta(hours=1)).isoformat(), mode='scheduled_audit',
                   schema_version=1, state='complete', browser_state='complete', scheduler_job_id='a' * 12,
                   scheduler_execution_id='c' * 32, implementation_commit='d' * 40,
                   audit_id='e' * 32, browser_execution_id='b' * 32, counts=status['counts'], batch=batch,
                   findings=['deliberately not the full findings'])
    return current, observations, status


class CaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.public = public_at()
        cls.by_id = {row['venue_id']: row for row in cls.public[1]['rows']}
        cls.fresh = next(identifier for identifier in sorted(cls.by_id)
                         if not any(cls.public[2]['venues'][identifier].get(key) for key in
                                     ('location_approvals', 'identity_reviews', 'google_identity_review')))

    def package(self, ids):
        current, observations, status = build_projection(self.public, ids=ids)
        cases = project(current, observations, status, self.public)
        return next(payloads(current, status, cases))

    def test_digest_verified_full_snapshot_and_stale_guard(self):
        ids = [(venue, 'ambiguous') for venue in sorted(self.by_id)[:10]]
        current, observations, status = build_projection(self.public, ids=ids)
        with tempfile.TemporaryDirectory() as temporary:
            install = Path(temporary)
            (install / 'bass-google-audit-install.json').write_text(
                '{"schema_version":1,"mode":"bass-google-browser-audit"}')
            root = install / 'state'
            folder = root / 'snapshot-0'
            folder.mkdir(parents=True)
            for name, data, key in (('observations.json', observations, 'observations_sha256'),
                                    ('hermes-google-status.json', status, 'status_sha256')):
                raw = encode(data).encode()
                (folder / name).write_bytes(raw)
                current[key] = sha256(raw)
            (root / 'current.json').write_text(encode(dict(current, slot=0)), encoding='ascii')
            inputs = snapshot(root, NOW)
            self.assertEqual(len(project(*inputs, self.public)), 10)
            with self.assertRaisesRegex(ValueError, 'stale'):
                snapshot(root, NOW + timedelta(days=3))
            (folder / 'observations.json').write_text('{}')
            with self.assertRaisesRegex(ValueError, 'digest'):
                snapshot(root, NOW)
            spoofed_status = dict(status, findings=status['findings'][:5])
            with self.assertRaisesRegex(ValueError, 'full_status'):
                project(current, observations, spoofed_status, self.public)

    def test_create_repeat_preserve_and_changed_closed(self):
        payload = self.package([(self.fresh, 'identity_conflict')])
        self.assertEqual(payload['cases'][0][3], IDENTITY)
        api = MemoryIssues('a' * 40)
        for number in range(100, 201):
            api.seed(number, f'<!-- bass-maps-audit-case:{self.fresh}:named-listing -->', STRANGER)
        send = []
        notify = lambda mail: send.append(mail) or 'accepted'
        first = run(api, payload, self.public, notify)
        number = first['cases'][0]['issue']
        self.assertEqual(first['cases'][0]['disposition'], 'created')
        self.assertEqual(first['cases'][0]['issue_id'], api.issues[number]['id'])
        self.assertEqual(first['cases'][0]['reminder'], 'accepted')
        self.assertTrue(any('page=2' in read for read in api.reads))
        self.assertEqual(len(send), 1)
        self.assertIn(f'{ISSUES}/{number}', send[0]['body'])
        writes = api.writes[:]
        # Bot-owned evidence in its own comment survives arbitrary body edits.
        api.issues[number]['body'] = 'Human-edited case body'
        self.assertEqual(run(api, payload, self.public, notify)['cases'][0]['disposition'], 'reused')
        another_audit = dict(payload, audit='f' * 32)
        repeat = run(api, another_audit, self.public, notify)['cases'][0]
        self.assertEqual((repeat['disposition'], repeat['issue_id']), ('reused', first['cases'][0]['issue_id']))
        self.assertEqual(api.writes, writes)
        api.add_comment(number, 'Keep the existing pin. Human decision remains on the issue.')
        api.issues[number]['state'] = 'closed'
        self.assertEqual(run(api, payload, self.public, notify)['cases'][0]['disposition'], 'closed_identical')
        changed = self.package([(self.fresh, 'pin_conflict')])
        self.assertEqual(run(api, changed, self.public, notify)['cases'][0]['disposition'], 'changed_closed_for_review')
        self.assertEqual(run(api, changed, self.public, notify)['cases'][0]['disposition'], 'closed_identical')
        self.assertEqual(api.issues[number]['state'], 'closed')
        self.assertEqual(api.issues[number]['body'], 'Human-edited case body')
        self.assertEqual(len(send), 1)

    def test_empty_repo_creates_named_case_and_routes_charles_separately(self):
        payload = self.package([(self.fresh, 'ambiguous'), (CHARLES, 'trading_conflict')])
        api = MemoryIssues('a' * 40)
        receipt = run(api, payload, self.public, lambda _: self.fail('No owner reminder due'))
        result = {case['venue_id']: case for case in receipt['cases']}
        self.assertEqual(result[self.fresh]['disposition'], 'created')
        self.assertEqual(result[CHARLES]['disposition'], 'separate_trading_review')
        self.assertEqual(result[CHARLES]['review_by'], '2026-12-10')
        self.assertEqual(len(api.issues), 1)
        self.assertEqual(len(api.writes), 2)
        again = {case['venue_id']: case for case in run(api, payload, self.public)['cases']}
        self.assertEqual(again[self.fresh]['disposition'], 'reused')
        self.assertEqual(len(api.writes), 2)

    def test_case_with_conflicting_immutable_record_is_held(self):
        payload = self.package([(self.fresh, 'ambiguous')])
        api = MemoryIssues('a' * 40)
        result = run(api, payload, self.public)['cases'][0]
        number = result['issue']
        api.issues[number]['id'] += 1
        writes = api.writes[:]
        held = run(api, payload, self.public)['cases'][0]
        self.assertEqual((held['disposition'], held['issues']), ('case_identity_conflict', [number]))
        self.assertEqual(api.writes, writes)

    def test_changed_evidence_keeps_open_owner_decision(self):
        api = MemoryIssues('a' * 40)
        first = run(api, self.package([(self.fresh, 'ambiguous')]), self.public)['cases'][0]
        issue = api.issues[first['issue']]
        issue['body'] = 'Edited by the owner'
        reply = api.add_comment(first['issue'], 'Keep the existing pin.')
        later = run(api, self.package([(self.fresh, 'identity_conflict')]), self.public,
                    lambda _: self.fail('An existing owner reply must prevent another reminder'))['cases'][0]
        self.assertEqual((later['disposition'], later['issue_id']), ('changed', first['issue_id']))
        self.assertEqual(issue['body'], 'Edited by the owner')
        self.assertEqual(reply['body'], 'Keep the existing pin.')
        self.assertEqual(issue['state'], 'open')

    def test_acceptance_replays_empty_repository_with_verified_comparison(self):
        from tests.accept_bass_maps_cases import live_comparison, replay

        current, observations, status = build_projection(self.public, ids=[(self.fresh, 'identity_conflict')])
        cases = project(current, observations, status, self.public)
        source, head = current['source_commit'], 'd' * 40
        public = (dict(self.public[0], source_commit=head), *self.public[1:])
        calls = []

        def github_get(url):
            calls.append(url)
            return {'status': 'ahead', 'merge_base_commit': {'sha': source}}

        evidence = replay(current, status, cases, public, live_comparison(head, lookup=github_get))
        self.assertEqual(calls, [f'https://api.github.com/repos/{REPO}/compare/{source}...{head}'] * 3)
        self.assertEqual(evidence['mock_issues_created'], 1)
        self.assertEqual(evidence['mock_mail_once'], 1)
        self.assertNotEqual(evidence['mock_new_audit_id'], current['audit_id'])
        false_history = lambda _: {'status': 'diverged', 'merge_base_commit': {'sha': 'c' * 40}}
        with self.assertRaisesRegex(ValueError, 'audit_source_is_not_on_main'):
            replay(current, status, cases, public, live_comparison(head, lookup=false_history))

    def test_reconcile_lost_issue_write_and_uncertain_mail(self):
        payload = self.package([(self.fresh, 'identity_conflict')])
        api = MemoryIssues('a' * 40)
        api.drop = True
        self.assertEqual(run(api, payload, self.public)['state'], 'partial')
        recovered = run(api, payload, self.public, lambda _: 'uncertain')['cases'][0]
        self.assertEqual((recovered['disposition'], recovered['reminder']), ('recovered', 'delivery_held'))
        repeated = run(api, payload, self.public, lambda _: self.fail('Duplicate email'))['cases'][0]
        self.assertEqual(repeated['reminder'], 'delivery_held')
        self.assertEqual(len(api.issues), 1)

    def test_untrusted_dispatch_and_venue_binding(self):
        payload = self.package([(self.fresh, 'ambiguous')])
        env = dict(GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_REPOSITORY=REPO, GITHUB_REF='refs/heads/main',
                   GITHUB_RUN_ATTEMPT='1', GITHUB_ACTOR_ID=str(APP_ACTOR))
        event = dict(sender=ACTOR, repository=dict(full_name=REPO, default_branch='main', owner=OWNER), ref='main',
                     inputs={'audit_cases': encode(payload), 'correlation': '1' * 32})
        self.assertEqual(event_payload(env, event, NOW)[0], payload)
        with self.assertRaisesRegex(ValueError, 'untrusted'):
            event_payload(env, dict(event, sender=OWNER), NOW)
        with self.assertRaisesRegex(ValueError, 'untrusted'):
            event_payload(dict(env, GITHUB_RUN_ATTEMPT='2'), event, NOW)
        with self.assertRaisesRegex(ValueError, 'stale'):
            event_payload(env, event, NOW + timedelta(days=3))
        spoofed = copy.deepcopy(payload)
        spoofed['cases'][0][1] = '1' * 64
        with self.assertRaisesRegex(ValueError, 'binding'):
            Intake(MemoryIssues('a' * 40), validate_payload(spoofed), self.public)
        self.assertFalse(payload['cases'][0][3] & TRADING)

    def test_lost_dispatch_and_partial_receipt_retries_with_run_ids(self):
        payload = self.package([(self.fresh, 'ambiguous')])
        record = dict(payload=payload, attempts=[], state='pending')
        saves = []

        class Remote:
            def dispatch(self, data, correlation):
                if len(record['attempts']) == 1:
                    raise OSError('The response was lost')
                return 200

            def find(self, correlation, started):
                return self.result(199, correlation)

            def run(self, number):
                return self.result(number, record['attempts'][-1]['correlation'])

            def result(self, number, correlation):
                return dict(id=number, path=f'.github/workflows/{WORKFLOW}', head_branch='main', event='workflow_dispatch',
                            run_attempt=1, display_title=RUN_NAME + correlation, repository={'full_name': REPO},
                            actor=ACTOR, status='completed', conclusion='success' if number == 200 else 'failure')

            def artifact(self, number):
                identifier, kind = case_key(payload['cases'][0])
                rows = [dict(venue_id=identifier, kind=kind, evidence=payload['cases'][0][2], issue=120, issue_id=3120,
                             disposition='reused' if number == 200 else 'failed')]
                return dict(v=RECEIPT_VERSION, run_id=number, correlation=record['attempts'][-1]['correlation'],
                            audit=payload['audit'], browser=payload['browser'], part=1, payload_sha256=digest(payload),
                            state='complete' if number == 200 else 'partial', cases=rows)

        remote = Remote()
        saved = lambda: saves.append(copy.deepcopy(record))
        with self.assertRaises(OSError):
            reconcile(record, remote, NOW, saved, current=True)
        self.assertEqual(len(saves), 1)
        reconcile(record, remote, NOW + timedelta(minutes=15), saved, current=True)
        self.assertEqual(record['attempts'][0]['receipt']['run_id'], 199)
        self.assertEqual(record['attempts'][1]['run_id'], 200)
        reconcile(record, remote, NOW + timedelta(minutes=30), saved, current=True)
        self.assertEqual(record['state'], 'complete')
        receipt = record['attempts'][1]['receipt']
        self.assertEqual(receipt['cases'][0]['issue'], 120)
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            verify_receipt(dict(receipt, cases=[]), payload, 200, record['attempts'][1]['correlation'])
        with self.assertRaisesRegex(ValueError, 'wrong_per_venue'):
            verify_receipt(dict(receipt, cases=[dict(receipt['cases'][0], issue=None)]),
                           payload, 200, record['attempts'][1]['correlation'])
        with self.assertRaisesRegex(ValueError, 'wrong_per_venue'):
            verify_receipt(dict(receipt, cases=[dict(receipt['cases'][0], issue_id=None)]),
                           payload, 200, record['attempts'][1]['correlation'])

    def test_only_fixed_dispatch_and_no_credential_on_artifact_redirect(self):
        payload = self.package([(self.fresh, 'ambiguous')])
        archive = BytesIO()
        with ZipFile(archive, 'w') as package:
            package.writestr(RECEIPT, '{"mock":true}')
        zip_data = archive.getvalue()
        signed = 'https://productionresultssa0.blob.core.windows.net/container/archive?signature=mock'
        calls = []

        class Response(BytesIO):
            status = 200

            def __init__(self, url, value):
                self.url = url
                super().__init__(value if isinstance(value, bytes) else encode(value).encode())

            def geturl(self):
                return self.url

        def open_exact(request, timeout):
            url = request.full_url
            calls.append((url, request.get_method(), request.get_header('Authorization')))
            if url.endswith('/dispatches'):
                self.assertEqual(json.loads(request.data), {'ref': 'main', 'inputs': {
                    'audit_cases': encode(payload), 'correlation': '1' * 32}})
                return Response(url, {'workflow_run_id': 199, 'run_url': f'{API}/actions/runs/199',
                                      'html_url': f'https://github.com/{REPO}/actions/runs/199'})
            if url.endswith('/zip'):
                raise HTTPError(url, 302, 'Found', {'Location': signed}, None)
            if url == signed:
                return Response(url, zip_data)
            return Response(url, {'total_count': 1, 'artifacts': [{
                'id': 99, 'name': 'bass-maps-receipt', 'expired': False,
                'size_in_bytes': len(zip_data), 'digest': 'sha256:' + sha256(zip_data)}]})

        actions = Actions('mock-app-token', opener=open_exact)
        self.assertEqual(actions.dispatch(payload, '1' * 32), 199)
        self.assertEqual(calls[0], (API + DISPATCH + '/dispatches', 'POST', 'Bearer mock-app-token'))
        with self.assertRaisesRegex(ValueError, 'destination'):
            actions.request(API + '/actions/workflows/other.yml/dispatches', {})
        self.assertEqual(actions.artifact(199), {'mock': True})
        self.assertEqual(calls[-1], (signed, 'GET', None))

    def test_receipt_from_previous_protocol_does_not_suppress_current_audit(self):
        current, observations, status = build_projection(self.public, ids=[(self.fresh, 'ambiguous')])
        cases = project(current, observations, status, self.public)
        payload = next(payloads(current, status, cases))
        previous = dict(payload, v=payload['v'] - 1)
        dispatched = []

        class Remote:
            def dispatch(self, data, correlation):
                dispatched.append(data)
                return 200

        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            old_path = state / f'receipt-{digest(previous)}.json'
            old_path.write_text(encode(dict(payload=previous, state='complete', attempts=[])), encoding='utf-8')
            result = consume(state, state, Remote, now=NOW, lookup=lambda *_args, **_kwargs: (current, status, cases))
            self.assertEqual(dispatched, [payload])
            self.assertEqual(result['receipts'][0]['run_id'], 200)
            self.assertTrue(old_path.exists())

    def test_install_and_reproducible_check_without_access_to_key(self):
        with tempfile.TemporaryDirectory() as temporary:
            temp = Path(temporary)
            home, repo, audit = temp / 'hermes', temp / 'repo', temp / 'audit' / 'state'
            audit.mkdir(parents=True)
            home.mkdir()
            repo.mkdir()
            (audit.parent / 'bass-google-audit-install.json').write_text(
                '{"schema_version":1,"mode":"bass-google-browser-audit"}')
            args = (repo, temp / 'git.exe', 'a' * 40, Path(sys.executable), audit, temp / 'consumer', home, '12345',
                    temp / 'unread-existing-key.pem', None)
            with patch('install_hermes_bass_maps_cases.committed_files', return_value={'source.py': b'# pinned'}):
                staged = install(*args, 'unbound')
                self.assertEqual(staged, install(*args, 'unbound', check=True))
                bound = install(*args, '123456abcdef')
                self.assertEqual(bound, install(*args, '123456abcdef', check=True))
                self.assertNotEqual(staged['launcher_sha256'], bound['launcher_sha256'])
                (temp / 'consumer' / f'app-{"a" * 40}' / 'source.py').write_bytes(b'# tampered')
                with self.assertRaisesRegex(ValueError, 'differs'):
                    install(*args, '123456abcdef', check=True)
