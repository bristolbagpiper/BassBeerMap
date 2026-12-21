"""Fictional duplicate cases using the real parser, importer and publisher entry point."""
import copy
import hashlib
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from approve_location import handle_case_response
from bass_maps_panel import observe_primary
from bass_pin_review import (PAIR_FINDING, PAIR_LEGACY_OPENING, PAIR_LEGACY_TITLE, digest, pair_binding,
                             pair_listing_text, pair_notice_work)
from directory_release import (REDIRECTS, bootstrap_registry, check_transition, checked_redirects, fingerprint, listing_fields,
                               read_json, read_rows, reconcile, RELEASE_FILES, venue_key, write_json, write_release,
                               permanent_id, validate_pdf_listings)
from google_listings import check_google, targets
from notify_location_review import GitHubIssueStateStore, notify_live_review
from pdf_upload_outcome import finalize
from request_pages_release import PagesReleaseError, VISITOR_CHECKS, readback_at
from tests.rehearse_venue_survivor import (BASE, OWNER_USER, PUBLISHED, ROOT, SIMULATED_ACTIONS_APP, Inventory, Offline,
                                          import_again, rehearse, request)
from tests.test_bass_maps_panel import BrowserFixture, FEATURE, POINT, panel
from tests.test_venue_review_cases import OWNER, REPO, REVISION, SMTP, Transports
from venue_owner_intent import REPOSITORY, identity, receipt_key
from venue_owner_maps import MapsHold, cid_url, listing_cid
from venue_owner_survivor import (LIVE_URL, RENDERED_VENUE, Production, SurvivorGitHub, check_run, copy_inputs,
                                  execute, new_record, original_thread, validate_candidate, verify_public)
from venue_owner_workflow import Workflow
from venue_review_cases import BOT, VenueIssues, case_marker, case_token, load_cases

ISSUE, ISSUE_ID, REPLY = 901, 901010, 1005
URL = f'https://github.com/{REPOSITORY}/issues/{ISSUE}'
PDF = 'latest-bass-directory.pdf'


def write_pdf(path, rows, highlights=()):
    """Emit the parser's table cells as positioned text in a real one-page PDF."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=840, height=810)
    name = NameObject
    font = DictionaryObject({name('/Type'): name('/Font'), name('/Subtype'): name('/Type1'),
                             name('/BaseFont'): name('/Helvetica')})
    page[name('/Resources')] = DictionaryObject({name('/Font'): DictionaryObject({name('/F1'): font})})
    lines = []

    def cell(x, y, text):
        lines.append(f'BT /F1 9 Tf 1 0 0 1 {x} {y} Tm ({text}) Tj ET')

    cell(30, 785, 'UK Area')
    cell(30, 775, 'ENGLAND')
    cell(30, 765, 'Example County')
    for index, row in enumerate(rows):
        if venue_key(row) in highlights:
            lines.append(f'q 1 0.75294 0 rg 110 {747 - index * 20} 120 12 re f Q')
        for x, field in zip((115, 260, 410, 510, 590, 660),
                            ('pub_name', 'place_name', 'postcode', 'pg', 'last', 'dispense'), strict=True):
            cell(x, 750 - index * 20, row[field])
        if row['notes']:
            cell(720, 750 - index * 20, row['notes'])
    cell(30, min(220, 750 - len(rows) * 20), f'Total {len(rows)}')
    stream = DecodedStreamObject()
    stream.set_data('\n'.join(lines).encode('ascii'))
    page[name('/Contents')] = writer._add_object(stream)
    writer.write(path)


def fixture(root, *, asymmetric=False):
    root.mkdir()
    point = {'lat': 51.45, 'lng': -2.59}
    postcode = 'BS1 1AA'
    cid = 'https://www.google.com/maps?cid=10846237'
    building = 'https://www.openstreetmap.org/way/999999997'
    occupancy = 'https://camra.org.uk/pubs/99999997'

    def row(pub, locality, code, seen='2026 Q2'):
        return dict(country='England', area='Example County', pub_name=pub, place_name=locality,
                    postcode=code, pg='Perm', last=seen, dispense='H', notes='')

    keep = row('Paper Swan', 'West Lark', postcode)
    old = row('Paper Swan', 'Lark District', postcode, '2026 Q1')
    if asymmetric:
        keep.update(place_name='Lark District: West Lark', last='2026 Q4')
        old.update(pub_name='Paper Swan Inn', place_name='West Lark')
    filler = [row(f'Fixture Pub {i}', f'Fixture Place {i}', 'BS2 1AA') for i in range(24)]
    if asymmetric:
        # Keep a cached centre for the pair's postcode even when both rows
        # disappear. Leave enough unrelated listings for the raw-count gate.
        filler.extend(row(f'Annex Pub {i}', f'Annex Place {i}', 'BS2 1AA') for i in range(5))
        filler.append(row('Copper Quill', 'Upper Fen', postcode))
    rows = [old, *filler, keep]
    for item in rows:
        item['venue_id'] = permanent_id(venue_key(item))
    survivor, retired = keep['venue_id'], old['venue_id']
    venues = {item['venue_id']: dict(aliases=[venue_key(item)], current_key=venue_key(item),
                                    listing={key: value for key, value in item.items() if key != 'venue_id'},
                                    verified_pin=None) for item in rows}
    for item, days in ((keep, 1), (old, 2)):
        checked = (date.today() - timedelta(days=days)).isoformat()
        entry = venues[item['venue_id']]
        entry['google_listing'] = dict(maps_url=cid, **{field: item[field]
                                      for field in ('pub_name', 'place_name', 'postcode')})
        entry['verified_pin'] = dict(point, source='fictional-test',
            evidence=[dict(source='camra', url=occupancy, checked_at=checked, reference_postcode=postcode,
                           reference_coordinate=point, reference_name=old['pub_name'], reference_address='17 Aster Lane')],
            premises_review=dict(checked_at=checked, venue_key=venue_key(item), point=point, precision='building',
                                 basis='Fictional occupancy and building', building_url=building,
                                 geometry_feature='way/999999997', sources=[building, occupancy],
                                 identity_sources=[occupancy]))
    if asymmetric:
        entry = venues[survivor]
        del entry['google_listing'], entry['verified_pin']['premises_review']
        entry['google_check'] = dict(outcome='identity_conflict', date=date.today().isoformat(),
            binding=[keep[field] for field in ('pub_name', 'place_name', 'postcode')] + [point['lat'], point['lng']])
        entry['verified_pin']['evidence'][0]['reference_locality'] = old['place_name']
    highlights = [venue_key(keep)] if asymmetric else []
    (root / 'index.html').write_bytes((ROOT / 'index.html').read_bytes())
    write_pdf(root / PDF, rows, highlights)
    write_json(root / 'trading-notices.json', {'schema_version': 1, 'notices': [], 'manual_hides': []})
    write_json(root / 'venue-coordinate-overrides.json', {'venues': {}})
    write_release(root, rows, {'schema_version': 1, 'venues': venues}, {'new_or_returning': highlights},
                  {postcode: point, 'BS2 1AA': {'lat': 51.46, 'lng': -2.58}})
    bundle = read_json(root / 'directory-release.json')
    a, b = pair = sorted((survivor, retired))
    issue = dict(number=ISSUE, id=ISSUE_ID, node_id='fictional_issue', html_url=URL, locked=False, state='open',
                 body=f'Fictional premises\n\n<!-- bass-pin-duplicate:v1:{a}:{b} -->',
                 user=BOT, labels=[{'name': 'Blocked'}, {'name': 'Fictional review'}])

    def comment(identifier, body, user=BOT):
        stamp = f'2026-01-01T00:{identifier - 1000:02d}:00Z'
        return dict(id=identifier, node_id=f'fictional_comment_{identifier}', body=body, user=user,
                    html_url=f'{URL}#issuecomment-{identifier}', created_at=stamp, updated_at=stamp,
                    performed_via_github_app=dict(SIMULATED_ACTIONS_APP) if user == BOT else None,
                    issue_url=f'https://api.github.com/repos/{REPOSITORY}/issues/{ISSUE}')

    anchor = comment(1001, f'<!-- bass-pin-duplicate-record:v1:{ISSUE_ID}:{a}:{b}:{"c" * 64} -->')
    question = comment(1002, 'Please review the duplicate candidates.')
    graphql = None
    if asymmetric:
        _, venues_text, marker = pair_listing_text({item['venue_id']: item for item in rows}, pair)
        facts = {PAIR_FINDING, f'The directory or a bound Google business panel associates CID '
                               f'{listing_cid(cid)} with both IDs.'}
        finding = '\n'.join(f'- {fact}' for fact in sorted(facts))
        anchor['body'] = (f'### Duplicate evidence recorded\n\n{finding}\n\n'
                          f'<!-- bass-pin-duplicate-record:v1:{ISSUE_ID}:{a}:{b}:{digest([pair, finding])} -->')
        legacy = f'{PAIR_LEGACY_OPENING}\n\n{venues_text}\n\n{finding}\n\n{marker}'
        issue.update(title=PAIR_LEGACY_TITLE, body=legacy, created_at='2026-01-01T00:00:00Z', comments=2,
                     labels=[{'name': 'Action required'}, {'name': 'Fictional review'}])
        # Capture both the real question generator and the canonical presentation.
        first_inventory = Inventory([issue], {ISSUE: [anchor, question]}, ISSUE)
        workflow = SimpleNamespace(api=first_inventory, bundle=bundle,
                                   registry=read_json(root / 'venue-registry.json'))
        question['body'] = pair_notice_work(workflow, ISSUE, allow_mail=False)[2]
        first_inventory.comments[ISSUE][1] = question
        issue['body'] = pair_notice_work(workflow, ISSUE, allow_mail=False)[-1]
        issue['labels'][0]['name'] = 'Blocked'
        author = dict(__typename='Bot', login=BOT['login'].removesuffix('[bot]'), id='fictional_actions_node',
                      databaseId=BOT['id'])
        edited = '2026-01-01T00:02:30Z'
        graphql = {issue['node_id']: {'data': {'node': dict(
            id=issue['node_id'], url=URL, body=issue['body'], title=issue['title'], createdAt=issue['created_at'],
            lastEditedAt=edited, author=author, userContentEdits=dict(totalCount=2,
                pageInfo=dict(hasNextPage=False, hasPreviousPage=False), nodes=[
                    dict(id='fictional_edit', diff=issue['body'], editedAt=edited, deletedAt=None, editor=dict(author)),
                    dict(id='fictional_original', diff=legacy, editedAt=issue['created_at'], deletedAt=None,
                         editor=dict(author))]))}}}
    first = comment(1003, 'These are duplicates', OWNER_USER)
    reply = comment(REPLY, f'Keep listing {survivor} as the survivor', OWNER_USER)
    binding = pair_binding(bundle, pair, [anchor])
    proposal = comment(1004, f'[{first["body"]}]({first["html_url"]})\n\n'
                       f'<!-- bass-pin-duplicate-owner:v1:{ISSUE_ID}:{binding}:{receipt_key(issue, first)}:proposed:none -->')
    confirmation = comment(1006, f'[Original owner reply]({reply["html_url"]})\n\n'
                          f'<!-- bass-pin-duplicate-owner:v1:{ISSUE_ID}:{binding}:{receipt_key(issue, reply)}:confirmed:{survivor} -->')
    thread = [anchor, question, first, proposal, reply, confirmation]
    issue['comments'] = len(thread)
    if graphql is not None:
        graphql.update({item['node_id']: {'data': {'node': dict(
            id=item['node_id'], url=item['html_url'], body=item['body'], createdAt=item['created_at'],
            updatedAt=item['updated_at'], lastEditedAt=None)}} for item in thread})
    return Inventory([issue], {ISSUE: thread}, ISSUE, graphql=graphql), survivor, retired, rows


class SurvivorPublicationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('Tests must stay offline')))
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.output = Path(workspace.name)
        self.source = self.output / 'source'
        self.api, self.survivor, self.retired, self.rows = fixture(self.source)

    def test_exact_entry_reimports_and_recovers_after_publication_without_duplicate_writes(self):
        runtime = rehearse(self.source, self.output, self.api, REPLY, self.survivor, self.retired)
        registry = read_json(runtime.root / 'venue-registry.json')
        old = read_json(self.source / 'venue-registry.json')
        archive = registry[REDIRECTS][self.retired]
        self.assertEqual({identifier: entry for identifier, entry in old['venues'].items()
                          if identifier != self.retired}, registry['venues'])
        self.assertEqual(archive['retired_entry'], old['venues'][self.retired])
        self.assertEqual(archive['retired_record_sha256'], fingerprint(old['venues'][self.retired]))
        self.assertEqual((runtime.root / PDF).read_bytes(), (self.source / PDF).read_bytes())
        bundle = read_json(runtime.root / 'directory-release.json')
        original = read_json(self.source / 'directory-release.json')
        self.assertEqual(bundle['locations'][self.survivor], original['locations'][self.survivor])
        self.assertEqual(bundle['venue_id_aliases'], {self.retired: self.survivor})
        self.assertEqual(self.api.issues[ISSUE]['labels'], [{'name': 'Fictional review'}])

        for name, observations, present in (
                ('reverse', list(reversed(self.rows)), True),
                ('retired-only', self.rows[:-1], True),
                ('survivor-only', self.rows[1:], True),
                ('neither', self.rows[1:-1], False)):
            with self.subTest(edition=name):
                edition = self.output / f'{name}.pdf'
                write_pdf(edition, observations)
                result = import_again(runtime.root, self.output / name, edition)
                public = read_json(result / 'directory-release.json')
                self.assertNotIn(self.retired, public['locations'])
                self.assertEqual(self.survivor in public['locations'], present)
                self.assertEqual(public.get('venue_id_aliases', {}).get(self.retired), self.survivor if present else None)
                reimported = read_json(result / 'venue-registry.json')
                self.assertNotIn(self.retired, reimported['venues'])
                self.assertEqual(reimported[REDIRECTS][self.retired], archive)

        changed = [dict(self.rows[0], place_name='Changed Lark'),
                   dict(self.rows[1], notes='Garden open'), *self.rows[2:]]
        result = self.import_edition(runtime.root, 'changed', changed)
        held = read_json(result / 'location-review.json')['pdf_identity_reviews']
        dispute, = held.values()
        self.assertEqual(dispute['observations'][venue_key(changed[0])], [listing_fields(changed[0])])
        self.assertEqual(dispute['observations'][venue_key(self.rows[-1])], [listing_fields(self.rows[-1])])
        self.assertEqual(read_json(result / 'directory-release.json')['locations'][self.survivor],
                         bundle['locations'][self.survivor])
        self.assertIn(changed[1], read_rows(result / 'pubs.csv'))
        tampered = copy.deepcopy(registry)
        tampered[REDIRECTS][self.retired]['retired_entry']['listing']['last'] = '2026 Q3'
        errors = validate_pdf_listings(runtime.root / PDF, bundle['rows'], registry=tampered)
        self.assertIn('redirect was rebound', errors[0])
        forged = copy.deepcopy(registry)
        forged_record = forged[REDIRECTS][self.retired]
        forged_record['observations'][self.retired]['last'] = '2026 Q4'
        forged_record['retired_entry']['listing']['last'] = '2026 Q4'
        forged_record['retired_record_sha256'] = fingerprint(forged_record['retired_entry'])
        self.assertIn('disagree with the original PDF',
                      validate_pdf_listings(runtime.root / PDF, bundle['rows'], registry=forged)[0])
        with self.assertRaisesRegex(ValueError, 'redirect was removed or changed'):
            check_transition(registry, forged, bundle['rows'])
        cyclic = copy.deepcopy(registry)
        cyclic[REDIRECTS][self.survivor] = dict(registry[REDIRECTS][self.retired], survivor=self.retired)
        self.assertTrue(reconcile(self.rows, cyclic, {})[2]['errors'])

        resurrected = copy.deepcopy(registry)
        resurrected['venues'][self.retired] = archive['retired_entry']
        self.assertTrue(reconcile(self.rows, resurrected, {})[2]['errors'])
        rebound = copy.deepcopy(registry)
        rebound['venues'][self.rows[1]['venue_id']]['aliases'].extend(archive['retired_entry']['aliases'])
        self.assertIn('retired venue key has been claimed again', reconcile(self.rows, rebound, {})[2]['errors'][0])

        dropped = dict(registry, **{REDIRECTS: {}})
        with self.assertRaisesRegex(ValueError, 'redirect was removed or changed'):
            check_transition(registry, dropped, bundle['rows'])
        rewritten = copy.deepcopy(registry)
        amended = rewritten[REDIRECTS][self.retired]
        amended['retired_entry']['verified_pin']['source'] = 'different-source'
        amended['retired_record_sha256'] = fingerprint(amended['retired_entry'])
        with self.assertRaisesRegex(ValueError, 'redirect was removed or changed'):
            check_transition(registry, rewritten, bundle['rows'])
        with self.assertRaisesRegex(ValueError, 'differs from the previously published pair'):
            check_transition(old, rewritten, original['rows'])

        different = dict(self.rows[1], pub_name='Unrelated Old Bell', place_name='Quill Town', postcode='BS3 1AA')
        with patch('directory_release.permanent_id', return_value=self.retired):
            _, _, report = reconcile([different], registry, {}, bundle['rows'])
        self.assertIn('derived venue ID is reserved by a reviewed redirect', report['errors'][0])

        missing = self.output / 'missing-archive'
        missing.mkdir()
        inactive = read_json(self.output / 'neither' / 'release' / 'directory-release.json')
        write_json(missing / 'directory-release.json', inactive)
        with self.assertRaisesRegex(ValueError, 'missing its venue registry'):
            bootstrap_registry(missing)
        self.assertEqual(bootstrap_registry(self.output / 'legacy'), {'schema_version': 1, 'venues': {}})

    def import_edition(self, previous, name, observations):
        pdf = self.output / f'{name}.pdf'
        write_pdf(pdf, observations)
        result = import_again(previous, self.output / name, pdf)
        validate_candidate(result)
        verify_public(result, Transports(result).open)
        return result

    def test_next_editions_keep_only_live_listing_data_and_keep_the_reviewed_premises(self):
        runtime = rehearse(self.source, self.output, self.api, REPLY, self.survivor, self.retired)
        old, keep = self.rows[0], self.rows[-1]
        filler = [dict(self.rows[1], last='2027 Q1'), *self.rows[2:-1]]
        original = read_json(runtime.root / 'venue-registry.json')
        original_bundle = read_json(runtime.root / 'directory-release.json')
        location = original_bundle['locations'][self.survivor]
        distinct = dict(old, pub_name='Copper Kettle', place_name='Quill Town')
        sighting = dict(old, last='2026 Q3')
        latest = dict(keep, last='2026 Q3')
        sole = dict(old, last='2026 Q4', pg='Guest', dispense='G', notes='Guest on Fridays')
        previous = runtime.root
        for name, incoming, expected in (
                ('sighting', [sighting, *filler, keep, distinct], latest),
                ('sighting-reordered', [distinct, keep, *reversed(filler), sighting], latest),
                ('retired-row', [sole, *filler, distinct], sole),
                ('disappeared', [*filler, distinct], None),
                ('returned', [*filler, keep, distinct], keep)):
            with self.subTest(edition=name):
                prior_rows = read_rows(previous / 'pubs.csv')
                prior_registry = read_json(previous / 'venue-registry.json')
                previous = self.import_edition(previous, name, incoming)
                rows = read_rows(previous / 'pubs.csv')
                bundle = read_json(previous / 'directory-release.json')
                registry = read_json(previous / 'venue-registry.json')
                entry = registry['venues'][self.survivor]
                original_entry = original['venues'][self.survivor]
                self.assertEqual(registry[REDIRECTS], original[REDIRECTS])
                self.assertEqual(entry['aliases'], original_entry['aliases'])
                self.assertEqual(entry['verified_pin'], original_entry['verified_pin'])
                self.assertEqual(entry['google_listing'], original_entry['google_listing'])
                self.assertNotIn(self.retired, registry['venues'])
                self.assertNotIn('pdf_identity_holds', registry)
                self.assertIn(dict(distinct, venue_id=permanent_id(venue_key(distinct))), rows)
                published = [row for row in rows if row['venue_id'] == self.survivor]
                if expected is None:
                    self.assertEqual(published, [])
                    self.assertNotIn(self.survivor, bundle['locations'])
                    self.assertNotIn(self.retired, bundle.get('venue_id_aliases', {}))
                    continue
                self.assertEqual(published, [dict(expected, venue_id=self.survivor)])
                self.assertEqual(bundle['locations'][self.survivor], location)
                self.assertEqual(bundle['venue_id_aliases'], {self.retired: self.survivor})
                queue = targets(published, registry, prior_rows, date.today(), prior_registry)
                self.assertEqual([item[3] for item in queue], [self.survivor] if name == 'returned' else [])
                self.assertEqual(self.observe_maps(previous, self.survivor).link, location['google_listing']['maps_url'])

    def test_maps_queue_and_direct_check_keep_the_confirmed_destination(self):
        runtime = rehearse(self.source, self.output, self.api, REPLY, self.survivor, self.retired)
        prior_rows = read_rows(runtime.root / 'pubs.csv')
        prior_registry = read_json(runtime.root / 'venue-registry.json')
        result = self.import_edition(runtime.root, 'alternate-locality', self.rows[:-1])
        row, = [item for item in read_rows(result / 'pubs.csv') if item['venue_id'] == self.survivor]
        base_registry = read_json(result / 'venue-registry.json')
        base_entry = base_registry['venues'][self.survivor]
        saved = base_entry['google_listing']
        pin = base_entry['verified_pin']
        base_entry['google_check'] = {'binding': [saved['pub_name'], saved['place_name'], saved['postcode'],
                                                  pin['lat'], pin['lng']],
                                      'date': date.today().isoformat(), 'outcome': 'named_listing'}
        self.assertEqual(targets([row], base_registry, prior_rows, date.today(), prior_registry), [])
        self.assertEqual(targets([row], base_registry, [row], date.today(), base_registry), [])
        for status in ('pending', 'missing', 'broken', 'pin change'):
            with self.subTest(status=status):
                registry = copy.deepcopy(base_registry)
                entry = registry['venues'][self.survivor]
                if status == 'pending':
                    entry['google_priority_pending'] = True
                elif status == 'missing':
                    del entry['google_listing']
                elif status == 'broken':
                    entry['google_listing']['maps_url'] = 'broken'
                else:
                    entry['verified_pin']['lat'] += .01
                queue = targets([row], registry, prior_rows, date.today(), prior_registry,
                                pending_only=status == 'pending')
                self.assertEqual([(rank, identifier) for rank, _, _, identifier, _, _ in queue],
                                 [(0, self.survivor)])
        for provider_result, expected in (
                (('named_listing', dict(saved, maps_url=cid_url('222222'))), 'destination_conflict'),
                (('pin_conflict', None), 'pin_conflict'),
                (('named_listing', saved), 'named_listing')):
            registry = copy.deepcopy(base_registry)
            entry = registry['venues'][self.survivor]
            entry['google_priority_pending'] = True
            with (patch('selenium.webdriver.Chrome'), patch('google_listings.os', SimpleNamespace(environ={})),
                  patch('google_listings.observe', return_value=provider_result) as observe):
                checks = check_google([row], registry, prior_rows, previous_registry=prior_registry)
            self.assertEqual(checks, {self.survivor: expected})
            observe.assert_called_once()
            self.assertEqual(observe.call_args.args[1]['place_name'], saved['place_name'])
            self.assertEqual(observe.call_args.args[3], {'maps_url': saved['maps_url']})
            self.assertEqual(entry['google_listing'], saved)
            self.assertEqual(entry['verified_pin'], base_registry['venues'][self.survivor]['verified_pin'])
            self.assertNotIn('google_priority_pending', entry)

    def test_conflicting_observations_open_a_scoped_github_question_and_clear_on_correction(self):
        runtime = rehearse(self.source, self.output, self.api, REPLY, self.survivor, self.retired)
        old, keep = self.rows[0], self.rows[-1]
        conflicting = dict(old, pg='Guest', dispense='G', notes='Guest on Fridays', last='2026 Q3')
        unrelated = dict(self.rows[1], notes='Garden open')
        incoming = [conflicting, unrelated, *self.rows[2:]]
        result = self.import_edition(runtime.root, 'conflicting', incoming)
        registry = read_json(result / 'venue-registry.json')
        bundle = read_json(result / 'directory-release.json')
        hold, = registry['pdf_identity_holds'].values()
        self.assertEqual(hold['observations'], {venue_key(old): [listing_fields(conflicting)],
                                               venue_key(keep): [listing_fields(keep)]})
        self.assertIn(keep, bundle['rows'])
        self.assertIn(unrelated, bundle['rows'])
        self.assertEqual(hold['reviewed_pairs'][self.survivor]['differing_fields'], ['pg', 'dispense', 'notes'])

        services = Transports(result)
        services.issue(5, 'Owner case index')
        api = VenueIssues(REPO, 'mock-token', OWNER['login'], OWNER['id'], services.open)
        store = GitHubIssueStateStore(REPO, 'mock-token', opener=services.open)
        smtp = MagicMock()
        smtp.return_value.__enter__.return_value.send_message.return_value = {}

        def git_bytes(revision, name):
            self.assertEqual(revision, REVISION)
            return (result / name).read_bytes()

        report = read_json(result / 'location-review.json')
        outcome = {'status': 'published', 'publication': {'edition': 'Fictional edition', 'commit': REVISION},
                   'event_id': 'push:123', 'pdf_revision': REVISION, 'kind': 'push',
                   'pages': {'commit': REVISION}, 'run_id': '123'}
        run = SimpleNamespace(data={}, env=dict(SMTP, GITHUB_REPOSITORY=REPO, GITHUB_RUN_ID='123'),
                              outcome=lambda *, opener: dict(outcome, readback=readback_at(REVISION, opener=opener)))
        # Use both workflow entry points with offline Git, HTTP and SMTP.
        with (patch('request_pages_release._git_bytes', side_effect=git_bytes),
              patch.dict('os.environ', {'GITHUB_OUTPUT': ''})):
            finalize(run, store, opener=services.open, smtp_factory=smtp, case_api=api)
            notify_live_review(REVISION, report, store, api, environ=SMTP,
                               opener=services.open, smtp_factory=smtp)
        tickets = [payload for method, path, payload in services.writes
                   if method == 'POST' and not path and payload['title'].startswith('Verify held PDF observations')]
        ticket, = tickets
        self.assertIn('disagree on Bass availability, dispense method, notes', ticket['body'])
        self.assertIn('Guest on Fridays', ticket['body'])
        self.assertIn('Lark District', ticket['body'])
        self.assertIn('West Lark', ticket['body'])
        self.assertIn('Guest · Gravity · Last sighting 2026 Q3', ticket['body'])
        self.assertIn('Permanent · Handpump · Last sighting 2026 Q2', ticket['body'])
        self.assertNotIn('full address', ticket['body'])
        self.assertNotIn(venue_key(old), ticket['body'])
        self.assertNotIn('&quot;pg&quot;', ticket['body'])
        self.assertIn('corrected edition', ticket['body'])

        issue, = [item for item in services.issues.values() if item['body'] == ticket['body']]
        number = issue['number']
        self.assertIsNone(identity(issue))
        _, cases = load_cases(result)
        ordinary = next(case for case in cases.values() if case['kind'] == 'coordinate')
        self.assertEqual(identity(dict(issue, body=case_marker(ordinary)))[0], 'coordinate')
        owner_api = VenueIssues(REPO, 'mock-token', OWNER_USER['login'], OWNER_USER['id'], services.open)
        workflow = Workflow(owner_api, result, REVISION, MagicMock(side_effect=AssertionError('No write admission')))
        stage = self.output / 'forbidden-owner-stage'
        writes = list(services.writes)
        case = cases['pdf-identity', self.survivor]
        token = case_token(case, REVISION)
        for text in (f'/verify-location {token} retain 51.45 -2.59 https://camra.org.uk/pubs/99999997',
                     f'/review-venue {token} hold Confirmed',
                     'Use the Google Maps pin and the address at 17 Aster Lane BS1 1AA. Close this case.'):
            comment = {'id': 90123, 'body': text, 'user': OWNER_USER, 'issue': number,
                       'html_url': f'{owner_api.url(number)}#issuecomment-90123',
                       'created_at': '2026-12-01T12:00:00Z', 'updated_at': '2026-12-01T12:00:00Z'}
            services.comments[comment['id']] = comment
            event = {'action': 'created', 'sender': OWNER_USER, 'repository': {'full_name': REPO},
                     'issue': issue, 'comment': comment}
            self.assertEqual(workflow.intake(number, event), 'ignored')
            with self.assertRaisesRegex(ValueError, 'corrected source edition'):
                handle_case_response(result, stage, event, owner_api, cases)
        self.assertEqual(services.writes, writes)
        self.assertEqual(services.issues[number]['state'], 'open')
        self.assertFalse(stage.exists())
        self.assertEqual(read_json(result / 'venue-registry.json'), registry)

        forged = copy.deepcopy(registry)
        dispute, = forged['pdf_identity_holds'].values()
        dispute['observations'][venue_key(old)][0]['notes'] = 'Invented source observation'
        self.assertIn('identity hold evidence disagrees',
                      validate_pdf_listings(result / PDF, bundle['rows'], registry=forged)[0])
        corrected = self.import_edition(result, 'corrected', incoming[:-1])
        self.assertNotIn('pdf_identity_holds', read_json(corrected / 'venue-registry.json'))
        self.assertIn(dict(conflicting, venue_id=self.survivor), read_rows(corrected / 'pubs.csv'))

    def test_repeated_confirmed_key_is_held_without_weakening_source_guards(self):
        runtime = rehearse(self.source, self.output, self.api, REPLY, self.survivor, self.retired)
        repeated = dict(self.rows[0], notes='Guest on Fridays')
        edition = self.import_edition(runtime.root, 'repeated', [repeated, *self.rows])
        registry = read_json(edition / 'venue-registry.json')
        key = venue_key(repeated)
        self.assertEqual(registry['pdf_duplicates'][key]['disposition'], 'identity_hold')
        hold, = registry['pdf_identity_holds'].values()
        self.assertEqual(len(hold['observations'][key]), 2)
        self.assertTrue(hold['reviewed_pairs'][self.survivor]['repeated_key'])
        pdf = self.output / 'mass-loss.pdf'
        write_pdf(pdf, [repeated, *self.rows[:15]])
        with self.assertRaisesRegex(ValueError, 'Row count changed too much'):
            import_again(edition, self.output / 'mass-loss', pdf)

    def test_production_pdf_replays_every_release_file(self):
        baseline = self.output / 'production-copy'
        copy_inputs(ROOT, baseline)
        result = import_again(baseline, self.output / 'production-replay')
        validate_candidate(result)
        for name in RELEASE_FILES:
            self.assertEqual((result / name).read_bytes(), (baseline / name).read_bytes(), name)
        verify_public(result, Transports(result).open)

    def observe_maps(self, root, identifier, third_party=None, panel_title=None):
        bundle = read_json(root / 'directory-release.json')
        registry = read_json(root / 'venue-registry.json')
        row, = (item for item in bundle['rows'] if item['venue_id'] == identifier)
        location = bundle['locations'][identifier]
        entry = registry['venues'][identifier]
        saved = entry['google_listing']
        cid = listing_cid(saved['maps_url'])
        if third_party:
            other = registry['venues'][third_party]
            other['google_listing'] = dict(maps_url=cid_url(cid), **{
                field: other['listing'][field] for field in ('pub_name', 'place_name', 'postcode')})
        address = location['directions_address']
        town = saved['place_name'].partition(':')[0]
        page = panel(title=panel_title or row['pub_name'], address=f'{address["street"]}, {town} {row["postcode"]}',
                     feature=(FEATURE[0], int(cid)))
        page['url'] = page['url'].replace(f'!3d{POINT["lat"]}!4d{POINT["lng"]}',
                                          f'!3d{location["lat"]}!4d{location["lng"]}')
        browser = BrowserFixture(page, page)
        try:
            return observe_primary(row, location, entry, registry, cid, browser=browser.browser)
        finally:
            self.assertEqual(browser.requests, [cid_url(cid), cid_url(cid)])

    def test_maps_observation_passes_after_reimport_and_third_party_still_collides(self):
        conflict = 'google-primary-ambiguous-identity-already-bound-to-another-venue'

        with self.assertRaisesRegex(MapsHold, conflict):
            self.observe_maps(self.source, self.survivor)
        runtime = rehearse(self.source, self.output, self.api, REPLY, self.survivor, self.retired)
        reimported = self.output / 'reimport' / 'release'
        published = read_json(runtime.root / 'directory-release.json')['locations'][self.survivor]
        observed = self.observe_maps(runtime.root, self.survivor)
        self.assertEqual(observed.link, published['google_listing']['maps_url'])
        self.assertEqual(observed.point, {field: published[field] for field in ('lat', 'lng')})
        self.assertEqual(observed, self.observe_maps(reimported, self.survivor))
        with self.assertRaisesRegex(MapsHold, conflict):
            self.observe_maps(reimported, self.survivor, self.rows[1]['venue_id'])

    def test_explicit_dispatch_owner_and_exact_issue_chain_are_required(self):
        for variant in ('consent', 'attempt', 'owner', 'edited', 'proposal', 'later', 'stale-head', 'foreign-case'):
            with self.subTest(variant=variant):
                api = copy.deepcopy(self.api)
                runtime = Offline(self.source, self.output / variant, api)
                env, event = request(BASE, ISSUE, REPLY, self.survivor, self.retired)
                if variant == 'consent':
                    event['inputs']['consolidate'] = 'false'
                elif variant == 'attempt':
                    env['GITHUB_RUN_ATTEMPT'] = '2'
                elif variant == 'owner':
                    env['GITHUB_ACTOR_ID'] = '17'
                elif variant == 'edited':
                    api.comments[ISSUE][-1]['lastEditedAt'] = '2026-01-01T00:07:00Z'
                elif variant == 'proposal':
                    api.comments[ISSUE][3]['body'] = 'The proposal is missing.'
                elif variant == 'later':
                    api.comments[ISSUE].append(dict(api.comments[ISSUE][-2], id=1007, body='Keep them separate',
                        html_url=f'{URL}#issuecomment-1007', created_at='2026-01-01T00:07:00Z'))
                    api.issues[ISSUE]['comments'] += 1
                elif variant == 'stale-head':
                    runtime.sha = 'c' * 40
                elif variant == 'foreign-case':
                    api.issues[ISSUE]['id'] += 1
                with self.assertRaises(ValueError):
                    execute(env, event, runtime, self.output / variant / 'work')
                self.assertEqual((runtime.promotions, runtime.deployments, api.mutations), (0, 0, []))

    def test_inaccessible_rendered_readback_cannot_write_or_close(self):
        runtime = Offline(self.source, self.output / 'render', self.api)
        runtime.render_available = False
        env, event = request(BASE, ISSUE, REPLY, self.survivor, self.retired)
        with self.assertRaisesRegex(OSError, 'browser is inaccessible'):
            execute(env, event, runtime, self.output / 'blocked')
        self.assertEqual((runtime.promotions, runtime.deployments, self.api.mutations), (1, 1, []))
        self.assertEqual(self.api.issues[ISSUE]['state'], 'open')

    def test_separate_ingestion_decision_holds_the_pair(self):
        write_json(self.source / 'ingestion-decisions.json',
                   {'identity_aliases': {'fictional alternative': {'previous_key': venue_key(self.rows[0])}}})
        runtime = Offline(self.source, self.output / 'conflict', self.api)
        with self.assertRaisesRegex(ValueError, 'A separate decision involves the pair'):
            execute(*request(BASE, ISSUE, REPLY, self.survivor, self.retired), runtime, self.output / 'work')
        self.assertEqual((runtime.promotions, runtime.deployments, self.api.mutations), (0, 0, []))

    def test_same_pdf_correction_keeps_uncached_observation_and_saved_published_point(self):
        # The source postcode is archival evidence; only the reviewed published
        # postcode has a saved point. Both the promotion and reimport must be offline.
        published = self.rows[1]
        observed = dict(listing_fields(published), postcode='BS2 1ZZ')
        write_pdf(self.source / PDF, [self.rows[0], observed, *self.rows[2:]])
        key = venue_key(observed)
        registry = read_json(self.source / 'venue-registry.json')
        registry['venues'][published['venue_id']]['aliases'].insert(0, key)
        correction = dict(observation=observed, postcode=published['postcode'], venue_id=published['venue_id'],
                          pdf_sha256=hashlib.sha256((self.source / PDF).read_bytes()).hexdigest(),
                          address=f'17 Example Lane, {published["postcode"]}', checked_at=date.today().isoformat(),
                          reason='Fictional reviewed postcode', reviewed_by='Fictional owner',
                          source_url='https://example.test/address', review_url='https://example.test/review')
        manifest = {'pdf_postcode_corrections': {key: correction}}
        registry.update(manifest)
        write_json(self.source / 'ingestion-decisions.json', manifest)
        codes = read_json(self.source / 'pub-coordinates.json')['coordinates']
        self.assertNotIn(observed['postcode'], codes)
        write_release(self.source, self.rows, registry, read_json(self.source / 'directory-meta.json'), codes)
        with patch('ingest_directory.urlopen', side_effect=AssertionError('Unexpected postcode lookup')) as lookup:
            runtime = rehearse(self.source, self.output, self.api, REPLY, self.survivor, self.retired)
            lookup.assert_not_called()
        self.assertIn(published, read_rows(runtime.root / 'pubs.csv'))
        self.assertEqual(read_json(runtime.root / 'ingestion-decisions.json'), manifest)
        self.assertEqual(read_json(runtime.root / 'venue-registry.json')['pdf_postcode_corrections'], manifest['pdf_postcode_corrections'])
        self.assertEqual(read_json(runtime.root / 'pub-coordinates.json')['coordinates'], codes)

    def test_uncached_reconciled_postcode_blocks_before_lookup(self):
        edition = self.output / 'uncached.pdf'
        new_row = dict(self.rows[1], pub_name='Uncached Quill', place_name='Other Hamlet', postcode='BS3 1ZZ')
        write_pdf(edition, [*self.rows, new_row])
        write_json(self.source / 'postcode-overrides.json', {'BS3 1ZZ': {'postcode': 'BS2 1AA'}})
        with patch('ingest_directory.urlopen') as lookup:
            with self.assertRaisesRegex(ValueError, 'Published postcodes have no saved coordinates: BS3 1ZZ'):
                import_again(self.source, self.output / 'uncached', edition)
            lookup.assert_not_called()

    def test_bot_readback_disallows_changes_to_proof(self):
        runtime = Offline(self.source, self.output / 'tampered-bot', self.api)
        original_request = self.api.request

        def changed(method, endpoint, payload=None):
            response = original_request(method, endpoint, payload)
            if method == 'GET' and endpoint == '/comments/1004':
                response['performed_via_github_app']['node_id'] = 'different_app'
            return response

        with patch.object(self.api, 'request', side_effect=changed):
            with self.assertRaisesRegex(ValueError, 'case bot comment'):
                execute(*request(BASE, ISSUE, REPLY, self.survivor, self.retired), runtime, self.output / 'work')
        self.assertEqual((runtime.promotions, self.api.mutations), (0, []))

    def test_receipt_post_with_lost_response_settles_without_a_second_post(self):
        runtime = Offline(self.source, self.output / 'lost-receipt-response', self.api)
        original_request = self.api.request

        def lose_response(method, endpoint, payload=None):
            response = original_request(method, endpoint, payload)
            if method == 'POST':
                raise OSError('Fictional response lost after writing the receipt')
            return response

        with patch.object(self.api, 'request', side_effect=lose_response):
            with self.assertRaisesRegex(OSError, 'lost after writing'):
                execute(*request(BASE, ISSUE, REPLY, self.survivor, self.retired), runtime, self.output / 'lost')
        self.assertEqual(execute(*request(PUBLISHED, ISSUE, REPLY, self.survivor, self.retired),
                                 runtime, self.output / 'settle-receipt'), 'completed')
        self.assertEqual([method for method, _, _ in self.api.mutations], ['POST', 'PATCH'])
        self.assertEqual((runtime.promotions, runtime.deployments), (1, 1))

    def test_public_readback_allows_delivery_markup_but_requires_visitor_markers_and_data(self):
        runtime = Offline(self.source, self.output / 'pages', self.api)
        verify_public(runtime.root, runtime.opener)
        homepage = runtime.public / 'index.html'
        original = homepage.read_bytes()
        marker = VISITOR_CHECKS['problem report form']
        homepage.write_bytes(original.replace(marker, b''))
        with self.assertRaisesRegex(ValueError, 'Missing homepage visitor markers: problem report form'):
            verify_public(runtime.root, runtime.opener)
        homepage.write_bytes(original)
        csv = runtime.public / 'pubs.csv'
        csv.write_bytes(csv.read_bytes() + b'\n')
        with self.assertRaisesRegex(PagesReleaseError, 'pubs.csv differs'):
            verify_public(runtime.root, runtime.opener)

    def test_actions_readback_uses_run_details_and_matches_original_attempt(self):
        api = SurvivorGitHub()
        env, _ = request(BASE, ISSUE, REPLY, self.survivor, self.retired)
        run = self.api.actions_run('1')
        with patch.object(api, 'json', return_value=run) as read:
            check_run(api, env, BASE)
            read.assert_called_once_with('/actions/runs/1')
        for change in (dict(run_attempt=True), dict(run_attempt=2), dict(head_sha='e' * 40),
                       dict(triggering_actor=dict(OWNER_USER, id=1))):
            with self.subTest(change=change), patch.object(api, 'json', return_value=dict(run, **change)):
                with self.assertRaisesRegex(ValueError, 'protected owner workflow attempt'):
                    check_run(api, env, BASE)

    def test_rendered_probe_opens_both_ids_on_desktop_and_mobile_with_runner_driver(self):
        bundle = read_json(self.source / 'directory-release.json')
        runtime = Production(self.source, 'fictional_token')
        driver_root = self.output / 'runner-driver'
        driver_path = str(driver_root / 'chromedriver')
        with patch.dict('os.environ', {'CHROMEWEBDRIVER': str(driver_root)}, clear=True), \
                patch('venue_owner_survivor.shutil.which', side_effect=lambda name: driver_path if name == driver_path else None), \
                patch('selenium.webdriver.Chrome') as chrome, patch('selenium.webdriver.chrome.service.Service') as service:
            driver = chrome.return_value.__enter__.return_value
            driver.get.side_effect = lambda url: setattr(driver, 'current_url', url)
            driver.execute_script.return_value = True
            runtime.rendered(self.survivor, self.retired, bundle)
        service.assert_called_once_with(driver_path)
        urls = [f'{LIVE_URL}/?venue={identifier}' for identifier in (self.survivor, self.retired)]
        self.assertEqual([call.args[0] for call in driver.get.call_args_list], urls * 2)
        self.assertEqual([call.args[:2] for call in driver.execute_script.call_args_list],
                         [(RENDERED_VENUE, False)] * 2 + [(RENDERED_VENUE, True)] * 2)
        driver.execute_cdp_cmd.assert_called_once_with('Emulation.setDeviceMetricsOverride',
            {'mobile': True, 'width': 390, 'height': 844, 'deviceScaleFactor': 1})


class CarriedPremisesTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('Tests must stay offline')))
        workspace = self.enterContext(tempfile.TemporaryDirectory())
        self.output = Path(workspace)
        self.source = self.output / 'source'
        self.api, self.survivor, self.retired, self.rows = fixture(self.source, asymmetric=True)

    def test_publish_reimport_settle_and_use_original_maps_destination(self):
        runtime = rehearse(self.source, self.output, self.api, REPLY, self.survivor, self.retired)
        bundle = read_json(runtime.root / 'directory-release.json')
        prior = read_json(self.source / 'directory-release.json')
        registry = read_json(runtime.root / 'venue-registry.json')
        originals = read_json(self.source / 'venue-registry.json')['venues']
        record = registry[REDIRECTS][self.retired]
        selected = registry['venues'][self.survivor]
        old, keep = self.rows[0], self.rows[-1]
        self.assertEqual(record['survivor_entry'], originals[self.survivor])
        self.assertEqual(record['retired_entry'], originals[self.retired])
        self.assertEqual(record['locations'], {key: prior['locations'][key] for key in (self.survivor, self.retired)})
        self.assertEqual(selected['google_listing'], originals[self.retired]['google_listing'])
        self.assertEqual(selected['google_check'], originals[self.survivor]['google_check'])
        self.assertEqual(selected['verified_pin']['premises_review'],
                         originals[self.retired]['verified_pin']['premises_review'])
        self.assertEqual(selected['verified_pin']['evidence'], originals[self.survivor]['verified_pin']['evidence'])
        self.assertIn(keep, bundle['rows'])
        location = bundle['locations'][self.survivor]
        self.assertTrue(location['new_or_returning'])
        self.assertEqual(location['search_aliases'], [old['pub_name']])
        self.assertEqual(location['directions_address'], prior['locations'][self.survivor]['directions_address'])
        self.assertEqual(location['premises_precision'], 'building')
        for root in (runtime.root, self.output / 'reimport' / 'release'):
            observed = SurvivorPublicationTests.observe_maps(self, root, self.survivor, panel_title=old['pub_name'])
            self.assertEqual((observed.link, observed.point),
                             (location['google_listing']['maps_url'], {field: location[field] for field in ('lat', 'lng')}))
        pending = copy.deepcopy(registry)
        pending['venues'][self.survivor]['google_priority_pending'] = True
        saved = selected['google_listing']
        with (patch('selenium.webdriver.Chrome'),
              patch('google_listings.observe', return_value=('named_listing', dict(saved, maps_url=cid_url('987'))))
              as observe):
            self.assertEqual(check_google([keep], pending, bundle['rows'], previous_registry=registry),
                             {self.survivor: 'destination_conflict'})
        observe.assert_called_once()
        self.assertEqual(observe.call_args.args[1], listing_fields(old))
        self.assertEqual(observe.call_args.args[3], {'maps_url': saved['maps_url']})
        self.assertEqual(pending['venues'][self.survivor]['google_listing'], saved)

        # Each genuinely new edition consumes the prior output.
        old_only = dict(old, last='2027 Q1', pg='Guest', dispense='G', notes='Guest on Fridays')
        keep_only = dict(keep, last='2027 Q1')
        both_primary = dict(keep, last='2027 Q2')
        editions = (
            ('older-label', [old_only], old_only, False, old_only),
            ('selected-label', [keep_only], keep_only, False, keep_only),
            ('both', [dict(old, last='2027 Q2'), keep_only], both_primary, False, None),
            ('conflicting', [dict(old, pg='Guest'), keep], both_primary, True, None),
            ('neither', [], None, False, None),
            ('conflict-without-prior', [old_only, keep_only], None, True, None),
            ('returned', [old_only], old_only, False, None),
        )
        previous = self.output / 'reimport' / 'release'
        source_hashes = {hashlib.sha256((previous / PDF).read_bytes()).hexdigest()}
        for name, pair_rows, expected, conflict, highlighted in editions:
            with self.subTest(edition=name):
                filler = [dict(self.rows[1], last='2027 Q3', notes=f'Edition {name}'), *self.rows[2:-1]]
                highlights = [venue_key(highlighted)] if highlighted else []
                metadata = read_json(previous / 'directory-meta.json')
                write_json(previous / 'candidate-directory-meta.json', dict(metadata, new_or_returning=highlights))
                pdf = self.output / f'{name}.pdf'
                write_pdf(pdf, [*filler, *pair_rows], highlights)
                source_hash = hashlib.sha256(pdf.read_bytes()).hexdigest()
                self.assertNotIn(source_hash, source_hashes)
                source_hashes.add(source_hash)
                previous = import_again(previous, self.output / name, pdf)
                validate_candidate(previous)
                self.assertEqual((previous / PDF).read_bytes(), pdf.read_bytes())
                next_bundle = read_json(previous / 'directory-release.json')
                next_registry = read_json(previous / 'venue-registry.json')
                next_entry = next_registry['venues'][self.survivor]
                self.assertEqual(next_registry[REDIRECTS][self.retired], record)
                self.assertEqual(bool(next_registry.get('pdf_identity_holds')), conflict)
                self.assertIn(filler[-1], next_bundle['rows'])
                self.assertEqual(next_entry['aliases'], selected['aliases'])
                self.assertEqual(next_entry['verified_pin'], selected['verified_pin'])
                self.assertEqual(next_entry['google_listing'], selected['google_listing'])
                self.assertEqual(next_entry['google_check'], selected['google_check'])
                self.assertEqual([row for row in next_bundle['rows'] if row['venue_id'] == self.survivor],
                                 [] if expected is None else [dict(expected, venue_id=self.survivor)])
                self.assertNotIn(self.retired, next_registry['venues'])
                self.assertEqual(next_bundle.get('venue_id_aliases', {}).get(self.retired),
                                 self.survivor if expected else None)
                if expected:
                    next_location = next_bundle['locations'][self.survivor]
                    alternate = keep if venue_key(expected) == venue_key(old) else old
                    self.assertEqual(next_entry['current_key'], venue_key(expected))
                    self.assertEqual(next_location['search_aliases'], [alternate['pub_name']])
                    self.assertEqual(bool(next_location.get('new_or_returning')), bool(highlighted))
                    for field in ('lat', 'lng', 'checked_at', 'premises_precision', 'directions_address', 'google_listing'):
                        self.assertEqual(next_location[field], location[field])
                    observed = SurvivorPublicationTests.observe_maps(
                        self, previous, self.survivor, panel_title=old['pub_name'])
                    self.assertEqual(observed.link, location['google_listing']['maps_url'])
                if name == 'older-label':
                    next_entry['listing']['pub_name'] = old['pub_name'].upper()
                    with self.assertRaisesRegex(ValueError, 'differ from the original'):
                        checked_redirects(next_registry)

    def test_partial_foreign_or_tampered_edit_history_blocks_before_promotion(self):
        for variant in ('errors', 'missing-page-info', 'next-page', 'previous-page', 'extra-edit', 'missing-edit',
                        'deleted', 'unknown-delete', 'foreign', 'human', 'unknown-editor', 'order', 'too-early',
                        'too-late', 'last-edit-time', 'old-suffix', 'new-body', 'question-edited', 'answer-edited'):
            with self.subTest(variant=variant):
                api = Inventory(self.api.issues.values(), self.api.comments, ISSUE,
                                graphql=copy.deepcopy(self.api.graphql.responses))
                response = api.graphql.responses['fictional_issue']
                node = response['data']['node']
                edits = node['userContentEdits']
                newest, oldest = edits['nodes']
                if variant == 'errors':
                    response['errors'] = [{'message': 'Fictional partial read'}]
                elif variant == 'missing-page-info':
                    del edits['pageInfo']
                elif variant in ('next-page', 'previous-page'):
                    edits['pageInfo']['hasNextPage' if variant == 'next-page' else 'hasPreviousPage'] = True
                elif variant == 'extra-edit':
                    edits['totalCount'] = 3
                elif variant == 'missing-edit':
                    edits['nodes'].pop()
                elif variant == 'deleted':
                    oldest['deletedAt'] = newest['editedAt']
                elif variant == 'unknown-delete':
                    del oldest['deletedAt']
                elif variant == 'foreign':
                    newest['editor']['databaseId'] += 1
                elif variant == 'human':
                    oldest['editor']['__typename'] = 'User'
                elif variant == 'unknown-editor':
                    newest['editor'] = None
                elif variant == 'order':
                    edits['nodes'].reverse()
                elif variant in ('too-early', 'too-late', 'last-edit-time'):
                    node['lastEditedAt'] = {'too-early': '2026-01-01T00:02:00Z',
                                            'too-late': '2026-01-01T00:03:01Z',
                                            'last-edit-time': '2026-01-01T00:02:45Z'}[variant]
                    if variant != 'last-edit-time':
                        newest['editedAt'] = node['lastEditedAt']
                elif variant == 'old-suffix':
                    oldest['diff'] = oldest['diff'].replace('West Lark', 'Third Location') + '\n'
                elif variant == 'new-body':
                    node['body'] = newest['diff'] = node['body'].replace('latest decision', 'latest finding')
                    api.issues[ISSUE]['body'] = node['body']
                else:
                    identifier = 1002 if variant == 'question-edited' else REPLY
                    api.graphql.responses[f'fictional_comment_{identifier}']['data']['node']['lastEditedAt'] = node['lastEditedAt']
                runtime = Offline(self.source, self.output / variant, api)
                with self.assertRaises(ValueError):
                    execute(*request(BASE, ISSUE, REPLY, self.survivor, self.retired), runtime, self.output / 'work')
                self.assertEqual((runtime.promotions, runtime.deployments, api.mutations), (0, 0, []))

    def test_carried_evidence_must_remain_tied_to_both_originals(self):
        bundle = read_json(self.source / 'directory-release.json')
        registry = read_json(self.source / 'venue-registry.json')
        authority = original_thread(self.api, bundle, registry['venues'], ISSUE, REPLY,
                                    self.survivor, self.retired, False)[-1]
        for variant in ('cid', 'coordinates', 'source', 'address', 'inactive', 'expired', 'review', 'third-party-link'):
            with self.subTest(variant=variant):
                candidate, proof = copy.deepcopy((registry, authority))
                survivor = candidate['venues'][self.survivor]
                pin = survivor['verified_pin']
                item = pin['evidence'][0]
                if variant == 'cid':
                    proof['premises_cid'] = '987'
                elif variant == 'coordinates':
                    pin['lat'] += .00001
                elif variant == 'source':
                    item['url'] = 'https://camra.org.uk/pubs/99999999'
                elif variant == 'address':
                    item['reference_address'] = '18 Aster Lane'
                elif variant == 'inactive':
                    item['disposition'] = 'superseded_by_source_refresh'
                elif variant == 'expired':
                    item['checked_at'] = '2000-01-01'
                elif variant == 'review':
                    survivor['independent_location_check'] = {'manual_action_required': True}
                else:
                    candidate['venues'][self.rows[1]['venue_id']]['google_listing'] = {
                        'maps_url': bundle['locations'][self.retired]['google_listing']['maps_url']}
                with self.assertRaises(ValueError):
                    new_record(self.source, bundle, candidate, BASE, self.survivor, self.retired, proof)

        runtime = rehearse(self.source, self.output, self.api, REPLY, self.survivor, self.retired)
        published = read_json(runtime.root / 'venue-registry.json')
        tampered = copy.deepcopy(published)
        tampered['venues'][self.survivor]['verified_pin']['premises_review']['venue_key'] = venue_key(self.rows[-1])
        with self.assertRaisesRegex(ValueError, 'differ from the original'):
            checked_redirects(tampered)
        history = self.api.graphql.responses['fictional_issue']['data']['node']['userContentEdits']['nodes']
        history[0]['id'] = 'fictional_replaced_edit'
        with self.assertRaisesRegex(ValueError, 'Original decision provenance changed'):
            execute(*request(PUBLISHED, ISSUE, REPLY, self.survivor, self.retired, '3'),
                    runtime, self.output / 'settled-with-different-history')
        self.assertEqual([item[0] for item in self.api.mutations], ['POST', 'PATCH'])


if __name__ == '__main__':
    unittest.main()
