"""Offline acceptance of the scoped directions policy and publisher readback."""

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from email.message import Message
from email.utils import format_datetime
from io import BytesIO
import json
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from bass_maps_cases import signatures
from bass_maps_followthrough import initial_state, journal_comment, read_journal
from bass_maps_owner import directions_context, directions_key, recover_directions, review
from convert_pdf_to_csv import PdfReader, parse_pdf_rows
from directory_release import build_bundle, read_json, read_rows, write_json, write_rows
import directions_policy as policy
from ingest_directory import stage_import
from tests.test_bass_maps_cases import MemoryIssues, public_at
from venue_owner_candidate import EXTRAS, RELEASE_FILES, stage
from venue_owner_evidence import Evidence, EvidenceHold, FSA_API, StaleEvidence, check_directions_freshness
from venue_owner_maps import MapsHold, NamedPlace, panel_address
from venue_owner_workflow import Workflow
from venue_review_cases import BOT


ROOT = Path(__file__).resolve().parents[1]
CANDIDATE = 'b' * 40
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

    def test_published_directions_and_next_import(self):
        candidate = read_json(ROOT / 'directory-release.json')
        location = candidate['locations'][policy.VENUE]
        self.assertEqual(location['directions_address']['postcode'], policy.POSTCODE)
        self.assertEqual({k: v for k, v in location.items() if k != 'directions_address'}, self.location)
        self.assertEqual(candidate['rows'], self.work.bundle['rows'])
        postal = read_json(ROOT / 'venue-registry.json')['venues'][policy.VENUE]['reviewed_postal_address']
        self.assertEqual(postal['sources']['operator']['url'], policy.OPERATOR)
        raw = parse_pdf_rows(PdfReader(str(ROOT / 'latest-bass-directory.pdf')), [])
        self.assertEqual(next(r['postcode'] for r in raw if r['pub_name'] == policy.NAME), policy.DIRECTORY_POSTCODE)
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            source, imported = parent / 'source.csv', parent / 'import'
            write_rows(source, raw)
            result = stage_import(source, ROOT, imported, check_sources=False)
            self.assertTrue(result['valid'], result)
            self.assertEqual(read_json(imported / 'directory-release.json')['locations'], candidate['locations'])
            self.assertEqual(read_json(imported / 'venue-registry.json')['venues'][policy.VENUE]['reviewed_postal_address'],
                             postal)

    def test_only_readback_settles_postcode_and_repeat_is_quiet(self):
        baseline = self.seed_journal()
        self.work.record(55, 'staged', directions_key(), 'Historical directions policy candidate', CANDIDATE)
        self.api.commit = CANDIDATE
        published = Workflow(self.api, ROOT, CANDIDATE, lambda: self.public,
                             send=self.work.send, directions_visitor=self.work.directions_visitor)
        published.effect_on_main = self.work.effect_on_main

        def recover():
            return recover_directions(published, directions_context(published))

        self.public = False
        self.assertEqual(recover(), 'awaiting-exact-release-assets')
        self.public = True
        with patch.object(published, 'directions_visitor', side_effect=MapsHold('missing source field')):
            self.assertIn('awaiting-rendered-directions', recover())
        self.assertEqual(read_journal(self.issue, self.api.comments, policy.VENUE), baseline)
        with patch.object(published, 'directions_visitor') as visited:
            self.assertEqual(recover(), 'directions-verified-case-open')
            visited.assert_called_once()
        after = read_journal(self.issue, self.api.comments, policy.VENUE)
        self.assertEqual(after['fields'], dict(baseline['fields'], postal_directions='directions_readback'))
        self.assertEqual(after['directions_policy_readback']['candidate'], CANDIDATE)
        self.assertEqual(after['directions_policy_readback']['sources']['operator']['url'], policy.OPERATOR)
        self.assertEqual(self.issue['state'], 'open')
        writes = list(self.api.writes)
        self.assertEqual(recover(), 'directions-already-verified')
        self.assertEqual(writes, self.api.writes)

        with patch.object(Evidence, 'maps_primary', side_effect=MapsHold('google-primary-technical-offline')):
            result = review(published, 55, Evidence(), lambda *_: self.fail('Unexpected publication'), self.day)
        self.assertEqual(result, 'google-primary-technical')
        state = read_journal(self.issue, self.api.comments, policy.VENUE)
        self.assertIsNone(state['question'])
        self.assertEqual(state['fields']['postal_directions'], 'directions_readback')
        self.assertEqual(state['directions_policy_readback'], after['directions_policy_readback'])
        location = published.bundle['locations'][policy.VENUE]
        self.assertFalse(location.get('google_listing'))
        postal = published.registry['venues'][policy.VENUE]['reviewed_postal_address']
        before_policy = deepcopy((location, postal))
        panel = NamedPlace('123456789', policy.NAME, f'{policy.STREET}, {policy.POSTCODE}',
                           location['lat'], location['lng'])
        lookup = Mock(return_value=panel)
        evidence = Evidence(primary=lookup)

        def check_agreement():
            return review(published, policy.ISSUE, evidence,
                          lambda *_: self.fail('Unexpected publication'), self.day, allow_mail=True)

        self.assertEqual(location['directions_address']['street'], policy.STREET)
        self.assertEqual(location['directions_address']['postcode'], policy.POSTCODE)
        self.assertEqual(check_agreement(), 'closed')
        state = read_journal(self.issue, self.api.comments, policy.VENUE)
        self.assertEqual(state['status'], 'complete')
        self.assertIsNone(state['question'])
        self.assertEqual(state['fields']['maps_link'], 'evidence_retained')
        self.assertEqual(state['fields']['postal_directions'], 'directions_readback')
        self.assertEqual(state['directions_policy_readback'], after['directions_policy_readback'])
        self.assertEqual((location, postal), before_policy)
        closed = self.api.request('GET', f'/{policy.ISSUE}')
        self.assertEqual((closed['id'], closed['state'], closed['state_reason'], closed['closed_by']),
                         (policy.ISSUE_ID, 'closed', 'completed', BOT))
        self.assertEqual(self.api.writes[-2:], [('POST', f'/{policy.ISSUE}/comments'), ('PATCH', f'/{policy.ISSUE}')])
        writes = list(self.api.writes)
        self.assertEqual(check_agreement(), 'ignored')
        self.assertEqual(self.api.writes, writes)
        lookup.assert_called_once()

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

    def test_immutable_case_and_retired_policy_mutation(self):
        self.issue['id'] = policy.ISSUE_ID + 1
        self.assertIsNone(directions_context(self.work))
        self.issue['id'] = policy.ISSUE_ID
        with TemporaryDirectory() as temporary, self.assertRaisesRegex(EvidenceHold, 'unsupported-maps'):
            stage(self.predecision, Path(temporary), ('maps-audit', policy.VENUE, None), None, self.row,
                  {'action': 'automatic-directions', 'cids': []}, provider_fixture(), None, None, self.day)
        self.assertEqual(self.api.writes, [])
