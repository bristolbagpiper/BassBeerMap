"""Offline acceptance of the scoped directions policy and publisher readback."""

from datetime import date
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from bass_maps_cases import signatures
from bass_maps_followthrough import initial_state, journal_comment, read_journal
from bass_maps_owner import authorize_directions, directions_context, directions_key, review_directions
from convert_pdf_to_csv import PdfReader, parse_pdf_rows
from directory_release import read_json, read_rows, write_rows
import directions_policy as policy
from ingest_directory import stage_import
from tests.test_bass_maps_cases import MemoryIssues, public_at
from venue_owner_candidate import EXTRAS, RELEASE_FILES, stage
from venue_owner_evidence import Evidence, EvidenceHold, FSA_API
from venue_owner_maps import MapsHold, panel_address
from venue_owner_intent import OWNER_ID, REPOSITORY
from venue_owner_workflow import Workflow, main, production_publish
from venue_review_cases import BOT


ROOT = Path(__file__).resolve().parents[1]
CANDIDATE = 'b' * 40
MARKER = f'<!-- bass-maps-audit-case:{policy.VENUE}:named-listing -->'
ANCHOR = f'<!-- bass-maps-audit-record:v1:{policy.ISSUE_ID}:{policy.VENUE}:named-listing -->'
EVIDENCE = f'<!-- bass-maps-audit-evidence:v1:{policy.VENUE}:named-listing:{"c" * 64} -->'
GOOGLE_PANEL = {'url': 'https://www.google.com/maps/place/The+Waveney/@52.474,1.71,15z',
                'namedBusinessPanel': True, 'h1': ['The Waveney'], 'category': 'Pub',
                'addressButtons': [{'label': 'Address: 132-134 Bridge Road, Lowestoft NR33 9JT'}]}
CONTACT_FALLBACK_AGES = {policy.OPERATOR: '4909', policy.OPERATOR_CONTACT: '8'}


def provider_fixture(*, panels=(), fsa_code=policy.POSTCODE, camra_code=policy.POSTCODE, ages=None, pages=None):
    address = '<address>132-134 Bridge Road<br>Lowestoft<br>NR33 9JT</address>'
    fsa = {'FHRSID': int(policy.FSA_ID), 'BusinessName': 'The Waveney', 'AddressLine1': '132 - 134 Bridge Road',
           'AddressLine2': 'Lowestoft', 'AddressLine3': 'Suffolk', 'PostCode': fsa_code}
    camra = {'@type': 'BarOrPub', 'name': 'Waveney, Oulton Broad - Live Sport and Music',
             'geo': {'latitude': 52.473223, 'longitude': 1.709892},
             'address': {'postalCode': camra_code, 'streetAddress': '132-134 Bridge Rd', 'addressLocality': 'Oulton Broad'}}
    bodies = {policy.OPERATOR: '<title>The Waveney | Craft Union</title><h1>Welcome to The Waveney</h1>' + address,
              policy.OPERATOR_CONTACT: '<title>Contact the Waveney | Craft Union</title><h1>Contact us</h1>' + address,
              FSA_API + policy.FSA_ID: json.dumps(fsa),
              policy.CAMRA: f'<script type="application/ld+json">{json.dumps(camra)}</script>'}
    bodies.update(pages or {})

    def opener(request, **_):
        url = request.full_url
        response = BytesIO(bodies[url].encode())
        response.geturl = lambda: url
        response.headers = {'Age': (ages or {}).get(url, '0')}
        return response

    return Evidence(opener=opener,
                    postal_panels=lambda row, cids: [address for p in panels if (address := panel_address(p, row))])


class DirectionsPolicyTests(unittest.TestCase):
    def setUp(self):
        release, bundle, registry = public_at(ROOT)
        self.api = MemoryIssues(release['source_commit'])
        self.issue = self.api.seed(policy.ISSUE, MARKER, BOT)
        self.issue['id'] = policy.ISSUE_ID
        self.api.add_comment(policy.ISSUE, f'{ANCHOR}\n{EVIDENCE}', BOT)
        self.api.seed(56, 'Unrelated case', BOT)
        self.public = True
        self.work = Workflow(self.api, ROOT, self.api.commit, lambda: self.public,
                             send=lambda *_: self.fail('Directions workflow attempted email'),
                             directions_visitor=lambda *_: self.fail('Readback attempted before publication'))
        self.work.effect_on_main = lambda sha, tag, key, **kwargs: (
            (sha, tag[:2], key, kwargs) == (CANDIDATE, ('maps-audit', policy.VENUE), directions_key(), {'policy': True}))
        self.day = date.today()
        self.row = dict(registry['venues'][policy.VENUE]['listing'], venue_id=policy.VENUE)
        self.location = bundle['locations'][policy.VENUE]

    def seed_journal(self):
        binding = signatures(self.row, self.location)['binding_signature']
        state = initial_state(self.issue, [policy.VENUE, binding, None, 0, []], self.row, self.location,
                              self.work.registry['venues'][policy.VENUE], None)
        state['status'] = 'publisher_review'
        self.api.add_comment(policy.ISSUE, journal_comment(state), BOT)
        return state

    def test_exact_candidate_and_next_import(self):
        self.seed_journal()
        assets = (*RELEASE_FILES, *EXTRAS)
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            retained = parent / 'candidate'

            def publish(target, key, number, payload, tag, case, row, scope, reply, evidence, effect):
                self.assertEqual((key, number, tag, case, row, reply),
                                 (directions_key(), 55, ('maps-audit', policy.VENUE, None), None, self.row, None))
                self.assertEqual(authorize_directions(self.work, payload)[2], scope)
                self.assertIsNone(authorize_directions(self.work, dict(payload, issue=56)))
                self.assertEqual(effect['directions_address']['postcode'], policy.POSTCODE)
                retained.mkdir()
                for name in assets:
                    dest = retained / name
                    dest.parent.mkdir(exist_ok=True, parents=True)
                    dest.write_bytes((target / name).read_bytes())
                return 'staged'

            evidence = provider_fixture(ages=CONTACT_FALLBACK_AGES)
            self.assertEqual(review_directions(self.work, evidence, publish, self.day), 'staged')
            self.assertEqual({name for name in assets if (retained / name).read_bytes() != (ROOT / name).read_bytes()},
                             {'directory-release.json', 'venue-registry.json'})
            candidate = read_json(retained / 'directory-release.json')
            location = candidate['locations'][policy.VENUE]
            self.assertEqual(candidate['locations'], dict(self.work.bundle['locations'], **{policy.VENUE: location}))
            self.assertEqual({k: v for k, v in location.items() if k != 'directions_address'}, self.location)
            self.assertEqual(candidate['rows'], self.work.bundle['rows'])
            postal = read_json(retained / 'venue-registry.json')['venues'][policy.VENUE]['reviewed_postal_address']
            self.assertEqual(postal['sources']['operator']['url'], policy.OPERATOR_CONTACT)
            self.assertEqual(next(r['postcode'] for r in read_rows(retained / 'pubs.csv') if r['venue_id'] == policy.VENUE),
                             policy.DIRECTORY_POSTCODE)
            source = parent / 'source.csv'
            raw = parse_pdf_rows(PdfReader(str(retained / 'latest-bass-directory.pdf')), [])
            self.assertEqual(next(r['postcode'] for r in raw if r['pub_name'] == policy.NAME), policy.DIRECTORY_POSTCODE)
            write_rows(source, raw)
            imported = parent / 'import'
            result = stage_import(source, retained, imported, check_sources=False)
            self.assertTrue(result['valid'], result)
            self.assertEqual(read_json(imported / 'directory-release.json')['locations'], candidate['locations'])
            self.assertEqual(read_json(imported / 'venue-registry.json')['venues'][policy.VENUE]['reviewed_postal_address'],
                             read_json(retained / 'venue-registry.json')['venues'][policy.VENUE]['reviewed_postal_address'])

    def test_only_readback_settles_postcode_and_repeat_is_quiet(self):
        baseline = self.seed_journal()
        with TemporaryDirectory() as temporary:
            target = Path(temporary)
            stage(ROOT, target, ('maps-audit', policy.VENUE, None), None, self.row,
                  {'action': 'automatic-directions', 'cids': []}, provider_fixture(), None, None, self.day)
            self.work.bundle = read_json(target / 'directory-release.json')
            self.work.registry = read_json(target / 'venue-registry.json')
        self.work.head = self.api.commit = CANDIDATE
        self.work.binding_time = lambda _: self.day.isoformat() + 'T00:00:00Z'
        self.work.record(55, 'staged', directions_key(), 'Directions policy candidate', CANDIDATE)
        self.public = False
        publish = lambda *_: self.fail('The policy tried to publish twice')
        evidence = object()
        self.assertEqual(review_directions(self.work, evidence, publish, self.day), 'awaiting-exact-release-assets')
        self.public = True
        with patch.object(self.work, 'directions_visitor', side_effect=MapsHold('missing source field')):
            self.assertIn('awaiting-rendered-directions', review_directions(self.work, evidence, publish, self.day))
        self.assertEqual(read_journal(self.issue, self.api.comments, policy.VENUE), baseline)
        with patch.object(self.work, 'directions_visitor') as visited:
            self.assertEqual(review_directions(self.work, evidence, publish, self.day), 'directions-verified-case-open')
            visited.assert_called_once()
        after = read_journal(self.issue, self.api.comments, policy.VENUE)
        self.assertEqual(after['fields'], dict(baseline['fields'], postal_directions='directions_readback'))
        self.assertEqual(after['directions_policy_readback']['candidate'], CANDIDATE)
        self.assertEqual(after['directions_policy_readback']['sources']['operator']['url'], policy.OPERATOR)
        self.assertEqual(self.issue['state'], 'open')
        writes = list(self.api.writes)
        self.assertEqual(review_directions(self.work, evidence, publish, self.day), 'directions-already-verified')
        self.assertEqual(writes, self.api.writes)
        self.assertTrue(all(method == 'POST' and route == '/55/comments' for method, route in writes))
        self.assertTrue(all(route.startswith('/55') for route in self.api.reads))

    def test_protected_gate_rechecks_a_changed_google_panel(self):
        self.api.token = 'offline-fixture'
        initial = {name: (ROOT / name).read_bytes()
                   for name in (*RELEASE_FILES, *EXTRAS, 'audit/closed-review-decisions.json')}
        conflict = dict(GOOGLE_PANEL, addressButtons=[{'label': 'Address: 132-134 Bridge Rd, Lowestoft NR32 3LN'}])
        evidence = provider_fixture(ages=CONTACT_FALLBACK_AGES)
        updated = provider_fixture(panels=(conflict,), ages=CONTACT_FALLBACK_AGES)
        base_opener = evidence.opener
        base_panels = evidence.postal_panels
        rechecking = False
        with TemporaryDirectory() as temporary:
            root = self.work.root = Path(temporary)
            for name, contents in initial.items():
                path = root / name
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_bytes(contents)

            def protected_gate(repository, token, execution, *, before_publish, owner_venue):
                nonlocal rechecking
                self.assertTrue(owner_venue)
                rechecking = True
                before_publish()
                self.fail('Protected promotion accepted a changed Google address')

            def fetch(request, **options):
                opener = updated.opener if rechecking else base_opener
                return opener(request, **options)

            def panels(row, cids):
                lookup = updated.postal_panels if rechecking else base_panels
                return lookup(row, cids)

            env = {'GITHUB_RUN_ID': '10', 'GITHUB_RUN_ATTEMPT': '1'}
            with patch.object(evidence, 'opener', side_effect=fetch) as checked, \
                    patch.object(evidence, 'postal_panels', side_effect=panels), \
                    patch('venue_owner_workflow.git', side_effect=lambda *args: CANDIDATE if args[0] == 'rev-parse' else ''), \
                    patch('venue_owner_workflow._git_bytes', side_effect=lambda _, name: initial[name]), \
                    patch('venue_owner_workflow.public_assets_match', return_value={'assets': True}), \
                    patch('venue_owner_workflow.promote', side_effect=protected_gate), \
                    patch('venue_owner_workflow.publish_and_verify') as publish_pages:
                result = review_directions(self.work, evidence, lambda *args: production_publish(self.work, env, *args), self.day)
                publish_pages.assert_not_called()
                urls = [call.args[0].full_url for call in checked.call_args_list]
                self.assertEqual([url for url in urls if url in policy.OPERATOR_URLS], list(policy.OPERATOR_URLS) * 2)
        self.assertIn('directions-evidence-held: operator-google-named-panel-postcode-disagreement', result)
        self.assertEqual(self.issue['state'], 'open')
        self.assertIsNone(read_journal(self.issue, self.api.comments, policy.VENUE))

    def test_contact_fallback_is_only_for_stale_homepage(self):
        scenarios = (
            ({policy.OPERATOR: '300'}, {}, policy.OPERATOR, None, [policy.OPERATOR]),
            (CONTACT_FALLBACK_AGES, {}, policy.OPERATOR_CONTACT, None, list(policy.OPERATOR_URLS)),
            ({policy.OPERATOR: '4909', policy.OPERATOR_CONTACT: '301'}, {}, None,
             'operator-homepage-and-contact-stale-evidence-response', list(policy.OPERATOR_URLS)),
            ({policy.OPERATOR: 'invalid'}, {}, None, 'stale-evidence-response', [policy.OPERATOR]),
            ({}, {policy.OPERATOR: '<h1>The Waveney</h1>'}, None,
             'operator-address-missing-or-ambiguous', [policy.OPERATOR]),
            (CONTACT_FALLBACK_AGES, {policy.OPERATOR_CONTACT: '<h1>Contact another pub</h1>'}, None,
             'operator-named-premises-missing', list(policy.OPERATOR_URLS)),
        )
        for ages, pages, source, reason, expected_urls in scenarios:
            with self.subTest(ages=ages, reason=reason):
                evidence = provider_fixture(ages=ages, pages=pages)
                with patch.object(evidence, 'opener', wraps=evidence.opener) as opener:
                    if reason:
                        with self.assertRaisesRegex(EvidenceHold, f'^{reason}$'):
                            evidence.directions_sources(self.row, [])
                    else:
                        sources = evidence.directions_sources(self.row, [])
                        self.assertEqual(sources['operator']['url'], source)
                urls = [call.args[0].full_url for call in opener.call_args_list]
                self.assertEqual(urls[:len(expected_urls)], expected_urls)
                self.assertNotIn(policy.OPERATOR_CONTACT, urls[len(expected_urls):])
                if reason:
                    self.assertEqual(urls, expected_urls)

    def test_stale_independent_sources_are_unavailable_and_fresh_conflicts_hold(self):
        fsa_url = FSA_API + policy.FSA_ID
        conflict = dict(GOOGLE_PANEL, addressButtons=[{'label': 'Address: 132-134 Bridge Rd, Lowestoft NR32 3LN'}])
        fsa_stale = {fsa_url: '301'}
        both_stale = {fsa_url: '301', policy.CAMRA: '301'}
        sources = provider_fixture(ages=fsa_stale, fsa_code=policy.DIRECTORY_POSTCODE).directions_sources(self.row, [])
        self.assertEqual(sources['fsa'], {'status': 'unavailable'})
        self.assertEqual(sources['camra']['url'], policy.CAMRA)
        with self.assertRaisesRegex(EvidenceHold, 'operator-camra-postcode-disagreement'):
            provider_fixture(ages=fsa_stale, camra_code=policy.DIRECTORY_POSTCODE).directions_sources(self.row, [])
        with self.assertRaisesRegex(EvidenceHold, 'directions-needs-independent-address-corroboration'):
            provider_fixture(ages=both_stale).directions_sources(self.row, [])
        sources = provider_fixture(ages=both_stale, panels=(GOOGLE_PANEL,)).directions_sources(self.row, [])
        self.assertEqual(sources['camra'], {'status': 'unavailable'})
        self.assertEqual(sources['google']['status'], 'agrees')
        with self.assertRaisesRegex(EvidenceHold, 'operator-google-named-panel-postcode-disagreement'):
            provider_fixture(ages=both_stale, panels=(conflict,)).directions_sources(self.row, [])

    def test_only_explicit_named_panel_address_counts_and_disagreement_holds(self):
        label_only = dict(GOOGLE_PANEL, url='https://www.google.com/maps/place/Waveney+NR32+3LN', addressButtons=[])
        search_only = dict(GOOGLE_PANEL, url='https://www.google.com/maps/search?q=Waveney')
        sources = provider_fixture(panels=(label_only, search_only)).directions_sources(self.row, [])
        self.assertEqual(sources['google'], {'status': 'unavailable'})
        sources = provider_fixture(panels=(GOOGLE_PANEL,)).directions_sources(self.row, [])
        self.assertEqual(sources['google']['status'], 'agrees')
        self.assertEqual(sources['google']['postcode'], policy.POSTCODE)
        conflict = dict(GOOGLE_PANEL, addressButtons=[{'label': 'Address: 132-134 Bridge Rd, Lowestoft NR32 3LN'}])
        with self.assertRaisesRegex(EvidenceHold, 'operator-google-named-panel-postcode-disagreement'):
            provider_fixture(panels=(GOOGLE_PANEL, conflict)).directions_sources(self.row, [])
        with self.assertRaisesRegex(EvidenceHold, 'operator-fsa-postcode-disagreement'):
            provider_fixture(fsa_code=policy.DIRECTORY_POSTCODE).directions_sources(self.row, [])
        with self.assertRaisesRegex(EvidenceHold, 'operator-camra-postcode-disagreement'):
            provider_fixture(camra_code=policy.DIRECTORY_POSTCODE).directions_sources(self.row, [])

    def test_immutable_case_and_exact_saved_building_are_required(self):
        self.issue['id'] = policy.ISSUE_ID + 1
        self.assertIsNone(directions_context(self.work))
        self.issue['id'] = policy.ISSUE_ID
        self.work.bundle['locations'][policy.VENUE]['lat'] += 0.001
        result = review_directions(self.work, object(), lambda *_: self.fail('Wrong building accepted'), self.day)
        self.assertEqual(result, 'automatic-directions-scope-held')
        self.assertEqual(self.api.writes, [])

    def test_dispatch_only_enters_the_single_case_mode(self):
        with TemporaryDirectory() as temporary:
            event_path = Path(temporary) / 'event.json'
            event = {'repository': {'full_name': REPOSITORY}, 'sender': {'id': OWNER_ID},
                     'inputs': {'directions_issue': '55', 'delivery_resolution': 'none'}}
            env = {'GITHUB_EVENT_PATH': str(event_path), 'GITHUB_REPOSITORY': REPOSITORY,
                   'GITHUB_REF': 'refs/heads/main', 'GITHUB_REPOSITORY_OWNER_ID': str(OWNER_ID),
                   'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_RUN_ATTEMPT': '1',
                   'GITHUB_ACTOR_ID': str(OWNER_ID), 'GH_TOKEN': 'offline-fixture'}
            with patch('sys.argv', ['venue_owner_workflow.py', 'directions']), patch('venue_owner_workflow.BassGitHub'), \
                    patch('venue_owner_workflow.git', return_value=self.work.head), \
                    patch('venue_owner_workflow.workflow_at', return_value=self.work), \
                    patch('bass_maps_owner.review_directions', return_value='directions-already-verified') as scoped:
                for extra in ({'directions_issue': '56'}, {'owner_decision': 'other'}, {'issue_number': '56'},
                              {'delivery_resolution': 'confirm_sent'}):
                    event_path.write_text(json.dumps(dict(event, inputs=dict(event['inputs'], **extra))), encoding='utf-8')
                    with self.assertRaisesRegex(ValueError, 'original case #55 alone'):
                        main(env)
                event_path.write_text(json.dumps(event), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'repository owner'):
                    main(dict(env, GITHUB_ACTOR_ID='999'))
                scoped.assert_not_called()
                self.assertEqual(main(env), 0)
                scoped.assert_called_once()
                self.assertEqual(self.api.reads, [])

    def test_scheduled_directions_publication_skips_the_ordinary_batch(self):
        with TemporaryDirectory() as temporary:
            event = Path(temporary) / 'event.json'
            output = Path(temporary) / 'output.txt'
            event.write_text('{}', encoding='utf-8')
            env = {'GITHUB_EVENT_PATH': str(event), 'GITHUB_REPOSITORY': REPOSITORY,
                   'GITHUB_REF': 'refs/heads/main', 'GITHUB_REPOSITORY_OWNER_ID': str(OWNER_ID),
                   'GITHUB_EVENT_NAME': 'schedule', 'GH_TOKEN': 'offline-fixture', 'GITHUB_OUTPUT': str(output)}
            with patch('sys.argv', ['venue_owner_workflow.py', 'intake']), \
                    patch('venue_owner_workflow.BassGitHub', return_value=self.api), \
                    patch('venue_owner_workflow.git', return_value=self.work.head), \
                    patch('venue_owner_workflow.workflow_at', return_value=self.work), \
                    patch('venue_owner_workflow.production_publish', return_value='awaiting-rendered-directions'), \
                    patch('bass_maps_owner.review_directions', side_effect=lambda _, __, publish, ___: publish()):
                main(env)
            self.assertEqual(output.read_text(encoding='utf-8'), 'directions_only=true\n')
            self.assertEqual(self.api.reads, [])
