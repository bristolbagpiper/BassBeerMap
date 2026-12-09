import base64
import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

from directory_release import RELEASE_FILES, read_json, read_rows, write_json, write_release
from hermes_owner_decisions import collect, run
from hermes_owner_interpreter import BASE_URL, MODEL, InterpreterFailure, interpret
from tests.test_venue_owner_maps import BrowserFixture, CARDIGAN as CARDIGAN_MAP, CROWNS as CROWNS_MAP
from tests.test_venue_review_cases import CARDIGAN, ROOT, THREE_CROWNS, TIGER, Transports
from venue_owner_candidate import EXTRAS, stage
from venue_owner_evidence import Evidence, EvidenceHold, TIGER as TIGER_SOURCE, TIGER_BUILDING
from venue_owner_intent import OWNER_ID, REPOSITORY, body_hash, identity, owner_scope, provenance
from venue_owner_maps import MapsHold, cid_url
from venue_owner_transport import BassGitHub
from venue_owner_workflow import Workflow, production_publish
from venue_review_cases import BOT, case_marker, load_cases, sync_cases


HEAD = '1' * 40
OWNER = {'id': OWNER_ID, 'type': 'User', 'login': 'bristolbagpiper'}
DECISION = {
    27: ('72-73 Stafford St, Willenhall WV13 1RT\n\nUse google maps pin as correct pin location - it\'s already linked correctly.',
         {'action': 'pin', 'postcode': 'WV13 1RT'}),
    28: ('Gwbert Rd, New Town, Cardigan SA43 1PH is correct.\n\nUse the google maps pin which is already linked correctly',
         {'action': 'pin', 'postcode': 'SA43 1PH'}),
    29: ('DE1 2DG is correct\n\n4 Lock Up Yard, Derby DE1 2DG', {'action': 'postcode', 'postcode': 'DE1 2DG'}),
}
POINTS = {27: (52.5858706, -2.056515), 28: (52.0873919, -4.6543211)}
POSTAL_COORDS = {'WV13 1RT': {'lat': 52.5863, 'lng': -2.0568}, 'DE1 2DG': {'lat': 52.9225, 'lng': -1.4765}}
THREE_CAMRA = 'https://camra.org.uk/pubs/three-crowns-willenhall-119695'
THREE_FSA = 'https://ratings.food.gov.uk/business/123456'
NEUTRAL_PIN = '72-73 Stafford St, Willenhall WV13 1RT\nUse the map pin at 52.5858706, -2.056515.'


def camra(name, street, locality, code, *, point=POINTS[27], extra=''):
    return '<script type="application/ld+json">' + json.dumps({'@type': 'BarOrPub', 'name': name,
        'geo': {'latitude': point[0], 'longitude': point[1]},
        'address': {'streetAddress': street, 'addressLocality': locality, 'postalCode': code}}) + '</script>' + extra


def three_fsa(**overrides):
    return {'FHRSID': 123456, 'BusinessName': 'The Three Crowns', 'AddressLine1': '72-73 Stafford Street',
            'AddressLine2': 'Willenhall', 'PostCode': 'WV13 1RT',
            'geocode': {'latitude': '52.585850', 'longitude': '-2.056500'}, **overrides}


def mock_provider(request, timeout):
    url = request.full_url
    assert request.get_method() == 'GET' and request.data is None
    assert request.get_header('Cache-control') == 'no-cache, max-age=0'
    if url == 'https://camra.org.uk/pubs/119695':
        raise HTTPError(url, 301, 'Moved', {'Location': '/pubs/three-crowns-willenhall-119695'}, None)
    if url == THREE_CAMRA:
        body = camra('Three Crowns, Willenhall', '72-73 Stafford Street', 'Willenhall', 'WV13 1RT',
                     extra=f'<link rel="canonical" href="{THREE_CAMRA}">')
    elif url == 'https://camra.org.uk/pubs/143461':
        body = camra('Tiger', '4 Lock Up Yard', 'Derby', 'DE1 2DQ')
    elif url == TIGER_SOURCE[1]:
        body = '<dd>The Tiger Bar, Lock -Up Yard, Derby, Derbyshire, United Kingdom, DE1 2DG</dd>'
    elif url == TIGER_BUILDING:
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

        writer = PdfWriter()
        for _ in range(25):
            page = writer.add_blank_page(width=300, height=300)
        stream = DecodedStreamObject()
        stream.set_data(b'BT /F1 12 Tf 20 40 Td (Tiger Bar 4 Lock Up Yard, Cornmarket, Derby DE1 1QH) Tj ET')
        page[NameObject('/Contents')] = stream
        font = {NameObject(key): NameObject(value) for key, value in
                {'/Type': '/Font', '/Subtype': '/Type1', '/BaseFont': '/Helvetica'}.items()}
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'):
            DictionaryObject({NameObject('/F1'): DictionaryObject(font)})})
        data = io.BytesIO()
        writer.write(data)
        data.seek(0)
        return data
    elif url == 'https://api.ratings.food.gov.uk/Establishments/863929':
        body = json.dumps({'FHRSID': 863929, 'BusinessName': 'Cardigan Bowls Club',
                           'AddressLine1': 'Gwbert Road', 'AddressLine2': 'New Town, Cardigan', 'PostCode': 'SA43 1PH'})
    elif url == 'https://api.ratings.food.gov.uk/Establishments/123456':
        assert request.get_header('X-api-version') == '2'
        body = json.dumps(three_fsa())
    elif url.startswith('https://api.postcodes.io/postcodes/'):
        from urllib.parse import unquote
        code = unquote(url.rsplit('/', 1)[1])
        point = POSTAL_COORDS[code]
        body = json.dumps({'result': {'postcode': code, 'latitude': point['lat'], 'longitude': point['lng']}})
    else:
        raise AssertionError(f'Unexpected provider attempt {url}')
    return io.BytesIO(body.encode())


class LocalApi(BassGitHub):
    def __init__(self, root):
        self.service = Transports(root)
        super().__init__('fixture', self.open_fixture)
        self.revision = HEAD
        self.payloads = []
        self.hidden_edit = set()

    def open_fixture(self, request, timeout):
        if request.full_url != 'https://api.github.com/graphql':
            return self.service.open(request, timeout)
        assert request.get_method() == 'POST'
        query = json.loads(request.data)
        assert 'mutation' not in query['query']
        node = query['variables']['id']
        reply = next(comment for comment in self.service.comments.values() if comment.get('node_id') == node)
        body = {'data': {'node': {'id': node, 'url': reply['html_url'], 'body': reply['body'],
            'createdAt': reply['created_at'], 'updatedAt': reply['updated_at'],
            'lastEditedAt': reply['created_at'] if node in self.hidden_edit else None}}}
        return io.BytesIO(json.dumps(body).encode())

    def head(self):
        return self.revision

    def dispatch(self, payload):
        self.payloads.append(payload)


class InterpreterTests(unittest.TestCase):
    def test_native_responses_gets_only_the_quoted_reply_and_no_tools(self):
        wire = []
        events = [{'type': 'response.output_text.done', 'text': '{"action":"clarify"}'},
                  {'type': 'response.completed', 'response': {'model': MODEL, 'status': 'completed', 'output': None}}]

        def create(**kwargs):
            wire.append(kwargs)
            return contextlib.nullcontext(events)

        def resolver(*, read_only):
            self.assertIs(read_only, True)
            return {'provider': 'openai-codex', 'base_url': BASE_URL, 'api_key': 'fixture-transport-auth'}

        def transport(**kwargs):
            self.assertEqual(kwargs, {'follow_redirects': False, 'trust_env': False})
            return contextlib.nullcontext('fixture-http')

        def client(**kwargs):
            self.assertEqual(kwargs['max_retries'], 0)
            self.assertEqual(kwargs['base_url'], BASE_URL)
            return contextlib.nullcontext(SimpleNamespace(responses=SimpleNamespace(create=create)))

        def headers(access, *, base_url):
            self.assertEqual(base_url, BASE_URL)
            return {}

        reply = {'kind': 'coordinate', 'current_postcode': 'SA43 1PH', 'owner_reply': 'A fixture owner reply.'}
        with patch('hermes_owner_interpreter.load_runtime', return_value=(resolver, headers, transport, client)):
            self.assertEqual(interpret(reply), {'action': 'clarify'})
            events.insert(0, {'type': 'response.output_item.added', 'item': {'type': 'function_call'}})
            with self.assertRaisesRegex(InterpreterFailure, 'tool-output-rejected'):
                interpret(reply)
        self.assertEqual(len(wire), 2)
        self.assertEqual(wire[0]['model'], MODEL)
        self.assertNotIn('tools', wire[0])
        self.assertNotIn('tool_choice', wire[0])
        self.assertFalse(wire[0]['store'])
        self.assertEqual(json.loads(wire[0]['input'][0]['content'][0]['text']), reply)
        self.assertNotIn('fixture-transport-auth', json.dumps(wire))


class VenueWorkerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        fixture = read_json(ROOT / 'tests/fixtures/venue-review-cases.json')
        registry = {key: fixture[key] for key in ('venues', 'pdf_postcode_holds')}
        registry['venues'][THREE_CROWNS[1]]['verification_attempt'].setdefault('sources', {})['fsa'] = {
            'url': THREE_FSA, 'status': 'evidence_found'}
        self.registry = registry
        rows = [dict(entry['listing'], venue_id=identifier) for identifier, entry in registry['venues'].items()]
        self.fixture_source = [next(iter(registry['pdf_postcode_holds'].values()))['approval']['observation'].copy()
                               if entry['venue_id'] == TIGER[1] else registry['venues'][entry['venue_id']]['listing'].copy()
                               for entry in rows]
        write_json(self.root / 'ingestion-decisions.json', {'pdf_postcode_holds': {
            key: record['approval'] for key, record in registry['pdf_postcode_holds'].items()}})
        write_json(self.root / 'trading-notices.json', {'schema_version': 1, 'manual_hides': [], 'notices': []})
        write_json(self.root / 'venue-coordinate-overrides.json', {'venues': {}})
        write_json(self.root / 'postcode-overrides.json', {})
        (self.root / 'audit').mkdir()
        header = (ROOT / 'audit/manual-place-checks.csv').read_text(encoding='utf-8').splitlines()[0]
        (self.root / 'audit/manual-place-checks.csv').write_text(header + '\n', encoding='utf-8')
        write_release(self.root, rows, registry, {}, fixture['postcodes'])
        (self.root / 'latest-bass-directory.pdf').write_bytes(b'fixture original PDF')
        self.api = LocalApi(self.root)
        self.public = True
        self.mail = []
        self.work = Workflow(self.api, self.root, HEAD, lambda: self.public,
                             binding_time=lambda sha: '2020-01-01T00:00:00Z', send=self.send)
        self.cases = self.work.cases
        self.service = self.api.service
        for tag, number in [(THREE_CROWNS, 27), (CARDIGAN, 28), (TIGER, 29)]:
            self.service.issue(number, case_marker(self.cases[tag]), user=OWNER)
            self.comment(number, number * 10, DECISION[number][0])
        sync_cases(self.api, self.cases, HEAD)
        p = patch('venue_owner_workflow.subprocess.run')
        self.mock_git = p.start()
        self.mock_git.return_value.returncode = 0
        self.addCleanup(p.stop)

    def send(self, payload):
        self.mail.append(payload)
        return 'accepted'

    def comment(self, issue, comment_id, body, user=OWNER, *, edited=False):
        item = {'id': comment_id, 'node_id': f'IC_{comment_id}', 'user': user, 'body': body, 'issue': issue, 'created_at': '2026-12-08T15:00:00Z',
                'updated_at': '2026-12-08T15:01:00Z' if edited else '2026-12-08T15:00:00Z',
                'html_url': f'https://github.com/{REPOSITORY}/issues/{issue}#issuecomment-{comment_id}'}
        self.service.comments[comment_id] = item
        return item

    def payload(self, number, decision=None):
        work = {n: w for n, status, w in collect(self.api, self.root, HEAD, True)}
        payload, prompt = work[number]
        self.assertIn('owner_reply', prompt)
        return dict(payload, intent=decision or DECISION[number][1])

    def test_neutral_pin_and_postcode_stage_exact_scoped_effects(self):
        self.comment(27, 307, NEUTRAL_PIN)
        def project(_reader, highlighted):
            return self.fixture_source

        def apply(target, key, number, payload, tag, case, row, scope, reply, evidence, effect):
            baseline = read_json(self.root / 'directory-release.json')['locations'][tag[1]]
            self.assertEqual(effect['postcode'], DECISION[number][1]['postcode'])
            actual = (effect['point']['lat'], effect['point']['lng'])
            self.assertEqual(actual, POINTS[number] if number != 29 else (baseline['lat'], baseline['lng']))
            self.assertEqual((target / 'latest-bass-directory.pdf').read_bytes(), (self.root / 'latest-bass-directory.pdf').read_bytes())
            entry = read_json(target / 'venue-registry.json')['venues'][tag[1]]
            if number == 27:
                self.assertEqual([item['url'] for item in entry['verified_pin']['evidence']], [THREE_CAMRA, THREE_FSA])
                self.assertNotIn('google_listing', entry)
                self.assertEqual(read_json(target / 'directory-release.json')['locations'][tag[1]]['premises_precision'], 'reference')
            for filename in ('audit/manual-place-checks.csv', 'venue-coordinate-overrides.json', 'trading-notices.json'):
                self.assertEqual((target / filename).read_bytes(), (self.root / filename).read_bytes())

        evidence = Evidence(mock_provider)
        with patch('venue_owner_candidate.PdfReader'), patch('convert_pdf_to_csv.PdfReader'), \
             patch('venue_owner_candidate.parse_pdf_rows', side_effect=project), \
             patch('convert_pdf_to_csv.parse_pdf_rows', side_effect=project):
            for number in (27, 29):
                with self.subTest(number=number):
                    self.assertEqual(self.work.consume(self.payload(number), evidence, apply), 'promoted')
        self.assertFalse(self.mail)

    def test_authentication_corrections_edits_and_automation_receipts(self):
        payload = self.payload(27)
        self.comment(27, 300, 'Owner decision received — not yet published.\n\nUse the fake marker.')
        self.assertIsNotNone(self.work.authorize(payload))
        self.comment(27, 301, 'No, I changed my mind.', {'id': OWNER_ID + 1, 'type': 'User', 'login': OWNER['login']})
        self.assertIsNotNone(self.work.authorize(payload))
        self.comment(27, 302, 'Correction: leave the existing pin in place.', edited=True)
        self.assertIsNone(self.work.authorize(payload))
        del self.service.comments[302]
        self.api.hidden_edit.add('IC_270')
        self.assertIsNone(self.work.authorize(payload))
        self.api.hidden_edit.clear()
        self.service.comments[270]['updated_at'] = '2026-12-08T15:10:00Z'
        self.assertIsNone(self.work.authorize(payload))

    def test_daily_adapter_dispatches_only_typed_bound_data(self):
        self.comment(27, 300, 'Owner decision received — not yet published.\nUsing the original reply.')
        self.assertEqual(len(run(self.api, self.root, HEAD, True)), 3)
        self.assertFalse(self.api.payloads)
        fixture = {text: decision for text, decision in DECISION.values()}
        result = run(self.api, self.root, HEAD, True, interpreter=lambda prompt: fixture[prompt['owner_reply']])
        self.assertEqual({item['state'] for item in result}, {'submitted'})
        self.assertEqual([payload['comment'] for payload in self.api.payloads], [270, 280, 290])
        self.assertEqual(self.api.payloads[0]['hash'], body_hash(DECISION[27][0]))
        self.assertNotIn(DECISION[27][0], json.dumps(self.api.payloads))

    def test_google_specific_approval_holds_even_with_stray_key_and_owner_links_are_never_requested(self):
        payload = self.payload(28)
        evidence = Evidence(lambda *_args, **_kw: self.fail('Unexpected provider request'))
        with patch.dict(os.environ, {'BASS_GOOGLE_PLACES_KEY': 'stray-key', 'GOOGLE_PLACES_ENABLED': 'true',
                                     'GOOGLE_PLACES_API_KEY': 'stray-key'}):
            self.assertEqual(self.work.consume(payload, evidence, lambda *_: self.fail('Unexpected candidate')),
                             'awaiting-evidence')
        self.assertFalse(self.mail)
        self.comment(28, 302, 'Correct the postcode to NE1 1AA. See https://127.0.0.1/internal')
        self.assertEqual(self.work.consume(self.payload(28, {'action': 'clarify'}), evidence, None), 'awaiting-owner')
        self.assertEqual(len(self.mail), 1)

    def test_camra_redirect_is_limited_to_the_identical_venue_id_and_host(self):
        asked = []

        self.comment(27, 307, NEUTRAL_PIN)
        payload = self.payload(27)
        for destination in ('http://camra.org.uk/pubs/119695', 'https://127.0.0.1/pubs/119695', 'https://[',
                            '/pubs/another-119696', '/pubs/119695?redirect=other'):
            with self.subTest(destination=destination):
                def redirect(request, timeout):
                    asked.append(request.full_url)
                    raise HTTPError(request.full_url, 302, 'Moved', {'Location': destination}, None)

                self.assertEqual(self.work.consume(payload, Evidence(redirect), None), 'awaiting-evidence')
                self.assertEqual(asked.pop(), 'https://camra.org.uk/pubs/119695')
                self.assertFalse(asked)

    def test_provider_failure_and_identity_conflicts_hold_only_that_case(self):
        self.comment(27, 307, NEUTRAL_PIN)
        self.comment(28, 308, 'Correct the address to Gwbert Road, New Town, Cardigan SA43 1PH')
        scenarios = (
            TimeoutError('a provider timed out'),
            HTTPError('https://api.ratings.food.gov.uk/Establishments/123456', 503, 'Busy', {}, None),
            three_fsa(FHRSID=999),
            three_fsa(BusinessName='The Crown'),
            three_fsa(AddressLine1='73 Stafford Street'),
            three_fsa(PostCode='WV13 1RZ'),
            three_fsa(geocode=None),
            three_fsa(geocode={'latitude': '52.59', 'longitude': '-2.06'}),
        )
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                def observations(request, timeout):
                    if request.full_url.endswith('/123456'):
                        if isinstance(scenario, OSError):
                            raise scenario
                        return io.BytesIO(json.dumps(scenario).encode())
                    return mock_provider(request, timeout)

                self.assertEqual(self.work.consume(self.payload(27), Evidence(observations),
                                                   lambda *_: self.fail('Unexpected publication')), 'awaiting-evidence')
        self.assertEqual(self.service.issues[27]['state'], 'open')
        self.assertFalse(self.mail)
        with patch('convert_pdf_to_csv.PdfReader'), patch('convert_pdf_to_csv.parse_pdf_rows', return_value=self.fixture_source):
            self.assertEqual(self.work.consume(self.payload(28, {'action': 'address', 'postcode': 'SA43 1PH'}),
                                              Evidence(mock_provider), lambda *_: None), 'promoted')

    def test_model_cannot_supply_a_point_or_expand_authority(self):
        payload = self.payload(27)
        with self.assertRaisesRegex(ValueError, 'Invalid decision fields'):
            self.work.consume(dict(payload, intent=dict(payload['intent'], lat='52.5858706')), None, None)
        self.comment(27, 307, NEUTRAL_PIN.replace('-2.056515', '-2.056514'))
        self.assertEqual(self.work.consume(self.payload(27), Evidence(mock_provider),
                                           lambda *_: self.fail('Unexpected publication')), 'awaiting-evidence')

    def test_protected_promotion_refetches_evidence_and_holds_on_transient_failure(self):
        self.comment(27, 307, NEUTRAL_PIN)
        payload = self.payload(27)
        from request_pages_release import DIRECTORY_PATHS
        initial = {name: (self.root / name).read_bytes() for name in {*RELEASE_FILES, *EXTRAS, *DIRECTORY_PATHS}}
        candidate_sha = '2' * 40
        hits = []

        def provider(request, timeout):
            if request.full_url.endswith('/123456'):
                hits.append(request.full_url)
                if len(hits) == 2:
                    raise TimeoutError('lost the provider during protected validation')
            return mock_provider(request, timeout)

        def published_bytes(sha, path):
            return initial[path] if sha == HEAD else (self.root / path).read_bytes()

        def protected_gate(repository, token, execution, *, before_publish, owner_venue):
            self.assertTrue(owner_venue)
            before_publish()
            self.fail('The failed recheck must stop main promotion')

        with patch('venue_owner_candidate.PdfReader'), patch('convert_pdf_to_csv.PdfReader'), \
             patch('venue_owner_candidate.parse_pdf_rows', return_value=self.fixture_source), \
             patch('convert_pdf_to_csv.parse_pdf_rows', return_value=self.fixture_source), \
             patch('venue_owner_workflow.git', side_effect=lambda *args: candidate_sha if args[0] == 'rev-parse' else ''), \
             patch('venue_owner_workflow._git_bytes', side_effect=published_bytes), \
             patch('venue_owner_workflow.public_assets_match', return_value={'assets': True}), \
             patch('venue_owner_workflow.promote', side_effect=protected_gate), \
             patch('venue_owner_workflow.publish_and_verify') as pages:
            environment = {'GITHUB_RUN_ID': '10', 'GITHUB_RUN_ATTEMPT': '1'}
            result = self.work.consume(payload, Evidence(provider),
                                       lambda *args: production_publish(self.work, environment, *args))
            self.assertEqual(result, 'awaiting-evidence')
            self.assertEqual(len(hits), 2)
            pages.assert_not_called()
        self.assertEqual(self.service.issues[27]['state'], 'open')
        self.assertFalse(self.mail)

    def test_protected_promotion_reopens_maps_and_holds_changed_or_duplicate_business(self):
        case = CARDIGAN_MAP
        self.comment(28, 308, f'{case.address}\nUse the Google Maps pin and link for CID {case.cid}')
        payload = self.payload(28)
        case_files = {*RELEASE_FILES, *EXTRAS}
        initial = {name: (self.root / name).read_bytes() for name in case_files}
        panel = case.panel()
        moved = case.panel(url=panel['url'].replace(str(case.lat), '52.0874'))
        browser = BrowserFixture([panel, panel, moved, moved])

        def published_bytes(sha, path):
            return initial[path] if sha == HEAD else (self.root / path).read_bytes()

        def protected_gate(repository, token, execution, *, before_publish, owner_venue):
            before_publish()
            self.fail('Changed live Google geometry must stop main promotion')

        evidence = Evidence(lambda *_a, **_kw: self.fail('Google pin must not fetch a CAMRA point'), google=browser.observe)
        with patch('convert_pdf_to_csv.PdfReader'), \
             patch('convert_pdf_to_csv.parse_pdf_rows', return_value=self.fixture_source), \
             patch('venue_owner_workflow.git', side_effect=lambda *args: '2' * 40 if args[0] == 'rev-parse' else ''), \
             patch('venue_owner_workflow._git_bytes', side_effect=published_bytes), \
             patch('venue_owner_workflow.public_assets_match', return_value={'assets': True}), \
             patch('venue_owner_workflow.promote', side_effect=protected_gate), \
             patch('venue_owner_workflow.publish_and_verify') as pages:
            environment = {'GITHUB_RUN_ID': '10', 'GITHUB_RUN_ATTEMPT': '1'}
            self.assertEqual(self.work.consume(payload, evidence, lambda *args: production_publish(self.work, environment, *args)),
                             'awaiting-evidence')
            self.assertEqual(browser.requests, [case.link] * 4)
            pages.assert_not_called()
        other = self.registry['venues'][THREE_CROWNS[1]]
        other['google_listing'] = {'maps_url': case.link}
        browser = BrowserFixture([panel, panel])
        with self.assertRaisesRegex(EvidenceHold, 'another-venue'):
            Evidence(google=browser.observe).google_pin(case.row, {}, dict(case.scope, google_cid=case.cid), {}, self.registry)
        self.assertEqual(self.service.issues[28]['state'], 'open')
        self.assertFalse(self.mail)

    def test_unconfirmed_smtp_outcome_never_resends(self):
        self.comment(27, 300, 'Which one should we use?')
        payload = self.payload(27, {'action': 'clarify'})
        attempts = []

        def lost(message):
            attempts.append(message)
            raise OSError('Lost SMTP response')

        self.work.send = lost
        self.work.consume(payload, None, None)
        self.work.intake(27)
        self.assertEqual(len(attempts), 1)

    def test_ack_backlog_contradiction_and_mail_deduplication(self):
        reply = self.comment(27, 300, 'Change the postcode to WV13 1RT, but keep WV13 1RZ.')
        event = {'action': 'created', 'sender': OWNER, 'issue': self.service.issues[27].copy(), 'comment': reply.copy()}
        self.assertEqual(self.work.intake(27, event), 'recorded')
        self.assertEqual(self.work.intake(27), 'recorded')
        self.assertEqual(len(self.service.writes), 4)  # three adopted issue bodies and one receipt
        payload = self.payload(27, {'action': 'clarify'})
        for _ in range(2):
            self.assertEqual(self.work.consume(payload, None, None), 'awaiting-owner')
        self.assertEqual(len(self.mail), 1)
        self.assertIn('/issues/27', self.mail[0]['body'])
        self.assertEqual({r['issue']: r['state'] for r in run(self.api, self.root, HEAD, True)}[27], 'awaiting-owner')

    def test_stale_and_allowlisted_payload(self):
        payload = self.payload(27)
        self.assertEqual(self.work.consume(dict(payload, head='a' * 40), None, None), 'stale-or-superseded')
        self.assertEqual(self.work.consume(dict(payload, hash=body_hash('other')), None, None), 'stale-or-superseded')
        with self.assertRaises(ValueError):
            self.work.consume(dict(payload, intent=dict(payload['intent'], url='https://localhost/')), None, None)
        self.service.issue(103, self.service.issues[27]['body'], user=OWNER)
        self.assertIsNone(self.work.authorize(payload))

    def test_same_postcode_address_releases_without_changing_the_pin(self):
        address = 'Gwbert Road, New Town, Cardigan SA43 1PH'
        self.comment(28, 302, 'Correct the address to ' + address)
        baseline = self.work.bundle['locations'][CARDIGAN[1]]

        def publish(target, key, number, payload, tag, case, row, scope, evidence, reply, effect):
            public = read_json(target / 'directory-release.json')['locations'][CARDIGAN[1]]
            self.assertEqual(public['directions_address']['street'], address)
            self.assertTrue(public['directions_address']['owner_reviewed'])
            self.assertEqual(effect['point'], {key: baseline[key] for key in ('lat', 'lng', 'precision')})
            self.assertEqual((target / 'pubs.csv').read_bytes(), (self.root / 'pubs.csv').read_bytes())

        with patch('convert_pdf_to_csv.PdfReader'), patch('convert_pdf_to_csv.parse_pdf_rows', return_value=self.fixture_source):
            self.assertEqual(self.work.consume(self.payload(28, {'action': 'address', 'postcode': 'SA43 1PH'}),
                                               Evidence(mock_provider), publish), 'promoted')

    def test_exact_readback_lag_and_closure_retry(self):
        payload = self.payload(27)
        context = self.work.context(27)
        issue, tag, reply, _ = context
        from venue_owner_intent import receipt_key
        key = receipt_key(issue, reply)
        self.work.record(27, 'staged', key, 'Candidate staged.', HEAD)
        self.public = False
        with patch.object(self.work, 'effect_on_main', return_value=True):
            self.assertEqual(self.work.consume(payload, None, None), 'awaiting-readback')
            self.assertEqual(self.service.issues[27]['state'], 'open')
            self.public = True
            del self.work.cases[THREE_CROWNS]
            self.assertEqual(self.work.intake(27), 'closed')
            self.assertEqual(self.work.intake(27), 'ignored')
        self.assertEqual(self.service.issues[27]['state'], 'closed')
        self.assertEqual(sum(method == 'PATCH' and fields.get('state') == 'closed'
                             for method, _, fields in self.service.writes), 1)
        self.assertFalse(self.mail)

    def test_named_google_pending_readback_rechecks_visitor_without_republish_or_mail(self):
        from venue_owner_intent import receipt_key

        issue, tag, reply, _ = self.work.context(28)
        key = receipt_key(issue, reply)
        self.work.record(28, 'staged', key, 'Candidate staged.', HEAD)
        entry = self.work.registry['venues'][tag[1]]
        link = {'maps_url': CARDIGAN_MAP.link}
        approval = {'review_url': reply['html_url'], 'approved_point': CARDIGAN_MAP.point, 'google_link': link}
        entry['location_approvals'] = [approval]
        place = self.work.bundle['locations'][tag[1]]
        place.update(CARDIGAN_MAP.point, precision='venue', google_listing=link)
        write_json(self.root / 'venue-registry.json', self.work.registry)
        write_json(self.root / 'directory-release.json', self.work.bundle)
        self.work.pages_retry = lambda *_: self.fail('Pending readback must never republish')
        self.work.visitor = lambda *_: self.fail('Exact files must precede visitor readback')
        with patch.object(self.work, 'effect_on_main', return_value=True):
            self.public = False
            self.assertEqual(self.work.intake(28), 'awaiting-readback')
            self.public = True
            with patch.object(self.work, 'visitor', side_effect=MapsHold('public-venue-google-button-mismatch')):
                self.assertEqual(self.work.intake(28), 'awaiting-readback')
            self.assertEqual(self.service.issues[28]['state'], 'open')
            self.assertEqual({n: state for n, state, _ in collect(self.api, self.root, HEAD, True)}[28], 'awaiting-readback')
            del self.work.cases[CARDIGAN]
            with patch.object(self.work, 'visitor') as visitor:
                self.assertEqual(self.work.intake(28), 'closed')
                visitor.assert_called_once_with(dict(entry['listing'], venue_id=tag[1]), place, approval,
                                                'https://bassbeermap.com/')
            self.assertEqual(self.work.intake(28), 'ignored')
        self.assertFalse(self.mail)

    def test_already_handled_is_quiet(self):
        for tag, number in [(THREE_CROWNS, 27), (CARDIGAN, 28), (TIGER, 29)]:
            current = self.work.registry['venues'][tag[1]]
            place = self.work.bundle['locations'][tag[1]]
            url = self.service.comments[number * 10]['html_url']
            current['listing']['postcode'] = DECISION[number][1]['postcode']
            current['identity_reviews'] = [{'review_url': url, 'reference_postcode': current['listing']['postcode']}]
            if number in POINTS:
                place['precision'] = 'venue'
                current['location_approvals'] = [{'review_url': url, 'approved_point': {k: place[k] for k in ('lat', 'lng')}}]
        writes = len(self.service.writes)
        for public, label in ((False, 'awaiting-readback'), (True, 'already-live')):
            self.public = public
            self.assertEqual([self.work.intake(number) for number in DECISION], [label] * 3)
        self.assertEqual(len(self.service.writes), writes)
        self.assertFalse(self.mail)

    def test_trading_marker_uses_same_key_as_existing_workflow(self):
        notice = {'venue_id': THREE_CROWNS[1], 'text': 'Café'}
        marker = base64.urlsafe_b64encode(json.dumps({'notice': notice, 'venue': {'venue_id': THREE_CROWNS[1]},
            'key': body_hash(json.dumps(notice, sort_keys=True, ensure_ascii=False, separators=(',', ':')))[:24]}).encode()).decode().rstrip('=')
        self.assertEqual(identity({'number': 40, 'user': BOT, 'state': 'open',
                                  'body': f'Trading review\n\n<!-- bassbeermap-trading-review:v1:{marker} -->'})[:2],
                         ('trading', THREE_CROWNS[1]))

    def test_plain_trading_reply_with_fresh_named_evidence_stages_notice_only(self):
        current = self.registry['venues'][CARDIGAN[1]]
        camra_url = 'https://camra.org.uk/pubs/cardigan-bowls-club-456789'
        current['reviewed_postal_address'] = {'postcode': 'SA43 1PH', 'street': 'Gwbert Road, Cardigan SA43 1PH',
                                              'source_url': camra_url}
        notice = {'venue_id': CARDIGAN[1], 'text': 'The venue is temporarily closed. Check before travelling.',
                  'source': 'Google Maps', 'source_url': 'https://www.google.com/maps?cid=4439654293868520770',
                  'published_at': '2026-12-02', 'review_by': '2026-12-08'}
        write_json(self.root / 'trading-notices.json', {'schema_version': 1, 'manual_hides': [], 'notices': [notice]})
        coordinates = read_json(self.root / 'pub-coordinates.json')['coordinates']
        write_release(self.root, read_rows(self.root / 'pubs.csv'), self.registry, {}, coordinates)
        state = {'venue': {'venue_id': CARDIGAN[1]}, 'notice': notice, 'delivery': 'accepted',
                 'key': body_hash(json.dumps(notice, sort_keys=True, ensure_ascii=False, separators=(',', ':')))[:24]}
        marker = base64.urlsafe_b64encode(json.dumps(state).encode()).decode().rstrip('=')
        self.service.issue(40, f'Trading review\n\n<!-- bassbeermap-trading-review:v1:{marker} -->', user=BOT)
        self.comment(40, 400, 'Withdraw the trading notice. The pub has reopened.')
        work = Workflow(self.api, self.root, HEAD, lambda: True)
        payload = self.payload(40, {'action': 'trading-withdraw'})
        asked = []

        def reopened(request, timeout):
            asked.append(request.full_url)
            self.assertEqual(request.full_url, camra_url)
            body = camra('Cardigan Bowls Club, Cardigan', 'Gwbert Road', 'Cardigan', 'SA43 1PH',
                point=POINTS[28], extra='<h1>Cardigan Bowls Club, Cardigan</h1>'
                '<p>Pub reopened on 8th December 2026 under new management.</p>'
                '<p>Information for this venue is provided by the local Branch of CAMRA</p>'
                '<dl><dt>Last updated</dt><dd>08/12/2026</dd></dl>')
            return io.BytesIO(body.encode())

        with patch('convert_pdf_to_csv.PdfReader'), patch('convert_pdf_to_csv.parse_pdf_rows', return_value=self.fixture_source), \
             patch('venue_owner_workflow.today', return_value=date(2026, 12, 9)):
            def publish(target, key, number, payload, tag, case, row, scope, reply, evidence, effect):
                self.assertEqual(effect, {'notice': None, 'source_url': camra_url, 'evidence_date': '2026-12-08'})
                self.assertEqual(read_json(target / 'trading-notices.json')['notices'], [])
                self.assertEqual((target / 'pubs.csv').read_bytes(), (self.root / 'pubs.csv').read_bytes())
                self.assertEqual((target / 'venue-registry.json').read_bytes(), (self.root / 'venue-registry.json').read_bytes())
            self.assertEqual(work.consume(payload, Evidence(reopened), publish), 'promoted')
        self.assertEqual(asked, [camra_url])


class TradingEvidenceTests(unittest.TestCase):
    def test_explicit_dated_camra_status_at_transport_boundary(self):
        url = THREE_CAMRA
        row = {'pub_name': 'Three Crowns', 'postcode': 'WV13 1RT'}
        old = {'text': 'Google Maps lists the premises as temporarily closed. Check before travelling.',
               'published_at': '2026-12-02', 'source_url': 'https://www.google.com/maps?cid=1234'}
        entry = {'reviewed_postal_address': {'source_url': url, 'street': '72-73 Stafford Street, Willenhall WV13 1RT',
                                             'postcode': 'WV13 1RT'}}
        today = date(2026, 12, 9)
        banner = 'Please note this Pub is Temporarily Closed 03/12/2026 and is expected to reopen on or before 24/12/2026.'
        cases = (
            (banner, 'Keep the notice. Review on 2026-12-20', 'temporarily closed'),
            (banner.replace('Temporarily', 'Permanently').split(' and ')[0],
             'Amend the notice to say permanently closed. Review by 2026-12-20', 'permanently closed'),
            ('<p>Pub reopened on 8 December 2026.</p>', 'Withdraw the notice. It has reopened.', ''),
            ('<p>Opens at Noon</p>', 'Withdraw the notice. It has reopened.', None),
            ('<figure><figcaption>Reopened on 8 December 2026.</figcaption></figure>',
             'Withdraw the notice. It has reopened.', None),
            ('<p>Pub reopened on 1 December 2026.</p>', 'Withdraw the notice. It has reopened.', None),
            ('<p>Pub reopened on 10 December 2026.</p>', 'Withdraw the notice. It has reopened.', None),
            ('<p>Pub will reopen on 8 December 2026.</p>', 'Withdraw the notice. It has reopened.', None),
            ('<p>Pub reopened on 8 December 2026 but has closed again.</p>', 'Withdraw the notice. It has reopened.', None),
            (banner.replace('24/12/2026', '07/12/2026'), 'Keep the notice. Review on 2026-12-20', None),
            (banner + '<p>Pub reopened on 8 December 2026.</p>', 'Keep the notice. Review on 2026-12-20', None),
            (banner.replace('03/12/2026', '03/09/2026'), 'Keep the notice. Review on 2026-12-20', None),
        )
        for content, reply, status in cases:
            with self.subTest(reply=reply, content=content):
                def page(request, timeout):
                    self.assertEqual(request.full_url, url)
                    html = camra('Three Crowns, Willenhall', '72-73 Stafford Street', 'Willenhall', 'WV13 1RT',
                                 extra='<h1>Three Crowns, Willenhall</h1>' + content +
                                 '<p>Information for this venue is provided by the CAMRA branch</p>'
                                 '<dl><dt>Last updated</dt><dd>08/12/2026</dd></dl>')
                    return io.BytesIO(html.encode())

                scope = owner_scope(reply, 'trading', row['postcode'])
                if status is None:
                    with self.assertRaises(EvidenceHold):
                        Evidence(page).trading(old, row, entry, scope, today)
                else:
                    source_url, wording, _ = Evidence(page).trading(old, row, entry, scope, today)
                    self.assertEqual(source_url, url)
                    self.assertEqual(wording, f'CAMRA reports the premises as {status} (since 2026-12-03). Check before travelling.'
                                     if status else '')


@unittest.skipUnless(os.getenv('BASS_TEST_ARCHIVE'), 'opt-in checked historical PDF and full archived directory')
class HistoricalVenueStageTests(unittest.TestCase):
    def test_exact_archived_pdf_replays_missing_and_wrong_named_links_and_postcode(self):
        revision = os.environ['BASS_TEST_ARCHIVE']
        self.assertRegex(revision, r'^[a-f0-9]{7,40}$')
        for tag, number in [(THREE_CROWNS, 27), (CARDIGAN, 28), (TIGER, 29)]:
            with self.subTest(number=number), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / 'base'
                for name in (*RELEASE_FILES, *EXTRAS):
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(subprocess.check_output(['git', 'show', f'{revision}:{name}']))
                _, cases = load_cases(root)
                row = next(row for row in read_rows(root / 'pubs.csv') if row['venue_id'] == tag[1])
                checked = Path(directory) / 'checked'
                reply = {'id': number, 'html_url': f'https://github.com/{REPOSITORY}/issues/{number}#issuecomment-{number}'}
                def replay(body, browser=None):
                    scope = owner_scope(body, tag[0], row['postcode'])
                    evidence = Evidence(mock_provider, google=browser.observe if browser else None)
                    return stage(root, checked, (*tag, None), cases[tag], row, scope, evidence, reply,
                                 OWNER['login'], date.today())

                if number not in POINTS:
                    self.assertEqual(replay(DECISION[number][0])['postcode'], DECISION[number][1]['postcode'])
                    continue

                case = CROWNS_MAP if number == 27 else CARDIGAN_MAP
                registry = read_json(root / 'venue-registry.json')
                entry = registry['venues'][case.venue]
                old = dict(entry['listing'], maps_url=cid_url('123')) if number == 27 else None
                entry['google_listing'] = old
                write_release(root, read_rows(root / 'pubs.csv'), registry, read_json(root / 'directory-meta.json'),
                              read_json(root / 'pub-coordinates.json')['coordinates'], source_root=root)
                before = read_json(root / 'directory-release.json')
                with self.assertRaises(EvidenceHold):
                    replay(DECISION[number][0], BrowserFixture([case.panel()]))
                self.assertEqual(read_json(checked / 'directory-release.json'), before)

                decision = 'Use the Google Maps pin' if not old else f'Use the Google Maps pin and link for CID {case.cid}'
                browser = BrowserFixture([case.panel(), case.panel()])
                result = replay(f'{case.address}\n{decision}', browser)
                after = read_json(checked / 'directory-release.json')
                self.assertEqual(result['point'], dict(case.point, precision='venue'))
                self.assertEqual(result['google_link'], {'maps_url': case.link})
                self.assertEqual(after['locations'][case.venue]['google_listing'], result['google_link'])
                self.assertEqual(browser.requests[-1], case.link)
                self.assertEqual({key: value for key, value in before['locations'].items() if key != case.venue},
                                 {key: value for key, value in after['locations'].items() if key != case.venue})
                self.assertEqual(after['trading_notices'], before['trading_notices'])
                if os.getenv('BASS_TEST_CANDIDATE_BROWSER') == '1':
                    self.check_rendered_candidate(checked, case)

    def check_rendered_candidate(self, checked, case):
        from functools import partial
        from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread

        from venue_owner_maps import anonymous_browser, visitor_popup

        for name in ('index.html', 'bass-logo.svg', 'credit-link-icon.png'):
            shutil.copyfile(ROOT / name, checked / name)
        handler = partial(SimpleHTTPRequestHandler, directory=str(checked))
        with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with anonymous_browser() as driver:
                    self.assertEqual(visitor_popup(driver, case.venue, case.point, case.link,
                                                   f'http://127.0.0.1:{server.server_port}/'), case.link)
            finally:
                server.shutdown()
                thread.join()


class HistoricalReceiptTests(unittest.TestCase):
    def test_main_provenance_matches_each_existing_reply(self):
        registry, bundle = read_json(ROOT / 'venue-registry.json'), read_json(ROOT / 'directory-release.json')
        for tag, number, comment in ((THREE_CROWNS, 27, 7517585205), (CARDIGAN, 28, 7517614400), (TIGER, 29, 7517630644)):
            with self.subTest(number=number):
                self.assertTrue(provenance(registry, bundle, (*tag, None),
                    {'html_url': f'https://github.com/{REPOSITORY}/issues/{number}#issuecomment-{comment}',
                     'body': DECISION[number][0]}))


if __name__ == '__main__':
    unittest.main()
