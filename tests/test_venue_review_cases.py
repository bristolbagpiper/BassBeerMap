import copy
import io
import json
import tempfile
import unittest
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

from approve_location import handle_case_response
from directory_release import read_json, sorted_observations, venue_key, write_json, write_release
from location_review import notification_items
from homepage_health import MARKER
from notify_location_review import (GitHubIssueStateStore, decode_state, issue_body, item_fingerprint,
                                    notify, notify_live_review)
from pdf_upload_outcome import finalize, format_outcome
from request_pages_release import DIRECTORY_PATHS, PagesReleaseError, readback_at
from venue_inbox import claims
from venue_review_cases import (BOT, VenueIssues, acknowledge, bind_response, case_marker,
                                case_token, load_cases, sync_cases, verified_cases)


ROOT = Path(__file__).resolve().parents[1]
REVISION = '6b72289e1a56597d4be1fa25967c2ba982ecfa7d'
REPO = 'bristolbagpiper/BassBeerMap'
OWNER = {'login': 'bristolbagpiper', 'type': 'User', 'id': 77}
OTHER = {'login': 'stranger', 'type': 'User', 'id': 78}
THREE_CROWNS = ('coordinate', 'v-496bfe9a-990f-5c92-acfd-6083e7c05044')
CARDIGAN = ('coordinate', 'v-53d704e0-339c-5b14-b516-596b0a126f50')
TIGER = ('pdf-postcode', 'v-de948283-fe31-5f55-b16a-547c37e592ce')
NUMBERS = {THREE_CROWNS: 27, CARDIGAN: 28, TIGER: 29}
BEACON = b'<script defer src="https://static.cloudflareinsights.com/beacon.min.js"></script>'
SMTP = dict(SMTP_HOST='smtp.example.test', SMTP_USERNAME='owner', SMTP_PASSWORD='dummy',
            ALERT_TO='owner@example.test')


class Transports:
    def __init__(self, root):
        self.root = root
        self.issues = {}
        self.comments = {}
        self.writes = []
        self.public_reads = []
        self.bad_asset = ''
        self.unavailable = ''
        self.home_insertion = b''

    def issue(self, number, body, user=OWNER, **changes):
        self.issues[number] = dict(number=number, title=f'Original title #{number}', body=body,
                                   user=user, state='open', **changes)

    def open(self, request, timeout):
        address = request.full_url if hasattr(request, 'full_url') else request
        parsed = urlsplit(address)
        if parsed.hostname == 'bassbeermap.com':
            name = parsed.path.lstrip('/') or 'index.html'
            self.public_reads.append(name)
            if self.unavailable == name:
                raise HTTPError(address, 503, 'Unavailable', None, None)
            body = b'wrong bytes' if name == self.bad_asset else (self.root / name).read_bytes()
            if name == 'index.html' and self.home_insertion:
                assert b'</body>' in body
                body = body.replace(b'</body>', self.home_insertion + b'</body>', 1)
            return io.BytesIO(body)
        assert parsed.hostname == 'api.github.com'
        path = parsed.path.removeprefix(f'/repos/{REPO}/issues')
        method = request.get_method()
        segments = path.strip('/').split('/') if path else []
        payload = json.loads(request.data) if request.data else {}
        if method != 'GET':
            self.writes.append((method, path, payload))
        if not segments:
            if method == 'POST':
                number = max(self.issues, default=0) + 1
                self.issue(number, payload['body'], BOT)
                self.issues[number]['title'] = payload['title']
                result = self.issues[number]
            else:
                result = list(self.issues.values())
        elif segments[0] == 'comments':
            result = self.comments[int(segments[1])]
        elif len(segments) == 2:
            number = int(segments[0])
            if method == 'POST':
                result = dict(payload, user=BOT, issue=number)
                self.comments[max(self.comments, default=500) + 1] = result
            else:
                result = [value for value in self.comments.values() if value['issue'] == number]
        else:
            result = self.issues[int(segments[0])]
            if method == 'PATCH':
                result.update(payload)
        return io.BytesIO(json.dumps(result).encode())


class VenueCaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        fixture = read_json(ROOT / 'tests/fixtures/venue-review-cases.json')
        self.assertEqual(fixture['revision'], REVISION)
        registry = {key: fixture[key] for key in ('venues', 'pdf_postcode_holds')}
        # Keep date-sensitive checks stable while retaining the recorded evidence.
        pin = registry['venues'][TIGER[1]]['verified_pin']
        for evidence in pin['evidence']:
            evidence['checked_at'] = date.today().isoformat()
        pin['premises_review']['checked_at'] = date.today().isoformat()
        rows = [dict(entry['listing'], venue_id=identifier) for identifier, entry in registry['venues'].items()]
        write_json(self.root / 'trading-notices.json', {'schema_version': 1, 'manual_hides': [], 'notices': []})
        write_json(self.root / 'venue-coordinate-overrides.json', {'venues': {}})
        write_release(self.root, rows, registry, {}, fixture['postcodes'])
        (self.root / 'latest-bass-directory.pdf').write_bytes(b'%PDF-1.7 mock source')
        (self.root / 'index.html').write_bytes((ROOT / 'index.html').read_bytes())
        self.services = Transports(self.root)
        self.api = VenueIssues(REPO, 'mock-token', OWNER['login'], OWNER['id'], self.services.open)
        self.store = GitHubIssueStateStore(REPO, 'mock-token', opener=self.services.open)
        self.report, self.cases = load_cases(self.root)
        self.smtp = MagicMock()
        self.smtp.return_value.__enter__.return_value.send_message.return_value = {}
        for identity, number in NUMBERS.items():
            marker = case_marker(self.cases[identity])
            self.services.issue(number, f'Original owner evidence for #{number}\n\n{marker}')
        self.services.issue(98, case_marker(self.cases[THREE_CROWNS]), OTHER)
        self.services.issue(97, case_marker(self.cases[THREE_CROWNS]), OWNER, pull_request={})
        self.services.issue(96, '<!-- bass-trading-notice:some-unrelated-case -->')
        self.services.issue(95, case_marker(self.cases[THREE_CROWNS]) + '\nClosed prior evidence')
        self.services.issues[95]['state'] = 'closed'
        ordinary = notification_items(self.report)
        key = self.cases[THREE_CROWNS]['item_key']
        self.services.issue(5, issue_body('Legacy ledger', {'items': {key: ordinary[key]}}))
        self.services.issues[5]['state'] = 'closed'

    def sync(self, cases=None, revision=REVISION):
        return sync_cases(self.api, self.cases if cases is None else cases, revision)

    def event(self, identity, text, *, command='/review-venue', number=None, owner=OWNER, token=None):
        number = number or NUMBERS[identity]
        token = token or case_token(self.cases[identity], REVISION)
        comment_id = max(self.services.comments, default=500) + 1
        comment = dict(id=comment_id, user=owner, issue=number, body=f'{command} {token} {text}',
                       html_url=f'{self.api.url(number)}#issuecomment-{comment_id}',
                       created_at='2026-12-03T20:00:00Z', updated_at='2026-12-03T20:00:00Z')
        self.services.comments[comment_id] = copy.deepcopy(comment)
        return dict(action='created', repository={'full_name': REPO},
                    issue=copy.deepcopy(self.services.issues[number]), comment=comment)

    def messages(self):
        send = self.smtp.return_value.__enter__.return_value.send_message
        return [call.args[0].get_content() for call in send.call_args_list]

    def notify_live(self, *, homepage_resolution='none'):
        with self.mock_git_snapshot():
            return notify_live_review(REVISION, self.report, self.store, self.api,
                                      opener=self.services.open, smtp_factory=self.smtp,
                                      environ=dict(SMTP, GITHUB_RUN_ID='12345'),
                                      homepage_resolution=homepage_resolution)

    def homepage_issue(self):
        issues = [issue for issue in self.services.issues.values() if issue['body'].startswith(MARKER)]
        self.assertEqual(len(issues), 1)
        return issues[0]

    def git_bytes(self, revision, name):
        self.assertEqual(revision, REVISION)
        return (self.root / name).read_bytes()

    @contextmanager
    def mock_git_snapshot(self):
        # PDF readback captures the import at module load. Case validation
        # imports the reader locally, so both lookups need the fixture bytes.
        with (
            patch('pdf_upload_outcome._git_bytes', side_effect=self.git_bytes),
            patch('request_pages_release._git_bytes', side_effect=self.git_bytes),
        ):
            yield

    def test_normal_event_adopts_three_real_venue_ids_and_replays_quietly(self):
        self.assertEqual(set(self.cases), set(NUMBERS))
        before = copy.deepcopy(self.services.issues)
        with self.mock_git_snapshot():
            report, cases = verified_cases(REVISION, opener=self.services.open)
        self.assertEqual(self.services.public_reads, list(DIRECTORY_PATHS))
        routes = self.sync(cases)
        self.assertEqual(routes, {case['item_key']: self.api.url(NUMBERS[key]) for key, case in cases.items()})
        self.assertEqual([(method, path) for method, path, _ in self.services.writes],
                         [('PATCH', '/27'), ('PATCH', '/28'), ('PATCH', '/29')])
        for number in NUMBERS.values():
            self.assertIn(f'Original owner evidence for #{number}', self.services.issues[number]['body'])
            self.assertEqual(self.services.issues[number]['title'], before[number]['title'])
        for number in (95, 96, 97, 98):
            self.assertEqual(self.services.issues[number], before[number])
        self.assertIn('WV13 1RT', self.services.issues[27]['body'])
        self.assertIn('business/863929', self.services.issues[28]['body'])
        self.assertIn('DE1 2DG', self.services.issues[29]['body'])
        self.assertIn('DE1 2DQ', self.services.issues[29]['body'])
        report['case_urls'] = routes
        self.assertTrue(notify(report, state_store=self.store, environ=SMTP, smtp_factory=self.smtp))
        self.assertEqual(len(self.messages()), 2)
        for number in (28, 29):
            self.assertEqual(sum(self.api.url(number) in text for text in self.messages()), 1)
        self.assertTrue(all(self.api.url(27) not in text and self.api.url(5) not in text for text in self.messages()))
        ledger = self.services.issues[5]
        self.assertEqual('closed', ledger['state'])
        self.assertIn(self.api.url(27), ledger['body'])
        self.assertEqual(decode_state(ledger['body'])['items'][cases[THREE_CROWNS]['item_key']],
                         item_fingerprint(notification_items(report)[cases[THREE_CROWNS]['item_key']]))
        writes = list(self.services.writes)
        self.assertEqual(self.sync(cases, 'a' * 40), routes)
        self.assertFalse(notify(report, state_store=self.store, environ=SMTP, smtp_factory=self.smtp))
        self.assertEqual(self.services.writes, writes)
        self.assertEqual(len(self.messages()), 2)

    def test_owner_location_and_held_postcode_follow_the_correct_cases(self):
        self.sync()
        camra = self.cases[THREE_CROWNS]['record']['research']['proposals'][0]
        event = self.event(THREE_CROWNS, camra['url'], command='/verify-location')
        with tempfile.TemporaryDirectory() as directory, patch('approve_location.fetch_text'), \
                patch('approve_location.parse_camra', return_value=camra):
            stage = Path(directory) / 'release'
            self.assertEqual(handle_case_response(self.root, stage, event, self.api, self.cases), ('staged', ''))
            entry = read_json(stage / 'venue-registry.json')['venues'][THREE_CROWNS[1]]
            self.assertEqual(entry['verified_pin']['lat'], camra['lat'])
            self.assertEqual(entry['location_approvals'][-1]['review_url'], event['comment']['html_url'])
            self.assertTrue(read_json(stage / 'location-review.json')['records'][THREE_CROWNS[1]]['active'])
            postcode_event = self.event(TIGER, 'postcode source-correction https://example.test/tiger Lockup Yard, Derby DE1 2DQ')
            state, message = handle_case_response(self.root, Path(directory) / 'untouched', postcode_event, self.api, self.cases)
            self.assertEqual(state, 'recorded')
            self.assertIn('bristolbagpiper owns the request', message)
            self.assertIn('DE1 2TQ', message)
            self.assertFalse((Path(directory) / 'untouched').exists())
            acknowledge(self.api, 29, postcode_event['comment']['id'], message)
            acknowledge(self.api, 29, postcode_event['comment']['id'], message)
            self.assertEqual(len([write for write in self.services.writes if write[0] == 'POST']), 1)
            incoming = self.event(TIGER, 'postcode incoming https://example.test/tiger Lockup Yard, Derby DE1 2DG')
            _, apply = handle_case_response(self.root, stage, incoming, self.api, self.cases)
            self.assertIn(TIGER[1], apply)
            self.assertIn('tiger|derby: central|de1 2dg', apply)
            _, hold = handle_case_response(self.root, stage, self.event(CARDIGAN, 'hold Cannot verify the clubhouse entrance'), self.api, self.cases)
            self.assertIn('pin stays in place', hold)
        self.assertTrue(all(self.services.issues[number]['state'] == 'open' for number in NUMBERS.values()))

    def test_drift_wrong_issue_edited_unauthorized_and_invalid_commands_fail(self):
        self.sync()
        text = 'hold Need a full address'
        legitimate = self.event(THREE_CROWNS, text)
        wrong_user = self.event(THREE_CROWNS, text, owner=OTHER)
        forged_author = self.event(THREE_CROWNS, text, owner=dict(OWNER, id=OTHER['id']))
        foreign_issue = self.event(THREE_CROWNS, text, number=98)
        pull_request = self.event(THREE_CROWNS, text, number=97)
        ledger = self.event(THREE_CROWNS, text, number=5)
        wrong_ticket = self.event(THREE_CROWNS, text, number=28)
        edited = self.event(THREE_CROWNS, text)
        self.services.comments[edited['comment']['id']]['updated_at'] = '2026-12-03T20:01:00Z'
        for event in (wrong_user, forged_author, foreign_issue, pull_request, ledger, wrong_ticket, edited):
            with self.subTest(comment=event['comment']['id']), self.assertRaises(ValueError):
                bind_response(self.api, event, self.cases)
        drift = copy.deepcopy(self.cases)
        drift[THREE_CROWNS]['digest'] = 'a' * 64
        with self.assertRaisesRegex(ValueError, 'evidence changed'):
            bind_response(self.api, legitimate, drift)
        self.sync(drift, 'b' * 40)
        with self.assertRaisesRegex(ValueError, 'evidence changed'):
            bind_response(self.api, legitimate, drift)
        for command, identity, suffix in [
            ('/verify-location', TIGER, 'https://camra.org.uk/pubs/143461'),
            ('/review-venue', TIGER, 'postcode incoming https://example.test/tiger Lockup Yard, Derby DE1 2DQ'),
            ('/review-venue', TIGER, 'postcode source-correction https://example.test/tiger DE1 2DQ'),
            ('/review-venue', TIGER, 'postcode incoming http://example.test/tiger Lockup Yard, Derby DE1 2DG'),
            ('/verify-location', CARDIGAN, THREE_CROWNS[1] + ' https://camra.org.uk/pubs/119695'),
        ]:
            invalid = self.event(identity, suffix, command=command)
            with self.assertRaises(ValueError):
                handle_case_response(self.root, self.root / 'unused', invalid, self.api, drift)

    def test_posted_pdf_report_links_both_existing_and_new_cases(self):
        routes = self.sync()
        report = dict(self.report, case_urls=routes)
        ordinary = notification_items(report)
        routed = {key: dict(ordinary[key], case_url=url) for key, url in routes.items()}
        outcome = {'status': 'published', 'publication': {'edition': 'December 2026', 'commit': REVISION},
                   'event_id': 'push:123', 'pdf_revision': REVISION, 'kind': 'push',
                   'pages': {'commit': REVISION}, 'run_id': '123'}
        key = self.cases[THREE_CROWNS]['item_key']
        _, text = format_outcome(outcome, {k: v for k, v in routed.items() if k != key}, {key: routed[key]})
        self.assertTrue(all(self.api.url(number) in text for number in NUMBERS.values()))
        self.assertNotIn(self.api.url(5), text)
        self.services.home_insertion = BEACON
        run = SimpleNamespace(data={}, env=dict(SMTP, GITHUB_REPOSITORY=REPO, GITHUB_RUN_ID='123'),
                              outcome=lambda *, opener: dict(outcome, readback=readback_at(REVISION, opener=opener)))
        with self.mock_git_snapshot():
            for _ in range(2):
                self.assertEqual(finalize(run, self.store, opener=self.services.open,
                                          smtp_factory=self.smtp, case_api=self.api)['status'], 'published')
        publication, alert = self.messages()
        self.assertTrue(all(self.api.url(number) in publication for number in NUMBERS.values()))
        self.assertIn('The homepage failed its separate health check', publication)
        self.assertIn(self.api.url(self.homepage_issue()['number']), alert)

    def duplicate_fixture(self, guest_sighting='2026 Q4'):
        fixture = read_json(ROOT / 'tests/fixtures/venue-review-cases.json')
        registry = read_json(self.root / 'venue-registry.json')
        venue = THREE_CROWNS[1]
        retained = registry['venues'][venue]['listing']
        withheld = dict(retained, pub_name='Unpublished Arms')

        def observations(row):
            return sorted_observations([dict(row, pg='Guest', last=guest_sighting),
                                        dict(row, pg='Perm', last='2026 Q2')])

        registry['pdf_duplicates'] = {
            venue_key(retained): dict(disposition='retained', venue_id=venue, observations=observations(retained)),
            venue_key(withheld): dict(disposition='withheld', observations=observations(withheld)),
        }
        rows = [dict(entry['listing'], venue_id=identifier) for identifier, entry in registry['venues'].items()]
        write_release(self.root, rows, registry, {}, fixture['postcodes'])
        self.report, self.cases = load_cases(self.root)
        identity = ('pdf-duplicate', venue)
        self.assertEqual(self.cases.keys(), NUMBERS.keys() | {identity})
        return identity

    def test_previously_emailed_duplicate_gets_a_trusted_case_without_resend(self):
        self.sync()
        identity = self.duplicate_fixture()
        case = self.cases[identity]
        key = case['item_key']
        receipts = {item_key: item_key if item_key.startswith('pdf-') else item
                    for item_key, item in notification_items(self.report).items()}
        self.services.issues[5]['body'] = issue_body('Legacy ledger', {'items': receipts})
        self.services.issue(99, case_marker(case), OTHER)
        before = copy.deepcopy(self.services.issues)
        self.services.writes.clear()

        self.assertFalse(self.notify_live())
        number = 100
        issue = self.services.issues[number]
        self.assertEqual([(method, path) for method, path, _ in self.services.writes],
                         [('POST', ''), ('PATCH', '/5')])
        self.assertTrue(all(self.services.issues[n] == prior for n, prior in before.items() if n != 5))
        self.assertIn(self.api.url(number), self.services.issues[5]['body'])
        for fragment in ('Bass availability', 'last sighting', '2026 Q2', '2026 Q4',
                         'Published point', 'publish_observation', 'allow_reindex'):
            self.assertIn(fragment, issue['body'])
        self.assertNotIn('/verify-location', issue['body'])
        self.assertNotIn('/review-venue', issue['body'])
        self.assertFalse(claims(issue, []))
        event = self.event(identity, 'hold test', number=number)
        with self.assertRaisesRegex(ValueError, 'checked input instructions'):
            bind_response(self.api, event, self.cases)
        writes = list(self.services.writes)
        self.assertFalse(self.notify_live())
        self.smtp.assert_not_called()
        self.assertEqual(self.services.writes, writes)
        issue['state'] = 'closed'
        self.assertEqual(self.sync()[key], self.api.url(number))
        self.duplicate_fixture(guest_sighting='2027 Q1')
        newer = self.cases[identity]
        self.assertNotEqual(newer['item_key'], key)
        self.assertEqual(self.sync({identity: newer})[newer['item_key']], self.api.url(number + 1))
        self.assertIn('2027 Q1', self.services.issues[number + 1]['body'])
        self.assertEqual(issue['state'], 'closed')

    def test_duplicate_links_in_ordinary_and_upload_smtp_messages(self):
        identity = self.duplicate_fixture()
        self.report['case_urls'] = self.sync()
        url = self.report['case_urls'][self.cases[identity]['item_key']]
        self.assertTrue(notify(self.report, state_path=self.root / 'receipts.json',
                               environ=SMTP, smtp_factory=self.smtp))
        routed, = [body for body in self.messages() if url in body]
        self.assertIn('Owner case: ' + url, routed)
        withheld, = [body for body in self.messages() if 'Unpublished Arms' in body]
        self.assertIn('keep this venue off the map', withheld)
        self.assertNotIn('Owner case:', withheld)

        outcome = {'status': 'published', 'publication': {'edition': 'January fixture', 'commit': REVISION},
                   'event_id': 'push:124', 'pdf_revision': REVISION, 'kind': 'push'}
        run = SimpleNamespace(data={}, env=dict(SMTP, GITHUB_REPOSITORY=REPO, GITHUB_RUN_ID='124'),
                              outcome=lambda *, opener: dict(outcome, readback=readback_at(REVISION, opener=opener)))
        with self.mock_git_snapshot():
            finalize(run, self.store, opener=self.services.open, smtp_factory=self.smtp, case_api=self.api)
        publication = self.messages()[-1]
        self.assertIn('Held for review', publication)
        self.assertIn('Owner case: ' + url, publication)
        self.assertIn('Dedicated venue cases:', publication)
        self.assertIn('Three Crowns: ' + url, publication)

    def test_unverified_revision_fails_before_github_writes(self):
        self.services.bad_asset = 'directory-release.json'
        with self.mock_git_snapshot():
            with self.assertRaisesRegex(ValueError, 'current verified Pages release'):
                verified_cases(REVISION, opener=self.services.open)
        self.assertEqual(self.services.public_reads, list(DIRECTORY_PATHS))
        self.assertEqual(self.services.writes, [])

    def test_beacon_sends_changed_venue_links_and_a_separate_deduped_homepage_alert(self):
        self.services.home_insertion = BEACON
        self.assertTrue(self.notify_live())
        regular, postcode, alert = self.messages()
        self.assertIn(self.api.url(28), regular)
        self.assertIn(self.api.url(29), postcode)
        self.assertTrue(all(self.api.url(27) not in body for body in self.messages()))
        self.assertTrue(all('The homepage failed its separate health check' in body for body in (regular, postcode)))
        ticket = self.homepage_issue()
        self.assertIn('differs from the exact committed index.html bytes', alert)
        self.assertIn(self.api.url(ticket['number']), alert)
        self.assertIn(REVISION, alert)
        self.assertIn('/actions/runs/12345', alert)
        self.assertIn('Visitors may have trouble', alert)
        self.assertEqual(self.services.issues[5]['state'], 'closed')
        self.assertNotIn(MARKER, self.services.issues[5]['body'])
        writes = list(self.services.writes)
        self.assertFalse(self.notify_live())
        self.assertEqual(self.services.writes, writes)
        self.assertEqual(len(self.messages()), 3)

    def test_bad_data_blocks_venue_mail_and_case_sync_with_perfect_or_unavailable_home(self):
        self.services.bad_asset = 'latest-bass-directory.pdf'
        with self.assertRaisesRegex(PagesReleaseError, 'latest-bass-directory.pdf differs'):
            self.notify_live()
        self.assertEqual(self.services.writes, [])
        self.assertEqual(self.messages(), [])
        self.services.unavailable = 'index.html'
        with self.assertRaisesRegex(PagesReleaseError, 'latest-bass-directory.pdf differs'):
            self.notify_live()
        self.assertTrue(all(path not in {'/5', '/27', '/28', '/29'} for _, path, _ in self.services.writes))
        alert, = self.messages()
        self.assertIn('HTTP 503', alert)
        self.assertIn('Directory data verification also failed', alert)
        self.assertNotIn('matched the pinned release', alert)

    def test_homepage_outage_alert_can_retry_and_recover_on_the_same_ticket(self):
        self.services.unavailable = 'index.html'
        smtp = self.smtp.return_value.__enter__.return_value
        smtp.login.side_effect = [None, None, TimeoutError('login did not complete')]
        with self.assertRaises(TimeoutError):
            self.notify_live()
        self.assertEqual(len(self.messages()), 2)
        ticket = self.homepage_issue()
        self.assertEqual(ticket['state'], 'open')
        self.assertFalse(decode_state(ticket['body'])['pending'])
        smtp.login.side_effect = None
        self.assertFalse(self.notify_live())
        self.assertIn('HTTP 503', self.messages()[-1])
        self.assertIn('matched the pinned release', self.messages()[-1])
        self.services.unavailable = ''
        self.assertFalse(self.notify_live())
        self.assertEqual(ticket['state'], 'closed')
        self.assertEqual(len(self.messages()), 3)
        self.services.unavailable = 'index.html'
        self.assertFalse(self.notify_live())
        self.assertEqual(self.homepage_issue()['number'], ticket['number'])
        self.assertIn(self.api.url(ticket['number']), self.messages()[-1])
        self.assertEqual(len(self.messages()), 4)

    def test_uncertain_homepage_delivery_needs_its_own_resolution(self):
        self.services.home_insertion = BEACON
        smtp = self.smtp.return_value.__enter__.return_value
        smtp.send_message.side_effect = [{}, {}, TimeoutError('after DATA')]
        with self.assertRaisesRegex(RuntimeError, 'SMTP outcome is uncertain'):
            self.notify_live()
        ticket = self.homepage_issue()
        self.assertIn('homepage_resolution', ticket['body'])
        self.assertEqual(decode_state(ticket['body'])['pending']['homepage']['status'], 'uncertain')
        self.assertFalse(decode_state(self.services.issues[5]['body'])['pending'])
        self.assertFalse(self.notify_live())
        self.assertEqual(len(self.messages()), 3)
        smtp.send_message.side_effect = None
        self.assertFalse(self.notify_live(homepage_resolution='confirm_not_sent'))
        self.assertEqual(len(self.messages()), 4)
        self.assertFalse(decode_state(ticket['body'])['pending'])

    def test_primary_mail_failure_still_sends_the_homepage_alert(self):
        self.services.home_insertion = BEACON
        smtp = self.smtp.return_value.__enter__.return_value
        smtp.send_message.side_effect = [TimeoutError('after DATA'), {}]
        with self.assertRaisesRegex(RuntimeError, 'SMTP outcome is uncertain'):
            self.notify_live()
        self.assertIn(self.api.url(self.homepage_issue()['number']), self.messages()[-1])
        self.assertTrue(decode_state(self.services.issues[5]['body'])['pending'])

    def test_homepage_receipt_write_failure_holds_accepted_smtp_attempt(self):
        self.services.home_insertion = BEACON
        request = self.api.request

        def fail_acknowledgement(method, endpoint, payload=None):
            if method == 'PATCH' and payload['body'].startswith(MARKER) and decode_state(payload['body'])['items']:
                raise OSError('homepage receipt write failed')
            return request(method, endpoint, payload)

        with patch.object(self.api, 'request', side_effect=fail_acknowledgement):
            with self.assertRaisesRegex(OSError, 'homepage receipt write failed'):
                self.notify_live()
        ticket = self.homepage_issue()
        self.assertEqual(decode_state(ticket['body'])['pending']['homepage']['status'], 'reserved')
        self.assertFalse(self.notify_live())
        self.assertFalse(self.notify_live(homepage_resolution='confirm_sent'))
        self.assertIn('homepage', decode_state(ticket['body'])['items'])
        self.assertFalse(decode_state(ticket['body'])['pending'])
        self.assertEqual(len(self.messages()), 3)

    def test_rejected_upload_keeps_verified_index_and_records_outcome(self):
        report = dict(self.report, case_urls=self.sync())
        notify(report, state_store=self.store, environ=SMTP, smtp_factory=self.smtp)
        index = self.services.issues[5]['body'].split('<!-- bassbeermap-notification-state:', 1)[0]
        outcome = {'status': 'rejected', 'event_id': 'push:321', 'kind': 'push', 'run_id': '321',
                   'baseline_commit': REVISION, 'failure': {'phase': 'PDF extraction', 'reason': 'Invalid PDF'}}
        run = SimpleNamespace(data={}, env=SMTP, outcome=lambda **kwargs: dict(outcome))
        before = len(self.services.writes)
        with patch('pdf_upload_outcome.owner_report', return_value=dict(self.report)):
            finalize(run, self.store, opener=self.services.open, smtp_factory=self.smtp, case_api=self.api)
        self.assertTrue(all(path == '/5' for _, path, _ in self.services.writes[before:]))
        after = self.services.issues[5]['body']
        self.assertTrue(after.startswith(index))
        self.assertIn('upload:push:321:failure', decode_state(after)['items'])

    def test_recorded_pdf_rerun_retries_homepage_delivery_only(self):
        self.services.home_insertion = BEACON
        with self.mock_git_snapshot():
            outcome = {'status': 'already_live', 'event_id': 'push:123', 'kind': 'push',
                       'readback': readback_at(REVISION, opener=self.services.open)}
            run = SimpleNamespace(data={}, env=SMTP, outcome=lambda **kwargs: outcome)
            pending = self.smtp.return_value.__enter__.return_value
            pending.login.side_effect = [None, TimeoutError('homepage SMTP login failed')]
            with self.assertRaises(TimeoutError):
                finalize(run, self.store, opener=self.services.open, smtp_factory=self.smtp, case_api=self.api)
            self.assertEqual(len(self.messages()), 1)
            self.assertIn('upload:push:123:success', decode_state(self.services.issues[5]['body'])['items'])
            run.data['already_recorded'] = True
            run.outcome = lambda **kwargs: None
            pending.login.side_effect = None
            with patch('pdf_upload_outcome.git', return_value=REVISION):
                for _ in range(2):
                    self.assertIsNone(finalize(run, self.store, opener=self.services.open,
                                               smtp_factory=self.smtp, case_api=self.api))
        self.assertEqual(len(self.messages()), 2)
        self.assertIn(self.api.url(self.homepage_issue()['number']), self.messages()[-1])

    def test_mere_source_warning_does_not_get_a_case(self):
        report = copy.deepcopy(self.report)
        report['records'][CARDIGAN[1]].update(review_category='source_warning',
                                            reasons=['Verification source unavailable'])
        write_json(self.root / 'location-review.json', report)
        _, cases = load_cases(self.root)
        self.assertNotIn(CARDIGAN, cases)
        self.assertNotIn(self.cases[CARDIGAN]['item_key'], notification_items(report))
        self.assertNotIn(self.cases[CARDIGAN]['item_key'], self.sync(cases))
        self.assertFalse(any(path == '/28' for _, path, _ in self.services.writes))

    def test_new_case_can_be_created_once_and_ambiguous_owner_cases_stop(self):
        del self.services.issues[28]
        routes = self.sync()
        self.assertNotEqual(routes[self.cases[CARDIGAN]['item_key']], self.api.url(28))
        self.assertEqual(sum(write[0] == 'POST' for write in self.services.writes), 1)
        self.assertEqual(self.sync(), routes)
        self.assertEqual(sum(write[0] == 'POST' for write in self.services.writes), 1)
        self.services.issue(105, case_marker(self.cases[CARDIGAN]))
        with self.assertRaisesRegex(ValueError, 'Multiple open trusted venue tickets'):
            self.sync()


if __name__ == '__main__':
    unittest.main()
