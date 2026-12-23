import base64
import json
import re
import shutil
import subprocess
import unittest
from contextlib import contextmanager
from datetime import date
from itertools import count
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, quote, quote_plus, urlsplit

from bass_maps_assessment import address_street, checked_panel
from bass_maps_panel import _DOM_READ, observe_primary
from venue_owner_evidence import Evidence
from venue_owner_maps import MAPS, MapsHold, NamedPlace, cid_url, verify_visitor, visitor_popup


ROW = {'venue_id': 'v-test', 'pub_name': 'Crown & Anchor', 'place_name': 'Testwick: Lower Testwick',
       'postcode': 'AB1 2CD'}
POINT = {'lat': 52.123456, 'lng': -2.123456}
LOCATION = {**POINT, 'precision': 'venue', 'premises_precision': 'building',
            'directions_address': {'street': '23 Main Street', 'postcode': ROW['postcode']}}
ENTRY = {'listing': ROW}
FEATURE = (int('4870993a4d503833', 16), 322)
CID = str(FEATURE[1])
TITLE = 'The Crown and Anchor'
ADDRESS = '23 Main Street, Testwick AB1 2CD, United Kingdom'
REFERENCE_TITLE = 'Crown & Anchor Inn'
ADDRESS_FEATURE = (FEATURE[0], 456)


def corroborated_entry(*, extra=()):
    proof = {'source': 'camra', 'url': 'https://camra.org.uk/pubs/example', 'checked_at': date.today().isoformat(),
             'reference_name': f'{REFERENCE_TITLE}, Testwick - Pub', 'reference_address': '23 Main Street',
             'reference_postcode': ROW['postcode'], 'reference_coordinate': POINT}
    return ENTRY | {'verified_pin': {**POINT, 'evidence': [proof, *extra]}}


def place_id(feature):
    raw = b'\x0a\x12\x09' + feature[0].to_bytes(8, 'little') + b'\x11' + feature[1].to_bytes(8, 'little')
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


def panel(*, title=TITLE, address=ADDRESS, feature=FEATURE, place_id='', category='Pub', **changes):
    url = (f'{MAPS}/place/Different+URL+Label/@52,-2,17z/data=!4m6!3m5!1s{feature[0]:#x}:{feature[1]:#x}'
           f'!8m2!3d{POINT["lat"]}!4d{POINT["lng"]}!16s%2Fg%2Fexample')
    if place_id:
        url += f'!19s{place_id}'
    pane = {'title': title, 'categories': [category],
            'addresses': [{'label': f'Address: {address}', 'text': f'\ue0c8\n{address}'}]}
    return dict(url=url, panes=[pane], consent=False, placeLinks=[], resultFeed=False, body=title) | changes


def search(*links, body='Results'):
    return panel(url=MAPS + '/search/Crown', panes=[], resultFeed=True, placeLinks=list(links), body=body)


def address_feature(title='23 Main St', address='23 Main St, Testwick AB1 2CD', *, route_title=None):
    page = panel(feature=ADDRESS_FEATURE, panes=[], body='')
    page['url'] = page['url'].replace('Different+URL+Label', quote_plus(route_title or title, safe=','))
    return page | {'nonBusiness': {'title': title, 'address': address}}


def matching_business(**changes):
    return panel(**({'title': 'The ' + REFERENCE_TITLE,
                     'address': f'{REFERENCE_TITLE}, 23 Main St, Testwick AB1 2CD'} | changes))


def hotel_panel(title, address, *, feature=FEATURE):
    page = panel(title=title, address=address, feature=feature)
    page['url'] = page['url'].replace('!8m2', '!5m2!4m1!1i2!8m2')
    page['panes'][0]['categories'] = []
    page['panes'][0]['hotel'] = True
    page['panes'][0]['addresses'][0]['explicit'] = True
    return page


class BrowserFixture:
    def __init__(self, *pages, redirects=(), log=True):
        self.pages = iter(pages)
        self.redirects = redirects
        self.log_navigation = log
        self.requests = []
        self.events = []

    def get(self, url):
        self.requests.append(url)
        self.page = next(self.pages)
        if self.log_navigation:
            for target in (url, *self.redirects):
                self.document(target)

    def document(self, url, method='GET'):
        event = {'method': 'Network.requestWillBeSent', 'params': {'type': 'Document', 'frameId': 'map',
                 'request': {'url': url, 'method': method}}}
        self.events.append({'message': json.dumps({'message': event})})

    def get_log(self, name):
        assert name == 'performance'
        events, self.events = self.events, []
        return events

    def execute_script(self, script, limit):
        assert 'location.href' in script and limit == 30
        return json.dumps(self.page)

    @contextmanager
    def browser(self):
        yield self

    def observe(self, row=ROW, location=LOCATION, entry=ENTRY, registry=None, *, cid=None):
        registry = registry if registry is not None else {'venues': {row['venue_id']: entry}}
        with patch('bass_maps_panel.time.monotonic', side_effect=count()), patch('bass_maps_panel.time.sleep'):
            return observe_primary(row, location, entry, registry, cid, browser=self.browser)


class RejectButton:
    text = 'Reject all'

    def __init__(self, browser):
        self.browser = browser

    def is_displayed(self):
        return True

    def is_enabled(self):
        return True

    def get_attribute(self, _):
        return None

    def click(self):
        browser = self.browser
        browser.clicks += 1
        browser.document('https://consent.google.com/save', method='POST')
        if browser.stalled:
            return
        browser.page = next(browser.pages)
        browser.document(browser.resumed)


class ConsentFixture(BrowserFixture):
    def __init__(self, *pages, start=None, continuing=None, resumed=None, buttons=1, repeated=False, challenge=False,
                 stalled=False):
        super().__init__(*pages)
        self.start = start or cid_url(CID)
        self.screen = ('https://consent.google.com/m?continue=' + quote(continuing or self.start, safe=':/?') + '&gl=GB')
        self.resumed = resumed or self.start
        self.buttons = buttons
        self.repeated = repeated
        self.challenge = challenge
        self.stalled = stalled
        self.clicks = 0

    def get(self, url):
        if not self.requests or self.repeated:
            self.requests.append(url)
            body = 'Before you continue to Google' + ('\nCaptcha' if self.challenge else '')
            self.page = panel(url=self.screen, panes=[], body=body, consent=True)
            self.document(url)
            self.document(self.screen)
        else:
            super().get(url)

    @property
    def current_url(self):
        return self.page['url']

    def find_elements(self, by, xpath):
        assert by == 'xpath' and 'Reject all' in xpath and 'Accept' not in xpath
        return [RejectButton(self) for _ in range(self.buttons)]


class PrimaryMapsTests(unittest.TestCase):
    def test_saved_pub_title_variation_reopens_only_at_the_numbered_premises(self):
        row = dict(ROW, pub_name='Lantern Inn')
        location = dict(LOCATION, google_listing={'maps_url': cid_url(CID)},
                        directions_address={'street': '23-25 Main Street North', 'postcode': ROW['postcode']})
        entry = {'listing': row}
        title = 'The Lantern Testwick'
        address = '23-25 Main St N, Testwick AB1 2CD, United Kingdom'
        saved = panel(title=title, address=address)
        driver = BrowserFixture(saved, saved)
        self.assertEqual(driver.observe(row, location, entry).title, title)
        self.assertEqual(driver.requests, [cid_url(CID), cid_url(CID)])
        for variant in (
                panel(title='The Lantern Lower Testwick', address=address),
                panel(title='The Lantern Testwick Hotel', address=address),
                panel(title=title, address=address.replace('23-25', '23')),
                panel(title=title, address='Unit 2, ' + address),
                panel(title=title, address=address.replace(' St N', ' St South')),
                panel(title=title, address=address.replace('AB1 2CD', 'AB1 2CE')),
                panel(title=title, address=address, feature=ADDRESS_FEATURE),
                panel(title=title, address=address, category='Building'),
                dict(saved, url=saved['url'].replace(f'!3d{POINT["lat"]}', f'!3d{POINT["lat"] + .001}'))):
            with self.subTest(variant=variant):
                with self.assertRaises(MapsHold):
                    BrowserFixture(variant).observe(row, location, entry)
        with self.assertRaisesRegex(MapsHold, 'direct-cid-reopen-mismatch'):
            BrowserFixture(saved, panel(title='A Different Business', address=address)).observe(row, location, entry)
        registry = {'venues': {row['venue_id']: entry, 'other': {'google_listing': location['google_listing']}}}
        with self.assertRaisesRegex(MapsHold, 'identity-already-bound-to-another-venue'):
            BrowserFixture(saved, saved).observe(row, location, entry, registry)

    @unittest.skipUnless(shutil.which('node'), 'Node is required for the offline DOM fixture')
    def test_hotel_dom_ignores_only_sponsored_headings_and_uses_title_bound_tabs(self):
        fixture = r"""
const assert = require('node:assert/strict');
class Element {
    constructor(tag, innerText = '', attributes = {}, children = []) {
        Object.assign(this, {tag, innerText, attributes, children});
        for (const child of children) child.parentElement = this;
    }
    getAttribute(key) { return this.attributes[key] ?? null; }
    getClientRects() { return [{}]; }
    contains(element) { return element === this || this.children.some(child => child.contains(element)); }
    matches(selector) {
        return selector.split(', ').some(term => {
            const [, tag, attribute, operation, value] = /^(\w+)?(?:\[([\w-]+)(?:(=|\*=)"([^"]*)")?\])?$/.exec(term);
            const actual = this.getAttribute(attribute);
            return (!tag || tag === this.tag) && (!attribute || (actual !== null &&
                (!operation || (operation === '=' ? actual === value : actual.includes(value)))));
        });
    }
    closest(selector) {
        return this.matches(selector) ? this : (this.parentElement?.closest(selector) ?? null);
    }
    querySelectorAll(selector) {
        return this.children.flatMap(child => [
            ...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector)]);
    }
}
const addressButton = address => new Element('button', `\ue0c8\n${address}`,
    {'aria-label': `Address: ${address}`, 'data-item-id': 'address'});
const tab = (text, label) => new Element('button', text, {role: 'tab', 'aria-label': label});
const link = (title, slug) => {
    const link = new Element('a', title, {href: `https://www.google.com/maps/place/${slug}`});
    link.href = link.attributes.href;
    return link;
};
const sponsored = (heading, ...content) => new Element('article', '', {}, [new Element('h1', heading), ...content]);
const root = (title, headings, address, options = {}) => {
    const tabs = [tab('Overview', `Overview of ${options.overviewFor || title}`),
                  tab('Price', `Prices for ${title}`), tab('About', `About ${title}`)];
    const badge = options.badge || '4-star hotel·\ue934';
    return new Element('div', `£129\nSee photos\n${title}\n4.7\n\ue88e\n${badge}\nOverview\nPrice\nAbout`,
        {role: 'main', 'aria-label': title}, [new Element('h1', title), ...tabs, ...headings,
        ...(address ? [addressButton(address)] : [])]);
};
function extract(...elements) {
    global.getComputedStyle = () => ({visibility: 'visible', opacity: '1'});
    global.location = {href: 'https://www.google.com/maps/place/Example'};
    global.document = new Element('document', '', {}, elements);
    document.body = document;
    return JSON.parse(readMapsPanel(30));
}
const first = 'Black Lion Inn', second = 'Black Boy Inn Hotel Caernarfon';
const featured = 'Sponsored\n\ue5d4\nFeatured options';
const ad = sponsored(featured, addressButton('9 Sponsored Rd LL55 1RW'), link(first, 'Paid'));
const adFeed = new Element('div', '', {role: 'feed'}, [ad, link(first, 'Organic')]);
for (const [title, address, extra, options] of [
    [first, 'Black Lion Inn, Butterton, Leek ST13 7SP', [adFeed]],
    [second, 'Stryd Pedwar a Chwech, Caernarfon LL55 1RW', [sponsored('Sponsored\n\ue5d4'), adFeed], {badge: 'Hotel'}],
]) {
    const result = extract(root(title, extra, address, options));
    assert.equal(result.ambiguousTitle, false);
    assert.deepEqual(result.panes.map(pane => [pane.title, pane.hotel, pane.addresses.map(a => a.label)]),
                     [[title, true, [`Address: ${address}`]]]);
    assert.deepEqual(result.placeLinks, []);
}
assert.deepEqual(extract(adFeed).placeLinks.map(place => place.href), ['https://www.google.com/maps/place/Organic']);
assert.deepEqual(extract(root(first, [ad], '')).panes[0].addresses, []);
const unlabeledAd = new Element('div', '', {}, [new Element('h1', featured), addressButton('9 Sponsored Rd LL55 1RW')]);
assert.deepEqual(extract(root(first, [unlabeledAd], '')).panes[0].addresses, []);
assert.deepEqual(extract(root(first, [ad], 'Address', {overviewFor: second})).panes, []);
for (const heading of [first, second, 'Sponsored Hotel and Spa']) {
    const result = extract(root(first, [ad, new Element('h1', heading)], 'Address'));
    assert.equal(result.ambiguousTitle, true);
    assert.deepEqual(result.panes, []);
}
const addressTitle = '23 Main St';
const streetAddress = `${addressTitle}, Testwick AB1 2CD`;
const addressBody = `${addressTitle}\n\ue54e\nDirections\n\ue0c8\n${streetAddress}\nAt this place\nThe Crown & Anchor Inn`;
const addressFeature = (...content) => new Element('div', addressBody, {role: 'main'},
    [new Element('h1', addressTitle), ...content]);
const addressRead = extract(addressFeature());
assert.deepEqual(addressRead.nonBusiness, {title: addressTitle, address: streetAddress});
assert.deepEqual(addressRead.panes, []);
const street = new Element('div', 'Mill Street\nDirections\n\ue0c8\nTestwick\nReport a problem on Mill Street',
    {role: 'main'}, [new Element('h1', 'Mill Street')]);
assert.deepEqual(extract(street).nonBusiness, {title: 'Mill Street', address: 'Testwick'});
for (const extra of [addressButton(streetAddress), tab('Overview', 'Overview'), new Element('h1', 'Another heading'),
    new Element('button', 'Pub', {jsaction: 'category'}), ad]) {
    assert.equal(extract(addressFeature(extra)).nonBusiness, null);
}
assert.equal(extract(addressFeature(), adFeed).nonBusiness, null);
const pubTitle = 'The Crown & Anchor Inn';
const pubAddress = `Crown & Anchor Inn, ${streetAddress}`;
const pub = new Element('div', `${pubTitle}\nPub`, {role: 'main', 'aria-label': pubTitle},
    [new Element('h1', pubTitle), new Element('button', 'Pub', {jsaction: 'category'}), addressButton(pubAddress)]);
console.log(JSON.stringify({addressRead, pubRead: extract(pub)}));
"""
        result = subprocess.run([shutil.which('node'), '-'], input='function readMapsPanel() {' + _DOM_READ + '}' + fixture,
                                capture_output=True, text=True, encoding='utf-8', timeout=10, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        produced = json.loads(result.stdout)
        read = produced['addressRead'] | {'url': address_feature()['url']}
        with self.assertRaisesRegex(MapsHold, 'ambiguous-address-only-feature') as hold:
            BrowserFixture(read).observe(cid=str(ADDRESS_FEATURE[1]))
        self.assertEqual(hold.exception.observation['address'], '23 Main St, Testwick AB1 2CD')
        pub_read = produced['pubRead'] | {'url': matching_business()['url']}
        self.assertEqual(BrowserFixture(read, pub_read, pub_read).observe(entry=corroborated_entry()).cid, CID)
        ambiguous = panel(ambiguousTitle=True)
        with self.assertRaisesRegex(MapsHold, 'ambiguous-missing-or-multiple-business-panels'):
            BrowserFixture(ambiguous).observe(cid=CID)

    def test_saved_cid_uses_displayed_panel_and_bound_marker(self):
        saved = {'maps_url': cid_url(CID)}
        browser = BrowserFixture(panel(), panel())
        actual = browser.observe(location=LOCATION | {'google_listing': saved})
        self.assertIsInstance(actual, NamedPlace)
        self.assertEqual((actual.cid, actual.title, actual.address, actual.point, actual.place_id, actual.link),
                         (CID, TITLE, ADDRESS, POINT, '', cid_url(CID)))
        self.assertEqual(browser.requests, [cid_url(CID), cid_url(CID)])

    def test_discovery_checks_independent_name_alias_and_follows_one_search_lead(self):
        actual = panel(title='Crown and Anchor Inn')
        link = {'title': 'Crown and Anchor Inn', 'href': actual['url'] + '?entry=ttu#ignored'}
        entry = ENTRY | {'verified_pin': {'evidence': [{'source': 'camra', 'reference_postcode': ROW['postcode'],
                                                       'reference_name': 'Crown and Anchor Inn, Testwick - Village Pub'}]}}
        browser = BrowserFixture(search(link, link), actual, actual)
        self.assertEqual(browser.observe(entry=entry).title, 'Crown and Anchor Inn')
        query = parse_qs(urlsplit(browser.requests[0]).query)
        self.assertEqual(query, {'api': ['1'], 'query': ['Crown & Anchor, Testwick, Lower Testwick, AB1 2CD, United Kingdom']})
        self.assertEqual(browser.requests[1:], [actual['url'], cid_url(CID)])

    def test_saved_place_id_binds_both_halves_of_the_observed_feature(self):
        expected = place_id(FEATURE)
        location = LOCATION | {'google_listing': {'place_id': expected}}
        browser = BrowserFixture(panel(), panel(place_id=expected))
        self.assertEqual(browser.observe(location=location).place_id, expected)
        self.assertEqual(parse_qs(urlsplit(browser.requests[0]).query)['query_place_id'], [expected])
        self.assertEqual(browser.requests[1], cid_url(CID))

        wrong = panel(feature=(FEATURE[0] + 1, FEATURE[1]))
        with self.assertRaisesRegex(MapsHold, 'ambiguous-saved-place-id-unconfirmed'):
            BrowserFixture(wrong).observe(location=location)

    def test_saved_listing_name_is_an_alias_only_for_that_identity(self):
        listing = {**ROW, 'maps_url': cid_url(CID), 'matched_name': 'Old House Tavern'}
        entry = ENTRY | {'google_listing': listing}
        exact = panel(title='Old House Tavern')
        self.assertEqual(BrowserFixture(exact, exact).observe(entry=entry).title, 'Old House Tavern')
        wrong = panel(title='Old House Tavern', feature=(FEATURE[0], 456))
        with self.assertRaisesRegex(MapsHold, 'ambiguous-venue-name-or-premises-unmatched'):
            BrowserFixture(wrong).observe(entry=entry, cid='456')

    def test_postcode_disagreement_can_be_validated_at_the_matching_numbered_address(self):
        changed = panel(address='23, Main St, Testwick AB1 2CE, United Kingdom')
        self.assertIn('AB1 2CE', BrowserFixture(changed, changed).observe(cid=CID).address)
        nearby = panel(address='25 Main St, Testwick AB1 2CE, United Kingdom')
        with self.assertRaisesRegex(MapsHold, 'ambiguous-venue-name-or-premises-unmatched'):
            BrowserFixture(nearby).observe(cid=CID)
        with self.assertRaisesRegex(MapsHold, 'ambiguous-venue-name-or-premises-unmatched'):
            BrowserFixture(nearby).observe(location=LOCATION | {'google_listing': {'maps_url': cid_url(CID)},
                                                               'precision': 'postcode'})

    def test_different_or_generic_panel_rejected_even_at_correct_cid(self):
        for bad, reason in ((panel(title='Crownand Anchor'), 'unmatched'),
                            (panel(title='The Crown and Anchor, Other Town'), 'unmatched'),
                            (panel(category='Street'), 'named-business-or-explicit-address'),
                            (panel(category='City center'), 'named-business-or-explicit-address'),
                            (panel(address='23 Main Street, Testwick'), 'full-postcode'),
                            (panel(address=ADDRESS + ', AB1 3XY'), 'full-postcode'),
                            (panel(panes=panel()['panes'] * 2), 'multiple-business-panels')):
            with self.subTest(reason=reason), self.assertRaisesRegex(MapsHold, f'ambiguous-.*{reason}'):
                BrowserFixture(bad).observe(cid=CID)
        bad = panel()
        bad['panes'][0]['addresses'][0]['text'] = ADDRESS.replace('23', '25')
        with self.assertRaisesRegex(MapsHold, 'ambiguous-visible-address'):
            BrowserFixture(bad).observe(cid=CID)

    def test_viewport_unbound_marker_conflicting_identity_and_reopen_drift_hold(self):
        good = panel()
        for suffix in ('!3d52!4d-2', '!1s0x1:0x2', '!19s' + place_id((FEATURE[0], 456))):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(MapsHold, 'ambiguous-'):
                BrowserFixture(panel(url=good['url'] + suffix)).observe(cid=CID)
        for url in (good['url'].split('/data=')[0], good['url'].replace('!8m2', '!2m2')):
            with self.subTest(url=url), self.assertRaisesRegex(MapsHold, 'ambiguous-identity-bound-marker'):
                BrowserFixture(panel(url=url)).observe(cid=CID)
        for changed in (panel(address=ADDRESS.replace('23', '25')), panel(feature=(FEATURE[0] + 1, FEATURE[1])),
                        panel(url=good['url'].replace(str(POINT['lat']), '52.123455'))):
            with self.subTest(reopened=changed), self.assertRaisesRegex(MapsHold, 'ambiguous-direct-cid-reopen-mismatch'):
                BrowserFixture(good, changed).observe(cid=CID)

    def test_multiple_search_results_and_registry_collisions_hold(self):
        links = [{'title': TITLE, 'href': panel(feature=(FEATURE[0], cid))['url']} for cid in (322, 456)]
        browser = BrowserFixture(search(*links))
        with self.assertRaisesRegex(MapsHold, 'ambiguous-multiple-or-truncated'):
            browser.observe()
        self.assertEqual(len(browser.requests), 1)

        for listing in ({'maps_url': cid_url(CID)}, {'place_id': place_id(FEATURE)}):
            registry = {'venues': {ROW['venue_id']: ENTRY, 'v-other': {'google_listing': listing}}}
            with self.subTest(listing=listing), self.assertRaisesRegex(MapsHold, 'ambiguous-identity-already-bound'):
                BrowserFixture(panel(), panel()).observe(registry=registry, cid=CID)

    def test_exact_history_cid_cannot_silently_redirect_elsewhere(self):
        browser = BrowserFixture(panel())
        with self.assertRaisesRegex(MapsHold, 'ambiguous-candidate-cid-mismatch'):
            browser.observe(cid='456')
        self.assertEqual(browser.requests, [cid_url('456')])
        for invalid in (0, '0', '01', '18446744073709551616', '١٢', '322&other=1'):
            with self.subTest(cid=invalid), self.assertRaisesRegex(MapsHold, 'ambiguous-invalid-candidate-cid'):
                BrowserFixture().observe(cid=invalid)

    def test_provider_block_and_failed_navigation_distinct_from_completed_no_result(self):
        for page, redirects, reason in (
            (panel(), ('https://consent.google.com/m',), 'provider-blocked'),
            (panel(), ('https://www.google.com/sorry/index',), 'provider-blocked'),
            (panel(consent=True), (), 'provider-blocked'),
            (panel(body='Unusual traffic from your network'), (), 'provider-blocked'),
            (panel(), ('https://www.google.com.evil.invalid/maps',), 'unsafe-navigation'),
            (panel(), ('https://www.google.com/maps/place/%2e%2e/private',), 'unsafe-navigation'),
            (panel(panes=[], body='Something went wrong'), (), 'provider-unavailable'),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(MapsHold, f'technical-{reason}'):
                BrowserFixture(page, redirects=redirects).observe(cid=CID)
        with self.assertRaisesRegex(MapsHold, 'technical-panel-unavailable'):
            BrowserFixture(panel(), log=False).observe(cid=CID)
        with self.assertRaisesRegex(MapsHold, 'ambiguous-no-unique-named-result'):
            BrowserFixture(search(body='No results found')).observe()

    def test_single_exact_consent_reject_then_named_panel_and_direct_reopen(self):
        browser = ConsentFixture(panel(), panel())
        self.assertEqual(browser.observe(cid=CID).cid, CID)
        self.assertEqual(browser.clicks, 1)
        self.assertEqual(browser.requests, [cid_url(CID), cid_url(CID)])

        for fixture, reason, clicks in (
            (ConsentFixture(panel(), continuing=cid_url('456')), 'provider-blocked', 0),
            (ConsentFixture(panel(), continuing='https://example.invalid/maps'), 'provider-blocked', 0),
            (ConsentFixture(panel(), buttons=2), 'consent-reject-unavailable', 0),
            (ConsentFixture(panel(), buttons=0), 'consent-reject-unavailable', 0),
            (ConsentFixture(panel(), challenge=True), 'provider-blocked', 0),
            (ConsentFixture(panel(), resumed=cid_url('456')), 'consent-continuation-mismatch', 1),
            (ConsentFixture(panel(), resumed='https://example.invalid/maps'), 'unsafe-navigation', 1),
            (ConsentFixture(panel(), repeated=True), 'provider-blocked', 1),
        ):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(MapsHold, f'technical-{reason}'):
                    fixture.observe(cid=CID)
                self.assertEqual(fixture.clicks, clicks)

    def test_exact_consent_return_without_a_pane_uses_post_return_outcome(self):
        for page, reason in (
            (panel(panes=[], body=''), 'technical-panel-unavailable'),
            (search(), 'ambiguous-no-unique-named-result'),
            (panel(panes=[], body='Unusual traffic from your network'), 'technical-provider-blocked'),
        ):
            fixture = ConsentFixture(page)
            with self.subTest(reason=reason), self.assertRaisesRegex(MapsHold, f'^google-primary-{reason}$'):
                fixture.observe(cid=CID)
            self.assertEqual(fixture.clicks, 1)
            self.assertEqual(fixture.requests, [fixture.start])

    def test_consent_submission_without_exact_return_keeps_consent_hold(self):
        for options, reason in (
            ({'stalled': True}, 'consent-continuation-unconfirmed'),
            ({'resumed': cid_url('456')}, 'consent-continuation-mismatch'),
        ):
            fixture = ConsentFixture(panel(panes=[], body=''), **options)
            with self.subTest(reason=reason), self.assertRaisesRegex(MapsHold, f'^google-primary-technical-{reason}$'):
                fixture.observe(cid=CID)
            self.assertEqual(fixture.clicks, 1)
            self.assertEqual(fixture.requests, [fixture.start])

    def test_search_consent_returns_exact_literal_comma_url(self):
        start = MAPS + '/search/?api=1&query=Black+Boy,+Caernarfon,+LL55+1RW,+United+Kingdom'
        row = ROW | {'pub_name': 'Black Boy', 'place_name': 'Caernarfon', 'postcode': 'LL55 1RW'}
        page = panel(title='Black Boy', address='Stryd Pedwar a Chwech, Caernarfon LL55 1RW')
        browser = ConsentFixture(page, page, start=start)
        self.assertEqual(browser.observe(row=row).cid, CID)
        self.assertEqual(browser.requests, [start, cid_url(CID)])
        self.assertEqual(browser.clicks, 1)

        for resumed in (start.replace('Black+Boy', 'Black+Lion'), start.replace(',', '%2C'),
                        start + '&query=Black+Boy', start + '&api=1', start + f'&cid={CID}',
                        start.replace('www.google.com', 'www.google.co.uk'),
                        start.replace('/maps/search/', '/maps/search'), cid_url(CID)):
            with self.subTest(resumed=resumed), self.assertRaisesRegex(MapsHold, 'consent-continuation-mismatch'):
                ConsentFixture(page, start=start, resumed=resumed).observe(row=row)

        duplicate = ConsentFixture(page, start=start)
        duplicate.screen += '&continue=' + quote(start, safe=':/?')
        with self.assertRaisesRegex(MapsHold, 'provider-blocked'):
            duplicate.observe(row=row)
        self.assertEqual(duplicate.clicks, 0)

    def test_outward_only_address_requires_saved_cid_numbered_street_and_close_building(self):
        cid = '1857753559476672903'
        row = ROW | {'pub_name': 'Bench and Bar', 'place_name': 'Stoke: Fenton', 'postcode': 'ST4 3AJ'}
        entry = {'listing': row}
        location = LOCATION | {'directions_address': {'street': '93 Christchurch Street'},
                               'google_listing': {'maps_url': cid_url(cid)}}
        address = 'Bench & Bar, 93 Christchurch St, Fenton, Stoke-on-Trent ST4'
        good = panel(title='Bench & Bar', address=address, feature=(FEATURE[0], int(cid)))
        self.assertEqual(BrowserFixture(good, good).observe(row, location, entry).address, address)
        for variant in (location | {'google_listing': {}}, location | {'lat': 52.3},
                        location | {'premises_precision': 'reference'},
                        location | {'directions_address': {'street': '95 Christchurch St'}}):
            with self.subTest(location=variant), self.assertRaisesRegex(MapsHold, 'ambiguous-venue-name-or-premises') as hold:
                BrowserFixture(good).observe(row, variant, entry, cid=cid)
            self.assertEqual(hold.exception.observation['address'], address)
        wrong_sector = panel(title='Bench & Bar', address=address[:-1] + '3', feature=(FEATURE[0], int(cid)))
        with self.assertRaisesRegex(MapsHold, 'ambiguous-venue-name-or-premises'):
            BrowserFixture(wrong_sector).observe(row, location, entry)

    def test_hotel_marker_and_scoped_alias_match_with_independent_address(self):
        row = ROW | {'pub_name': 'Black Boy', 'place_name': 'Caernarfon', 'postcode': 'LL55 1RW'}
        entry = {'listing': row, 'verified_pin': {'evidence': [{'source': 'camra', 'reference_postcode': 'LL55 1RW',
                                                              'reference_name': 'Black Boy Inn, Caernarfon'}]}}
        street = 'Stryd Pedwar a Chwech'
        location = LOCATION | {'directions_address': {'street': street}}
        name = 'Black Boy Inn Hotel Caernarfon'
        address = f'{street}, Caernarfon LL55 1RW'
        good = hotel_panel(name, address)
        lead = search({'title': name, 'href': good['url']})
        self.assertEqual(BrowserFixture(lead, good, good).observe(row, location, entry).title, name)
        for other in (hotel_panel('Black Boy Inn Hotel Caernarfon Annex', address),
                      hotel_panel('Black Boy Inn Hotel Bangor', address),
                      hotel_panel(name, 'Market Street, Caernarfon LL55 1RW')):
            with self.subTest(panel=other), self.assertRaisesRegex(MapsHold, 'ambiguous-venue-name-or-premises'):
                BrowserFixture(other).observe(row, location, entry)
        good['panes'][0]['hotel'] = False
        with self.assertRaisesRegex(MapsHold, 'ambiguous-named-business'):
            BrowserFixture(good).observe(row, location, entry)

    def test_saved_hotel_with_named_address_that_has_no_numbered_street(self):
        row = ROW | {'pub_name': 'Black Lion', 'place_name': 'Butterton', 'postcode': 'ST13 7SP'}
        listing = {**row, 'maps_url': cid_url(CID), 'matched_name': 'Black Lion Inn'}
        entry = {'listing': row, 'google_listing': listing}
        page = hotel_panel('Black Lion Inn', 'Black Lion Inn, Butterton, Leek ST13 7SP')
        self.assertEqual(BrowserFixture(page, page).observe(row, LOCATION, entry).title, 'Black Lion Inn')
        page['panes'][0]['addresses'][0]['explicit'] = False
        with self.assertRaisesRegex(MapsHold, 'ambiguous-named-business'):
            BrowserFixture(page).observe(row, LOCATION, entry)

    def test_building_without_independent_proof_stays_diagnostic(self):
        building = panel()
        building['panes'][0].update(building=True, buildingAddress=ADDRESS, categories=[], addresses=[])
        browser = BrowserFixture(building)
        with self.assertRaisesRegex(MapsHold, 'ambiguous-building-panel') as hold:
            browser.observe(cid=CID)
        self.assertEqual(hold.exception.observation, {'name': TITLE, 'address': ADDRESS, 'kind': 'building',
                                                     'cid': CID, 'marker': POINT})
        self.assertEqual(browser.requests, [cid_url(CID)])

        unbound = BrowserFixture(building)
        with self.assertRaisesRegex(MapsHold, 'ambiguous-building-panel'):
            unbound.observe()
        self.assertEqual(len(unbound.requests), 1)

    def test_stable_address_only_explicit_cid_stays_diagnostic(self):
        page = address_feature()
        candidate = str(ADDRESS_FEATURE[1])
        browser = BrowserFixture(page)
        with self.assertRaisesRegex(MapsHold, '^google-primary-ambiguous-address-only-feature$') as hold:
            browser.observe(entry=corroborated_entry(), cid=candidate)
        self.assertEqual(hold.exception.observation, {'kind': 'address', 'name': '23 Main St',
                                                     'address': '23 Main St, Testwick AB1 2CD',
                                                     'cid': candidate, 'marker': POINT})
        self.assertEqual(browser.requests, [cid_url(candidate)])
        with self.assertRaisesRegex(MapsHold, 'ambiguous-candidate-cid-mismatch'):
            BrowserFixture(page).observe(entry=corroborated_entry(), cid=CID)

    def test_non_business_discovery_uses_one_verified_query_and_checked_panel(self):
        entry = corroborated_entry()
        registry = {'venues': {ROW['venue_id']: entry}}
        good = matching_business()
        building = address_feature()
        building['panes'] = [{'title': '23 Main St', 'building': True, 'buildingAddress': ADDRESS,
                              'addresses': [], 'categories': []}]
        for first in (address_feature(), address_feature('Main Street', 'Main St, Testwick'),
                      address_feature('Mill Street', 'Testwick', route_title='Mill St, Testwick'),
                      address_feature('Mill Street', 'Testwick, UK', route_title='Mill St, Testwick, UK'),
                      address_feature('Mill Street', 'Testwick, United Kingdom', route_title='Mill St, Testwick, United Kingdom'),
                      address_feature('Testwick', ''), building):
            fixture = BrowserFixture(first, search({'title': good['panes'][0]['title'], 'href': good['url']}), good, good)

            def primary(*args):
                return observe_primary(*args, browser=fixture.browser)

            with self.subTest(first=first['url']), patch('bass_maps_panel.time.monotonic', side_effect=count()), \
                    patch('bass_maps_panel.time.sleep'):
                place, details = checked_panel(Evidence(primary=primary), ROW, LOCATION, entry, registry)
                self.assertEqual((place.cid, details['street'], details['postcode']), (CID, '23 Main St', ROW['postcode']))
                self.assertEqual(fixture.requests[1:], [MAPS + '/search/?api=1&query=Crown+%26+Anchor+Inn+pub,+Testwick,+United+Kingdom',
                                                        good['url'], cid_url(CID)])

    def test_street_with_locality_only_pin_requires_route_and_venue_locality(self):
        for pin in ('Testwick', 'Testwick, UK', 'Testwick, United Kingdom'):
            page = address_feature('Mill Street', pin, route_title=f'Mill St, {pin}')
            fixture = BrowserFixture(page)
            with self.subTest(pin=pin), self.assertRaisesRegex(MapsHold, '^google-primary-ambiguous-non-business-feature$') as hold:
                fixture.observe()
            self.assertEqual(hold.exception.observation['address'], pin)
            self.assertEqual(len(fixture.requests), 1)

        for pin, route in (
            ('Testwick', 'Mill Street'),
            ('Testwick', 'Mill Street, Other Town'),
            ('Testwick', 'Other Street, Testwick'),
            ('Other Town', 'Mill Street, Other Town'),
            ('Testwick, Other Town', 'Mill Street, Testwick'),
            ('Testwick UK', 'Mill Street, Testwick UK'),
            ('Testwick, UK', 'Mill Street, Testwick'),
            ('Testwick', 'Mill Street, Testwick, UK'),
            ('Testwick, UK', 'Mill Street, Testwick, United Kingdom'),
            ('Testwick, France', 'Mill Street, Testwick, France'),
            ('Testwick, UK, UK', 'Mill Street, Testwick, UK, UK'),
            ('Testwick, UK, United Kingdom', 'Mill Street, Testwick, UK, United Kingdom'),
            ('Testwick, , UK', 'Mill Street, Testwick, , UK'),
            ('Testwick, UK', 'Mill Street, , UK'),
            (', UK', 'Mill Street, , UK'),
            ('Testwick UK, UK', 'Mill Street, Testwick UK, UK'),
            ('Testwick AB1 2CD, UK', 'Mill Street, Testwick AB1 2CD, UK'),
            ('Testwick, UK', 'Other Street, Testwick, UK'),
            ('Testwick, UK', 'Mill Street, Other Town, UK'),
            ('Other Town, UK', 'Mill Street, Other Town, UK'),
        ):
            fixture = BrowserFixture(address_feature('Mill Street', pin, route_title=route))
            with self.subTest(pin=pin, route=route), self.assertRaisesRegex(MapsHold, 'technical-panel-unavailable'):
                fixture.observe(entry=corroborated_entry())
            self.assertEqual(len(fixture.requests), 1)

    def test_discovery_holds_address_without_matching_independent_proof(self):
        entry = corroborated_entry()
        proof = entry['verified_pin']['evidence'][0]
        for first, context, location in (
            (address_feature(), ENTRY, LOCATION),
            (address_feature(address='23 Main St, Testwick AB1 2CE'), entry, LOCATION),
            (address_feature('25 Main St', '25 Main St, Testwick AB1 2CD'), entry, LOCATION),
            (address_feature(), entry, LOCATION | {'premises_precision': 'site'}),
            (address_feature(), corroborated_entry(extra=[proof | {'reference_name': 'Other Pub'}]), LOCATION),
            (address_feature(), corroborated_entry(extra=[proof | {'reference_address': '24 Main Street'}]), LOCATION),
        ):
            fixture = BrowserFixture(first)
            with self.subTest(first=first['url'], context=context), self.assertRaisesRegex(MapsHold, 'ambiguous-address-only-feature'):
                fixture.observe(entry=context, location=location)
            self.assertEqual(len(fixture.requests), 1)

    def test_discovery_requires_address_and_marker_to_bind_the_rendered_feature(self):
        page = address_feature()
        street = address_feature('Mill Street', 'Testwick, UK', route_title='Mill St, Testwick, UK')
        for first, reason in (
            (address_feature(address='24 Main St, Testwick AB1 2CD'), 'technical-panel-unavailable'),
            (page | {'url': page['url'].replace('23+Main+St', '24+Main+St')}, 'technical-panel-unavailable'),
            (page | {'url': page['url'] + '!1s0x123:0x7b'}, 'ambiguous-identity-bound-marker'),
            (street | {'url': street['url'] + '!1s0x123:0x7b'}, 'ambiguous-identity-bound-marker'),
        ):
            fixture = BrowserFixture(first)
            with self.subTest(reason=reason), self.assertRaisesRegex(MapsHold, reason):
                fixture.observe(entry=corroborated_entry())
            self.assertEqual(len(fixture.requests), 1)
        untraced = BrowserFixture(page, log=False)
        with self.assertRaisesRegex(MapsHold, 'technical-panel-unavailable'):
            untraced.observe(entry=corroborated_entry())
        self.assertEqual(len(untraced.requests), 1)

        fading = BrowserFixture(page)
        blank = json.dumps(page | {'nonBusiness': None})
        fading.execute_script = Mock(side_effect=[json.dumps(page), *([blank] * 10)])
        with self.assertRaisesRegex(MapsHold, 'technical-panel-unavailable'):
            fading.observe(entry=corroborated_entry())
        self.assertEqual(len(fading.requests), 1)

    def test_fallback_rejects_conflicts_and_keeps_technical_failure(self):
        good = matching_business()
        far = good | {'url': good['url'].replace(f'!3d{POINT["lat"]}', f'!3d{POINT["lat"] + .001}')}
        competing = search(*({'title': 'The ' + REFERENCE_TITLE, 'href': matching_business(feature=feature)['url']}
                             for feature in (FEATURE, (FEATURE[0], 789))))
        for page, reason in (
            (matching_business(title='Crown & Anchor'), 'independent-premises-readback-unmatched'),
            (matching_business(address=f'{REFERENCE_TITLE}, 24 Main St, Testwick AB1 2CD'), 'independent-premises-readback-unmatched'),
            (matching_business(address='Main St, Testwick AB1 2CD'), 'independent-premises-readback-unmatched'),
            (matching_business(address='23 Main St, Testwick AB1 2CE'), 'independent-premises-readback-unmatched'),
            (matching_business(feature=ADDRESS_FEATURE), 'independent-premises-readback-unmatched'),
            (far, 'independent-premises-readback-unmatched'),
            (competing, 'ambiguous-multiple-or-truncated-search-results'),
            (panel(panes=[], body=''), 'technical-panel-unavailable'),
            (matching_business(body='Unusual traffic from your network'), 'technical-provider-blocked'),
        ):
            fixture = BrowserFixture(address_feature(), page)
            with self.subTest(page=page['url'], reason=reason), self.assertRaisesRegex(MapsHold, reason):
                fixture.observe(entry=corroborated_entry())
            self.assertEqual(len(fixture.requests), 2)

    def test_fallback_requires_same_business_on_direct_cid_reopen(self):
        good = matching_business()
        fixture = BrowserFixture(address_feature(), good, matching_business(feature=(FEATURE[0], 789)))
        with self.assertRaisesRegex(MapsHold, 'ambiguous-direct-cid-reopen-mismatch'):
            fixture.observe(entry=corroborated_entry())
        self.assertEqual(fixture.requests[-1], cid_url(CID))

    def test_address_title_prefix_preserves_numbered_street(self):
        self.assertEqual(address_street('Crown & Anchor Inn, 23 Main St, Testwick', 'The Crown & Anchor Inn'), '23 Main St')
        self.assertEqual(address_street('23 Main St, Testwick', '23 Main St'), '23 Main St')

    def test_new_visitor_readback_requires_exact_approved_hotel_panel_and_full_postcode(self):
        approved_title = 'Crown & Anchor Hotel Testwick'
        page = hotel_panel(approved_title, ADDRESS)
        approval = {'google_link': {'maps_url': cid_url(CID)}, 'google_title': approved_title,
                    'google_address': ADDRESS, 'google_postcode': ROW['postcode'], 'google_point': POINT}
        site = 'https://example.invalid/'
        with patch('venue_owner_maps.visitor_popup', return_value=cid_url(CID)) as popup, \
                patch('bass_maps_panel.time.monotonic', side_effect=count()), patch('bass_maps_panel.time.sleep'):
            browser = ConsentFixture(page)
            verify_visitor(ROW, LOCATION, approval, site, browser=browser.browser)
            popup.assert_called_once_with(browser, ROW['venue_id'], LOCATION, cid_url(CID), site)
            self.assertEqual(browser.clicks, 1)
            for wrong in (hotel_panel('Wrong hotel', ADDRESS), hotel_panel(approved_title, ADDRESS.replace('23', '25')),
                          hotel_panel(approved_title, ADDRESS.replace('AB1 2CD', 'AB1')),
                          hotel_panel(approved_title, ADDRESS, feature=(FEATURE[0], 456))):
                with self.subTest(panel=wrong), self.assertRaisesRegex(MapsHold, 'public-venue-google-panel-changed'):
                    verify_visitor(ROW, LOCATION, approval, site, browser=BrowserFixture(wrong).browser)

    def test_legacy_visitor_reopens_with_existing_strict_reader(self):
        expected = NamedPlace(CID, TITLE, ADDRESS, **POINT)
        approval = {'google_link': {'maps_url': cid_url(CID)}, 'google_title': TITLE, 'google_address': ADDRESS}
        browser = BrowserFixture()
        with patch('venue_owner_maps.visitor_popup', return_value=cid_url(CID)), \
                patch('venue_owner_maps.open_panel', return_value=expected) as legacy:
            verify_visitor(ROW, POINT, approval, 'https://example.invalid/', browser=browser.browser)
        legacy.assert_called_once_with(browser, cid_url(CID), ROW, ADDRESS, ROW['postcode'])

    def test_ordinary_visitor_readback_binds_displayed_identity_to_exact_url_and_point(self):
        point = LOCATION.copy()
        site = 'https://example.invalid/'
        href = cid_url(CID)
        identity = (ROW['pub_name'], ROW['place_name'], ROW['postcode'])
        shown = [ROW['pub_name'], ROW['postcode'], f"Open in Google Maps, {ROW['pub_name']}, {ROW['place_name']}"]
        with patch('venue_owner_maps.open_venue_popup', return_value='return null;') as opened:
            driver = Mock()
            driver.execute_script.side_effect = [href, shown]
            self.assertEqual(visitor_popup(driver, ROW['venue_id'], point, href, site, identity=identity), href)
            opened.assert_called_once_with(driver, ROW['venue_id'], point, site, precision='venue')
            for address, display, failure in ((cid_url('42'), shown, 'google-button-mismatch'),
                                              (href, ['Other Tap', *shown[1:]], 'identity-mismatch')):
                driver.execute_script.side_effect = [address, display]
                with self.assertRaisesRegex(MapsHold, failure):
                    visitor_popup(driver, ROW['venue_id'], point, href, site, identity=identity)

    def test_saved_audit_comment_urls_do_not_substitute_for_a_panel(self):
        fixture = Path(__file__).resolve().parents[1] / '.audit-fixture'
        if not (fixture / 'comments.json').is_file():
            self.skipTest('Optional public audit issue fixture is unavailable')
        issues = {issue['number']: issue for issue in json.loads((fixture / 'issues.json').read_bytes())}
        comments = json.loads((fixture / 'comments.json').read_bytes())
        urls = []
        for number in range(68, 77):
            self.assertEqual(issues[number]['state'], 'closed')
            thread = comments[str(number)]
            self.assertEqual(len(thread), 5)
            self.assertTrue(all(message['user']['type'] == 'Bot' for message in thread))
            urls.extend(url for message in thread for url in re.findall(
                r'https://www\.google\.com/maps/place/[^\s)>]+', message['body']))
        self.assertTrue(urls)
        for url in list(dict.fromkeys(urls))[:4]:
            with self.assertRaisesRegex(MapsHold, 'google-primary-(?:ambiguous|technical)-'):
                BrowserFixture(panel(url=url, panes=[], body='')).observe(cid=CID)


if __name__ == '__main__':
    unittest.main()
