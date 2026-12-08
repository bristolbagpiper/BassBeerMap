"""Re-fetch bounded, independent premises evidence inside GitHub Actions."""
import io
import json
import re
import urllib.error
import urllib.request
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, urljoin, urlsplit

from coordinate_sources import parse_camra
from directory_release import point_valid
from google_listings import norm
from venue_owner_intent import POSTCODE, postcode, words
from venue_owner_transport import open_exact


CAMRA = r'https://camra\.org\.uk/pubs/(?:[a-z0-9-]+-)?([0-9]+)/?'
FSA = r'https://ratings\.food\.gov\.uk/business/(\d{1,12})'
# Reviewed source identity. The case, comment, and interpreter cannot supply a destination.
TIGER = ('v-de948283-fe31-5f55-b16a-547c37e592ce',
         'https://find-and-update.company-information.service.gov.uk/company/08104045/officers')
TIGER_BUILDING = 'https://www.derbycathedralquarter.co.uk/wp-content/uploads/2024/09/CQ-Food-Drink-Brochure-2024-v4.pdf'


class NeedsOwner(ValueError):
    def __init__(self, question):
        super().__init__(question)
        self.question = question


def pc_in(value):
    matches = {postcode(item) for item in re.findall(rf'\b{POSTCODE}\b', value, re.I)}
    return next(iter(matches)) if len(matches) == 1 else None


def same_address(owner, reference):
    street = re.split(r'[,\n]', owner, maxsplit=1)[0]
    if pc_in(street):
        street = re.split(rf'\b{POSTCODE}\b', street, maxsplit=1, flags=re.I)[0]
    street = words(street)
    return pc_in(owner) == pc_in(reference) and len(street.split()) >= 2 and f' {street} ' in f' {words(reference)} '


class AddressBlocks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.addresses = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        if tag == 'dd':
            self.current = []

    def handle_data(self, data):
        if self.current is not None:
            self.current.append(data.strip())

    def handle_endtag(self, tag):
        if tag == 'dd' and self.current is not None:
            self.addresses.append(' '.join(part for part in self.current if part))
            self.current = None


class Evidence:
    def __init__(self, google_key='', opener=open_exact):
        self.google_key, self.opener = google_key, opener

    def fetch(self, url, *, body=None, headers=None, binary=False):
        req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                     headers={'User-Agent': 'BassBeerMap-venue-review', **(headers or {})})
        with self.opener(req, timeout=20) as response:
            limit = 20_000_000 if binary else 4_000_000
            raw = response.read(limit + 1)
            if len(raw) > limit:
                raise ValueError('Provider response exceeded its bound')
            return raw if binary else raw.decode('utf-8')

    def camra(self, url, source_id):
        try:
            return url, self.fetch(url)
        except urllib.error.HTTPError as error:
            if error.code not in (301, 302, 307, 308) or not error.headers:
                raise
            canonical = urljoin(url, error.headers.get('Location', ''))
            match = re.fullmatch(CAMRA, canonical)
            if not match or match[1] != source_id or canonical == url:
                raise NeedsOwner('address') from None
        return canonical, self.fetch(canonical)

    def tiger_number(self, street):
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(self.fetch(TIGER_BUILDING, binary=True)))
        for page_number, page in enumerate(reader.pages[23:26], start=24):
            text = f' {words(page.extract_text())} '
            if ' tiger bar ' in text and f' {street} cornmarket ' in text:
                return f'{TIGER_BUILDING}#page={page_number}'
        return ''

    def postal(self, case, row, address):
        detail, record = case['detail'], case['record']
        urls = {detail.get('reference_source_url'), (record.get('reference') or {}).get('source_url'),
                *((check or {}).get('url') for check in record.get('source_checks', {}).values()),
                *(proposal.get('url') for proposal in (record.get('research') or {}).get('proposals', []))}
        accepted = []
        for url in sorted(filter(None, urls)):
            try:
                if match := re.fullmatch(CAMRA, url):
                    canonical, html = self.camra(url, match[1])
                    source = parse_camra(html)
                    name = re.split(r',| - ', source['name'], maxsplit=1)[0]
                    current = f"{source['address']}, {source['locality']} {source['postcode']}"
                    if norm(name) == norm(row['pub_name']) and same_address(address, current):
                        accepted.append((canonical, current, ''))
                elif match := re.fullmatch(FSA, url):
                    source = json.loads(self.fetch('https://api.ratings.food.gov.uk/Establishments/' + match[1],
                                                   headers={'x-api-version': '2', 'Accept': 'application/json'}))
                    current = ', '.join(source.get(key) or '' for key in
                                        ('AddressLine1', 'AddressLine2', 'AddressLine3', 'AddressLine4', 'PostCode'))
                    if (str(source.get('FHRSID')) == match[1] and norm(source.get('BusinessName', '')) == norm(row['pub_name'])
                            and same_address(address, current)):
                        accepted.append((url, current, ''))
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
        if row['venue_id'] == TIGER[0]:
            blocks = AddressBlocks()
            blocks.feed(self.fetch(TIGER[1]))
            matching = {block for block in blocks.addresses if ' tiger bar ' in f' {words(block)} '
                        and same_address(address, block)}
            if len(matching) == 1:
                accepted.append((TIGER[1], matching.pop(), ''))
            elif not accepted and re.fullmatch(r'4 lock up yard', words(address.split(',')[0])):
                # The company's correspondence address supplies the chosen postcode.
                # The BID's numbered premises cross-check independently identifies the building.
                unnumbered = address.removeprefix('4 ')
                matching = {block for block in blocks.addresses if ' tiger bar ' in f' {words(block)} '
                            and same_address(unnumbered, block)}
                if len(matching) == 1 and (building := self.tiger_number('4 lock up yard')):
                    accepted.append((TIGER[1], matching.pop(), building))
        if not accepted:
            raise NeedsOwner('address')
        return accepted[0]

    def google(self, row, address, entry):
        if not self.google_key:
            raise RuntimeError('The Google Places API credential is not configured')
        name = row['pub_name'].removesuffix(' (PMC)')
        trusted = entry.get('google_listing') or {}
        fields = 'id,displayName,formattedAddress,location,googleMapsUri,businessStatus'
        headers = {'X-Goog-Api-Key': self.google_key, 'Content-Type': 'application/json'}
        if re.fullmatch(r'[a-zA-Z0-9_-]{10,256}', trusted.get('place_id', '')):
            url = 'https://places.googleapis.com/v1/places/' + trusted['place_id']
            places = [json.loads(self.fetch(url, headers={**headers, 'X-Goog-FieldMask': fields}))]
        else:
            places = json.loads(self.fetch('https://places.googleapis.com/v1/places:searchText',
                                           body={'textQuery': f'{name}, {address}', 'regionCode': 'GB', 'languageCode': 'en'},
                                           headers={**headers, 'X-Goog-FieldMask': ','.join('places.' + f for f in fields.split(','))})).get('places', [])
        matches = []
        for place in places:
            label = place.get('displayName', {}).get('text', '')
            full = place.get('formattedAddress', '')
            point = {'lat': place.get('location', {}).get('latitude'), 'lng': place.get('location', {}).get('longitude')}
            place_id = place.get('id', '')
            uri = urlsplit(place.get('googleMapsUri', ''))
            cid = parse_qs(uri.query).get('cid', [])
            expected = re.fullmatch(r'https://www\.google\.com/maps\?cid=([1-9][0-9]{0,19})', trusted.get('maps_url', ''))
            names = {norm(name)}
            if trusted.get('matched_name'):
                names.add(norm(trusted['matched_name']))
            if (norm(label) not in names or not re.fullmatch(r'[a-zA-Z0-9_-]{10,256}', place_id)
                    or not pc_in(full) or not (same_address(address, full) if pc_in(address) else False)
                    or not point_valid(point) or uri.scheme != 'https'
                    or uri.netloc not in ('maps.google.com', 'www.google.com') or (expected and cid != [expected[1]])):
                continue
            matches.append(dict(point, name=label, address=full, place_id=place_id,
                                url=(f"https://www.google.com/maps/place/{quote(label, safe='')}/"
                                     f"@{point['lat']:.8f},{point['lng']:.8f},17z/data=!1s{place_id}!3d{point['lat']:.8f}!4d{point['lng']:.8f}"),
                                provider_url=place['googleMapsUri'], status=place.get('businessStatus')))
        if len(matches) != 1:
            raise NeedsOwner('marker')
        return matches[0]

    def trading(self, old, row, entry, scope):
        # This narrow path handles explicit closure / reopening facts. Other kinds of
        # notice evidence continue through the existing dedicated structured review.
        pin = entry.get('verified_pin') or {}
        address = next((item['reference_address'] if pc_in(item['reference_address']) else
                        f"{item['reference_address']}, {row['postcode']}" for item in pin.get('evidence', [])
                        if item.get('reference_address') and (pc_in(item['reference_address']) or
                            item.get('reference_postcode')) == row['postcode']), '')
        if not address:
            raise NeedsOwner('trading')
        try:
            place = self.google(row, address, entry)
        except NeedsOwner:
            raise NeedsOwner('trading') from None
        action = scope['action']
        statuses = {'temporarily closed': 'CLOSED_TEMPORARILY', 'permanently closed': 'CLOSED_PERMANENTLY'}
        if action == 'trading-amend':
            if place['status'] == statuses[scope['status']]:
                return place['provider_url'], f"Google Maps lists the premises as {scope['status']}. Check before travelling."
        elif closure := re.fullmatch(r'(?:The (?:pub|venue) is |Google Maps lists the premises as )(temporarily closed|permanently closed)\. Check before travelling\.', old['text']):
            if action == 'trading-keep' and place['status'] == statuses[closure[1]]:
                return place['provider_url'], old['text']
            if action == 'trading-withdraw' and place['status'] == 'OPERATIONAL':
                return place['provider_url'], ''
        raise NeedsOwner('trading')
