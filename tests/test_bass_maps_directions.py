"""Offline acceptance of the scoped directions policy and publisher readback."""

from datetime import date, datetime, timedelta, timezone
from email.message import Message
from email.utils import format_datetime
from io import BytesIO
import json
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from bass_maps_cases import signatures
from bass_maps_followthrough import initial_state, journal_comment, read_journal
from bass_maps_owner import authorize_directions, directions_context, directions_key, review_directions
from convert_pdf_to_csv import PdfReader, parse_pdf_rows
from directory_release import build_bundle, read_json, read_rows, write_json, write_rows
import directions_policy as policy
from ingest_directory import stage_import
from tests.test_bass_maps_cases import MemoryIssues, public_at
from venue_owner_candidate import EXTRAS, RELEASE_FILES, stage
from venue_owner_evidence import Evidence, EvidenceHold, FSA_API, StaleEvidence, check_directions_freshness
from venue_owner_maps import MapsHold, panel_address
from venue_owner_intent import OWNER_ID, REPOSITORY, receipts
from venue_owner_workflow import Workflow, main, production_publish
from venue_review_cases import BOT


ROOT = Path(__file__).resolve().parents[1]
CANDIDATE = 'b' * 40
FAILED_CANDIDATE = 'd' * 40
STAGING_FILES = (*RELEASE_FILES, *EXTRAS, 'audit/closed-review-decisions.json')
MARKER = f'<!-- bass-maps-audit-case:{policy.VENUE}:named-listing -->'
ANCHOR = f'<!-- bass-maps-audit-record:v1:{policy.ISSUE_ID}:{policy.VENUE}:named-listing -->'
EVIDENCE = f'<!-- bass-maps-audit-evidence:v1:{policy.VENUE}:named-listing:{"c" * 64} -->'
GOOGLE_PANEL = {'url': 'https://www.google.com/maps/place/The+Waveney/@52.474,1.71,15z',
                'namedBusinessPanel': True, 'h1': ['The Waveney'], 'category': 'Pub',
                'addressButtons': [{'label': 'Address: 132-134 Bridge Road, Lowestoft NR33 9JT'}]}
CONTACT_FALLBACK_AGES = {policy.OPERATOR: '86401', policy.OPERATOR_CONTACT: '8'}


def provider_fixture(*, panels=(), fsa_code=policy.POSTCODE, camra_code=policy.POSTCODE, ages=None, dates=None, pages=None):
    address = '<address>132-134 Bridge Road<br>Lowestoft<br>NR33 9JT</address>'
    fsa = {'FHRSID': int(policy.FSA_ID), 'BusinessName': 'The Waveney', 'AddressLine1': '132 - 134 Bridge Road',
           'AddressLine2': 'Lowestoft', 'AddressLine3': 'Suffolk', 'PostCode': fsa_code}
    camra = {'@type': 'BarOrPub', 'name': 'Waveney, Oulton Broad - Live Sport and Music',
             'geo': {'latitude': 52.473223, 'longitude': 1.709892},
             'address': {'postalCode': camra_code, 'streetAddress': '132-134 Bridge Rd', 'addressLocality': 'Oulton Broad'}}
    camra_html = f'<script type="application/ld+json">{json.dumps(camra)}</script>'
    bodies = {policy.OPERATOR: '<title>The Waveney | Craft Union</title><h1>Welcome to The Waveney</h1>' + address,
              policy.OPERATOR_CONTACT: '<title>Contact the Waveney | Craft Union</title><h1>Contact us</h1>' + address,
              FSA_API + policy.FSA_ID: json.dumps(fsa),
              policy.CAMRA: camra_html, policy.CAMRA_CANONICAL: camra_html}
    bodies.update(pages or {})

    def opener(request, **_):
        url = request.full_url
        response = BytesIO(bodies[url].encode())
        response.geturl = lambda: url
        response.headers = {'Age': (ages or {}).get(url, '0')}
        if dates and url in dates:
            response.headers['Date'] = dates[url]
        return response

    return Evidence(opener=opener,
                    postal_panels=lambda row, cids: [address for p in panels if (address := panel_address(p, row))])


class DirectionsFreshnessTests(unittest.TestCase):
    def test_effective_age_uses_the_older_indication_at_exact_boundaries(self):
        now = datetime(2026, 12, 10, 10, tzinfo=timezone.utc)
        old = format_datetime(now - timedelta(hours=24), usegmt=True)
        stale = format_datetime(now - timedelta(seconds=86401), usegmt=True)
        for headers in ({'Age': '86400'}, {'Date': old}, {'Age': '86400', 'Date': old},
                        {'Age': '4909', 'Date': old}, {'Age': '0'}):
            with self.subTest(headers=headers):
                check_directions_freshness(headers, now=now)
        for headers in ({'Age': '86401'}, {'Date': stale}, {'Age': '0', 'Date': stale},
                        {'Age': '86401', 'Date': old}):
            with self.subTest(headers=headers), self.assertRaises(StaleEvidence):
                check_directions_freshness(headers, now=now)
        with self.assertRaises(StaleEvidence):
            check_directions_freshness({'Date': old}, now=now + timedelta(microseconds=1))

    def test_bad_or_missing_headers_are_rejected(self):
        now = datetime(2026, 12, 10, 10, tzinfo=timezone.utc)
        future = format_datetime(now + timedelta(seconds=1), usegmt=True)
        for headers, reason in (({}, 'missing-directions-freshness-headers'),
                                ({'Age': '0', 'Date': future}, 'future-directions-date-header'),
                                ({'Age': '-1', 'Date': format_datetime(now, usegmt=True)}, 'invalid-directions-age-header'),
                                ({'Age': '0', 'Date': 'bad'}, 'invalid-directions-date-header'),
                                ({'Age': '0', 'Date': 'Wed, 10 Dec 2026 10:00:00 GMT'}, 'invalid-directions-date-header')):
            with self.subTest(headers=headers), self.assertRaisesRegex(EvidenceHold, f'^{reason}$'):
                check_directions_freshness(headers, now=now)
        for name, value in (('Age', '0'), ('Date', format_datetime(now, usegmt=True))):
            duplicate = Message()
            duplicate[name] = value
            duplicate[name] = value
            with self.subTest(name=name), self.assertRaisesRegex(EvidenceHold, 'duplicate-directions-freshness-header'):
                check_directions_freshness(duplicate, now=now)


class DirectionsIssues(MemoryIssues):
    def request(self, method, endpoint, payload=None):
        if method == 'PATCH' and endpoint.startswith('/comments/'):
            comment_id = int(endpoint.rsplit('/', 1)[1])
            comment = next(item for item in self.comments if item['id'] == comment_id)
            self.writes.append((method, endpoint))
            comment.update(payload)
            return dict(comment)
        return super().request(method, endpoint, payload)


class DirectionsPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = TemporaryDirectory(prefix='waveney-predecision-')
        cls.addClassCleanup(temporary.cleanup)
        cls.predecision = root = Path(temporary.name)
        for name in STAGING_FILES:
            path = root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            copyfile(ROOT / name, path)

        # Use the current directory as the import corpus and explicitly set Waveney's decision state.
        registry = read_json(root / 'venue-registry.json')
        registry['venues'][policy.VENUE].pop('reviewed_postal_address', None)
        bundle = build_bundle(read_rows(root / 'pubs.csv'), read_json(root / 'directory-meta.json'),
                              read_json(root / 'pub-coordinates.json')['coordinates'],
                              read_json(root / 'coordinate-verification.json'),
                              read_json(root / 'trading-notices.json'), registry)
        write_json(root / 'venue-registry.json', registry)
        write_json(root / 'directory-release.json', bundle)

    def setUp(self):
        release, bundle, registry = public_at(self.predecision)
        self.api = DirectionsIssues(release['source_commit'])
        self.issue = self.api.seed(policy.ISSUE, MARKER, BOT)
        self.issue['id'] = policy.ISSUE_ID
        self.api.add_comment(policy.ISSUE, f'{ANCHOR}\n{EVIDENCE}', BOT)
        self.api.seed(56, 'Unrelated case', BOT)
        self.public = True
        self.work = Workflow(self.api, self.predecision, self.api.commit, lambda: self.public,
                             send=lambda *_: self.fail('Directions workflow attempted email'),
                             directions_visitor=lambda *_: self.fail('Readback attempted before publication'))
        self.work.effect_on_main = lambda sha, tag, key, **kwargs: (
            (sha, tag[:2], key, kwargs) == (CANDIDATE, ('maps-audit', policy.VENUE), directions_key(), {'policy': True}))
        self.day = date.today()
        self.row = dict(registry['venues'][policy.VENUE]['listing'], venue_id=policy.VENUE)
        self.location = bundle['locations'][policy.VENUE]
        self.assertNotIn('directions_address', self.location)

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
            self.assertEqual({name for name in assets if (retained / name).read_bytes() != (self.predecision / name).read_bytes()},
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
        temporary = TemporaryDirectory(prefix='waveney-postdecision-')
        self.addCleanup(temporary.cleanup)
        postdecision = Path(temporary.name)
        stage(self.predecision, postdecision, ('maps-audit', policy.VENUE, None), None, self.row,
              {'action': 'automatic-directions', 'cids': []}, provider_fixture(), None, None, self.day)
        self.work.record(55, 'staged', directions_key(), 'Directions policy candidate', CANDIDATE)
        self.api.commit = CANDIDATE
        published = Workflow(self.api, postdecision, CANDIDATE, lambda: self.public,
                             send=self.work.send, directions_visitor=self.work.directions_visitor,
                             binding_time=lambda _: self.day.isoformat() + 'T00:00:00Z')
        published.effect_on_main = self.work.effect_on_main
        self.public = False
        publish = lambda *_: self.fail('The policy tried to publish twice')
        evidence = object()
        self.assertEqual(review_directions(published, evidence, publish, self.day), 'awaiting-exact-release-assets')
        self.public = True
        with patch.object(published, 'directions_visitor', side_effect=MapsHold('missing source field')):
            self.assertIn('awaiting-rendered-directions', review_directions(published, evidence, publish, self.day))
        self.assertEqual(read_journal(self.issue, self.api.comments, policy.VENUE), baseline)
        with patch.object(published, 'directions_visitor') as visited:
            self.assertEqual(review_directions(published, evidence, publish, self.day), 'directions-verified-case-open')
            visited.assert_called_once()
        after = read_journal(self.issue, self.api.comments, policy.VENUE)
        self.assertEqual(after['fields'], dict(baseline['fields'], postal_directions='directions_readback'))
        self.assertEqual(after['directions_policy_readback']['candidate'], CANDIDATE)
        self.assertEqual(after['directions_policy_readback']['sources']['operator']['url'], policy.OPERATOR)
        self.assertEqual(self.issue['state'], 'open')
        writes = list(self.api.writes)
        self.assertEqual(review_directions(published, evidence, publish, self.day), 'directions-already-verified')
        self.assertEqual(writes, self.api.writes)
        self.assertTrue(all(method == 'POST' and route == '/55/comments' for method, route in writes))
        self.assertTrue(all(route.startswith('/55') for route in self.api.reads))

    def run_protected_publisher(self, evidence, updated):
        self.api.token = 'offline-fixture'
        initial = {name: (self.predecision / name).read_bytes() for name in STAGING_FILES}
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
                self.api.commit = CANDIDATE

            def published_bytes(sha, name):
                return (root / name).read_bytes() if sha == CANDIDATE else initial[name]

            def checkout_candidate(api, sha):
                def read_directions(row, location, postal, site):
                    self.assertEqual(location['directions_address']['postcode'], policy.POSTCODE)
                    self.assertEqual(postal['checked_at'], self.day.isoformat())

                after = Workflow(api, root, sha, lambda: True, directions_visitor=read_directions)
                after.effect_on_main = self.work.effect_on_main
                return after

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
                    patch('venue_owner_workflow._git_bytes', side_effect=published_bytes), \
                    patch('venue_owner_workflow.public_assets_match', return_value={'assets': True}), \
                    patch('venue_owner_workflow.promote', side_effect=protected_gate), \
                    patch('venue_owner_workflow.today', return_value=self.day + timedelta(days=1)), \
                    patch('venue_owner_workflow.workflow_at', side_effect=checkout_candidate), \
                    patch('venue_owner_workflow.publish_and_verify') as publish_pages:
                result = review_directions(self.work, evidence, lambda *args: production_publish(self.work, env, *args), self.day)
                urls = [call.args[0].full_url for call in checked.call_args_list]
                return result, urls, publish_pages.call_count

    def test_protected_gate_rechecks_a_changed_google_panel(self):
        conflict = dict(GOOGLE_PANEL, addressButtons=[{'label': 'Address: 132-134 Bridge Rd, Lowestoft NR32 3LN'}])
        evidence = provider_fixture(ages=CONTACT_FALLBACK_AGES)
        updated = provider_fixture(panels=(conflict,), ages=CONTACT_FALLBACK_AGES)
        result, urls, releases = self.run_protected_publisher(evidence, updated)
        self.assertEqual(releases, 0)
        self.assertEqual([url for url in urls if url in policy.OPERATOR_URLS], list(policy.OPERATOR_URLS) * 2)
        self.assertIn('directions-evidence-held: operator-google-named-panel-postcode-disagreement', result)
        self.assertEqual(self.issue['state'], 'open')
        self.assertIsNone(read_journal(self.issue, self.api.comments, policy.VENUE))

    def test_protected_gate_accepts_identical_candidate_with_updated_http_headers(self):
        key = directions_key()
        self.work.record(policy.ISSUE, 'staged', key, 'Candidate held by validation', FAILED_CANDIDATE)
        failed_receipt = self.api.comments[-1]
        self.assertEqual(receipts(self.api.comments)[('staged', key)], FAILED_CANDIDATE)
        self.assertIsNone(read_journal(self.issue, self.api.comments, policy.VENUE))
        now = datetime.now(timezone.utc)
        urls = [policy.OPERATOR, FSA_API + policy.FSA_ID, policy.CAMRA]
        evidence = provider_fixture(ages=dict.fromkeys(urls, '4909'),
                                    dates=dict.fromkeys(urls, format_datetime(now - timedelta(hours=1), usegmt=True)))
        updated = provider_fixture(ages=dict.fromkeys(urls, '4919'),
                                   dates=dict.fromkeys(urls, format_datetime(now - timedelta(hours=2), usegmt=True)))
        result, requested, releases = self.run_protected_publisher(evidence, updated)
        self.assertEqual(result, 'directions-verified-case-open')
        self.assertEqual(requested, urls * 2)
        self.assertEqual(releases, 1)
        self.assertEqual(receipts(self.api.comments)[('staged', key)], CANDIDATE)
        self.assertIn(('PATCH', f'/comments/{failed_receipt["id"]}'), self.api.writes)
        readback = read_journal(self.issue, self.api.comments, policy.VENUE)['directions_policy_readback']
        self.assertEqual(readback['sources']['operator'],
                         {'url': policy.OPERATOR, 'street': policy.STREET, 'postcode': policy.POSTCODE})

    def test_contact_fallback_is_only_for_stale_homepage(self):
        scenarios = (
            ({policy.OPERATOR: '86400'}, {}, policy.OPERATOR, None, [policy.OPERATOR]),
            ({policy.OPERATOR: '4909'}, {}, policy.OPERATOR, None, [policy.OPERATOR]),
            (CONTACT_FALLBACK_AGES, {}, policy.OPERATOR_CONTACT, None, list(policy.OPERATOR_URLS)),
            ({policy.OPERATOR: '86401', policy.OPERATOR_CONTACT: '86401'}, {}, None,
             'operator-homepage-and-contact-stale-evidence-response', list(policy.OPERATOR_URLS)),
            ({policy.OPERATOR: 'invalid'}, {}, None, 'invalid-directions-age-header', [policy.OPERATOR]),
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
        fsa_stale = {fsa_url: '86401'}
        both_stale = {fsa_url: '86401', policy.CAMRA: '86401'}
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

    def test_stale_dates_trigger_fallback_and_unavailable_even_with_a_low_age(self):
        yesterday = datetime.now(timezone.utc) - timedelta(days=2)
        sources = provider_fixture(ages={policy.OPERATOR: '4909'}, dates={
            policy.OPERATOR: format_datetime(yesterday, usegmt=True),
            FSA_API + policy.FSA_ID: format_datetime(yesterday, usegmt=True),
        }).directions_sources(self.row, [])
        self.assertEqual(sources['operator']['url'], policy.OPERATOR_CONTACT)
        self.assertEqual(sources['fsa'], {'status': 'unavailable'})
        self.assertEqual(sources['camra']['url'], policy.CAMRA)

    def test_extended_freshness_is_scoped_to_the_directions_lookup(self):
        fsa_url = FSA_API + policy.FSA_ID
        fresh = provider_fixture(ages={policy.OPERATOR: '300', fsa_url: '300', policy.CAMRA: '300'},
                                 dates={policy.OPERATOR: 'invalid'})
        self.assertIn('The Waveney', fresh.fetch(policy.OPERATOR))
        self.assertEqual(fresh.fsa(policy.FSA_ID)['PostCode'], policy.POSTCODE)
        self.assertEqual(fresh.premises(policy.CAMRA, policy.CAMRA_ID)[1]['postcode'], policy.POSTCODE)

        evidence = provider_fixture(ages={policy.OPERATOR: '301', fsa_url: '301', policy.CAMRA: '301'})
        sources = evidence.directions_sources(self.row, [])
        self.assertEqual(sources['operator']['url'], policy.OPERATOR)
        self.assertEqual(sources['fsa']['url'], policy.FSA)
        self.assertEqual(sources['camra']['url'], policy.CAMRA)
        case = {'detail': {'reference_source_url': policy.CAMRA},
                'record': {'reference': {'source_url': policy.FSA}}}
        with self.assertRaises(StaleEvidence):
            evidence.pin(case, self.row, {}, {})
        with self.assertRaises(StaleEvidence):
            evidence.trading({'source_url': policy.CAMRA, 'text': ''}, self.row, {}, {'action': 'trading-amend'}, self.day)
        with self.assertRaises(StaleEvidence):
            evidence.fsa(policy.FSA_ID)
        with patch.object(evidence, 'opener') as opener:
            with self.assertRaisesRegex(EvidenceHold, 'untrusted-directions-address-venue'):
                evidence.directions_sources(dict(self.row, venue_id='other-venue'), [])
            for url in (policy.OPERATOR_CONTACT + '?extra=1', FSA_API + '1234', 'https://camra.org.uk/pubs/1234',
                        f'https://camra.org.uk/pubs/other-name-{policy.CAMRA_ID}'):
                with self.assertRaisesRegex(EvidenceHold, 'untrusted-directions-address-url'):
                    evidence._fetch_directions_address(url)
            opener.assert_not_called()

    def test_waveney_camra_canonical_redirect_uses_address_freshness(self):
        evidence = provider_fixture(ages={policy.CAMRA_CANONICAL: '4909'})
        opener = evidence.opener

        def redirect(request, **kwargs):
            if request.full_url == policy.CAMRA:
                raise HTTPError(policy.CAMRA, 301, 'Moved', {'Location': policy.CAMRA_CANONICAL}, None)
            return opener(request, **kwargs)

        with patch.object(evidence, 'opener', side_effect=redirect):
            sources = evidence.directions_sources(self.row, [])
            self.assertEqual(sources['camra']['url'], policy.CAMRA_CANONICAL)
            with self.assertRaises(StaleEvidence):
                evidence.premises(policy.CAMRA, policy.CAMRA_ID)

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
