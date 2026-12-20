"""Fictional duplicate cases using the real parser, importer and publisher entry point."""
import copy
import hashlib
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from bass_maps_panel import observe_primary
from bass_pin_review import pair_binding
from directory_release import (REDIRECTS, bootstrap_registry, check_transition, fingerprint, listing_fields,
                               read_json, read_rows, reconcile, venue_key, write_json, write_release,
                               permanent_id, validate_pdf_listings)
from request_pages_release import PagesReleaseError, VISITOR_CHECKS
from tests.rehearse_venue_survivor import (BASE, OWNER_USER, PUBLISHED, ROOT, SIMULATED_ACTIONS_APP, Inventory, Offline,
                                          import_again, rehearse, request)
from tests.test_bass_maps_panel import BrowserFixture, FEATURE, POINT, panel
from venue_owner_intent import REPOSITORY, receipt_key
from venue_owner_maps import MapsHold, cid_url, listing_cid
from venue_owner_survivor import (LIVE_URL, RENDERED_VENUE, Production, SurvivorGitHub, check_run, execute,
                                  verify_public)
from venue_review_cases import BOT

ISSUE, ISSUE_ID, REPLY = 901, 901010, 1005
URL = f'https://github.com/{REPOSITORY}/issues/{ISSUE}'
PDF = 'latest-bass-directory.pdf'


def write_pdf(path, rows):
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
        for x, field in zip((115, 260, 410, 510, 590, 660),
                            ('pub_name', 'place_name', 'postcode', 'pg', 'last', 'dispense'), strict=True):
            cell(x, 750 - index * 20, row[field])
    cell(30, 220, f'Total {len(rows)}')
    stream = DecodedStreamObject()
    stream.set_data('\n'.join(lines).encode('ascii'))
    page[name('/Contents')] = writer._add_object(stream)
    writer.write(path)


def fixture(root):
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
    filler = [row(f'Fixture Pub {i}', f'Fixture Place {i}', 'BS2 1AA') for i in range(24)]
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
                           reference_coordinate=point, reference_name='Paper Swan', reference_address='17 Aster Lane')],
            premises_review=dict(checked_at=checked, venue_key=venue_key(item), point=point, precision='building',
                                 basis='Fictional occupancy and building', building_url=building,
                                 geometry_feature='way/999999997', sources=[building, occupancy],
                                 identity_sources=[occupancy]))
    (root / 'index.html').write_bytes((ROOT / 'index.html').read_bytes())
    write_pdf(root / PDF, rows)
    write_json(root / 'trading-notices.json', {'schema_version': 1, 'notices': [], 'manual_hides': []})
    write_release(root, rows, {'schema_version': 1, 'venues': venues}, {'new_or_returning': []},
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
    first = comment(1003, 'These are duplicates', OWNER_USER)
    reply = comment(REPLY, f'Keep listing {survivor} as the survivor', OWNER_USER)
    binding = pair_binding(bundle, pair, [anchor])
    proposal = comment(1004, f'[{first["body"]}]({first["html_url"]})\n\n'
                       f'<!-- bass-pin-duplicate-owner:v1:{ISSUE_ID}:{binding}:{receipt_key(issue, first)}:proposed:none -->')
    confirmation = comment(1006, f'[Original owner reply]({reply["html_url"]})\n\n'
                          f'<!-- bass-pin-duplicate-owner:v1:{ISSUE_ID}:{binding}:{receipt_key(issue, reply)}:confirmed:{survivor} -->')
    thread = [anchor, comment(1002, 'Please review the duplicate candidates.'), first, proposal, reply, confirmation]
    issue['comments'] = len(thread)
    return Inventory([issue], {ISSUE: thread}, ISSUE), survivor, retired, rows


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

        changed = [dict(self.rows[0], place_name='Changed Lark'), *self.rows[1:]]
        altered = self.output / 'changed.pdf'
        write_pdf(altered, changed)
        with self.assertRaisesRegex(ValueError, 'competing source observation'):
            import_again(runtime.root, self.output / 'changed', altered)
        tampered = copy.deepcopy(registry)
        tampered[REDIRECTS][self.retired]['retired_entry']['listing']['last'] = '2026 Q3'
        errors = validate_pdf_listings(runtime.root / PDF, bundle['rows'], registry=tampered)
        self.assertIn('redirect was rebound', errors[0])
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

    def test_maps_observation_passes_after_reimport_and_third_party_still_collides(self):
        conflict = 'google-primary-ambiguous-identity-already-bound-to-another-venue'

        def observe(root, third_party=False):
            bundle = read_json(root / 'directory-release.json')
            registry = read_json(root / 'venue-registry.json')
            row, = (item for item in bundle['rows'] if item['venue_id'] == self.survivor)
            location = bundle['locations'][self.survivor]
            entry = registry['venues'][self.survivor]
            cid = listing_cid(entry['google_listing']['maps_url'])
            if third_party:
                other = registry['venues'][self.rows[1]['venue_id']]
                other['google_listing'] = dict(maps_url=cid_url(cid), **{
                    field: other['listing'][field] for field in ('pub_name', 'place_name', 'postcode')})
            address = location['directions_address']
            page = panel(title=row['pub_name'], address=f'{address["street"]}, {row["place_name"]} {row["postcode"]}',
                         feature=(FEATURE[0], int(cid)))
            page['url'] = page['url'].replace(f'!3d{POINT["lat"]}!4d{POINT["lng"]}',
                                              f'!3d{location["lat"]}!4d{location["lng"]}')
            browser = BrowserFixture(page, page)
            try:
                return observe_primary(row, location, entry, registry, cid, browser=browser.browser)
            finally:
                self.assertEqual(browser.requests, [cid_url(cid), cid_url(cid)])

        with self.assertRaisesRegex(MapsHold, conflict):
            observe(self.source)
        runtime = rehearse(self.source, self.output, self.api, REPLY, self.survivor, self.retired)
        reimported = self.output / 'reimport' / 'release'
        published = read_json(runtime.root / 'directory-release.json')['locations'][self.survivor]
        observed = observe(runtime.root)
        self.assertEqual(observed.link, published['google_listing']['maps_url'])
        self.assertEqual(observed.point, {field: published[field] for field in ('lat', 'lng')})
        self.assertEqual(observed, observe(reimported))
        with self.assertRaisesRegex(MapsHold, conflict):
            observe(reimported, third_party=True)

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


if __name__ == '__main__':
    unittest.main()
