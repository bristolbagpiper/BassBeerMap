"""Fresh, anonymous Maps evidence for a venue's decision-stage case journal."""

import base64
import json
import re
import time
import unicodedata
from dataclasses import dataclass, replace
from urllib.parse import parse_qs, unquote, unquote_plus, urlencode, urlsplit

from bass_maps_assessment import PIN_REVIEW_METRES, address_title_prefix, locality_name, street_parts, street_text
from directory_release import (REDIRECTS, active_evidence, checked_redirects, distance_metres, evidence_valid, point_valid,
                               redirect_counterpart, reviewed_trading_name)
from hermes_google_browser import GOOGLE_CHALLENGE, _point_from_url
from owner_location_review import primary_title
from venue_owner_intent import POSTCODE, google_cid, postcode, words
from venue_owner_maps import (BLOCKED, FEATURE_ID, MAPS, MARKER, MapsHold, NamedPlace,
                              anonymous_browser, cid_url, listing_cid)


TECHNICAL = 'google-primary-technical-'
AMBIGUOUS = 'google-primary-ambiguous-'
ADDRESS_ONLY = AMBIGUOUS + 'address-only-feature'
NON_BUSINESS = AMBIGUOUS + 'non-business-feature'
BUILDING_PANEL = AMBIGUOUS + 'building-panel'
HOSTS = {'www.google.com', 'google.com', 'maps.google.com', 'www.google.co.uk'}
PLACE_ID = re.compile(r'[A-Za-z0-9_-]{10,256}')
CODE = re.compile(rf'\b{POSTCODE}\b', re.I)
OUTWARD = re.compile(r'\b[A-Z]{1,2}\d[A-Z\d]?(?=\s*(?:,\s*(?:UK|United Kingdom))?$)', re.I)
HOTEL_MARKER = re.compile(MARKER.pattern.replace('!8m2', '!5m2!4m1!1i2!8m2', 1))
NO_RESULT = re.compile(r'\b(?:no results(?: found)?|couldn.t find|can.t find|did not match any)\b', re.I)
BROWSER_ERROR = re.compile(r'\b(?:something went wrong|maps can.t load|ERR_[A-Z_]+)\b', re.I)
BUSINESS = re.compile(r'\b(?:pub|bar|tavern|inn|hotel|club|brewery|restaurant|café|cafe|gastropub|'
                      r'canteen|venue|taproom|campground|resort|shop|(?:arts|community|conference|'
                      r'garden|leisure|sports|visitor) cent(?:re|er))\b|^business$', re.I)
INDEPENDENT_NAMES = {'camra', 'openstreetmap', 'openstreetmap-named-venue', 'openstreetmap-named-building'}
RESULT_LIMIT = 30
PANEL_TIMEOUT = 10

# Read the visible name and address from one detail pane. Results supply leads
# only, and the address label must agree with the rendered address button.
_DOM_READ = r"""
const visible = e => {
    const css = getComputedStyle(e);
    return e.getClientRects().length && css.visibility === 'visible' && css.opacity !== '0'
        && !e.closest('[aria-hidden="true"], [inert]');
};
const pick = (parent, selector) => [...parent.querySelectorAll(selector)].filter(visible);
const label = e => (e.getAttribute('aria-label') || '').trim();
const text = e => e.innerText.trim();
const normalize = value => value.replace(/\s+/g, ' ').trim();
const sponsoredHeading = e => /^Sponsored \uE5D4(?: Featured options)?$/.test(normalize(text(e)));
const sponsoredSelector = '[aria-label="Sponsored"], [data-ad-client], [data-ad-slot]';
const cardSelector = `article, [role="article"], [role="listitem"], ${sponsoredSelector}`;
const sponsoredCards = [];
for (const heading of pick(document, 'h1').filter(sponsoredHeading)) {
    const scope = heading.closest('[role="main"], [role="feed"]');
    const card = heading.closest(cardSelector);
    if (card && (!scope || (scope !== card && scope.contains(card)))) sponsoredCards.push(card);
}
const isSponsored = e => e.closest(sponsoredSelector) || sponsoredCards.some(card => card.contains(e));
const hotelTab = (tab, title) => {
    const name = normalize(text(tab));
    const accessible = normalize(label(tab));
    if (name === 'Overview' && (!accessible || accessible === name || accessible === `Overview of ${title}`)) return 'overview';
    if (name === 'About' && (!accessible || accessible === name || accessible === `About ${title}`)) return 'about';
    if (/^Prices?$/.test(name) && (!accessible || /^Prices?$/.test(accessible) ||
            accessible === `Prices for ${title}` || accessible === `Price for ${title}`)) return 'price';
    return '';
};
const panes = [];
const detailRoots = [];
const roots = pick(document, '[role="main"]');
const feeds = pick(document, '[role="feed"]');
let ambiguousTitle = false;
let nonBusiness = null;
for (const root of roots) {
    const local = selector => pick(root, selector).filter(e => e.closest('[role="main"]') === root);
    const allHeadings = local('h1');
    const ads = allHeadings.filter(sponsoredHeading);
    const headings = allHeadings.filter(e => !sponsoredHeading(e));
    const panelLabel = normalize(label(root));
    if (headings.length !== 1) {
        if (headings.length > 1 && panelLabel && headings.some(e => normalize(text(e)) === panelLabel)) ambiguousTitle = true;
        continue;
    }
    const heading = headings[0];
    if (isSponsored(heading)) continue;
    const title = normalize(text(heading));
    const lines = root.innerText.slice(0, 12000).split('\n').map(normalize).filter(Boolean);
    const headingAt = lines.indexOf(title);
    const building = !panelLabel && !ads.length && headingAt >= 0 && lines[headingAt + 1] === 'Building';
    if (!building && !panelLabel && !root.getAttribute('aria-labelledby') && title && headingAt >= 0 &&
            roots.length === 1 && !feeds.length && pick(document, 'h1').length === 1 && !isSponsored(root) &&
            !pick(document, sponsoredSelector).length &&
            !local('[role="tab"], button[jsaction*="category"], button[data-item-id="address"]').length &&
            !local('button[aria-label]').some(e => /^address\s*:/i.test(label(e)))) {
        const atThisPlace = lines.indexOf('At this place');
        const header = atThisPlace < 0 ? lines : lines.slice(0, atThisPlace);
        const pin = header.indexOf('\uE0C8');
        if (headingAt < header.length && header.includes('Directions') &&
                (pin < 0 || (pin > headingAt && header.lastIndexOf('\uE0C8') === pin))) {
            nonBusiness = {title: title.slice(0, 161), address: pin < 0 ? '' : (header[pin + 1] || '').slice(0, 301)};
        }
    }
    if (!building && (!title || panelLabel !== title)) continue;
    const adHeaders = ads.map(e => e.parentElement)
        .filter(parent => parent && parent !== root && !parent.contains(heading));
    const own = selector => local(selector).filter(e => !isSponsored(e) && !adHeaders.some(parent => parent.contains(e)));
    const tabs = own('[role="tab"]').map(e => hotelTab(e, title));
    const profileLines = headingAt >= 0 ? lines.slice(headingAt + 1, headingAt + 8) : [];
    const firstAd = profileLines.indexOf('Sponsored');
    const hotel = (firstAd < 0 ? profileLines : profileLines.slice(0, firstAd))
        .some(line => /^(?:[1-5]-star\s+)?hotel(?:\s*[·\uE000-\uF8FF].*)?$/i.test(line))
        && ['overview', 'price', 'about'].every(tab => tabs.filter(value => value === tab).length === 1);
    if (ads.length && !hotel) continue;
    detailRoots.push(root);
    const pinIcon = building ? lines.findIndex(line => line === '\uE0C8') : -1;
    panes.push({title: text(heading).slice(0, 161), building, hotel,
        buildingAddress: pinIcon >= 0 ? (lines[pinIcon + 1] || '').slice(0, 301) : '',
        addresses: own('button[aria-label]').filter(e => /^address\s*:/i.test(label(e))).slice(0, 2)
            .map(e => ({label: label(e).slice(0, 321), text: text(e).slice(0, 321),
                explicit: e.getAttribute('data-item-id') === 'address'})),
        categories: own('button[jsaction*="category"]').slice(0, 2).map(e => text(e).slice(0, 100))});
}
const links = feeds.flatMap(feed => pick(feed, 'a[href*="/maps/place/"]'))
    .filter(e => !isSponsored(e) && !detailRoots.some(root => root.contains(e))).slice(0, arguments[0]);
return JSON.stringify({url: location.href, panes: panes.slice(0, 2), ambiguousTitle, nonBusiness,
    placeLinks: links.map(e => ({href: e.href.slice(0, 8193), title: (label(e) || text(e)).slice(0, 161)})),
    resultFeed: feeds.length > 0,
    consent: pick(document, 'button').some(e => /^(reject all|accept all)$/i.test(label(e) || text(e))),
    body: (document.body?.innerText || '').slice(0, 12000)});
"""


def _clean(value, limit):
    if not isinstance(value, str) or len(value) > limit:
        return ''
    if any(unicodedata.category(char) in ('Cc', 'Cf', 'Cs') and char not in '\t\r\n' for char in value):
        return ''
    return ' '.join(value.split())


def _name(value):
    name = unicodedata.normalize('NFC', _clean(value, 160)).casefold().removesuffix(' (pmc)')
    name = re.sub(r"(?<=\w)['’](?=\w)", '', name).replace('&', ' and ')
    tokens = re.findall(r'[^\W_]+', name)
    return tuple(tokens[1:] if tokens[:1] == ['the'] else tokens)


def _matches(title, names, locality):
    if _name(title) in names:
        return True
    base, separator, suffix = title.rpartition(',')
    return bool(separator and _name(base) in names and words(suffix) in locality)


def _hotel_name_matches(title, names, locality):
    tokens = _name(title)
    for town in locality:
        suffix = ('hotel', *_name(town))
        if tokens[-len(suffix):] == suffix and (tokens[:-len(suffix)] in names or tokens[:-len(suffix) + 1] in names):
            return True
    return False


def _route(url):
    if (not isinstance(url, str) or len(url) > 8192 or not url.isascii() or
            re.search(r'[\s\\\x00-\x1f\x7f]|%(?![0-9a-fA-F]{2})', url)):
        raise MapsHold(TECHNICAL + 'unsafe-navigation')
    try:
        route = urlsplit(url)
        decoded = unquote(route.path, errors='strict')
    except ValueError as error:
        raise MapsHold(TECHNICAL + 'unsafe-navigation') from error
    if route.scheme == 'https' and (route.netloc in {'consent.google.com', 'consent.google.co.uk'} or
            (route.netloc in HOSTS and re.match(r'^/sorry(?:/|$)', decoded))):
        raise MapsHold(TECHNICAL + 'provider-blocked')
    if (route.scheme != 'https' or route.netloc not in HOSTS or
            not re.fullmatch(r'/maps(?:/(?:place|search)(?:/[^\s\\]*)?)?/?', route.path) or
            re.search(r'[\\\x00-\x1f\x7f]|(?:^|/)\.{1,2}(?:/|$)', decoded)):
        raise MapsHold(TECHNICAL + 'unsafe-navigation')
    return route


def _consent_screen(url, start):
    if len(url) > 8192 or not url.isascii() or re.search(r'[\s\\\x00-\x1f\x7f]', url):
        return False
    route = urlsplit(url)
    if (route.scheme, route.netloc, route.path, route.fragment) != ('https', 'consent.google.com', '/m', ''):
        return False
    query = parse_qs(route.query, keep_blank_values=True, max_num_fields=30)
    return query.get('continue') == [start]


@dataclass
class _Consent:
    used: bool = False


@dataclass
class _Navigation:
    start: str
    consent: _Consent
    frame: str = ''
    screen: str = ''
    clicked: bool = False

    def check(self, driver):
        for record in driver.get_log('performance'):
            event = json.loads(record['message'])['message']
            params = event.get('params', {})
            if event['method'] != 'Network.requestWillBeSent' or params.get('type') != 'Document':
                continue
            request = params['request']
            target = request['url']
            if not self.frame and target == self.start:
                self.frame = params['frameId']
            if not self.frame or self.frame != params['frameId']:
                continue
            if not self.consent.used and not self.screen and _consent_screen(target, self.start):
                self.screen = target
            elif self.clicked and self.screen and target == 'https://consent.google.com/save' and request.get('method') == 'POST':
                continue
            else:
                _route(target)
                if self.screen:
                    if not self.clicked or target != self.start:
                        raise MapsHold(TECHNICAL + 'consent-continuation-mismatch')
                    self.screen = ''

    def reject(self, driver, page):
        if self.clicked or self.consent.used or not self.screen or self.screen != page['url']:
            raise MapsHold(TECHNICAL + 'provider-blocked')
        if driver.current_url != self.screen or not BLOCKED.search(page['body']):
            raise MapsHold(TECHNICAL + 'provider-blocked')
        buttons = driver.find_elements('xpath', "//button[normalize-space(.)='Reject all' or @aria-label='Reject all']")
        visible = [button for button in buttons if button.is_displayed()]
        if (len(visible) != 1 or not visible[0].is_enabled() or
                any(value and value != 'Reject all' for value in
                    (visible[0].text.strip(), (visible[0].get_attribute('aria-label') or '').strip()))):
            raise MapsHold(TECHNICAL + 'consent-reject-unavailable')
        self.clicked = self.consent.used = True
        visible[0].click()


def _place_id_feature(value):
    # The standard ChIJ encoding of both 64-bit feature components can bind a
    # saved Place ID when the browser renders only the hexadecimal feature ID.
    if isinstance(value, str) and re.fullmatch(r'ChIJ[A-Za-z0-9_-]{23}', value):
        raw = base64.urlsafe_b64decode(value + '=')
        if (raw[:3] == b'\x0a\x12\x09' and raw[11] == 17 and
                base64.urlsafe_b64encode(raw).decode().rstrip('=') == value):
            return int.from_bytes(raw[3:11], 'little'), int.from_bytes(raw[12:], 'little')
    return None


def _address_words(value):
    return re.findall(r'[^\W_]+', unicodedata.normalize('NFC', value).casefold())


def _marker_geometry(data, hotel):
    markers = list(MARKER.finditer(data))
    if hotel:
        markers.extend(HOTEL_MARKER.finditer(data))
    point = _point_from_url(data)
    if len(FEATURE_ID.findall(data)) != 1 or len(markers) != 1 or not point_valid(point):
        raise MapsHold(AMBIGUOUS + 'identity-bound-marker-missing-or-ambiguous')
    feature = tuple(int(part, 16) for part in markers[0]['feature'][3:].split(':'))
    if not google_cid(str(feature[1])):
        raise MapsHold(AMBIGUOUS + 'invalid-cid')
    return feature, point


def _marker(route, *, hotel=False):
    data = unquote(route.path.partition('/data=')[2])
    feature, point = _marker_geometry(data, hotel)
    ids = set(re.findall(r'!19s([A-Za-z0-9_-]{10,256})(?=!|/|$)|!1s(ChIJ[A-Za-z0-9_-]{10,252})(?=!|/|$)', data))
    ids = {first or second for first, second in ids}
    if len(ids) > 1 or any(_place_id_feature(value) not in (None, feature) for value in ids):
        raise MapsHold(AMBIGUOUS + 'conflicting-place-id')
    return feature, point, next(iter(ids), '')


def _diagnostic(route, title, address, kind):
    observed = {'kind': kind}
    for field, value, limit in (('name', title, 160), ('address', address, 300)):
        value = _clean(value, limit)
        if value and not re.search(r'https?://|\bwww\.', value, re.I):
            observed[field] = value
    if not route.path.startswith('/maps/place/'):
        return observed
    data = unquote(route.path.partition('/data=')[2])
    cids = FEATURE_ID.findall(data)
    if len(cids) == 1 and google_cid(cid := str(int(cids[0], 16))):
        observed['cid'] = cid
    try:
        _, point = _marker_geometry(data, hotel=True)
    except MapsHold:
        pass
    else:
        observed['marker'] = point
    return observed


def _place_diagnostic(place, kind):
    return {'name': place.title, 'address': place.address, 'cid': place.cid, 'marker': place.point, 'kind': kind}


def _numbered_address(value, title=''):
    value = _clean(value, 300)
    codes = list(CODE.finditer(value))
    if len(codes) != 1 or not re.fullmatch(r'\s*(?:,\s*(?:UK|United Kingdom))?', value[codes[0].end():], re.I):
        return None
    first, *rest = [part.strip() for part in value[:codes[0].start()].strip(' ,').split(',')]
    if rest and address_title_prefix(first, title):
        first = rest.pop(0)
    street = street_parts(first)
    if street and street[0] and all(locality_name(street_text(part)) for part in rest):
        return street, postcode(codes[0][0])
    return None


def saved_pub_title_variant(place, row, location):
    """A town suffix may replace a generic pub suffix at the exact saved premises."""
    town = _name(row['place_name'].partition(':')[0])
    expected, observed = _name(row['pub_name']), _name(place.title)
    if not town or observed[-len(town):] != town:
        return False
    base = observed[:-len(town)]
    if not base or (base != expected and not (expected[-1:] in {('inn',), ('pub',)} and base == expected[:-1])):
        return False
    directions = location.get('directions_address') or {}
    street = street_parts(directions.get('street') or '')
    code = postcode(row['postcode'])
    return bool(
        street and street[0] and postcode(directions.get('postcode') or '') == code
        and place.cid == listing_cid((location.get('google_listing') or {}).get('maps_url'))
        and _numbered_address(place.address, place.title) == (street, code)
        and location.get('precision') == 'venue' and location.get('premises_precision') == 'building'
        and point_valid(location) and point_valid(place.point)
        and distance_metres(location, place.point) <= PIN_REVIEW_METRES)


def _non_business(rendered, route, locality):
    title, address = (_clean(rendered[key], limit) for key, limit in (('title', 160), ('address', 300)))
    if not title or (rendered['address'] and not address) or re.search(r'https?://|\bwww\.', title + ' ' + address, re.I):
        return None
    slug, _, route_locality = unquote_plus(route.path.split('/')[3]).partition(',')
    street = street_parts(title)
    if street and street[0]:
        full = _numbered_address(address)
        if not full or full[0] != street or street_parts(slug) != street:
            return None
        reason, kind = ADDRESS_ONLY, 'address'
    elif ((street and street == street_parts(slug)) or
          (words(title) in locality and words(title) == words(slug))):
        if address:
            first, *rest = [part.strip() for part in address.split(',')]
            pin_locality = street_text(first)
            locality_key = words(first)
            same_feature = street == street_parts(first) if street else words(title) == locality_key
            # Compare the town alone when both renderings carry the same country suffix.
            route_town, *route_suffix = [part.strip() for part in route_locality.split(',')]
            matching_suffix = rest == route_suffix and rest in ([], ['UK'], ['United Kingdom'])
            locality_only = (street and matching_suffix and locality_name(pin_locality)
                             and pin_locality == street_text(route_town) and locality_key in locality
                             and len(pin_locality.split()) == len(locality_key.split()))
            if not (locality_only or (same_feature and all(locality_name(street_text(part)) for part in rest))):
                return None
        reason, kind = NON_BUSINESS, 'unknown'
    else:
        return None
    feature, point, place_id = _marker(route)
    detail = dict(kind=kind, name=title, cid=str(feature[1]), marker=point)
    if address:
        detail['address'] = address
    return reason, detail, feature, place_id


def _panel(page, route):
    panes = page['panes']
    if len(panes) != 1:
        raise MapsHold(AMBIGUOUS + 'missing-or-multiple-business-panels')
    pane = panes[0]
    title = _clean(pane['title'], 160)
    categories = pane['categories']
    addresses = pane['addresses']
    category = categories[0] if len(categories) == 1 else ''
    hotel = pane.get('hotel') and len(addresses) == 1 and addresses[0].get('explicit')
    label = addresses[0]['label'] if len(addresses) == 1 else ''
    label = re.fullmatch(r'Address\s*:\s*(.+)', label.strip(), re.I) if _clean(label, 320) else None
    address = label[1].strip() if label and _clean(label[1].strip(), 300) else ''
    if pane.get('building') or category.casefold() == 'building':
        observed = _diagnostic(route, title, address or pane.get('buildingAddress'), 'building')
        raise MapsHold(BUILDING_PANEL, observation=observed)
    kind = 'hotel' if hotel or re.search(r'\bhotel\b', category, re.I) else 'business'
    observed = _diagnostic(route, title, address, kind if hotel or BUSINESS.search(category) else 'unknown')
    if not _name(title) or not ((hotel and not categories) or BUSINESS.search(category)) or len(addresses) != 1:
        raise MapsHold(AMBIGUOUS + 'named-business-or-explicit-address-missing', observation=observed)
    rendered = _clean(addresses[0]['text'], 320)
    # Maps includes a decorative icon in the button's innerText.
    codes = list(CODE.finditer(address))
    postal = codes[0] if len(codes) == 1 else OUTWARD.search(address) if not codes else None
    if (not postal or not re.search(r'[^\W\d_]', address[:postal.start()]) or
            re.search(r'https?://|\bwww\.', title + ' ' + address, re.I) or
            _address_words(address) != _address_words(re.sub(r'^Address\s*:\s*', '', rendered, flags=re.I))):
        raise MapsHold(AMBIGUOUS + 'visible-address-or-full-postcode-unconfirmed', observation=observed)
    try:
        feature, point, place_id = _marker(route, hotel=bool(hotel))
    except MapsHold as error:
        raise MapsHold(str(error), observation=observed) from error
    return NamedPlace(str(feature[1]), title, address, **point, place_id=place_id), feature, kind


def _search_lead(page, names, locality):
    matches = {}
    for item in page['placeLinks']:
        title = _clean(item['title'], 160)
        if not (_matches(title, names, locality) or _hotel_name_matches(title, names, locality)):
            continue
        route = _route(item['href'])
        if not route.path.startswith('/maps/place/'):
            raise MapsHold(TECHNICAL + 'unsafe-navigation')
        target = route._replace(query='', fragment='').geturl()
        features = list(FEATURE_ID.finditer(unquote(route.path.partition('/data=')[2])))
        key = features[0][0].lower() if len(features) == 1 else target
        matches[key] = target
    if len(matches) > 1 or len(page['placeLinks']) >= RESULT_LIMIT:
        raise MapsHold(AMBIGUOUS + 'multiple-or-truncated-search-results')
    return next(iter(matches.values()), '')


def _open(driver, start, names, locality, *, consent, discover=False):
    _route(start)
    driver.get_log('performance')
    driver.get(start)
    deadline = time.monotonic() + PANEL_TIMEOUT
    navigation = _Navigation(start, consent)
    issue = MapsHold(TECHNICAL + 'panel-unavailable')
    previous = None
    while time.monotonic() < deadline:
        try:
            navigation.check(driver)
            page = json.loads(driver.execute_script(_DOM_READ, RESULT_LIMIT))
            if GOOGLE_CHALLENGE.search(page['body']):
                raise MapsHold(TECHNICAL + 'provider-blocked')
            if navigation.screen and page['url'] == navigation.screen:
                if not navigation.clicked and page['consent'] and BLOCKED.search(page['body']):
                    navigation.reject(driver, page)
                issue = MapsHold(TECHNICAL + ('consent-continuation-unconfirmed' if navigation.clicked else
                                             'consent-reject-unavailable'))
                time.sleep(.35)
                continue
            route = _route(page['url'])
            if page['consent'] or BLOCKED.search(page['body']):
                raise MapsHold(TECHNICAL + 'provider-blocked')
            if BROWSER_ERROR.search(page['body']) and not page['panes']:
                raise MapsHold(TECHNICAL + 'provider-unavailable')
            observation = None
            traced = navigation.frame and not navigation.screen
            # The tracked consent screen clears only on the exact return after rejection.
            if traced and navigation.clicked and str(issue) == TECHNICAL + 'consent-continuation-unconfirmed':
                issue = MapsHold(TECHNICAL + 'panel-unavailable')
            if traced and route.path.startswith('/maps/place/') and page.get('ambiguousTitle'):
                raise MapsHold(AMBIGUOUS + 'missing-or-multiple-business-panels')
            if traced and page['panes'] and (route.path.startswith('/maps/place/') or
                                             any(pane.get('building') for pane in page['panes'])):
                observation = _panel(page, route)
            elif traced and (page['resultFeed'] or NO_RESULT.search(page['body'])):
                issue = MapsHold(AMBIGUOUS + 'no-unique-named-result')
                if discover and route.path.startswith('/maps/search'):
                    observation = _search_lead(page, names, locality) or None
            elif traced and route.path.startswith('/maps/place/') and page.get('nonBusiness'):
                observation = _non_business(page['nonBusiness'], route, locality)
                if observation and observation == previous:
                    reason, detail, _, _ = observation
                    raise MapsHold(reason, observation=detail)
            if observation and observation == previous:
                return observation
            previous = observation
        except MapsHold as error:
            if (str(error).startswith(TECHNICAL) or str(error) in (ADDRESS_ONLY, NON_BUSINESS)
                    or error.observation.get('kind') == 'building'):
                raise
            issue, previous = error, None
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise MapsHold(TECHNICAL + 'invalid-browser-readback') from error
        time.sleep(.35)
    raise issue


def _read_candidate(driver, start, names, locality, consent, *, discover):
    observation = _open(driver, start, names, locality, consent=consent, discover=discover)
    if isinstance(observation, str):
        return _open(driver, observation, names, locality, consent=consent)
    return observation


def read_published_panel(driver, destination, expected, expected_postcode):
    """Repeat a published CID readback against the exact approved full-address evidence."""
    if (not google_cid(expected.cid) or destination != expected.link or not isinstance(expected_postcode, str)
            or not CODE.fullmatch(expected_postcode)):
        raise MapsHold('public-venue-google-panel-changed')
    actual, feature, _ = _open(driver, destination, set(), set(), consent=_Consent())
    code = CODE.search(actual.address)
    if not code or postcode(code[0]) != postcode(expected_postcode):
        raise MapsHold('public-venue-google-panel-changed')
    if expected.place_id and not actual.place_id and _place_id_feature(expected.place_id) == feature:
        actual = replace(actual, place_id=expected.place_id)
    return actual


def _street(value, locality, title=''):
    postal = CODE.search(value) or OUTWARD.search(value)
    value = (value[:postal.start()] if postal else value).strip(' ,')
    first, comma, rest = value.partition(',')
    if comma and title and _name(first) == _name(title):
        first, comma, rest = rest.strip().partition(',')
    if comma and re.fullmatch(r'\d+[A-Za-z]?(?:\s*[-–]\s*\d+[A-Za-z]?)?', first.strip()):
        first = first + ' ' + rest.split(',')[0]
    key = words(first)
    for town in sorted(locality, key=len, reverse=True):
        key = key.removesuffix(' ' + town)
    return key if len(key.split()) >= 2 and key not in locality else ''


def _full_title(value):
    return unicodedata.normalize('NFC', _clean(value, 160)).casefold().removeprefix('the ')


def _fallback_reference(row, location, pin, diagnostic):
    directions = location.get('directions_address') or {}
    street = street_parts(_clean(directions.get('street'), 300))
    code = _clean(directions.get('postcode'), 12)
    if (not street or not street[0] or not CODE.fullmatch(code) or postcode(code) != postcode(row['postcode'])
            or location.get('precision') != 'venue' or location.get('premises_precision') != 'building'
            or not point_valid(location)):
        return None
    premises = street, postcode(code)
    if str(diagnostic) != NON_BUSINESS:
        observed = diagnostic.observation
        if (not point_valid(observed.get('marker')) or not google_cid(observed.get('cid')) or
                _numbered_address(observed.get('address'), observed.get('name') or '') != premises):
            return None

    titles = set()
    verified = ''
    for item in active_evidence(pin):
        if item.get('source') not in INDEPENDENT_NAMES or not evidence_valid(dict(pin, evidence=[item])):
            continue
        title = _clean(primary_title(item.get('reference_name')), 160)
        if not _full_title(title):
            continue
        titles.add(_full_title(title))
        ref_code = _clean(item.get('reference_postcode'), 12)
        ref_address = _clean(item.get('reference_address'), 300)
        if ref_code and (not CODE.fullmatch(ref_code) or postcode(ref_code) != premises[1]):
            return None
        if ref_address:
            full = ref_address if CODE.search(ref_address) else f'{ref_address} {code}'
            if _numbered_address(full, title) != premises:
                return None
            if ref_code and not street_parts(title) and re.search(r'[^\W\d_]', title):
                verified = title
    return (verified, premises) if verified and len(titles) == 1 else None


def _venue_match(place, row, location, locality, saved, saved_cid, kind):
    full = CODE.search(place.address)
    expected = postcode(row['postcode'])
    if full and postcode(full[0]) == expected and (kind != 'hotel' or saved):
        return True
    postal = full or OUTWARD.search(place.address)
    address_parts = [words(part) for part in place.address[:postal.start()].split(',')]
    local = locality.intersection(address_parts) or any(address_parts[-1].endswith(' ' + town) for town in locality)
    reference = _clean((location.get('directions_address') or {}).get('street'), 300)
    observed_street = _street(place.address, locality, place.title)
    street_matches = bool(reference and observed_street and _street(reference, locality) == observed_street)
    numbered = bool(re.match(r'^\d', observed_street))
    near_building = (location.get('precision') == 'venue' and location.get('premises_precision') == 'building'
                     and point_valid(location) and distance_metres(location, place.point) <= 25)
    if not full:
        return bool(place.cid == saved_cid and postal[0].upper() == expected.split()[0] and
                    near_building and street_matches and numbered)
    if not local or (kind == 'hotel' and not saved and not street_matches):
        return False
    if postcode(full[0]) == expected:
        return True
    # A different full postcode can still describe the same premises.
    return (street_matches and (numbered or near_building or saved)) or (saved and near_building)


def _ids(listing):
    cid = listing_cid(listing.get('maps_url'))
    place_id = listing.get('place_id', '')
    if place_id and not (isinstance(place_id, str) and PLACE_ID.fullmatch(place_id)):
        raise MapsHold(AMBIGUOUS + 'invalid-saved-listing')
    if listing.get('maps_url') and not cid:
        raise MapsHold(AMBIGUOUS + 'invalid-saved-listing')
    feature = _place_id_feature(place_id)
    if feature and cid and str(feature[1]) != cid:
        raise MapsHold(AMBIGUOUS + 'conflicting-saved-identities')
    return cid, place_id


def observe_primary(row, location, entry, registry, cid=None, *, browser=anonymous_browser):
    """Call with a current directory row, release location and full venue registry.

    An optional decimal CID from case history supplies a lead. With no lead,
    reopen the saved listing or do one name/locality/postcode search. Returns
    NamedPlace after direct CID readback. Its address carries only what Maps
    rendered and may contain an outward code alone for a bound saved listing.
    Place ID is empty when no explicit or verifiably bound saved ID is available.
    MapsHold may carry diagnostic observed fields with no approval authority.
    """
    if cid is not None and not google_cid(cid):
        raise MapsHold(AMBIGUOUS + 'invalid-candidate-cid')
    if not all(isinstance(value, dict) for value in (row, location, entry, registry)):
        raise MapsHold(AMBIGUOUS + 'invalid-venue-context')
    name, place_name, code = (_clean(row.get(key), limit) for key, limit in
                              (('pub_name', 160), ('place_name', 160), ('postcode', 12)))
    town, _, district = place_name.partition(':')
    locality = {words(town)} - {''}
    district = words(district)
    if district and district not in {'central', 'city centre', 'town centre', 'north', 'south', 'east', 'west'}:
        locality.add(district)
    venues = registry.get('venues')
    venue = row.get('venue_id')
    if (not isinstance(venues, dict) or not isinstance(venue, str) or not venue or venues.get(venue) != entry or
            not (_name(name) and locality and CODE.fullmatch(code))):
        raise MapsHold(AMBIGUOUS + 'invalid-venue-context')
    redirects = registry.get(REDIRECTS, {})
    if any(record['survivor'] == venue for record in redirects.values()):
        try:
            counterpart = redirect_counterpart(row, checked_redirects(registry))
        except (KeyError, TypeError, ValueError) as error:
            raise MapsHold(AMBIGUOUS + 'invalid-venue-context') from error
        if counterpart:
            other_town, _, other_district = counterpart['place_name'].partition(':')
            if other_town := words(other_town):
                locality.add(other_town)
            if (other_district := words(other_district)) and other_district not in {
                    'central', 'city centre', 'town centre', 'north', 'south', 'east', 'west'}:
                locality.add(other_district)

    public = location.get('google_listing') or {}
    stored = entry.get('google_listing') or {}
    if not isinstance(public, dict) or not isinstance(stored, dict):
        raise MapsHold(AMBIGUOUS + 'invalid-saved-listing')
    fields = ('pub_name', 'place_name', 'postcode')
    current = not any(key in stored for key in fields) or all(stored.get(key) == row[key] for key in fields)
    stored_bound = current or any(public.get(key) and public[key] == stored.get(key) for key in ('maps_url', 'place_id'))
    saved = (public | stored) if stored_bound else public
    if stored_bound and any(public.get(key) and stored.get(key) and public[key] != stored[key]
                            for key in ('maps_url', 'place_id')):
        raise MapsHold(AMBIGUOUS + 'conflicting-saved-identities')
    saved_cid, saved_id = _ids(saved)
    expected_cid = cid or saved_cid
    expected_id = saved_id if cid is None or cid == saved_cid else ''
    pin = entry.get('verified_pin') or {}
    search_aliases = location.get('search_aliases')
    aliases = [name, location.get('alternate_name'), pin.get('alternate_name'), reviewed_trading_name(row, entry)]
    if isinstance(search_aliases, list):
        aliases.extend(search_aliases)
    aliases.extend(primary_title(item.get('reference_name')) for item in active_evidence(pin)
                   if item.get('source') in INDEPENDENT_NAMES and item.get('reference_postcode') == row['postcode'])
    names = {_name(value) for value in aliases} - {()}
    query = {'api': '1', 'query': f"{name.removesuffix(' (PMC)')}, {place_name.replace(':', ',')}, {code}, United Kingdom"}
    if expected_id and not cid:
        query['query_place_id'] = expected_id
    discover = not (expected_cid or expected_id)
    # Maps keeps literal commas in the search URL returned after consent.
    start = (cid_url(expected_cid) if expected_cid and 'query_place_id' not in query else
             MAPS + '/search/?' + urlencode(query, safe=','))

    try:
        with browser() as driver:
            consent = _Consent()
            try:
                place, feature, kind = _read_candidate(driver, start, names, locality, consent, discover=discover)
            except MapsHold as diagnostic:
                reason = str(diagnostic)
                if reason in (ADDRESS_ONLY, NON_BUSINESS) and expected_cid and diagnostic.observation['cid'] != expected_cid:
                    raise MapsHold(AMBIGUOUS + 'candidate-cid-mismatch', observation=diagnostic.observation) from diagnostic
                if not discover or reason not in (ADDRESS_ONLY, NON_BUSINESS, BUILDING_PANEL):
                    raise
                reference = _fallback_reference(row, location, pin, diagnostic)
                if not reference:
                    raise
                title, premises = reference
                nearby_query = urlencode({'api': '1', 'query': f'{title} pub, {town}, United Kingdom'}, safe=',')
                place, feature, kind = _read_candidate(driver, MAPS + '/search/?' + nearby_query, {_name(title)},
                                                       locality, consent, discover=True)
                if (kind != 'business' or _full_title(place.title) != _full_title(title)
                        or _numbered_address(place.address, place.title) != premises
                        or place.cid == diagnostic.observation.get('cid')
                        or distance_metres(location, place.point) > PIN_REVIEW_METRES):
                    raise MapsHold(AMBIGUOUS + 'independent-premises-readback-unmatched',
                                   observation=_place_diagnostic(place, kind)) from diagnostic
            observed = _place_diagnostic(place, kind)
            if expected_cid and place.cid != expected_cid:
                raise MapsHold(AMBIGUOUS + 'candidate-cid-mismatch', observation=observed)
            if expected_id and place.place_id and place.place_id != expected_id:
                raise MapsHold(AMBIGUOUS + 'saved-place-id-mismatch', observation=observed)
            if expected_id and not place.place_id and _place_id_feature(expected_id) != feature:
                raise MapsHold(AMBIGUOUS + 'saved-place-id-unconfirmed', observation=observed)
            bound_id = saved_id if saved_id and (place.place_id == saved_id or _place_id_feature(saved_id) == feature) else ''
            saved_match = place.cid == saved_cid or bool(bound_id)
            if saved_match and (alias := _name(stored.get('matched_name') if stored_bound else '')):
                names.add(alias)
            name_matches = (_matches(place.title, names, locality) or
                            (kind == 'hotel' and _hotel_name_matches(place.title, names, locality)) or
                            (kind == 'business' and saved_pub_title_variant(place, row, location)))
            if not name_matches or not _venue_match(place, row, location, locality, saved_match, saved_cid, kind):
                raise MapsHold(AMBIGUOUS + 'venue-name-or-premises-unmatched', observation=observed)

            try:
                reopened, reopened_feature, reopened_kind = _open(driver, place.link, names, locality, consent=consent)
            except MapsHold as error:
                if str(error).startswith(AMBIGUOUS) and not error.observation:
                    raise MapsHold(str(error), observation=observed) from error
                raise
            place_id = place.place_id or bound_id or reopened.place_id
            if (reopened_kind != kind or reopened_feature != feature or
                    replace(place, place_id='') != replace(reopened, place_id='') or
                    any(value and value != place_id for value in (place.place_id, reopened.place_id)) or
                    (place_id and (not place.place_id or not reopened.place_id) and _place_id_feature(place_id) != feature)):
                raise MapsHold(AMBIGUOUS + 'direct-cid-reopen-mismatch', observation=observed)
    except MapsHold as error:
        if str(error).startswith((AMBIGUOUS, TECHNICAL)):
            raise
        reasons = {'selenium-unavailable': 'selenium-unavailable', 'chromedriver-unavailable': 'chromedriver-unavailable',
                   'public-browser-navigation-unavailable': 'browser-navigation-unavailable'}
        raise MapsHold(TECHNICAL + reasons.get(str(error), 'browser-unavailable')) from error
    except OSError as error:
        raise MapsHold(TECHNICAL + 'browser-unavailable') from error

    for other_venue, other in venues.items():
        if other_venue == venue:
            continue
        listing = other.get('google_listing') or {}
        other_id = listing.get('place_id', '')
        other_feature = _place_id_feature(other_id)
        if (place.cid == listing_cid(listing.get('maps_url')) or (place_id and place_id == other_id) or
                (other_feature and str(other_feature[1]) == place.cid)):
            raise MapsHold(AMBIGUOUS + 'identity-already-bound-to-another-venue', observation=observed)
    return replace(place, place_id=place_id)
