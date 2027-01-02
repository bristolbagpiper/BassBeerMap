"""Offline production-entry rehearsals for the daily pin review."""

from contextlib import redirect_stdout
from datetime import date, timedelta
from hashlib import sha256
from http.client import IncompleteRead
from io import BytesIO, StringIO
from pathlib import Path
import json
import os
import shutil
from tempfile import TemporaryDirectory
from textwrap import dedent
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from bass_maps_assessment import visitor_approval
from bass_maps_cases import payloads, project
from bass_maps_followthrough import journal_comment, journal_states, read_journal
from bass_maps_owner import context, publisher_batch, review, update
from bass_pin_review import PinCases, compare, duplicate_leads
from bass_pin_review_run import (IMPORT, MAIN, REVIEW, DailyPinGitHub, checkpoint, empty_progress, load_progress,
                                 main, request, run, select, summarize)
from directory_release import (build_bundle, build_ledger, distance_metres, fingerprint, permanent_id,
                               read_json, read_rows, validate_release, venue_key, write_release)
from request_pages_release import DIRECTORY_PATHS, PagesReleaseError
from tests.test_bass_maps_cases import BOT, OWNER, ROOT, build_projection, public_at, run as legacy_intake
from tests.test_bass_maps_owner import OwnerApi
from venue_inbox import InboxGitHub, make_plan, rehearse
from venue_inbox_maps import present
from venue_owner_candidate import EXTRAS, RELEASE_FILES
from venue_owner_evidence import Evidence
from venue_owner_intent import REPOSITORY, receipt_key, receipts
from venue_owner_maps import MapsHold, NamedPlace
from venue_owner_workflow import Workflow


NEWHALL = 'v-b16a1c6c-a684-5d5d-b81e-87a2a0464f7a'
NEWHALL_BEFORE = {'lat': 52.7844, 'lng': -1.57129}
PANEL = NamedPlace('11382366438743407460', 'Newhall Social Club',
                   '97 High St, Newhall, Swadlincote DE11 0HT', 52.7839139, -1.5707151)
PAIR_PANEL = NamedPlace('7000000123456', 'Paper Wren Inn', '17 Aster Lane, West Lark BS9 9ZZ', 51.49, -2.60)
DAY = date(2026, 12, 14)


class DailyPinReadTests(unittest.TestCase):
    head = 'a' * 40
    ref = dict(object=dict(sha=head))
    issues = '/issues?state=all&per_page=100&page='
    comments = '/issues/comments?per_page=100&page=1'
    head_path = '/git/ref/heads/main'

    @staticmethod
    def issue(number):
        return dict(number=number, id=1000 + number, user=BOT, body='Fictional case', labels=[],
                    comments=0, state='closed' if number % 2 else 'open',
                    html_url=f'https://github.com/{REPOSITORY}/issues/{number}')

    @staticmethod
    def http(status, headers=None):
        return HTTPError('https://example.invalid/fictional', status, 'fictional response', headers, None)

    def opener(self, routes):
        requests = []
        prefix = f'/repos/{REPOSITORY}'

        def open_request(request, timeout):
            url = urlsplit(request.full_url)
            self.assertEqual((url.netloc, timeout), ('api.github.com', 25))
            self.assertEqual(request.get_header('X-github-api-version'), '2026-03-10')
            route = url.path.removeprefix(prefix) + ('?' + url.query if url.query else '')
            requests.append((request.get_method(), route))
            method, path, item = next(routes)
            self.assertEqual(requests[-1], (method, path))
            if isinstance(item, Exception):
                raise item
            return item if isinstance(item, BytesIO) else BytesIO(json.dumps(item).encode())

        return open_request, requests

    def test_main_retries_the_failed_census_page_only(self):
        for issues, last in ((80, 1), (101, 2), (None, 1)):
            with self.subTest(issues=issues), TemporaryDirectory() as directory:
                root = Path(directory)
                (root / 'latest-bass-directory.pdf').write_bytes(b'fictional PDF')
                (root / 'event').write_text('{}', encoding='utf-8')
                env = dict(GITHUB_EVENT_PATH=str(root / 'event'), GH_TOKEN='', PIN_PROGRESS=str(root / 'progress'),
                           GITHUB_STEP_SUMMARY=str(root / 'summary'), GITHUB_OUTPUT=str(root / 'output'))
                work = Workflow.__new__(Workflow)
                work.head, work.root = self.head, root
                work.bundle = dict(release_id='fictional', locations={}, rows=[], trading_notices={})
                work.registry = dict(venues={})
                work.public = Mock(return_value=True)
                routes = [('GET', self.head_path, self.ref)] * 2
                if last == 2:
                    routes.append(('GET', self.issues + '1', [self.issue(n) for n in range(1, 101)]))
                target = self.issues + str(last)
                routes.append(('GET', target, self.http(503)))
                if issues is None:
                    routes.extend([('GET', target, self.http(503))] * 2)
                else:
                    first = 1 if last == 1 else 101
                    routes.extend([('GET', target, [self.issue(n) for n in range(first, issues + 1)]),
                                   ('GET', self.comments, []), ('GET', self.head_path, self.ref),
                                   ('GET', self.head_path, self.ref)])
                opener, calls = self.opener(iter(routes))
                init = InboxGitHub.__init__

                def workflow_at(api, head):
                    self.assertEqual(head, work.head)
                    work.api = api
                    return work

                with (patch.object(InboxGitHub, '__init__', autospec=True,
                                   side_effect=lambda api, token: init(api, token, opener=opener)),
                      patch.multiple('bass_pin_review_run', request=Mock(return_value=('daily', '', '', '')),
                                     git=Mock(return_value=self.head), validate_inputs=Mock(),
                                     workflow_at=Mock(side_effect=workflow_at)),
                      patch('bass_pin_review_run.sleep') as wait,
                      patch('bass_pin_review_run.scan', return_value={}) as scan,
                      patch('bass_pin_review_run.run', wraps=run) as review, redirect_stdout(StringIO())):
                    if issues is None:
                        with self.assertRaisesRegex(OSError, 'pin_github_read_retries_exhausted_http_503'):
                            main(env)
                        scan.assert_not_called()
                        self.assertFalse((root / 'summary').exists())
                    else:
                        self.assertEqual(main(env), 0)
                        scan.assert_called_once()
                        census = review.call_args.kwargs['cases'].issues
                        self.assertEqual(census, {number: self.issue(number) for number in range(1, issues + 1)})
                    self.assertEqual([call.args[0] for call in wait.call_args_list], [1, 2] if issues is None else [1])
                self.assertEqual(calls, [(method, route) for method, route, _ in routes])
                self.assertFalse((root / 'progress').exists() or (root / 'output').exists())

    def test_transient_head_and_thread_reads_do_not_repeat_a_comment(self):
        issue = self.issue(1)
        comment = dict(id=567, user=BOT, body='Fictional checkpoint',
                       issue_url=f'https://api.github.com/repos/{REPOSITORY}/issues/1',
                       html_url=f'{issue["html_url"]}#issuecomment-567')
        interrupted = BytesIO()
        interrupted.read = Mock(side_effect=IncompleteRead(b'partial'))
        thread = '/issues/1/comments?per_page=100&page=1'
        routes = [('GET', self.head_path, self.ref), ('GET', self.issues + '1', [issue]),
                  ('GET', self.comments, []), ('GET', self.head_path, URLError(ConnectionResetError())),
                  ('GET', self.head_path, self.ref), ('POST', '/issues/1/comments', comment),
                  ('GET', thread, interrupted), ('GET', thread, [comment]),
                  ('GET', '/issues/1', dict(issue, comments=1))]
        opener, calls = self.opener(iter(routes))
        api = DailyPinGitHub(opener=opener)
        workflow = Mock(api=api, head=self.head, bundle=dict(release_id='fictional', rows=[]), registry={})
        cases = PinCases(workflow, dict(source_commit=self.head, release_id='fictional'), write=True, allow_mail=False)
        with patch('bass_pin_review_run.sleep') as wait:
            cases.comment(1, comment['body'])
            self.assertEqual(api.thread(1), (dict(issue, comments=1), [comment]))
        self.assertEqual([call.args for call in wait.call_args_list], [(1,), (1,)])
        self.assertEqual(calls, [(method, route) for method, route, _ in routes])

    def test_no_retry_on_permanent_invalid_or_write_responses(self):
        for item in (self.http(302), self.http(401), self.http(403), self.http(404), self.http(429),
                     self.http(501), self.http(503, {'Retry-After': '60'}),
                     self.http(503, {'Retry-After': 'Wed, 01 Jan 2020 12:00:00 GMT'}),
                     URLError('permanent'), BytesIO(b'{bad json'), {}, [None]):
            with self.subTest(item=type(item)), patch('bass_pin_review_run.sleep') as wait:
                opener, calls = self.opener(iter([('GET', self.issues + '1', item)]))
                with self.assertRaises((OSError, ValueError)):
                    list(DailyPinGitHub(opener=opener).pages(query='state=all&'))
                wait.assert_not_called()
                self.assertEqual(len(calls), 1)
        for method in ('POST', 'PATCH', 'PUT', 'DELETE'):
            with self.subTest(method=method), patch('bass_pin_review_run.sleep') as wait:
                opener, calls = self.opener(iter([(method, '/issues/1', TimeoutError())]))
                with self.assertRaises(TimeoutError):
                    DailyPinGitHub(opener=opener).request(method, '/1', {})
                self.assertEqual(len(calls), 1)
                wait.assert_not_called()
        opener, calls = self.opener(iter([('POST', '/graphql', self.http(503))]))
        with self.assertRaises(HTTPError):
            DailyPinGitHub('fictional', opener=opener).unedited({'node_id': 'fixture'})
        self.assertEqual(calls, [('POST', '/graphql')])

    def test_retry_after_and_run_wide_budget(self):
        routes = [('GET', self.head_path, self.http(503, {'Retry-After': '4'})),
                  ('GET', self.head_path, self.ref)] * 8 + [('GET', self.head_path, TimeoutError())]
        opener, calls = self.opener(iter(routes))
        api = DailyPinGitHub(opener=opener)
        with patch('bass_pin_review_run.sleep') as wait:
            for _ in range(8):
                self.assertEqual(api.head(), self.head)
            with self.assertRaisesRegex(OSError, 'pin_github_read_retries_exhausted_connection'):
                api.head()
        self.assertEqual([call.args for call in wait.call_args_list], [(4,)] * 8)
        self.assertEqual(len(calls), 17)


def write_before_release(root):
    for path in (*RELEASE_FILES, *EXTRAS, 'audit/closed-review-decisions.json'):
        target = root / path
        target.parent.mkdir(exist_ok=True)
        data = (ROOT / path).read_bytes()
        target.write_bytes(data if path.endswith('.pdf') else data.replace(b'\r\n', b'\n'))

    registry = read_json(root / 'venue-registry.json')
    entry = registry['venues'][NEWHALL]
    # Restore the recorded pre-decision CAMRA pin and evidence on the fixture
    # even when the checked-in release already contains the approved correction.
    entry['verified_pin'] = dict(NEWHALL_BEFORE, source='camra-primary', evidence=[{
        'source': 'camra', 'url': 'https://camra.org.uk/pubs/124096', 'checked_at': '2026-12-03',
        'match': 'primary_named_venue_full_postcode_and_address', 'reference_name': 'Newhall Social Club, Newhall',
        'reference_locality': 'Newhall', 'reference_postcode': 'DE11 0HT', 'reference_address': '97 High Street',
        'reference_coordinate': NEWHALL_BEFORE,
    }], additional_checks={'fsa': {
        'difference_metres': 69.6, 'lat': 52.7838748, 'lng': -1.5707261,
        'status': 'coordinate_disagreement', 'url': 'https://ratings.food.gov.uk/business/241264',
    }})
    entry['google_listing'] = {key: entry['listing'][key] for key in ('pub_name', 'place_name', 'postcode')}
    entry['google_listing']['maps_url'] = PANEL.link
    entry.pop('maps_point_approvals', None)
    write_release(root, read_rows(root / 'pubs.csv'), registry, read_json(root / 'directory-meta.json'),
                  read_json(root / 'pub-coordinates.json')['coordinates'])


class CaseApi(OwnerApi):
    def __init__(self, head):
        super().__init__(head)
        self.labels = {}

    def label(self, name):
        return self.labels.get(name)

    def configure_label(self, name, prior):
        self.writes.append(('LABEL', name))
        self.labels[name] = 'fbca04'

    def request(self, method, endpoint, payload=None):
        issue = super().request(method, endpoint, payload)
        if payload and 'labels' in payload and (method == 'PATCH' or method == 'POST' and not endpoint):
            labels = [{'name': name, 'color': self.labels.get(name, 'd73a4a')} for name in payload['labels']]
            self.issues[issue['number']]['labels'] = issue['labels'] = labels
        return issue

    def seed(self, *args, **kwargs):
        issue = super().seed(*args, **kwargs)
        issue['labels'] = []
        issue['comments'] = 0
        return issue

    def add_comment(self, number, *args, **kwargs):
        item = super().add_comment(number, *args, **kwargs)
        item['created_at'] = item['updated_at'] = f'2026-12-14T12:{item["id"] // 60:02d}:{item["id"] % 60:02d}Z'
        item['performed_via_github_app'] = None
        self.issues[number]['comments'] += 1
        return item


class PinReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.before_root = Path(scratch.name)
        write_before_release(cls.before_root)
        cls.public = public_at(cls.before_root)
        cls.ids = {row['venue_id']: row for row in cls.public[1]['rows']}
        cls.legacy_payload = cls.legacy_packet(NEWHALL)

    @classmethod
    def legacy_packet(cls, venue):
        current, observations, status = build_projection(cls.public, ids=[(venue, 'ambiguous')])
        return next(payloads(current, status, project(current, observations, status, cls.public)))

    def setUp(self):
        identity, self.bundle, self.registry = self.public
        self.work = Workflow.__new__(Workflow)
        self.work.head = identity['source_commit']
        self.api = self.work.api = CaseApi(self.work.head)
        self.work.bundle, self.work.registry, self.work.root = self.bundle, self.registry, self.before_root
        self.work.public = Mock(return_value=True)
        self.sent, self.readbacks = [], []
        self.work.send = lambda message: self.sent.append(message) or 'accepted'
        self.work.visitor = lambda *args: self.readbacks.append(args)
        self.work.effect_on_main = lambda *_: False
        self.panel = PANEL
        self.pair = ()
        self.ambiguous_distances = {}
        self.evidence = Evidence(primary=self.observe, opener=self.forbidden)

    def use_ambiguous_fixture(self):
        postcode = 'BS9 9ZZ'
        rows, venues = [], {}
        for number, name in enumerate(('Lantern House', 'Copper Finch Club', 'Orchard Tap'), 1):
            listing = dict(country='England', area='Example County', pub_name=name, place_name='West Lark',
                           postcode=postcode, pg='Perm', last='2026 Q4', dispense='H', notes='')
            key = venue_key(listing)
            venue = permanent_id(key)
            point = dict(lat=51.49 + number / 1000, lng=-2.60)
            pin = dict(point, source='camra-primary', evidence=[dict(
                source='camra', url=f'https://camra.org.uk/pubs/9999998{number}', checked_at='2026-12-03',
                reference_coordinate=point, reference_postcode=postcode, reference_address=f'{number} Lantern Lane')])
            venues[venue] = dict(listing=listing, current_key=key, aliases=[key], verified_pin=pin)
            rows.append(dict(listing, venue_id=venue))
        registry = {'venues': venues}
        metadata = dict(directory_month_year='December 2026', new_or_returning=[venue_key(row) for row in rows[:2]])
        notices = dict(schema_version=1, notices=[], manual_hides=[])
        bundle = build_bundle(rows, metadata, {postcode: PAIR_PANEL.point}, build_ledger(rows, registry),
                              notices=notices, registry=registry)
        self.use_fixture_bundle(bundle, registry)
        first, second, _ = (row['venue_id'] for row in rows)
        self.ambiguous_distances = {first: 25, second: 87}
        return first, second

    def use_duplicate_fixture(self, *, include_newhall=False, survivor_only=False):
        street, postcode = '17 Aster Lane', 'BS9 9ZZ'
        rows, venues = [], {}
        postcodes = {postcode: PAIR_PANEL.point}
        for name, locality in ((PAIR_PANEL.title.removesuffix(' Inn'), 'Lark District: West Lark'),
                               (PAIR_PANEL.title, 'West Lark')):
            listing = dict(country='England', area='Example County', pub_name=name, place_name=locality,
                           postcode=postcode, pg='Perm', last='2026 Q4', dispense='H', notes='')
            key = venue_key(listing)
            identifier = permanent_id(key)
            rows.append(dict(listing, venue_id=identifier))
            pin = dict(PAIR_PANEL.point, source='camra-primary', evidence=[dict(
                source='camra', url='https://camra.org.uk/pubs/99999997', checked_at=DAY.isoformat(),
                reference_coordinate=PAIR_PANEL.point, reference_postcode=postcode, reference_address=street)])
            entry = venues[identifier] = dict(listing=listing, current_key=key, aliases=[key], verified_pin=pin)
            if name == PAIR_PANEL.title:
                entry['google_listing'] = {**{field: listing[field] for field in ('pub_name', 'place_name', 'postcode')},
                                           'maps_url': PAIR_PANEL.link}
        self.survivor, retired = (row['venue_id'] for row in rows)
        self.pair = tuple(sorted((self.survivor, retired)))
        if survivor_only:
            rows.pop()
            venues[self.survivor]['google_listing'] = venues.pop(retired)['google_listing']
        metadata = dict(self.bundle['metadata'], new_or_returning=[venue_key(row) for row in rows])
        if include_newhall:
            row = self.ids[NEWHALL]
            rows.append(row)
            venues[NEWHALL] = self.registry['venues'][NEWHALL]
            postcodes[row['postcode']] = self.bundle['locations'][NEWHALL]['postcode_location']
        registry = {'venues': venues}
        bundle = build_bundle(rows, metadata, postcodes, build_ledger(rows, registry), registry=registry)
        if survivor_only:
            # Model the published redirect and carried link while keeping the saved link bound to its old label.
            bundle['locations'][self.survivor]['google_listing'] = {'maps_url': PAIR_PANEL.link}
            bundle['venue_id_aliases'] = {retired: self.survivor}
            del bundle['release_id']
            bundle['release_id'] = fingerprint(bundle)
        self.use_fixture_bundle(bundle, registry)

    def use_fixture_bundle(self, bundle, registry):
        identity = dict(self.public[0], release_id=bundle['release_id'],
                        directory_edition=bundle['metadata']['directory_month_year'])
        self.public = (identity, bundle, registry)
        self.work.bundle = self.bundle = bundle
        self.work.registry = self.registry = registry
        self.ids = {row['venue_id']: row for row in bundle['rows']}

    def forbidden(self, *_args, **_kwargs):
        self.fail('Unexpected provider or publication request')

    def observe(self, row, location, entry, registry, cid):
        if row['venue_id'] == NEWHALL:
            if self.panel is None:
                raise MapsHold('google-primary-technical-browser-unavailable')
            return self.panel
        if row['venue_id'] in self.pair:
            if location.get('google_listing', {}).get('maps_url') == PAIR_PANEL.link:
                return PAIR_PANEL
            raise MapsHold('google-primary-ambiguous-identity-already-bound-to-another-venue',
                           observation=dict(kind='business', name=PAIR_PANEL.title, address=PAIR_PANEL.address,
                                            cid=PAIR_PANEL.cid, marker=PAIR_PANEL.point))
        if delta := self.ambiguous_distances.get(row['venue_id']):
            raise MapsHold('google-primary-ambiguous-venue-name-or-premises-unmatched',
                           observation=dict(kind='business', name=f"{row['pub_name']} Annex", address=row['postcode'],
                                            marker=dict(lat=location['lat'] + delta / 111195, lng=location['lng'])))
        raise MapsHold('google-primary-technical-browser-unavailable')

    def perform(self, venues=(NEWHALL,), mode='pilot', *, deliveries=None):
        return run(self.work, self.public[0], list(venues), mode=mode, evidence=self.evidence, allow_mail=True,
                   deliveries=deliveries)

    def journal(self, number, venue=NEWHALL):
        return read_journal(self.api.issues[number], self.api.thread_comments(number), venue)

    def test_current_panel_to_original_issue_inbox_and_email_without_repeat(self):
        before, _ = self.perform(mode='dry-run')
        self.assertEqual(before[NEWHALL]['disposition'], 'would-ask-maps_point')
        self.assertFalse(self.api.writes or self.sent)
        results, _ = self.perform()
        result = results[NEWHALL]
        self.assertAlmostEqual(result['metres'], 66.5, delta=0.2)
        self.assertEqual((result['status'], result['disposition']), ('gap', 'accepted'))
        number = result['issue']
        issue = self.api.issues[number]
        inventory = {str(number): self.api.comments}
        changes, held, _ = make_plan([issue], inventory, self.bundle, self.registry, (present,))
        self.assertEqual((changes[0].label, held), ('Action required', []))
        self.assertIn('52.7839139', changes[0].fields['body'])
        metres = f'{result["metres"]:.2f}'.rstrip('0').rstrip('.')
        self.assertIn(f'move the saved pin {metres} m', changes[0].fields['title'])
        self.assertIn(f'The verified Maps marker for the named business is {metres} m', changes[0].fields['body'])
        rehearse([issue], inventory, changes, held, self.bundle, self.registry, (present,), None, report=False)
        issue.update(changes[0].fields)
        self.api.writes.clear()
        for mode in ('repeat', 'pilot'):
            self.assertEqual(self.perform(mode=mode)[0][NEWHALL]['issue'], number)
        self.assertFalse(self.api.writes)
        self.assertEqual(len(self.sent), 1)
        self.assertIn(issue['html_url'], self.sent[0]['body'])
        self.assertEqual(legacy_intake(self.api, self.legacy_payload, self.public)['cases'][0]['issue'], number)
        self.assertFalse(self.api.writes)

    def test_missed_initial_mail_read_recovers_the_same_question_once(self):
        def miss_once(workflow, number):
            if lookup.call_count == 1:
                return None
            return context(workflow, number)

        with (patch('bass_maps_owner.context', side_effect=miss_once) as lookup,
              patch('bass_pin_review.sleep') as delay):
            outcome = self.perform()[0][NEWHALL]
        self.assertEqual(outcome['disposition'], 'accepted')
        delay.assert_called_once_with(.25)
        self.work.public.assert_any_call(refresh=True)
        self.assertEqual(len(self.api.issues), 1)
        comments = self.api.thread_comments(outcome['issue'])
        self.assertEqual(len(journal_states(self.api.issues[outcome['issue']], comments, NEWHALL)), 1)
        self.assertEqual([stage for stage, _ in receipts(comments)], ['reserved', 'mail'])
        self.assertEqual(len(self.sent), 1)
        self.api.writes.clear()
        self.perform(mode='repeat')
        self.assertEqual(self.perform()[0][NEWHALL]['disposition'], 'already-accepted')
        self.assertFalse(self.api.writes)

    def test_pilot_checkpoints_pending_delivery_and_recovers_on_daily(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            event, progress, summary, output = (root / name for name in ('event.json', 'progress.json', 'summary', 'output'))
            event.write_text('{}', encoding='utf-8')
            env = dict(GITHUB_EVENT_PATH=str(event), PIN_PROGRESS=str(progress), GITHUB_STEP_SUMMARY=str(summary),
                       GITHUB_OUTPUT=str(output), GH_TOKEN='', PIN_OWNER_EMAIL='1')
            with (patch.multiple('bass_pin_review_run', request=Mock(return_value=('pilot', NEWHALL, '', '')),
                                 InboxGitHub=Mock(return_value=self.api), git=Mock(return_value=self.work.head),
                                 workflow_at=Mock(return_value=self.work), Evidence=Mock(return_value=self.evidence)),
                  patch('bass_maps_owner.context', return_value=None) as lookup,
                  patch('bass_pin_review.sleep') as delay, redirect_stdout(StringIO()) as logged):
                self.assertEqual(main(env), 1)
            self.assertEqual(lookup.call_count, 3)
            self.assertEqual(delay.call_count, 2)
            self.assertIn('"outcome":"delivery-pending"', logged.getvalue())
            self.assertIn('checkpoint=true', output.read_text(encoding='utf-8'))
            saved = json.loads(progress.read_bytes())
            attempts, due, binding = saved['retry'][NEWHALL]
            self.assertEqual((attempts, len(binding), saved['priority']), (1, 64, []))
            due_day = date.fromisoformat(due)
            saved = load_progress(progress, saved['pdf'], self.ids, due_day)
            ready, _ = select(self.bundle, saved, 'daily', '', due_day)
            self.assertIn(NEWHALL, ready)
            still_pending = {NEWHALL: dict(status='gap', disposition='delivery-pending', retry=True,
                                          delivery_binding=binding)}
            checkpoint(saved, self.bundle, [NEWHALL], [], still_pending, 'daily', due_day)
            self.assertEqual(saved['retry'][NEWHALL][0], 2)
            checkpoint(saved, self.bundle, [NEWHALL], [], still_pending, 'daily', due_day + timedelta(days=1))
            self.assertNotIn(NEWHALL, saved['retry'])
        self.assertFalse(self.sent or receipts(self.api.comments))
        number, = self.api.issues
        question = self.journal(number)['question']
        self.api.writes.clear()
        for mode in ('dry-run', 'repeat'):
            self.perform(mode=mode)
        self.assertFalse(self.api.writes or self.sent)
        delivery = self.perform(mode='daily', deliveries={NEWHALL: binding})[0][NEWHALL]
        self.assertEqual((delivery['issue'], delivery['disposition']), (number, 'accepted'))
        self.assertEqual(self.journal(number)['question'], question)
        self.assertEqual(len(self.sent), 1)

    def test_pending_delivery_stops_when_the_observed_marker_changes(self):
        with patch('bass_maps_owner.context', return_value=None), patch('bass_pin_review.sleep'):
            pending = self.perform()[0][NEWHALL]
        self.assertEqual(pending['disposition'], 'delivery-pending')
        question = self.journal(pending['issue'])['question']
        self.panel = NamedPlace(PANEL.cid, PANEL.title, PANEL.address, PANEL.lat + .0001, PANEL.lng)
        self.api.writes.clear()
        changed = self.perform(mode='daily', deliveries={NEWHALL: pending['delivery_binding']})[0][NEWHALL]
        self.assertEqual(changed['disposition'], 'superseded')
        self.assertFalse(changed.get('retry') or self.api.writes or self.sent)
        self.assertEqual(self.journal(pending['issue'])['question'], question)

    def test_recovery_checks_owner_reply_and_unchanged_public_snapshot(self):
        for change in ('reply', 'public'):
            with self.subTest(change=change):
                self.setUp()

                def before_retry(_):
                    if change == 'reply':
                        self.api.add_comment(next(iter(self.api.issues)), 'keep existing', OWNER)
                    else:
                        self.work.public.return_value = False

                with (patch('bass_maps_owner.context', return_value=None) as lookup,
                      patch('bass_pin_review.sleep', side_effect=before_retry)):
                    result = self.perform()[0][NEWHALL]
                self.assertEqual(lookup.call_count, 1)
                self.assertEqual(result['disposition'],
                                 'superseded' if change == 'reply' else 'delivery-readback-unconfirmed')
                self.assertFalse(self.sent or receipts(self.api.comments))

    def test_missing_post_reservation_read_is_uncertain_and_never_resends(self):
        def lose_reserved_read(workflow, number):
            return None if any(stage == 'reserved' for stage, _ in receipts(self.api.comments)) else context(workflow, number)

        with (patch('bass_maps_owner.context', side_effect=lose_reserved_read),
              patch('bass_pin_review.sleep') as delay):
            result = self.perform()[0][NEWHALL]
        self.assertEqual(result['disposition'], 'uncertain')
        delay.assert_not_called()
        self.assertEqual([stage for stage, _ in receipts(self.api.comments)], ['reserved'])
        self.api.writes.clear()
        self.assertEqual(self.perform()[0][NEWHALL]['disposition'], 'uncertain')
        self.assertFalse(self.api.writes or self.sent)

    def test_protected_original_reply_stages_exact_pin_and_preserves_directory(self):
        root = self.before_root
        number = self.perform()[0][NEWHALL]['issue']
        reply = self.api.add_comment(number, 'approve', OWNER)
        old = self.bundle['locations'][NEWHALL]
        recorded = []

        def publish(target, _key, _number, _payload, _tag, _case, _row, scope, original, _evidence, effect):
            self.assertEqual(original, reply)
            self.assertTrue(scope['pin_review'])
            self.assertEqual({axis: effect[axis] for axis in ('lat', 'lng')}, PANEL.point)
            new = read_json(target / 'directory-release.json')
            self.assertEqual(new['rows'], self.bundle['rows'])
            self.assertEqual(new['metadata'], self.bundle['metadata'])
            self.assertEqual(new['locations'][NEWHALL], dict(old, **PANEL.point, checked_at=DAY.isoformat()))
            self.assertEqual(validate_release(target, root), [])
            self.assertEqual((target / 'latest-bass-directory.pdf').read_bytes(),
                             (ROOT / 'latest-bass-directory.pdf').read_bytes())
            recorded.append((new, read_json(target / 'venue-registry.json')))
            return 'staged-fixture'

        self.api.hidden_edits = (reply['id'],)
        self.assertEqual(review(self.work, number, self.evidence, self.forbidden, DAY), 'edited-reply-held')
        self.api.hidden_edits = ()
        self.panel = NamedPlace(PANEL.cid, PANEL.title, PANEL.address, PANEL.lat + .0001, PANEL.lng)
        self.assertEqual(review(self.work, number, self.evidence, self.forbidden, DAY - timedelta(days=1)),
                         'evidence-retry-due')
        self.panel = PANEL
        result = review(self.work, number, self.evidence, publish, DAY)
        self.assertEqual(result, 'staged-fixture')
        self.assertEqual(len(recorded), 1)
        self.work.bundle, self.work.registry = recorded[0]
        self.work.effect_on_main = lambda *_: True
        self.work.record(number, 'staged', receipt_key(self.api.issues[number], reply), 'Fixture stage', 'e' * 40)
        self.assertEqual(review(self.work, number, self.evidence, self.forbidden, DAY), 'closed')
        self.assertEqual(self.readbacks[-1][1]['lat'], PANEL.lat)
        self.assertEqual(self.readbacks[-1][2]['google_point'], PANEL.point)
        self.api.writes.clear()
        self.assertEqual(review(self.work, number, self.evidence, self.forbidden, DAY), 'ignored')
        self.assertFalse(self.api.writes)
        self.assertEqual(len(self.sent), 1)

        with self.subTest(state='already corrected, without an issue history'):
            self.work.api = CaseApi(self.work.head)
            self.work.send = self.forbidden
            identity = dict(self.public[0], release_id=self.work.bundle['release_id'])
            results, pairs = run(self.work, identity, [NEWHALL], mode='pilot', evidence=self.evidence, allow_mail=True)
            result = results[NEWHALL]
            self.assertEqual((result['status'], result['metres'], result['disposition'], result['issue']),
                             ('within', 0.0, 'no-case', None))
            self.assertEqual(result['panel']['cid'], PANEL.cid)
            self.assertFalse(pairs or self.work.api.issues or self.work.api.writes)

    def test_closed_owner_choice_and_open_legacy_thread_reuse(self):
        legacy = legacy_intake(self.api, self.legacy_payload, self.public)['cases'][0]
        number = legacy['issue']
        self.assertEqual(self.perform()[0][NEWHALL]['issue'], number)
        self.assertIsNone(legacy_intake(self.api, self.legacy_payload, self.public)['cases'][0].get('recheck'))
        self.api.add_comment(number, 'keep existing', OWNER)
        self.assertEqual(review(self.work, number, self.evidence, self.forbidden, DAY), 'publisher_review')
        state = self.journal(number)
        self.assertEqual(state['last_owner_disposition']['action'], 'retained')
        settled = dict(state, status='complete', fields={key: 'owner_retained' for key in state['fields']},
                       revision=state['revision'] + 1)
        self.api.add_comment(number, journal_comment(settled), BOT)
        self.api.issues[number].update(state='closed', state_reason='completed', closed_by=BOT)
        self.api.writes.clear()
        self.assertEqual(self.perform()[0][NEWHALL]['disposition'], 'unchanged')
        self.assertFalse(self.api.writes)
        self.assertEqual(len(self.sent), 1)
        self.panel = NamedPlace(PANEL.cid, PANEL.title, PANEL.address, PANEL.lat + .00008, PANEL.lng)
        result = self.perform()[0][NEWHALL]
        self.assertEqual(result['issue'], number)
        self.assertEqual(self.api.issues[number]['state'], 'open')
        self.assertEqual(len(self.sent), 2)

    def test_link_readback_prioritizes_pin_on_the_same_issue(self):
        location = {key: value for key, value in self.bundle['locations'][NEWHALL].items() if key != 'google_listing'}
        self.work.bundle = dict(self.bundle, locations=dict(self.bundle['locations'], **{NEWHALL: location}))
        number = self.perform()[0][NEWHALL]['issue']
        self.assertEqual(self.journal(number)['question']['field'], 'maps_link')
        reply = self.api.add_comment(number, 'approve', OWNER)
        self.work.bundle = self.bundle
        approval = dict(visitor_approval(PANEL), review_url=reply['html_url'])
        entry = dict(self.registry['venues'][NEWHALL], maps_link_approvals=[approval])
        self.work.registry = dict(self.registry, venues=dict(self.registry['venues'], **{NEWHALL: entry}))
        self.work.effect_on_main = lambda *_: True
        self.work.record(number, 'staged', receipt_key(self.api.issues[number], reply), 'Fixture link stage', 'e' * 40)
        self.assertEqual(review(self.work, number, self.evidence, self.forbidden, DAY), 'publisher_review')
        other = next(venue for venue in self.ids if venue != NEWHALL)
        results, _ = self.perform([other], mode='daily')
        self.assertEqual(results[NEWHALL]['issue'], number)
        self.assertEqual(self.journal(number)['question']['field'], 'maps_point')
        self.assertEqual(len(self.api.issues), 1)
        self.assertEqual(len(self.sent), 2)

    def test_unverified_results_stay_in_retrospective_coverage(self):
        highlighted = self.use_ambiguous_fixture()
        selected, _ = select(self.bundle, empty_progress('f' * 64), 'retrospective', '', DAY)
        self.assertEqual(selected, sorted(highlighted))
        results, pairs = self.perform(selected, mode='retrospective')
        self.assertEqual(set(results), set(highlighted))
        for venue, distance in zip(highlighted, (25, 87)):
            self.assertEqual(results[venue]['status'], 'ambiguous')
            self.assertIsNone(results[venue]['issue'])
            self.assertGreater(results[venue]['metres'], 10)
            self.assertAlmostEqual(results[venue]['metres'], distance, delta=.2)
        self.assertFalse(pairs or self.api.writes or self.sent)

    def test_bound_pair_gets_one_question(self):
        self.use_duplicate_fixture()
        selected, _ = select(self.bundle, empty_progress('f' * 64), 'retrospective', '', DAY)
        self.assertEqual(tuple(selected), self.pair)
        results, pairs = self.perform(selected, mode='retrospective')
        duplicate, = pairs
        self.assertEqual(tuple(duplicate['venues']), self.pair)
        self.assertIsNotNone(duplicate['issue'])
        issue = self.api.issues[duplicate['issue']]
        self.assertTrue(issue['body'].startswith(
            'These listings may describe the same venue. See the latest review below. Both listings remain published.\n\n'))
        self.assertIn(PAIR_PANEL.title, issue['title'])
        self.assertIn('West Lark', issue['title'])
        self.assertIn(f'CID {PAIR_PANEL.cid} with both IDs.', issue['body'])
        other, = set(self.pair) - {self.survivor}
        self.assertEqual(results[self.survivor]['status'], 'ambiguous')
        self.assertEqual(results[self.survivor]['problem']['reason'],
                         'google-primary-ambiguous-identity-already-bound-to-another-venue')
        self.assertEqual(results[other]['status'], 'within')
        self.assertEqual([venue for venue in self.pair if results[venue]['issue']], [])
        self.assertEqual(sum('two separate venues' in message['body'] for message in self.sent), 1)
        self.assertEqual({label['name'] for label in issue['labels']}, {'Action required'})
        self.api.writes.clear()
        self.perform(selected, mode='retrospective')
        self.assertFalse(self.api.writes)

    def test_survivor_alone_does_not_recreate_the_pair(self):
        self.use_duplicate_fixture(survivor_only=True)
        self.assertEqual(duplicate_leads(self.bundle, self.registry, {}), {})
        results, pairs = self.perform([self.survivor])
        self.assertEqual(results[self.survivor]['status'], 'within')
        self.assertEqual(pairs, [])
        self.assertFalse(self.api.issues or self.api.writes or self.sent)

    def test_same_pdf_adopts_a_legacy_highlight_without_recreating_the_case(self):
        venue, _ = self.use_ambiguous_fixture()
        current, observations, status = build_projection(self.public, ids=[(venue, 'ambiguous')])
        payload = next(payloads(current, status, project(current, observations, status, self.public)))
        number = legacy_intake(self.api, payload, self.public)['cases'][0]['issue']
        original = self.journal(number, venue)
        for _ in range(2):
            comparison = self.perform([venue])[0][venue]
            self.assertEqual(comparison['issue'], number)
            self.assertEqual(comparison['status'], 'ambiguous')
        self.assertEqual(self.journal(number, venue), original)
        self.assertEqual(self.api.issues[number]['state'], 'open')
        self.assertEqual(len(self.api.issues), 1)
        self.assertFalse(self.sent)

    def test_established_duplicate_pair_does_not_consume_another_recheck_slot(self):
        self.use_duplicate_fixture()
        _, reports = self.perform(self.pair)
        number = next(report['issue'] for report in reports if tuple(report['venues']) == self.pair)
        cases = PinCases(self.work, self.public[0], write=True, allow_mail=True)
        held, _, pairs = cases.investigations(DAY)
        self.assertTrue(set(self.pair) <= held)
        self.assertEqual(pairs[number], (self.pair, 'owner-decision-ready', None))
        first, second = self.pair
        incomplete = {first: {'status': 'ambiguous'}, second: {'status': 'unreached'}}
        self.api.writes.clear()
        cases.recheck_pair(number, self.pair, incomplete, DAY)
        self.assertFalse(self.api.writes)
        completed = dict(incomplete, **{second: {'status': 'unavailable'}})
        for offset in range(3):
            day = DAY + timedelta(days=offset)
            cases.recheck_pair(number, self.pair, completed, day)
            cases.recheck_pair(number, self.pair, completed, day)
        cases = PinCases(self.work, self.public[0], write=True, allow_mail=True)
        self.assertEqual(cases.investigations(DAY + timedelta(days=3))[2][number][1], 'owner-decision-ready')
        self.assertEqual(self.api.writes, [])
        self.assertEqual(len(self.api.issues), 1)
        self.assertEqual(len(self.sent), 1)

    def test_fresh_exact_visitor_check_can_close_only_the_settled_pin_case(self):
        self.work.visitor = Mock(side_effect=MapsHold('fixture visitor readback unavailable'))
        number = self.perform()[0][NEWHALL]['issue']
        self.assertEqual(self.api.issues[number]['state'], 'open')
        self.assertEqual(self.journal(number)['question']['proposal']['action'], 'compare')
        location = self.bundle['locations'][NEWHALL]
        self.panel = NamedPlace(PANEL.cid, PANEL.title, PANEL.address, location['lat'], location['lng'])
        self.perform()
        self.assertEqual(self.api.issues[number]['state'], 'open')
        self.work.visitor = Mock()
        self.assertEqual(self.perform()[0][NEWHALL]['disposition'], 'closed')
        self.work.visitor.assert_called_once()
        self.assertEqual(self.journal(number)['fields']['maps_point'], 'primary_agrees')
        self.assertEqual(len(self.sent), 1)

    def test_scheduled_publisher_prioritizes_only_due_authenticated_pin_approvals(self):
        number = self.perform()[0][NEWHALL]['issue']
        reply = self.api.add_comment(number, 'approve', OWNER)
        key = receipt_key(self.api.issues[number], reply)
        tomorrow = DAY + timedelta(days=1)
        update(self.work, context(self.work, number), evidence_failure={
            'owner': key, 'attempts': 1, 'retry_on': tomorrow.isoformat(), 'reason': 'fixture-address-evidence'})
        order, cohorts = publisher_batch(self.work, DAY, allow_mail=True)
        self.assertNotIn(number, order)
        self.assertEqual(cohorts[number], 'approval-not-due')
        self.assertEqual(publisher_batch(self.work, tomorrow, allow_mail=True)[0], [number])
        self.api.hidden_edits = (reply['id'],)
        order, cohorts = publisher_batch(self.work, tomorrow, allow_mail=True)
        self.assertNotIn(number, order)
        self.assertEqual(cohorts[number], 'reply-authentication-held')
        self.assertEqual(len(self.sent), 1)

    def test_duplicate_detection_requires_business_evidence_beyond_colocation(self):
        self.use_duplicate_fixture()
        locations = self.bundle['locations']
        a, b = self.pair
        rows = [dict(self.ids[a], pub_name='Bakery'), dict(self.ids[b], pub_name='Chemist')]
        points = {key: dict(locations[key], google_listing={}) for key in (a, b)}
        registry = {'venues': {key: dict(self.registry['venues'][key], google_listing={}, verified_pin={})
                               for key in (a, b)}}
        self.assertEqual(duplicate_leads(dict(rows=rows, locations=points), registry, {}), {})
        self.assertIn((a, b), duplicate_leads(self.bundle, self.registry, {}))

    def test_exact_boundary_and_missing_panel_after_question(self):
        row, location, entry = self.ids[NEWHALL], self.bundle['locations'][NEWHALL], self.registry['venues'][NEWHALL]
        for delta, wanted in ((3.7, 'within'), (10, 'within'), (10.0001, 'gap'), (18.8, 'gap')):
            with patch('bass_pin_review.distance_metres', return_value=delta):
                self.assertEqual(compare(self.evidence, row, location, entry, self.registry)['status'], wanted)
        self.assertGreater(distance_metres(location, PANEL.point), 10)
        number = self.perform()[0][NEWHALL]['issue']
        self.panel = None
        result = self.perform()[0][NEWHALL]
        self.assertEqual((result['status'], result['issue']), ('technical', number))
        self.assertTrue(self.journal(number)['google_revalidation'])
        self.assertEqual(len(self.sent), 1)
        self.panel = PANEL
        self.perform()
        self.assertIsNone(self.journal(number)['google_revalidation'])
        self.assertEqual(self.journal(number)['question']['field'], 'maps_point')
        self.assertEqual(len(self.sent), 1)

    def test_lost_create_receipt_recovers_anchor(self):
        self.api.drop = True
        self.assertEqual(self.perform()[0][NEWHALL]['disposition'], 'case-write-held')
        self.assertEqual(len(self.api.issues), 1)
        result = self.perform()[0][NEWHALL]
        self.assertEqual(result['disposition'], 'accepted')
        self.assertEqual(len(self.api.issues), 1)

    def test_catalogue_coverage_and_bounded_retry(self):
        # Two import highlights and four daily batches of ordinary catalogue rows.
        ids = [f'v-00000000-0000-4000-8000-{index:012x}' for index in range(66)]
        pending, complete = ids[:2]
        bundle = dict(rows=[dict(venue_id=venue) for venue in ids],
                      locations={venue: dict(new_or_returning=venue in (pending, complete)) for venue in ids})
        pdf = 'f' * 64
        state = empty_progress(pdf)
        priority, rotated = select(bundle, state, 'import', '', DAY)
        self.assertEqual((priority, rotated), ([pending, complete], []))
        statuses = {complete: {'status': 'within'}, pending: {'status': 'unreached'}}
        checkpoint(state, bundle, priority, rotated, statuses, 'import', DAY)
        self.assertEqual(select(bundle, state, 'import', '', DAY), ([pending], []))
        seen = {complete}
        attempts = 0
        for offset in range(4):
            day = DAY + timedelta(days=offset)
            selected, rotated = select(bundle, state, 'daily', '', day)
            self.assertEqual(rotated, ids[2 + offset * 16:2 + (offset + 1) * 16])
            attempts += pending in selected
            results = {venue: {'status': 'technical' if venue == pending else 'within'} for venue in selected}
            seen.update(results)
            checkpoint(state, bundle, selected, rotated, results, 'daily', day)
            self.assertEqual(select(bundle, state, 'daily', '', day), ([], []))
        self.assertEqual(seen, set(ids))
        self.assertEqual(attempts, 3)
        self.assertNotIn(pending, state['retry'])
        with TemporaryDirectory() as temp:
            progress = Path(temp) / 'progress.json'
            progress.write_text(json.dumps(state), encoding='utf-8')
            restored = load_progress(progress, pdf, ids, day)
            self.assertEqual(restored, state)
            self.assertEqual(select(bundle, load_progress(progress, 'e' * 64, ids, day), 'import', '', day),
                             ([pending, complete], []))

    def test_trusted_owner_selectors_and_pdf_caller(self):
        repository = dict(full_name='bristolbagpiper/BassBeerMap', default_branch='main', owner=OWNER)
        event = dict(repository=repository, sender=OWNER, ref='main', inputs=dict(mode='pilot', venue=NEWHALL))
        env = dict(GITHUB_ACTIONS='true', GITHUB_REPOSITORY=repository['full_name'], GITHUB_REF=MAIN,
                   GITHUB_ACTOR_ID=str(OWNER['id']), GITHUB_RUN_ATTEMPT='1', GITHUB_EVENT_NAME='workflow_dispatch',
                   PIN_TRIGGER_WORKFLOW_REF=f'{repository["full_name"]}/{REVIEW}@{MAIN}')
        self.assertEqual(request(env, event), ('pilot', NEWHALL, '', ''))
        for changed in (dict(GITHUB_ACTOR_ID='123'), dict(GITHUB_REF='refs/heads/test'),
                        dict(GITHUB_RUN_ATTEMPT='2'), dict(PIN_IMPORT_PDF='f' * 64)):
            with self.assertRaises(ValueError):
                request(dict(env, **changed), event)
        caller_ref = f'{repository["full_name"]}/{IMPORT}@{MAIN}'
        imported = dict(env, PIN_AUTOMATION_ENABLED='1', PIN_IMPORT_PDF='f' * 64, PIN_IMPORT_RELEASE='e' * 64,
                        PIN_TRIGGER_WORKFLOW_REF=caller_ref, GITHUB_WORKFLOW_REF=env['PIN_TRIGGER_WORKFLOW_REF'])
        for trigger in ('schedule', 'push', 'workflow_dispatch'):
            with self.subTest(trigger=trigger):
                self.assertEqual(request(dict(imported, GITHUB_EVENT_NAME=trigger), dict(repository=repository)),
                                 ('import', '', 'f' * 64, 'e' * 64))
        for invalid in (dict(PIN_IMPORT_PDF=''), dict(GITHUB_EVENT_NAME='workflow_call'),
                        dict(PIN_TRIGGER_WORKFLOW_REF=env['PIN_TRIGGER_WORKFLOW_REF']),
                        dict(PIN_TRIGGER_WORKFLOW_REF=caller_ref.replace('/main', '/test'))):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                request(dict(imported, **invalid), dict(repository=repository))
        workflow = (ROOT / REVIEW).read_text(encoding='utf-8')
        self.assertIn('PIN_TRIGGER_WORKFLOW_REF: ${{ github.workflow_ref }}', workflow)
        self.assertIn(f'uses: ./{REVIEW}', (ROOT / IMPORT).read_text(encoding='utf-8'))

    def test_import_handoff_uses_both_verified_hashes_and_fails_closed(self):
        producer = (ROOT / IMPORT).read_text(encoding='utf-8')
        consumer = (ROOT / REVIEW).read_text(encoding='utf-8')
        artifact = 'name: bass-pin-import-${{ github.run_id }}-${{ github.run_attempt }}'
        self.assertIn(artifact, producer)
        self.assertIn(artifact, consumer)
        self.assertNotIn('github-token:', consumer)
        outputs = producer.split('    outputs:\n', 1)[1].split('    steps:\n', 1)[0]
        self.assertIn('pin_review_required:', outputs)
        self.assertIn("steps.pages_release.outcome == 'success'", outputs)
        self.assertIn("steps.source_fingerprint.outputs.unchanged == 'false'", outputs)
        self.assertIn("steps.source_fingerprint.outputs.recovered_commit != ''", outputs)
        self.assertNotIn('sha256', outputs)

        def script(workflow, step):
            block = workflow.split(f'- name: {step}\n', 1)[1].split("python - <<'PY'\n", 1)[1]
            return compile(dedent(block.split('\n          PY', 1)[0]), step, 'exec')

        write_handoff = script(producer, 'Prepare verified pin review handoff')
        read_handoff = script(consumer, 'Validate verified pin review handoff')
        with TemporaryDirectory() as directory:
            root = Path(directory)
            runner_env = root / 'env'
            uploaded = root / 'bass-pin-import.sha256'
            downloaded = root / 'bass-pin-import' / uploaded.name
            downloaded.parent.mkdir()
            hashes = {name: sha256(name.encode()).hexdigest() for name in DIRECTORY_PATHS}
            pdf, release = hashes['latest-bass-directory.pdf'], hashes['directory-release.json']
            commit = 'a' * 40
            pages = dict(commit=commit, build_status='built', asset_sha256=hashes, directory_errors=[])
            data = dict(pages=pages, pages_commit=commit, sha256=pdf)
            context = root / 'bass-import-outcome.json'
            context.write_text(json.dumps(data), encoding='utf-8')
            with patch.dict(os.environ, RUNNER_TEMP=directory, GITHUB_ENV=str(runner_env)):
                exec(write_handoff, {})
                shutil.copyfile(uploaded, downloaded)
                exec(read_handoff, {})
                received = dict(line.split('=', 1) for line in runner_env.read_text().splitlines())
                self.assertEqual(received, dict(PIN_IMPORT_PDF=pdf, PIN_IMPORT_RELEASE=release))
                runner_env.unlink()
                downloaded.unlink()
                with self.assertRaises(FileNotFoundError):
                    exec(read_handoff, {})
                for bad in (f'{pdf}\n', f'{pdf}\n{release.upper()}\n', f'{pdf}\n{release}\nextra'):
                    downloaded.write_bytes(bad.encode('ascii'))
                    with self.assertRaisesRegex(SystemExit, 'Invalid pin review handoff'):
                        exec(read_handoff, {})
                self.assertFalse(runner_env.exists())
                uploaded.unlink()
                context.write_text(json.dumps(dict(data, sha256='b' * 64)), encoding='utf-8')
                with self.assertRaisesRegex(SystemExit, 'does not match the verified import'):
                    exec(write_handoff, {})
                context.write_text(json.dumps(dict(data, pages=dict(pages, directory_errors=['Readback failed']))),
                                   encoding='utf-8')
                with self.assertRaises(PagesReleaseError):
                    exec(write_handoff, {})
                self.assertFalse(uploaded.exists())

    def test_summary_logs_real_comparison_and_duplicate_without_raw_evidence(self):
        self.use_duplicate_fixture(include_newhall=True)
        results, pairs = self.perform((NEWHALL, *self.pair), mode='dry-run')
        self.assertFalse(self.api.writes or self.sent)
        identity = self.public[0]
        attack = 'https://provider.invalid/secret\n::warning::user text\x1b\x00\u202e'
        results[NEWHALL]['panel']['address'] = attack
        results[self.pair[0]]['problem'] = {'reason': 'secret-token'}
        results[attack] = dict(status=attack, metres=float('inf'), issue=attack, disposition=attack,
                               failure=attack, problem={'reason': 'secret-token'})
        pairs[0]['issue'] = 42
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'summary.md'
            with redirect_stdout(StringIO()) as output:
                summarize(path, identity, 'f' * 64, 'dry-run', results, pairs)
            log_lines = output.getvalue().splitlines()
            self.assertEqual(len(log_lines), 1 + len(results) + len(pairs))
            self.assertTrue(all(line.startswith('PIN_REVIEW ') and line.isascii() for line in log_lines))
            header, *records = [json.loads(line.removeprefix('PIN_REVIEW ')) for line in log_lines]
            self.assertEqual(header, dict(record='selection', mode='dry-run', selected=4))
            venue = next(record for record in records if record.get('venue') == NEWHALL)
            self.assertEqual((venue['status'], venue['outcome'], venue['proposed_field'], venue['issue']),
                             ('gap', 'would-ask-maps_point', 'maps_point', None))
            self.assertAlmostEqual(venue['metres'], 66.5, delta=.2)
            duplicate = next(record for record in records if record['record'] == 'pair')
            self.assertEqual(duplicate['venues'], list(self.pair))
            self.assertEqual(duplicate['outcome'], 'would-open-duplicate')
            self.assertEqual(duplicate['issue'], 42)
            self.assertEqual(duplicate['reason'], 'possible-duplicate')
            redacted = next(record for record in records if record.get('venue') == 'unknown')
            self.assertIsNone(redacted['outcome'])
            self.assertIsNone(redacted['issue'])
            self.assertIsNone(redacted['metres'])
            self.assertEqual(redacted['reason'], 'case-write-failed')
            with redirect_stdout(StringIO()) as repeated:
                summarize(path, identity, 'f' * 64, 'dry-run', dict(reversed(list(results.items()))),
                          list(reversed(pairs)))
            self.assertEqual(output.getvalue(), repeated.getvalue())
            report = path.read_text(encoding='utf-8')
            self.assertIn('| Venue ID | Panel comparison', report)
            self.assertIn('Possible duplicate pairs', report)
            for forbidden in ('https://', 'secret', '::warning::', 'user text', '\x1b', '\x00', '\u202e',
                              PANEL.address, PANEL.cid, PAIR_PANEL.address, PAIR_PANEL.cid):
                self.assertNotIn(forbidden, output.getvalue() + report)
