"""Offline edition imports through the real PDF parser, release gate and issue path."""
import copy
import hashlib
import io
import json
import shutil
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from convert_pdf_to_csv import PdfReader, parse_pdf_rows
from directory_release import (RELEASE_FILES, listing_fields, permanent_id, read_json, read_rows,
                               validate_pdf_listings, validate_release, venue_key, write_json, write_release, write_rows)
from ingest_directory import postcode_coordinates, stage_import
from location_review import PDF_IDENTITY_PREFIX, format_case_index, notification_items
from notify_location_review import GitHubIssueStateStore, decode_state, notify_live_review
from pdf_upload_outcome import finalize
from request_pages_release import readback_at
from tests.test_venue_review_cases import OWNER, REPO, REVISION, SMTP, Transports
from tests.test_venue_survivor import write_pdf
from venue_owner_intent import identity
from venue_review_cases import VenueIssues


PDF = 'latest-bass-directory.pdf'
A, B, C = 'BS1 1AA', 'BS1 1AB', 'BS1 1AD'
POINT = {'lat': 51.45, 'lng': -2.59}
AREA_POINT = {'lat': 51.46, 'lng': -2.58}
SOURCE = 'https://camra.org.uk/pubs/fixture-123'
CID = 'https://www.google.com/maps?cid=10846237'
STREET = '17 Aster Lane'


def row(name='Paper Swan', code=A, place='West Lark'):
    return dict(country='England', area='Example County', pub_name=name, place_name=place,
                postcode=code, pg='Perm', last='2026 Q3', dispense='H', notes='')


class EditionIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.root = self.workspace / 'baseline'
        self.root.mkdir()
        self.source, self.corrected = row(), row(code=B)
        self.filler = [row(f'Fixture Pub {i}', 'BS2 1AA', f'Fixture Place {i}') for i in range(15)]
        self.identifier = permanent_id(venue_key(self.source))
        self.checked = date.today().isoformat()
        self.pin = dict(POINT, source='reviewed', evidence=[dict(source='camra', url=SOURCE,
            checked_at=self.checked, reference_coordinate=POINT, reference_name='Paper Swan',
            reference_address=STREET, reference_postcode=B)], metadata_issue=dict(field='postcode',
                listed=A, reference=B, use_reference_for_directions=True, source_url=SOURCE))
        self.registry = {'schema_version': 1, 'venues': {}}
        self.entry = self.add_venue(self.source, self.pin)
        self.entry['google_listing'] = dict(maps_url=CID, pub_name=self.source['pub_name'],
                                            place_name=self.source['place_name'], postcode=B)
        for item in self.filler:
            self.add_venue(item)
        write_pdf(self.root / PDF, [self.source, *self.filler])
        self.correction = dict(pdf_sha256=hashlib.sha256((self.root / PDF).read_bytes()).hexdigest(),
                               venue_id=self.identifier, observation=self.source, postcode=B,
                               address=f'{STREET}, West Lark {B}', checked_at=self.checked, source_url=SOURCE,
                               review_url='https://example.test/review', reason='Checked the premises', reviewed_by='Owner')
        self.decisions = {'pdf_postcode_corrections': {venue_key(self.source): self.correction},
                          'identity_aliases': {venue_key(self.source): dict(previous_key=venue_key(self.source),
                              checked_at=self.checked, reference_postcode=B, source_url=SOURCE,
                              reason='Recorded identity of the archived listing', use_reference_for_directions=True)}}
        self.write_baseline()

    def add_venue(self, item, pin=None):
        key = venue_key(item)
        entry = dict(aliases=[key], current_key=key, listing=item, verified_pin=pin)
        self.registry['venues'][permanent_id(key)] = entry
        return entry

    def write_baseline(self):
        rows = [dict(entry['listing'], venue_id=identifier) for identifier, entry in self.registry['venues'].items()]
        write_json(self.root / 'trading-notices.json', {'schema_version': 1, 'notices': [], 'manual_hides': []})
        write_json(self.root / 'venue-coordinate-overrides.json', {'venues': {}})
        write_json(self.root / 'ingestion-decisions.json', self.decisions)
        write_release(self.root, rows, self.registry, {'new_or_returning': []},
                      {A: AREA_POINT, B: POINT, 'BS2 1AA': AREA_POINT})

    def edition(self, name, previous, rows=None, *, cached=True, decisions=None):
        path = self.workspace / name
        path.mkdir()
        pdf = path / 'incoming.pdf' if rows is not None else previous / PDF
        if rows is not None:
            write_pdf(pdf, rows)
        source = path / 'observations.csv'
        write_rows(source, parse_pdf_rows(PdfReader(str(pdf))))
        stage = path / 'staged'
        result = stage_import(source, previous, stage, check_sources=False, source_pdf=pdf,
                              cached_postcodes_only=cached)
        self.assertTrue(result['valid'], result['errors'])
        for name in ('ingestion-decisions.json', 'venue-coordinate-overrides.json', 'postcode-overrides.json'):
            if (previous / name).exists():
                shutil.copyfile(previous / name, stage / name)
        prior = (read_rows(previous / 'pubs.csv'), read_json(previous / 'venue-registry.json'))
        self.assertEqual(validate_release(stage, previous), [])
        self.assertEqual(self.pdf_errors(stage, previous=prior,
                         decisions=decisions if decisions is not None else read_json(previous / 'ingestion-decisions.json')), [])
        self.assertEqual(self.pdf_errors(stage), [])
        return stage

    def pdf_errors(self, stage, registry=None, **kwargs):
        return validate_pdf_listings(stage / PDF, read_rows(stage / 'pubs.csv'),
                                     read_json(stage / 'directory-meta.json'),
                                     registry=registry or read_json(stage / 'venue-registry.json'), **kwargs)

    def listing(self, stage):
        return {item['venue_id']: listing_fields(item) for item in read_rows(stage / 'pubs.csv')}.get(self.identifier)

    def location(self, stage):
        return read_json(stage / 'directory-release.json')['locations'].get(self.identifier)

    def hold(self, stage):
        result, = read_json(stage / 'venue-registry.json')['pdf_identity_holds'].values()
        return result

    def test_exact_correction_disputed_editions_catch_up_removal_and_return(self):
        first = self.edition('exact', self.root)
        self.assertEqual(self.listing(first), self.corrected)
        location = self.location(first)
        self.assertEqual(location['google_listing'], {'maps_url': CID})
        self.assertEqual(location['directions_address']['street'], STREET)
        self.assertEqual(location['directions_address']['postcode'], B)
        replay = self.edition('exact-replay', first)
        self.assertTrue(all((replay / name).read_bytes() == (first / name).read_bytes() for name in RELEASE_FILES))

        unrelated = dict(self.filler[0], notes='Garden open')
        for label, incoming in (('reprint', self.source), ('third-code', row(code=C)),
                                ('renamed', row(name='Aster House', code=B)),
                                ('locality', row(code=B, place='Aster End'))):
            with self.subTest(label=label):
                # Changing an unrelated row also makes the reprint a different PDF.
                result = self.edition(label, first, [incoming, unrelated, *self.filler[1:]])
                self.assertEqual(self.listing(result), self.corrected)
                self.assertEqual(self.location(result), location)
                self.assertEqual(self.hold(result)['observations'], {venue_key(incoming): [incoming]})
                self.assertIn(unrelated, [listing_fields(item) for item in read_rows(result / 'pubs.csv')])

        held = self.workspace / 'reprint' / 'staged'
        held_registry = read_json(held / 'venue-registry.json')
        self.assertNotIn('pdf_postcode_corrections', held_registry)
        tampered = copy.deepcopy(held_registry)
        tampered['pdf_postcode_correction_history'][venue_key(self.source)]['venue_id'] = 'wrong-id'
        self.assertTrue(self.pdf_errors(held, tampered))
        del tampered['pdf_postcode_correction_history']
        self.assertTrue(self.pdf_errors(held, tampered))

        newer = dict(self.corrected, last='2026 Q4', pg='Guest', dispense='G', notes='Garden open')
        caught_up = self.edition('caught-up', held, [newer, *self.filler])
        self.assertEqual(self.listing(caught_up), newer)
        self.assertEqual(self.location(caught_up), location)
        self.assertNotIn('pdf_identity_holds', read_json(caught_up / 'venue-registry.json'))
        removed = self.edition('removed', caught_up, [dict(unrelated, last='2026 Q4'), *self.filler[1:]])
        self.assertIsNone(self.listing(removed))
        disputed = self.edition('disputed-return', removed, [dict(self.source, last='2026 Q4'),
                                                            dict(unrelated, last='2026 Q4'), *self.filler[1:]])
        self.assertIsNone(self.listing(disputed))
        self.assertFalse(self.hold(disputed)['candidates'][self.identifier]['published'])
        # The accepted postcode has to be resolved again when it comes back after removal.
        with patch('ingest_directory.urlopen', return_value=self.centres(B, POINT)):
            returned = self.edition('accepted-return', disputed, [newer, *self.filler], cached=False)
        self.assertEqual(self.listing(returned), newer)
        self.assertEqual(self.location(returned), location)

    @staticmethod
    def centres(code, point):
        return io.BytesIO(json.dumps({'result': [{'query': code, 'result': {'latitude': point['lat'],
                                                                           'longitude': point['lng']}}]}).encode())

    def test_single_key_hold_replaces_the_incoming_row_in_place(self):
        source_rows = [*self.filler[:3], self.source, *self.filler[3:]]
        write_pdf(self.root / PDF, source_rows)
        self.correction['pdf_sha256'] = hashlib.sha256((self.root / PDF).read_bytes()).hexdigest()
        write_json(self.root / 'ingestion-decisions.json', self.decisions)
        first = self.edition('exact-in-place', self.root)
        self.assertEqual(read_rows(first / 'pubs.csv')[3]['venue_id'], self.identifier)

        source_rows[3] = dict(self.source, last='2026 Q2')
        held = self.edition('held-in-place', first, source_rows)
        self.assertEqual(self.hold(held)['observations'], {venue_key(self.source): [source_rows[3]]})
        for name in ('pubs.csv', 'directory-release.json'):
            self.assertEqual((held / name).read_bytes(), (first / name).read_bytes(), name)

        replay = self.edition('replay-in-place', held)
        for name in RELEASE_FILES:
            self.assertEqual((replay / name).read_bytes(), (held / name).read_bytes(), name)

    @patch.dict('os.environ', {'GITHUB_OUTPUT': ''})
    def test_hold_creates_one_evidence_only_github_case_across_replays(self):
        first = self.edition('exact', self.root)
        incoming = dict(self.source, last='2026 Q2')
        held = self.edition('held', first, [incoming, *self.filler])
        resighted = dict(self.source, last='2026 Q4')
        replay = self.edition('replayed', held, [resighted, *self.filler])
        digests = {hashlib.sha256((stage / PDF).read_bytes()).hexdigest() for stage in (first, held, replay)}
        self.assertEqual(len(digests), 3)
        for stage, observation in ((held, incoming), (replay, resighted)):
            self.assertEqual(self.hold(stage)['observations'], {venue_key(self.source): [observation]})
            self.assertEqual(self.listing(stage), self.corrected)
        services = Transports(held)
        services.issue(5, 'Owner case index')
        api = VenueIssues(REPO, 'mock-token', OWNER['login'], OWNER['id'], services.open)
        store = GitHubIssueStateStore(REPO, 'mock-token', opener=services.open)
        smtp = MagicMock()
        smtp.return_value.__enter__.return_value.send_message.return_value = {}
        for stage in (held, replay):
            shutil.copyfile(Path(__file__).resolve().parents[1] / 'index.html', stage / 'index.html')
        outcome = {'status': 'published', 'publication': {'edition': 'Fictional edition', 'commit': REVISION},
                   'event_id': 'push:123', 'pdf_revision': REVISION, 'kind': 'push',
                   'pages': {'commit': REVISION}, 'run_id': '123'}
        run = SimpleNamespace(data={}, env=dict(SMTP, GITHUB_REPOSITORY=REPO, GITHUB_RUN_ID='123'),
                              outcome=lambda *, opener: dict(outcome, readback=readback_at(REVISION, opener=opener)))
        with patch('request_pages_release._git_bytes', side_effect=lambda rev, name: (held / name).read_bytes()):
            for _ in range(2):
                self.assertEqual(finalize(run, store, opener=services.open, smtp_factory=smtp,
                                          case_api=api)['status'], 'published')
        for stage, revision in ((held, REVISION), (replay, 'e' * 40)):
            services.root = stage
            report = read_json(stage / 'location-review.json')
            with patch('request_pages_release._git_bytes', side_effect=lambda rev, name: (stage / name).read_bytes()):
                notify_live_review(revision, report, store, api, environ=SMTP, opener=services.open, smtp_factory=smtp)
        tickets = [payload for method, _, payload in services.writes if method == 'POST'
                   and payload.get('title', '').startswith('Verify held PDF observations')]
        ticket, = tickets
        for text in ('Confirm the venue name, locality and full street address', A, B, STREET):
            self.assertIn(text, ticket['body'])
        self.assertNotIn('&quot;pg&quot;', ticket['body'])
        self.assertNotIn('/review-venue', ticket['body'])
        issue, = [item for item in services.issues.values() if item['body'] == ticket['body']]
        self.assertIsNone(identity(issue))
        self.assertFalse(any(method == 'PATCH' and path == f"/{issue['number']}"
                             for method, path, _ in services.writes))
        send = smtp.return_value.__enter__.return_value.send_message
        send.assert_called_once()
        self.assertIn(api.url(issue['number']), send.call_args.args[0].get_content())
        issue_body = services.issues[5]['body']
        self.assertIn(f"Paper Swan {api.url(issue['number'])}", issue_body)
        state = decode_state(issue_body)
        key, = [key for key in notification_items(report) if key.startswith(PDF_IDENTITY_PREFIX)]
        self.assertEqual([item for item in state['items'] if item.startswith(PDF_IDENTITY_PREFIX)], [key])
        self.assertIn('upload:push:123:success', state['items'])

        changed = self.edition('changed-hold', replay, [row(code=C), *self.filler])
        self.assertNotIn(hashlib.sha256((changed / PDF).read_bytes()).hexdigest(), digests)
        self.assertEqual(self.hold(changed)['observations'], {venue_key(row(code=C)): [row(code=C)]})
        shutil.copyfile(held / 'index.html', changed / 'index.html')
        services.root = changed
        report = read_json(changed / 'location-review.json')
        with patch('request_pages_release._git_bytes', side_effect=lambda rev, name: (changed / name).read_bytes()):
            notify_live_review('f' * 40, report, store, api, environ=SMTP, opener=services.open, smtp_factory=smtp)
        fresh, = [item for item in notification_items(report) if item.startswith(PDF_IDENTITY_PREFIX)]
        self.assertNotEqual(key, fresh)
        self.assertEqual(send.call_count, 2)
        self.assertIn(api.url(issue['number']), send.call_args.args[0].get_content())
        self.assertIn(C, services.issues[issue['number']]['body'])
        self.assertEqual(sum(method == 'POST' and payload.get('title', '').startswith('Verify held PDF observations')
                             for method, _, payload in services.writes), 1)
        self.assertEqual({item for item in decode_state(services.issues[5]['body'])['items']
                          if item.startswith(PDF_IDENTITY_PREFIX)}, {key, fresh})

    def test_case_index_names_all_candidates_in_one_conflict(self):
        competitor = row(name='Aster Tap', code=B)
        candidate = dict(listing=self.corrected, published=True, reference_postcode=None, reference_source_url=None)
        hold = dict(observations={venue_key(self.source): [self.source]}, candidates={
            self.identifier: candidate,
            permanent_id(venue_key(competitor)): dict(candidate, listing=competitor),
        })
        before = copy.deepcopy(hold)
        report = {'pdf_identity_reviews': {venue_key(self.source): hold}}
        key, = notification_items(report)
        url = 'https://example.test/issues/17'
        formatted = format_case_index(dict(report, case_urls={key: url}))
        self.assertIn(f'Aster Tap, West Lark {B} / Paper Swan, West Lark {B} {url}', formatted)
        self.assertEqual(hold, before)

    def test_inactive_directions_address_does_not_authorize_source_change(self):
        self.decisions.clear()
        self.entry['reviewed_postal_address'] = dict(venue_key=venue_key(self.source), street=STREET,
            directory_postcode=A, postcode=B, checked_at=self.checked, reviewed_by='Owner',
            source_url='https://ratings.food.gov.uk/business/12345',
            review_url='https://github.com/example/map/issues/10#issuecomment-100')
        self.write_baseline()
        self.assertEqual(self.location(self.root)['directions_address']['postcode'], B)
        active = self.edition('same-key', self.root, [dict(self.source, notes='Garden open'), *self.filler])
        self.assertEqual(self.listing(active)['notes'], 'Garden open')
        removed = self.edition('removed', active, self.filler)
        result = self.edition('apparent-agreement', removed, [self.corrected, *self.filler])
        candidate = self.hold(result)['candidates'][self.identifier]
        self.assertIsNone(self.listing(result))
        self.assertFalse(candidate['published'])
        self.assertEqual(candidate['reviewed_address']['postcode'], B)

    def test_fresh_alias_can_update_label_but_historical_alias_cannot_revert(self):
        first = self.edition('exact', self.root)
        next_row = dict(self.corrected, place_name='Aster End', notes='Garden open')
        decision = dict(previous_key=venue_key(self.corrected), checked_at=self.checked, reference_postcode=B,
                        reason='Same named building at the approved address', source_url=SOURCE,
                        preserve_premises_review=True)
        decisions = dict(self.decisions, identity_aliases={**self.decisions['identity_aliases'], venue_key(next_row): decision})
        write_json(first / 'ingestion-decisions.json', decisions)
        changed = self.edition('alias', first, [next_row, *self.filler])
        self.assertEqual(self.listing(changed), next_row)
        self.assertEqual(self.location(changed)['google_listing'], {'maps_url': CID})
        old = self.edition('historic-label', changed, [self.corrected, *self.filler])
        self.assertEqual(self.listing(old), next_row)
        self.assertIn(venue_key(self.corrected), self.hold(old)['observations'])

    def test_new_venue_at_old_code_uses_neither_lookup_redirect_nor_cached_alias(self):
        self.decisions.clear()
        self.write_baseline()
        write_json(self.root / 'postcode-overrides.json', {A: {'postcode': B}})
        other = row('Aster Tap')
        centre = {'lat': 51.44, 'lng': -2.60}
        with patch('ingest_directory.urlopen', return_value=self.centres(A, centre)) as request:
            stage = self.edition('separate-venue', self.root, [self.source, other, *self.filler], cached=False)
        self.assertEqual(json.loads(request.call_args.args[0].data), {'postcodes': [A]})
        identifier = permanent_id(venue_key(other))
        bundle = read_json(stage / 'directory-release.json')
        self.assertNotEqual(identifier, self.identifier)
        self.assertEqual(bundle['locations'][identifier],
                         dict(centre, precision='postcode', postcode_location=centre))
        self.assertIsNone(read_json(stage / 'venue-registry.json')['venues'][identifier]['verified_pin'])
        self.assertEqual(self.location(stage)['lat'], POINT['lat'])
        with patch('ingest_directory.urlopen', side_effect=AssertionError('Direct lookup was saved')):
            replay = self.edition('cached-shared-code', stage)
        self.assertEqual((replay / 'pub-coordinates.json').read_bytes(), (stage / 'pub-coordinates.json').read_bytes())
        self.assertEqual((replay / 'directory-release.json').read_bytes(), (stage / 'directory-release.json').read_bytes())
        with patch('ingest_directory.urlopen', side_effect=AssertionError('Area reference needs no lookup')):
            self.assertEqual(postcode_coordinates([other], {}, {A: centre}), {A: centre})

    def test_inactive_evidence_cannot_authorize_a_lookup_redirect(self):
        listing = dict(self.source, venue_id=self.identifier)
        cache = {A: AREA_POINT}
        overrides = {A: {'postcode': B}}
        self.assertEqual(postcode_coordinates([listing], cache, overrides, registry=self.registry, cached_only=True), cache)
        self.pin['evidence'][0]['disposition'] = 'superseded_by_source_refresh'
        with self.assertRaisesRegex(ValueError, 'no saved coordinates'):
            postcode_coordinates([listing], cache, overrides, registry=self.registry, cached_only=True)
