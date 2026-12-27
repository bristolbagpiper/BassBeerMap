"""Anonymous, read-only browser evidence for the protected owner publisher."""
import json
import os
import re
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

from directory_release import distance_metres, point_valid, read_json, venue_key
from google_listings import business_profile, norm
from hermes_google_browser import GOOGLE_CHALLENGE, _DOM_READ, _point_from_url
from venue_owner_intent import POSTCODE, google_cid, postcode, words


MAPS = 'https://www.google.com/maps'
PLACE_ID = r'ChIJ[A-Za-z0-9_-]{10,246}'
FEATURE = r'0x[0-9a-fA-F]{1,16}:0x([0-9a-fA-F]{1,16})'
FEATURE_ID = re.compile(rf'!1s{FEATURE}(?=!|/|$)')
MARKER = re.compile(rf'(?P<feature>!1s{FEATURE})!8m2(?P<point>!3d-?\d+(?:\.\d+)?!4d-?\d+(?:\.\d+)?)(?=!|/|$)')
BLOCKED = re.compile(r'before you continue to google|review your privacy options', re.I)


class MapsHold(ValueError):
    """The provider did not supply a usable named listing or visitor readback."""

    def __init__(self, reason, *, observation=None):
        super().__init__(reason)
        self.observation = {} if observation is None else observation


def publishable_maps_point(root, row, point):
    overrides = read_json(root / 'venue-coordinate-overrides.json')['venues']
    postcodes = read_json(root / 'pub-coordinates.json')['coordinates']
    return venue_key(row) not in overrides and distance_metres(postcodes[row['postcode']], point) <= 6000


def cid_url(cid):
    return f'{MAPS}?cid={cid}'


def listing_cid(url):
    if isinstance(url, str) and url.startswith(MAPS + '?cid='):
        cid = url.split('=', 1)[1]
        if google_cid(cid):
            return cid
    return None


def maps_path(url):
    try:
        route = urlsplit(url)
    except ValueError:
        return ''
    if route.scheme != 'https' or route.netloc != 'www.google.com':
        return ''
    return route.path if re.fullmatch(r'/maps(?:/(?:place|search)(?:/[^\\\s]*)?)?/?', route.path) else ''


def street_key(address, locality, expected_postcode):
    """Compare the full first street component and a unique full UK postcode."""
    codes = list(re.finditer(rf'\b{POSTCODE}\b', address, re.I))
    if len(codes) != 1 or postcode(codes[0][0]) != expected_postcode or words(address[codes[0].end():]):
        return ''
    before = address[:codes[0].start()].strip(' ,')
    street = words(before.split(',')[0])
    if ',' not in before and locality:
        street = street.removesuffix(' ' + words(locality))
    return street if len(street.split()) >= 2 else ''


@dataclass(frozen=True)
class NamedPlace:
    cid: str
    title: str
    address: str
    lat: float
    lng: float
    place_id: str = ''

    @property
    def link(self):
        return cid_url(self.cid)

    @property
    def point(self):
        return {'lat': self.lat, 'lng': self.lng}


def named_place(page, row, address, expected_postcode):
    path = unquote(maps_path(page['url']))
    titles, addresses = page.get('h1', []), page.get('addressButtons', [])
    if (not path.startswith('/maps/place/') or not page.get('namedBusinessPanel') or not business_profile(page)
            or len(titles) != 1 or len(addresses) != 1):
        raise MapsHold('named-business-panel-missing-or-ambiguous')
    title = titles[0]
    current_address = re.sub(r'^Address\s*:\s*', '', addresses[0].get('label', ''), flags=re.I)
    locality = row['place_name'].split(':', 1)[0].strip()
    street = street_key(address, locality, expected_postcode)
    if norm(title) != norm(row['pub_name']) or not street or street != street_key(current_address, locality, expected_postcode):
        raise MapsHold('google-name-or-full-street-address-mismatch')
    data = path.partition('/data=')[2]
    markers = list(MARKER.finditer(data))
    point = _point_from_url(data)
    if len(FEATURE_ID.findall(data)) != 1 or len(markers) != 1 or not point:
        raise MapsHold('google-identity-bound-marker-missing-or-ambiguous')
    cid = str(int(markers[0][2], 16))
    if not google_cid(cid) or not point_valid(point):
        raise MapsHold('invalid-google-business-marker')
    place_ids = set(re.findall(rf'!(?:1|19)s({PLACE_ID})(?=!|/|$)', data))
    if len(place_ids) > 1:
        raise MapsHold('multiple-google-business-identities')
    return NamedPlace(cid, title, current_address, point['lat'], point['lng'], next(iter(place_ids), ''))


@contextmanager
def anonymous_browser():
    try:
        from selenium import webdriver
        from selenium.common.exceptions import WebDriverException
        from selenium.webdriver.chrome.service import Service
    except ImportError as error:
        raise MapsHold('selenium-unavailable') from error
    runner_driver = os.environ.get('CHROMEWEBDRIVER')
    executable = shutil.which('chromedriver') or (shutil.which(str(Path(runner_driver) / 'chromedriver')) if runner_driver else None)
    if not executable:
        raise MapsHold('chromedriver-unavailable')
    with tempfile.TemporaryDirectory(prefix='bass-public-browser-') as profile:
        options = webdriver.ChromeOptions()
        for option in ('--headless=new', '--lang=en-GB', '--window-size=1440,1000', '--disable-sync',
                       '--disable-background-networking', '--no-first-run', f'--user-data-dir={profile}'):
            options.add_argument(option)
        options.add_experimental_option('prefs', {'credentials_enable_service': False,
                                                  'profile.password_manager_enabled': False})
        options.set_capability('goog:loggingPrefs', {'performance': 'ALL'})
        options.page_load_strategy = 'eager'
        if sys.platform == "win32":
            options.add_argument('--disable-features=AutofillAiWalletPrivatePasses,AutofillAmbientAutofill')
        if os.environ.get('CHROME_BIN'):
            options.binary_location = os.environ['CHROME_BIN']
        # Keep GitHub, SMTP and any provider credentials out of Chrome's environment.
        child_env = {key: os.environ[key] for key in ('PATH', 'SystemRoot', 'WINDIR', 'TEMP', 'TMP', 'LANG')
                     if os.environ.get(key)}
        child_env.update(HOME=profile, USERPROFILE=profile, XDG_CONFIG_HOME=profile, XDG_CACHE_HOME=profile)
        try:
            service = Service(executable_path=executable, env=child_env, driver_path_env_key='BASS_UNUSED_DRIVER_OVERRIDE')
            with webdriver.Chrome(options=options, service=service) as driver:
                driver.set_page_load_timeout(20)
                driver.set_script_timeout(15)
                yield driver
        except (OSError, WebDriverException) as error:
            raise MapsHold('public-browser-navigation-unavailable') from error


def check_navigation(driver, url, frame):
    """Check the top-frame navigation chain using Chrome's WebDriver logs."""
    for record in driver.get_log('performance'):
        event = json.loads(record['message'])['message']
        params = event.get('params', {})
        if event['method'] != 'Network.requestWillBeSent' or params.get('type') != 'Document':
            continue
        target = params['request']['url']
        if frame is None and target == url:
            frame = params['frameId']
        if frame and frame == params['frameId'] and not maps_path(target):
            raise MapsHold('blocked-or-untrusted-google-navigation')
    return frame


def panel_address(page, row):
    """Read the explicit address from the named business panel."""
    titles, addresses = page.get('h1', []), page.get('addressButtons', [])
    if (not maps_path(page['url']).startswith('/maps/place/') or not page.get('namedBusinessPanel')
            or not business_profile(page) or len(titles) != 1 or len(addresses) != 1):
        return None
    title = titles[0]
    if len(title) > 160:
        return None
    name, _, locality = title.partition(',')
    if norm(name) != norm(row['pub_name']) or (locality and words(locality) not in
            {words(part) for part in row['place_name'].split(':')}):
        return None
    label = re.fullmatch(r'Address\s*:\s*(.+)', addresses[0].get('label', ''), re.I)
    if not label or not 5 <= len(label[1].strip()) <= 300 or len(page['url']) > 1800:
        return None
    return {'title': title, 'address': label[1].strip(), 'url': page['url']}


def open_panel(driver, url, row, address, code, *, discover=False, timeout=20, address_only=False):
    if not maps_path(url):
        raise MapsHold('untrusted-google-destination')
    driver.get_log('performance')
    driver.get(url)
    frame = None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        frame = check_navigation(driver, url, frame)
        page = json.loads(driver.execute_script('return ' + _DOM_READ))
        path = maps_path(page['url'])
        if not path or GOOGLE_CHALLENGE.search(page['body']) or BLOCKED.search(page['body']) or page['consentButtons']:
            raise MapsHold('blocked-or-untrusted-google-navigation')
        if discover and frame:
            matches = {link['href'] for link in page['placeLinks'] if norm(link['text']) == norm(row['pub_name'])
                       and maps_path(link['href']).startswith('/maps/place/')}
            if len(matches) > 1 or len(page['placeLinks']) >= 30:
                raise MapsHold('multiple-google-search-results')
            if matches and path.startswith('/maps/search/'):
                return open_panel(driver, matches.pop(), row, address, code, timeout=timeout, address_only=address_only)
        if frame and path.startswith('/maps/place/') and page['namedBusinessPanel'] and business_profile(page):
            if address_only:
                if explicit := panel_address(page, row):
                    return explicit
            elif _point_from_url(unquote(path)):
                return named_place(page, row, address, code)
        time.sleep(.4)
    raise MapsHold('google-named-panel-or-exact-marker-unavailable')


def observe_postal_panels(row, cids, *, browser=anonymous_browser):
    # Use existing CIDs as navigation leads and search without either disputed postcode.
    query = urlencode({'api': '1', 'query': f"{row['pub_name']}, {row['place_name']}"})
    observations = []
    try:
        with browser() as driver:
            for cid in (*cids, None):
                try:
                    observations.append(open_panel(driver, cid_url(cid) if cid else f'{MAPS}/search/?{query}',
                                                   row, '', '', discover=not cid, address_only=True, timeout=10))
                except MapsHold:
                    continue
    except MapsHold:
        pass
    return observations


def observe(row, scope, current, saved, *, browser=anonymous_browser):
    address, code = scope['address'], scope['postcode']
    name = row['pub_name'].removesuffix(' (PMC)')
    query = {'api': '1', 'query': f'{name}, {address}'}
    correction = scope.get('google_cid')
    expected = correction or listing_cid(current.get('maps_url'))
    place_id = '' if correction else current.get('place_id', '')
    if place_id and not re.fullmatch(PLACE_ID, place_id):
        raise MapsHold('invalid-existing-google-place-id')
    if not correction and ((current and not (expected or place_id)) or (saved and not current)
                           or (scope.get('google_linked') and not current)):
        raise MapsHold('existing-google-link-unavailable-or-unbound')
    if place_id:
        query['query_place_id'] = place_id
        if saved_cid := listing_cid(saved.get('maps_url')):
            expected = saved_cid
    discover = not (expected or place_id)
    url = cid_url(expected) if expected and not place_id else MAPS + '/search/?' + urlencode(query)
    with browser() as driver:
        place = open_panel(driver, url, row, address, code, discover=discover)
        if (expected and place.cid != expected) or (place_id and place.place_id != place_id):
            raise MapsHold('google-business-id-mismatch')
        if open_panel(driver, place.link, row, address, code) != place:
            raise MapsHold('google-direct-link-reopen-mismatch')
    return place


def open_venue_popup(driver, venue, point, site, *, precision='venue', mobile=False):
    from selenium.webdriver.support.ui import WebDriverWait

    driver.get(site)
    if driver.current_url != site:
        raise MapsHold('unexpected-public-directory-navigation')
    locate = '''
        const matches = typeof pubData === 'undefined' ? [] : pubData.filter(item => item.venue_id === arguments[0]);
        return matches.length === 1 && matches[0].marker ? matches[0] : null;
    '''
    # Use the existing map and marker to open the very same popup visitors see.
    # Do not call the link builder or check markup generated from our expectation.
    def opened(browser):
        return browser.execute_script(f'''
            const item = (() => {{ {locate} }})();
            if (!item || typeof markerLayer === 'undefined' ||
                !document.querySelector('#loadingSplash.hidden')) return false;
            if (!item.marker.getElement()?.isConnected) {{
                map.setView(item.marker.getLatLng(), 18, {{animate: false}});
                return false;
            }}
            const latLng = item.marker.getLatLng();
            if (item.locationPrecision !== arguments[3] || latLng.lat !== arguments[1] || latLng.lng !== arguments[2])
                return 'point-mismatch';
            if (arguments[4]) {{
                item.marker.getElement().click();
                return document.querySelector('#mobileVenue[open]') ? 'opened' : false;
            }}
            item.marker.openPopup();
            const panel = item.marker.getPopup()?.getElement();
            return panel?.isConnected ? 'opened' : false;
        ''', venue, point['lat'], point['lng'], precision, mobile)

    if WebDriverWait(driver, 25).until(opened) != 'opened':
        raise MapsHold('public-venue-marker-mismatch')
    return locate


def visitor_popup(driver, venue, point, expected_url, site, *, precision='venue', identity=None):
    """Read the actual Leaflet marker and its rendered popup action for this stable venue ID."""
    locate = open_venue_popup(driver, venue, point, site, precision=precision)
    href = driver.execute_script(f'''
        const item = (() => {{ {locate} }})();
        const panel = item?.marker.getPopup()?.getElement();
        const links = panel?.isConnected ? [...panel.querySelectorAll('.popup a')].filter(link =>
            link.getClientRects().length && /^Open in Google Maps, /.test(link.getAttribute('aria-label')) &&
            link.textContent.trim() === 'Open in Google Maps') : [];
        return links.length === 1 ? links[0].getAttribute('href') : null;
    ''', venue)
    if href != expected_url or not listing_cid(href):
        raise MapsHold('public-venue-google-button-mismatch')
    if identity is not None:
        name, locality, code = identity
        rendered = driver.execute_script(f'''
            const item = (() => {{ {locate} }})();
            const panel = item?.marker.getPopup()?.getElement();
            const text = selector => {{
                const field = panel?.querySelector(selector);
                return field?.getClientRects().length ? field.textContent : null;
            }};
            const link = panel?.querySelector('.popup a[aria-label^="Open in Google Maps, "]');
            return [text('.popup h3'), text('.directory-postcode'), link?.getAttribute('aria-label')];
        ''', venue)
        if rendered != [name, code, f'Open in Google Maps, {name}, {locality}']:
            raise MapsHold('public-venue-identity-mismatch')
    return href


def verify_directions(row, location, approval, site, *, browser=anonymous_browser):
    precision = location['precision']
    point = location if precision == 'venue' else location['postcode_location']
    with browser() as driver:
        for mobile in (False, True) if approval.get('policy') else (False,):
            if mobile:
                driver.execute_cdp_cmd('Emulation.setDeviceMetricsOverride',
                                       {'width': 390, 'height': 844, 'deviceScaleFactor': 1, 'mobile': True})
            locate = open_venue_popup(driver, row['venue_id'], point, site, precision=precision, mobile=mobile)
            address, source = driver.execute_script(f'''
                const item = (() => {{ {locate} }})();
                const panel = arguments[1] ? document.querySelector('#mobileVenue[open]')
                                           : item?.marker.getPopup()?.getElement();
                const text = selector => {{
                    const field = panel?.querySelector(selector);
                    return field?.getClientRects().length ? field.textContent : null;
                }};
                return [text('.reviewed-directions-address'), text('.directory-postcode')];
            ''', row['venue_id'], mobile)
            if address != f"{approval['street']}, {approval['postcode']}" or (
                    approval.get('policy') and source != row['postcode']):
                raise MapsHold('public-directions-address-mismatch')


def verify_visitor(row, point, approval, site, *, browser=anonymous_browser, ordinary_directions=False):
    href = approval['google_link']['maps_url']
    marker = approval.get('google_point', point)
    code = approval.get('google_postcode', row['postcode'])
    expected = NamedPlace(listing_cid(href), approval['google_title'], approval['google_address'],
                          marker['lat'], marker['lng'], approval.get('google_place_id', ''))
    with browser() as driver:
        if ordinary_directions:
            destination = visitor_popup(driver, row['venue_id'], point, href, site,
                                        identity=(row['pub_name'], row['place_name'], row['postcode']))
        elif 'google_point' in approval and point.get('precision') == 'postcode':
            destination = visitor_popup(driver, row['venue_id'], point['postcode_location'], href, site, precision='postcode')
        else:
            destination = visitor_popup(driver, row['venue_id'], point, href, site)
        if 'google_point' in approval:
            from bass_maps_panel import read_published_panel

            actual = read_published_panel(driver, destination, expected, code)
        else:
            actual = open_panel(driver, destination, row, expected.address, code)
        if actual != expected:
            raise MapsHold('public-venue-google-panel-changed')


def verify_pin_only(row, location, site, *, browser=anonymous_browser):
    """Read the actual point, directions and Maps destination in both visitor layouts."""
    from selenium.common.exceptions import WebDriverException

    saved = location['directions_address']
    street, code = (saved[key] for key in ('street', 'postcode'))
    displayed = f'{street}, {code}' if (saved.get('owner_reviewed')
                                       and saved.get('directory_postcode') == row['postcode']) else None
    locality = row['place_name'].split(':')[0].strip()
    if code.upper() in street.upper():
        address = street
    else:
        included = any(part.strip().lower() == locality.lower() for part in street.split(','))
        address = ', '.join(part for part in (street, '' if included else locality, code) if part)
    name = re.sub(r'\s+\(PMC\)$', '', row['pub_name'], flags=re.I)
    listing = location.get('google_listing') or {}
    destination = listing.get('maps_url')
    if listing and (not listing_cid(destination) or listing != {'maps_url': destination}):
        raise MapsHold('public-pin-only-invalid-saved-destination')
    try:
        for mobile in (False, True):
            with browser() as driver:
                if mobile:
                    driver.execute_cdp_cmd('Emulation.setDeviceMetricsOverride',
                                           {'width': 390, 'height': 844, 'deviceScaleFactor': 1, 'mobile': True})
                locate = open_venue_popup(driver, row['venue_id'], location, site, mobile=mobile)
                title, postal, directions, links = driver.execute_script(f'''
                    const item = (() => {{ {locate} }})();
                    const panel = arguments[1] ? document.querySelector('#mobileVenue[open]')
                                               : item?.marker.getPopup()?.getElement();
                    const text = selector => {{
                        const field = panel?.querySelector(selector);
                        return field?.getClientRects().length ? field.textContent : null;
                    }};
                    const links = [...(panel?.querySelectorAll('a[aria-label]') || [])].filter(link =>
                        link.getClientRects().length && /^(Find|Open) in Google Maps, /.test(link.getAttribute('aria-label')));
                    return [text(arguments[1] ? 'h2' : '.popup h3'), text('.directory-postcode'),
                            text('.reviewed-directions-address'), links.map(link => [link.textContent.trim(), link.href])];
                ''', row['venue_id'], mobile)
                if (title, postal, directions) != (row['pub_name'], row['postcode'], displayed) or len(links) != 1:
                    raise MapsHold('public-pin-only-venue-details-mismatch')
                label, href = links[0]
                if destination:
                    if (label, href) != ('Open in Google Maps', destination):
                        raise MapsHold('public-pin-only-cid-mismatch')
                    continue
                url = urlsplit(href)
                if (label != 'Find in Google Maps' or url._replace(query='').geturl() != MAPS + '/search/'
                        or parse_qs(url.query, keep_blank_values=True) != {'api': ['1'], 'query': [f'{name}, {address}']}):
                    raise MapsHold('public-pin-only-fallback-search-mismatch')
    except WebDriverException as error:
        raise MapsHold('public-pin-only-browser-readback-unavailable') from error
