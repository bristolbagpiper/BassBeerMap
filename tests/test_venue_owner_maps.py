import json
import unittest
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlencode

from venue_owner_intent import owner_scope, typed_intent
from venue_owner_maps import MAPS, MapsHold, cid_url, named_place, observe


@dataclass(frozen=True)
class PublicCase:
    venue: str
    name: str
    locality: str
    postcode: str
    address: str
    cid: str
    lat: float
    lng: float
    feature: str

    @property
    def row(self):
        return {'venue_id': self.venue, 'pub_name': self.name, 'place_name': self.locality, 'postcode': self.postcode}

    @property
    def point(self):
        return {'lat': self.lat, 'lng': self.lng}

    @property
    def link(self):
        return cid_url(self.cid)

    @property
    def scope(self):
        return owner_scope(f'{self.address}\nUse the Google Maps pin', 'coordinate', self.postcode)

    def panel(self, **changes):
        title = self.name.removesuffix(' (PMC)')
        slug = title.replace(' ', '+')
        # The camera points elsewhere. Only the feature's !8m2 point is evidence.
        location = (f'{MAPS}/place/{slug}/@52,-2,17z/data=!4m6!3m5!1s{self.feature}'
                    f'!8m2!3d{self.lat}!4d{self.lng}!16s%2Fg%2Fexample')
        return dict(url=location, h1=[title], addressButtons=[{'label': f'Address: {self.address}, United Kingdom'}],
                    namedBusinessPanel=True, category='Business', placeLinks=[], body=title, consentButtons=[]) | changes


CARDIGAN = PublicCase('v-53d704e0-339c-5b14-b516-596b0a126f50', 'Cardigan Bowls Club (PMC)', 'Cardigan', 'SA43 1PH',
                      'Gwbert Rd, New Town, Cardigan SA43 1PH', '4439654293868520770', 52.0873919, -4.6543211,
                      '0x486f2fd3b5391549:0x3d9cd20ed7922542')
CROWNS = PublicCase('v-496bfe9a-990f-5c92-acfd-6083e7c05044', 'Three Crowns', 'Willenhall', 'WV13 1RT',
                    '72-73 Stafford St, Willenhall WV13 1RT', '16917013948016149685', 52.5858706, -2.056515,
                    '0x4870993a4d503833:0xeac54e8e37d4c4b5')


class BrowserFixture:
    def __init__(self, responses, *, redirects=()):
        self.responses = list(responses)
        self.redirects = redirects
        self.requests = []
        self.log = []

    def get(self, url):
        self.requests.append(url)
        self.page = self.responses.pop(0)
        for target in (url, *self.redirects):
            event = {'method': 'Network.requestWillBeSent',
                     'params': {'type': 'Document', 'frameId': 'page', 'request': {'url': target}}}
            self.log.append({'message': json.dumps({'message': event})})

    def get_log(self, _):
        logs, self.log = self.log, []
        return logs

    def execute_script(self, _):
        return json.dumps(self.page)

    @contextmanager
    def browser(self):
        yield self

    def observe(self, *args):
        return observe(*args, browser=self.browser)


class GoogleMapsEvidenceTests(unittest.TestCase):
    def test_owner_can_select_only_one_cid_and_only_original_carries_it(self):
        scope = owner_scope(f'{CROWNS.address}\nUse the Google Maps pin and link for CID {CROWNS.cid}.',
                            'coordinate', CROWNS.postcode)
        self.assertEqual(scope['google_cid'], CROWNS.cid)
        self.assertEqual(typed_intent(scope), {'action': 'pin', 'postcode': CROWNS.postcode})
        for bad in (f'{CROWNS.cid} or 123', '18446744073709551616', '0', 'https://google.com/maps?cid=123'):
            self.assertIsNone(owner_scope(f'{CROWNS.address}\nUse the Google Maps pin and link for CID {bad}',
                                          'coordinate', CROWNS.postcode))

    def test_named_point_needs_unique_feature_geometry_and_full_numbered_street(self):
        case = CROWNS
        panel = case.panel(h1=['The Three Crowns'])
        place = named_place(panel, case.row, case.address, case.postcode)
        self.assertEqual((place.point, place.link, place.title), (case.point, case.link, 'The Three Crowns'))
        for bad in (case.panel(url=panel['url'].replace('!8m2', '!2m2')),
                    case.panel(url=panel['url'] + '!1s0x1:0x2'), case.panel(url=panel['url'] + '!3d52!4d-2'),
                    case.panel(url=panel['url'].replace('www.google.com/', 'www.google.com.evil.invalid/')),
                    case.panel(url=panel['url'].replace('/place/', '/search/')), case.panel(namedBusinessPanel=False),
                    case.panel(h1=['The Three Crowns', 'The Three Crowns']),
                    case.panel(addressButtons=[{'label': 'Address: 73 Stafford St, Willenhall WV13 1RT'}]),
                    case.panel(addressButtons=[{'label': 'Address: Willenhall WV13 1RT'}]),
                    case.panel(addressButtons=[{'label': 'Address: 72-73 Stafford St, Willenhall AB1 2CD'}])):
            with self.subTest(page=bad), self.assertRaises(MapsHold):
                named_place(bad, case.row, case.address, case.postcode)

    def test_discovery_uses_owner_address_and_reopens_the_direct_link(self):
        case = CARDIGAN
        panel = case.panel()
        browser = BrowserFixture([panel, panel])
        place = browser.observe(case.row, case.scope, {}, {})
        query = urlencode({'api': 1, 'query': 'Cardigan Bowls Club, ' + case.address})
        self.assertEqual(browser.requests, [f'{MAPS}/search/?{query}', case.link])
        self.assertEqual((place.link, place.point), (case.link, case.point))

    def test_linked_approval_cannot_search_or_follow_a_redirect_to_another_cid(self):
        case = CROWNS
        old = {'maps_url': cid_url('123')}
        scope = dict(case.scope, google_linked=True)
        browser = BrowserFixture([case.panel()])
        with self.assertRaisesRegex(MapsHold, 'id-mismatch'):
            browser.observe(case.row, scope, old, old)
        self.assertEqual(browser.requests, [old['maps_url']])
        with self.assertRaisesRegex(MapsHold, 'unbound'):
            browser.observe(case.row, scope, {}, {})
        replacement = BrowserFixture([case.panel(), case.panel()])
        self.assertEqual(replacement.observe(case.row, dict(case.scope, google_cid=case.cid), old, old).link, case.link)
        self.assertEqual(replacement.requests, [case.link, case.link])

    def test_multiple_results_blocking_redirect_or_changed_reopen_hold(self):
        case = CROWNS
        panel = case.panel()
        name = case.name
        matches = [{'href': panel['url'], 'text': name},
                   {'href': panel['url'].replace(case.feature, '0x1:0x2'), 'text': name}]
        for pages, redirects, error in (
            ([case.panel(placeLinks=matches)], [], 'multiple-google-search-results'),
            ([panel], ['https://consent.google.com/m'], 'untrusted'),
            ([panel], ['https://evil.invalid/', panel['url']], 'untrusted'),
            ([case.panel(body='Unusual traffic from your computer network')], [], 'untrusted'),
            ([panel, case.panel(url=panel['url'].replace(str(case.lat), '52.58589'))], [], 'reopen-mismatch'),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(MapsHold, error):
                BrowserFixture(pages, redirects=redirects).observe(case.row, case.scope, {}, {})
