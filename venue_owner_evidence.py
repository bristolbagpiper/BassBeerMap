"""Re-fetch bounded, independent premises evidence inside GitHub Actions."""
import io
import re
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from html.parser import HTMLParser
from http.client import HTTPException
from urllib.parse import quote, urljoin

from coordinate_sources import parse_camra
import directions_policy as directions
from directory_release import active_evidence, distance_metres, point_valid
from google_listings import norm
from venue_owner_intent import POSTCODE, load_strict, postcode, words
from venue_owner_transport import open_exact


CAMRA = r'https://camra\.org\.uk/pubs/(?:[a-z0-9-]{1,180}-)?([1-9][0-9]{0,11})/?'
FSA = r'https://ratings\.food\.gov\.uk/business/([1-9][0-9]{0,11})'
FSA_API = 'https://api.ratings.food.gov.uk/Establishments/'
POSTCODE_API = 'https://api.postcodes.io/postcodes/'
MAX_DIRECTIONS_ADDRESS_AGE = 24 * 60 * 60
# Reviewed source identity. The case, comment, and interpreter cannot supply a destination.
TIGER = ('v-de948283-fe31-5f55-b16a-547c37e592ce',
         'https://find-and-update.company-information.service.gov.uk/company/08104045/officers')
TIGER_BUILDING = 'https://www.derbycathedralquarter.co.uk/wp-content/uploads/2024/09/CQ-Food-Drink-Brochure-2024-v4.pdf'


class NeedsOwner(ValueError):
    def __init__(self, question):
        super().__init__(question)
        self.question = question


class EvidenceHold(ValueError):
    """The reply supplies authority, but this case lacks independently checked evidence."""


class StaleEvidence(EvidenceHold):
    """The response exceeded the freshness limit."""

    def __init__(self):
        super().__init__('stale-evidence-response')


class ProviderHTTP(EvidenceHold):
    def __init__(self, status, location):
        super().__init__(f'provider HTTP {status}')
        self.status, self.location = status, location


def case_urls(case, entry):
    record, detail = case.get('record', {}), case.get('detail', {})
    return {url for url in (
        detail.get('reference_source_url'), (record.get('reference') or {}).get('source_url'),
        *(check.get('url') for check in record.get('source_checks', {}).values() if check),
        *(p.get('url') for p in (record.get('research') or {}).get('proposals', [])),
        *(item.get('url') for item in active_evidence(entry.get('verified_pin'))),
        (entry.get('reviewed_postal_address') or {}).get('source_url'),
    ) if isinstance(url, str)}


def source_route(urls, pattern):
    matches = [(match[1], url) for url in sorted(urls) if (match := re.fullmatch(pattern, url))]
    if len({identifier for identifier, _ in matches}) != 1:
        raise EvidenceHold('missing-or-conflicting-source-ids')
    # Prefer the committed canonical slug over a numeric alias when both exist.
    return next((item for item in matches if '-' in item[1]), matches[0])


def camra_url(origin, target, source_id):
    try:
        resolved = urljoin(origin, target) if target else ''
    except ValueError as error:
        raise EvidenceHold('invalid-camra-location') from error
    match = re.fullmatch(CAMRA, resolved)
    if not match or match[1] != source_id:
        raise EvidenceHold('camra-location-identity-mismatch')
    return resolved


def check_directions_freshness(headers, *, now=None):
    if hasattr(headers, 'get_all') and any(len(headers.get_all(name, ())) > 1 for name in ('Age', 'Date')):
        raise EvidenceHold('duplicate-directions-freshness-header')
    age, sent = headers.get('Age'), headers.get('Date')
    if age is None and sent is None:
        raise EvidenceHold('missing-directions-freshness-headers')
    if age is not None and not re.fullmatch(r'[0-9]{1,9}', age):
        raise EvidenceHold('invalid-directions-age-header')
    elapsed = 0
    if sent is not None:
        try:
            issued = parsedate_to_datetime(sent)
            if format_datetime(issued, usegmt=True) != sent:
                raise ValueError('noncanonical HTTP date')
        except (IndexError, OverflowError, TypeError, ValueError) as error:
            raise EvidenceHold('invalid-directions-date-header') from error
        observed = now or datetime.now(timezone.utc)
        elapsed = (observed - issued).total_seconds()
        if elapsed < 0:
            raise EvidenceHold('future-directions-date-header')
    if max(int(age or 0), elapsed) > MAX_DIRECTIONS_ADDRESS_AGE:
        raise StaleEvidence()


def pc_in(value):
    matches = {postcode(item) for item in re.findall(rf'\b{POSTCODE}\b', value, re.I)}
    return next(iter(matches)) if len(matches) == 1 else None


def same_address(owner, reference):
    street = re.split(r'[,\n]', owner, maxsplit=1)[0]
    if pc_in(street):
        street = re.split(rf'\b{POSTCODE}\b', street, maxsplit=1, flags=re.I)[0]
    street = words(street)
    return pc_in(owner) == pc_in(reference) and len(street.split()) >= 2 and f' {street} ' in f' {words(reference)} '


def exact_street(address, source, expected_postcode, extra_localities=()):
    if pc_in(address) != expected_postcode or pc_in(source['postcode']) != expected_postcode:
        return False
    street = words(source['address'])
    locality = words(source['locality'])
    before, _, after = re.split(rf'(\b{POSTCODE}\b)', address, maxsplit=1, flags=re.I)
    parts = [words(part) for part in before.split(',') if words(part)]
    localities = {locality, *(words(line) for line in extra_localities if isinstance(line, str))}
    return (len(street.split()) >= 2 and not words(after) and bool(parts)
            and (parts == [f'{street} {locality}'.strip()]
                 or parts[0] == street and set(parts[1:]) <= localities))


def camra_name(source):
    name, separator, suffix = source['name'].partition(',')
    if separator and words(suffix.split(' - ', 1)[0]) != words(source['locality']):
        return ''
    return norm(name)


class OperatorAddress(HTMLParser):
    """Collect page text and headings from the bound operator's pub page."""

    def __init__(self):
        super().__init__()
        self.hidden = None
        self.heading = None
        self.headings = []
        self.text = []

    def handle_starttag(self, tag, attrs):
        if self.hidden is None and tag in ('script', 'style', 'template', 'noscript'):
            self.hidden = tag
        elif self.hidden is None and tag in ('h1', 'h2', 'title'):
            self.heading = []

    def handle_endtag(self, tag):
        if tag == self.hidden:
            self.hidden = None
        elif tag in ('h1', 'h2', 'title') and self.heading is not None:
            self.headings.append(' '.join(self.heading))
            self.heading = None

    def handle_data(self, text):
        if self.hidden is None and text.strip():
            self.text.append(text.strip())
            if self.heading is not None:
                self.heading.append(text.strip())


def waveney_street(value):
    return words(value) == words(directions.STREET)


def operator_postcode(html):
    page = OperatorAddress()
    page.feed(html)
    page.close()
    if not any(re.search(r'\bwaveney\b', heading, re.I) for heading in page.headings):
        raise EvidenceHold('operator-named-premises-missing')
    pattern = (r'\b132\s*[-–—]\s*134\s+Bridge\s+(?:Road|Rd)\b'
               r'(?:(?:[\s,.]+)(?:Oulton Broad|Lowestoft|Suffolk|United Kingdom|UK|England))*'
               rf'[\s,.]+({POSTCODE})\b')
    codes = {postcode(code) for code in re.findall(pattern, ' '.join(page.text), re.I)}
    if len(codes) != 1:
        raise EvidenceHold('operator-address-missing-or-ambiguous')
    return codes.pop()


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


class CamraPage(HTMLParser):
    """Extract CAMRA's canonical identity and visible editorial text."""
    def __init__(self):
        super().__init__()
        self.canonicals = []
        self.text = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'link' and (attrs.get('rel') or '').lower() == 'canonical':
            self.canonicals.append(attrs.get('href', ''))
        if tag in ('script', 'style', 'template', 'noscript', 'figure', 'figcaption', 'nav', 'footer'):
            self.hidden.append(tag)
        if tag == 'h1' and not self.hidden:
            self.text.append('\n\x00')
        if tag in ('p', 'br', 'div', 'dt', 'dd', 'li', 'section', 'h1', 'h2'):
            self.text.append('\n')

    def handle_endtag(self, tag):
        if self.hidden and self.hidden[-1] == tag:
            self.hidden.pop()
        if tag in ('p', 'div', 'li', 'section', 'h1', 'h2'):
            self.text.append('\n')

    def handle_data(self, data):
        if not self.hidden:
            self.text.append(data + ' ')


DAY = r'(?:\d{1,2}/\d{1,2}/(?:\d{4}|\d{2})|\d{1,2}(?:\s*(?:st|nd|rd|th))? [A-Za-z]{3,9} \d{4})'
CLOSED = r'temporarily closed|permanently closed'
NOTICE_CLOSURE = re.compile(
    rf'(?:The (?:pub|venue) is|(?:Google Maps|CAMRA) (?:lists|reports) the premises as) ({CLOSED})'
    r'(?: \(since \d{4}-\d{2}-\d{2}\))?\. Check before travelling\.', re.I)


def source_date(value):
    clean = re.sub(r'(?<=\d)\s*(?:st|nd|rd|th)\b', '', value, flags=re.I)
    for fmt in ('%d/%m/%Y', '%d/%m/%y', '%d %B %Y', '%d %b %Y'):
        try:
            return datetime.strptime(clean, fmt).date()
        except ValueError:
            continue
    raise EvidenceHold('invalid-camra-event-date')


def camra_status(page, today):
    visible = ''.join(page.text)
    flat = ' '.join(visible.split())
    updates = {source_date(value) for value in re.findall(rf'\bLast updated\s+({DAY})\b', flat, re.I)}
    earliest = today - timedelta(days=60)
    if len(updates) != 1 or not earliest <= (updated := updates.pop()) <= today:
        raise EvidenceHold('camra-status-not-current')
    closure = {(status.lower(), source_date(start), source_date(end) if end else None)
               for status, start, end in re.findall(
                   rf'\bPlease note this Pub is ({CLOSED})(?: on| since)? ({DAY})\b'
                   rf'(?: and is expected to reopen on or before ({DAY})\b)?', flat, re.I)}
    badges = {status.lower() for status in re.findall(rf'\bThis Pub is ({CLOSED})\b', flat, re.I)}
    # The CAMRA branch's venue description precedes its attribution. Do not
    # infer status from nearby listings, photo captions, or hours.
    article = visible.split('\x00')
    parts = re.split(r'Information for this venue is provided by', article[1], flags=re.I) if len(article) == 2 else []
    editorial = parts[0] if len(parts) == 2 else ''
    prose = ' '.join(editorial.split())
    reopening = {source_date(value) for value in re.findall(
        rf'(?:^|[.!?]\s+|\n\s*)(?:(?:the |this )?pub (?:has )?)?reopened (?:on )?({DAY})\b',
        re.sub(r'[^\S\n]+', ' ', editorial), re.I)}
    for dated in re.finditer(rf'(?:^|[.!?]\s+)({DAY})\s*[-–—]\s*(?:The|This) Pub [^.?!]{{0,120}}\bhas now reopened\b',
                             prose, re.I):
        reopening.add(source_date(dated[1]))
    if closure or badges:
        if len(closure) != 1:
            raise EvidenceHold('camra-closure-date-unverified')
        status, since, expected = closure.pop()
        if (badges != {status} or not earliest <= since <= updated
                or (expected and (status != 'temporarily closed' or expected <= today))
                or any(value >= since for value in reopening)
                or re.search(r'\b(?:has now reopened|is now open again|is now trading)\b', prose, re.I)):
            raise EvidenceHold('camra-closure-stale-or-conflicting')
        return status, since
    if (len(reopening) == 1 and earliest <= (since := reopening.pop()) <= updated
            and not re.search(r'\b(?:has not reopened|(?:remains |is (?:still |currently )?)'
                              r'(?:(?:temporarily|permanently) )?closed|closed again|will close|'
                              r'(?:but|and) (?:has )?closed)\b', prose, re.I)):
        return 'reopened', since
    raise EvidenceHold('camra-reopening-date-unverified')


class Evidence:
    def __init__(self, opener=open_exact, *, google=None, postal_panels=None):
        self.opener = opener
        self.google = google
        self.postal_panels = postal_panels

    def fetch(self, url, *, headers=None, binary=False):
        return self._fetch(url, headers=headers, binary=binary)

    def _fetch_directions_address(self, url, *, headers=None):
        if (url not in (*directions.OPERATOR_URLS, FSA_API + directions.FSA_ID)
                and url.removesuffix('/') not in (directions.CAMRA, directions.CAMRA_CANONICAL)):
            raise EvidenceHold('untrusted-directions-address-url')
        return self._fetch(url, headers=headers, check_freshness=check_directions_freshness)

    def _fetch(self, url, *, headers=None, binary=False, check_freshness=None):
        if not (url in (TIGER[1], TIGER_BUILDING, *directions.OPERATOR_URLS) or re.fullmatch(CAMRA, url)
                or re.fullmatch(re.escape(FSA_API) + r'[1-9][0-9]{0,11}', url)
                or re.fullmatch(re.escape(POSTCODE_API) + POSTCODE.replace(r'\s*', '%20'), url)):
            raise EvidenceHold('untrusted-evidence-url')
        req = urllib.request.Request(url, headers={'User-Agent': 'BassBeerMap-venue-review',
                                     'Cache-Control': 'no-cache, max-age=0', **(headers or {})})
        try:
            with self.opener(req, timeout=20) as response:
                if hasattr(response, 'geturl') and response.geturl() != url:
                    raise EvidenceHold('unexpected-evidence-redirect')
                response_headers = getattr(response, 'headers', {})
                if check_freshness:
                    check_freshness(response_headers)
                else:
                    age = response_headers.get('Age', '0')
                    if not re.fullmatch(r'[0-9]{1,9}', age):
                        raise EvidenceHold('stale-evidence-response')
                    if int(age) > 300:
                        raise StaleEvidence()
                limit = 20_000_000 if binary else 4_000_000
                raw = response.read(limit + 1)
                if len(raw) > limit:
                    raise EvidenceHold('oversized-evidence-response')
                return raw if binary else raw.decode('utf-8')
        except urllib.error.HTTPError as error:
            with error:
                raise ProviderHTTP(error.code, error.headers.get('Location') if error.headers else None) from error
        except (OSError, HTTPException) as error:
            raise EvidenceHold('provider-unavailable') from error
        except UnicodeError as error:
            raise EvidenceHold('invalid-provider-response') from error

    def camra(self, url, source_id, *, fetch=None):
        fetch = fetch or self.fetch
        camra_url(url, url, source_id)
        try:
            return url, fetch(url)
        except ProviderHTTP as error:
            if error.status not in (301, 302, 307, 308) or not error.location:
                raise
            canonical = camra_url(url, error.location, source_id)
            if canonical == url:
                raise EvidenceHold('untrusted-camra-redirect') from None
        return canonical, fetch(canonical)

    def fsa(self, source_id, *, fetch=None):
        fetch = fetch or self.fetch
        try:
            response = fetch(FSA_API + source_id, headers={'x-api-version': '2', 'Accept': 'application/json'})
            source = load_strict(response)
        except EvidenceHold:
            raise
        except (ValueError, RecursionError) as error:
            raise EvidenceHold('invalid-fsa-response') from error
        if not isinstance(source, dict) or type(source.get('FHRSID')) is not int or str(source['FHRSID']) != source_id:
            raise EvidenceHold('fsa-identity-mismatch')
        if any(source.get(key) is not None and not isinstance(source[key], str) for key in
               ('BusinessName', 'PostCode', 'AddressLine1', 'AddressLine2', 'AddressLine3', 'AddressLine4')):
            raise EvidenceHold('invalid-fsa-address')
        return source

    def postcode_point(self, code):
        try:
            source = load_strict(self.fetch(POSTCODE_API + quote(code, safe=''), headers={'Accept': 'application/json'}))['result']
            point = {'lat': source['latitude'], 'lng': source['longitude']}
            if source.get('postcode') != code or not point_valid(point):
                raise EvidenceHold('postcode-fallback-unverified')
            return point
        except EvidenceHold:
            raise
        except (TypeError, KeyError, ValueError, RecursionError) as error:
            raise EvidenceHold('postcode-fallback-unverified') from error

    def premises(self, url, source_id, *, fetch=None):
        canonical, html = self.camra(url, source_id, fetch=fetch)
        page = CamraPage()
        try:
            page.feed(html)
            page.close()
            source = parse_camra(html)
            if not all(isinstance(source[key], str) for key in ('name', 'postcode', 'address', 'locality')):
                raise ValueError('invalid structured address')
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError) as error:
            raise EvidenceHold('invalid-camra-premises') from error
        for advertised in page.canonicals:
            camra_url(canonical, advertised, source_id)
        return canonical, source, page

    def tiger_number(self, street):
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError

        try:
            reader = PdfReader(io.BytesIO(self.fetch(TIGER_BUILDING, binary=True)))
            for page_number, page in enumerate(reader.pages[23:26], start=24):
                text = f' {words(page.extract_text())} '
                if ' tiger bar ' in text and f' {street} cornmarket ' in text:
                    return f'{TIGER_BUILDING}#page={page_number}'
        except PyPdfError as error:
            raise EvidenceHold('invalid-tiger-address-source') from error
        return ''

    def postal(self, case, row, address):
        accepted = []
        urls = sorted(url for url in case_urls(case, {}) if re.fullmatch(CAMRA, url) or re.fullmatch(FSA, url))
        if len(urls) > 6:
            raise EvidenceHold('too-many-postal-sources')
        for url in urls:
            try:
                if match := re.fullmatch(CAMRA, url):
                    canonical, source, _ = self.premises(url, match[1])
                    name = re.split(r',| - ', source['name'], maxsplit=1)[0]
                    current = f"{source['address']}, {source['locality']} {source['postcode']}"
                    if norm(name) == norm(row['pub_name']) and same_address(address, current):
                        accepted.append((canonical, current, ''))
                elif match := re.fullmatch(FSA, url):
                    source = self.fsa(match[1])
                    current = ', '.join(source.get(key) or '' for key in
                                        ('AddressLine1', 'AddressLine2', 'AddressLine3', 'AddressLine4', 'PostCode'))
                    if (norm(source.get('BusinessName') or '') == norm(row['pub_name'])
                            and same_address(address, current)):
                        accepted.append((url, current, ''))
            except ProviderHTTP as error:
                if error.status != 404:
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
            raise EvidenceHold('postal-address-unverified')
        return accepted[0]

    def maps_address(self, row, entry, *, address='', fsa_id=''):
        """Read the venue's official food-registration address and cross-check known directory sources."""
        urls = case_urls({}, entry)
        urls.update(source.get('url', '') for source in (entry.get('verification_attempt') or {}).get('sources', {}).values()
                    if isinstance(source, dict))
        ids = {match[1] for url in urls if (match := re.fullmatch(FSA, url))}
        if fsa_id:
            if not re.fullmatch(r'[1-9][0-9]{0,11}', fsa_id) or (ids and fsa_id not in ids):
                raise EvidenceHold('maps-address-conflicting-fsa-identity')
            ids.add(fsa_id)
        if len(ids) != 1:
            raise EvidenceHold('maps-address-needs-one-fsa-establishment')
        identifier = ids.pop()
        info = self.fsa(identifier)
        street = (info.get('AddressLine1') or '').strip()
        locality = tuple(value.strip() for key in ('AddressLine2', 'AddressLine3', 'AddressLine4')
                         if (value := info.get(key)) and value.strip())
        code = pc_in(info.get('PostCode') or '')
        expected_locality = {words(part) for part in row['place_name'].split(':') if words(part)}
        name = norm(row['pub_name'])
        if (norm(info.get('BusinessName') or '') != name or not code or not 5 <= len(street) <= 160
                or len(words(street).split()) < 2 or pc_in(street)
                or not expected_locality & {words(value) for value in locality}):
            raise EvidenceHold('maps-address-fsa-name-street-locality-mismatch')
        other = ''
        camra_ids = {match[1] for url in urls if (match := re.fullmatch(CAMRA, url))}
        if len(camra_ids) > 1:
            raise EvidenceHold('maps-address-conflicting-camra-identity')
        if camra_ids:
            camra_id, url = source_route(urls, CAMRA)
            other, record, _ = self.premises(url, camra_id)
            if (camra_name(record) != name or words(record['address']) != words(street)
                    or pc_in(record['postcode']) != code):
                raise EvidenceHold('maps-address-authoritative-sources-disagree')
        if address and not exact_street(address, {'address': street, 'locality': locality[0], 'postcode': code},
                                        code, locality):
            raise EvidenceHold('maps-address-reply-does-not-match-official-address')
        return {'street': street, 'postcode': code, 'address': ', '.join((street, *locality, code)),
                'source_url': f'https://ratings.food.gov.uk/business/{identifier}', 'corroborating_source_url': other}

    def directions_sources(self, row, cids):
        from venue_owner_maps import observe_postal_panels

        if not directions.same_listing(row):
            raise EvidenceHold('untrusted-directions-address-venue')
        fetch = self._fetch_directions_address
        operator = directions.OPERATOR
        try:
            html = fetch(operator)
        except StaleEvidence:
            operator = directions.OPERATOR_CONTACT
            try:
                html = fetch(operator)
            except StaleEvidence as error:
                raise EvidenceHold('operator-homepage-and-contact-stale-evidence-response') from error
        code = operator_postcode(html)
        sources = {'operator': {'url': operator, 'street': directions.STREET, 'postcode': code}}
        optional = (('fsa', self.directions_fsa), ('camra', self.directions_camra))
        for provider, lookup in optional:
            try:
                url, other_code = lookup(fetch)
            except EvidenceHold as error:
                unavailable = (isinstance(error, StaleEvidence) or str(error) == 'provider-unavailable'
                               or isinstance(error, ProviderHTTP) and error.status in (403, 404, 429, 500, 502, 503, 504))
                if not unavailable:
                    raise
                sources[provider] = {'status': 'unavailable'}
            else:
                if other_code != code:
                    raise EvidenceHold(f'operator-{provider}-postcode-disagreement: {code} / {other_code}')
                sources[provider] = {'url': url, 'street': directions.STREET, 'postcode': other_code}

        sources['google'] = {'status': 'unavailable'}
        for panel in (self.postal_panels or observe_postal_panels)(row, cids):
            address = panel['address']
            google_code = pc_in(address)
            if not google_code:
                continue
            before = re.split(rf'\b{POSTCODE}\b', address, maxsplit=1, flags=re.I)[0]
            street = words(before.split(',')[0]).removesuffix(' lowestoft').removesuffix(' oulton broad')
            if street != words(directions.STREET):
                raise EvidenceHold(f'operator-google-named-panel-street-disagreement (Google postcode {google_code})')
            if google_code != code:
                raise EvidenceHold(f'operator-google-named-panel-postcode-disagreement: {code} / {google_code}')
            if sources['google']['status'] == 'unavailable':
                sources['google'] = dict(panel, status='agrees', street=directions.STREET, postcode=google_code)
        if code != directions.POSTCODE:
            raise EvidenceHold('operator-postcode-differs-from-confirmed-premises-reference')
        if all(sources[provider].get('status') == 'unavailable' for provider in ('fsa', 'camra', 'google')):
            raise EvidenceHold('directions-needs-independent-address-corroboration')
        return sources

    def directions_fsa(self, fetch):
        source = self.fsa(directions.FSA_ID, fetch=fetch)
        locality = {words(source.get(f'AddressLine{line}') or '') for line in range(2, 5)}
        code = pc_in(source.get('PostCode') or '')
        if (norm(source.get('BusinessName') or '') != norm(directions.NAME) or not code
                or not waveney_street(source.get('AddressLine1') or '') or not locality & {'lowestoft', 'oulton broad'}):
            raise EvidenceHold('fsa-named-premises-address-mismatch')
        return directions.FSA, code

    def directions_camra(self, fetch):
        url, source, _ = self.premises(directions.CAMRA, directions.CAMRA_ID, fetch=fetch)
        code = pc_in(source['postcode'])
        name = re.split(r',| - ', source['name'], maxsplit=1)[0]
        if (norm(name) != norm(directions.NAME) or not code or not waveney_street(source['address'])
                or words(source['locality']) not in {'lowestoft', 'oulton broad'}):
            raise EvidenceHold('camra-named-premises-address-mismatch')
        return url, code

    def google_pin(self, row, entry, scope, public_link, registry):
        from venue_owner_maps import MapsHold, listing_cid, observe

        try:
            observed = (self.google or observe)(row, scope, public_link, entry.get('google_listing') or {})
        except MapsHold as error:
            raise EvidenceHold(str(error)) from error
        for identifier, other in registry['venues'].items():
            if identifier == row['venue_id']:
                continue
            listing = other.get('google_listing') or {}
            if (listing_cid(listing.get('maps_url')) == observed.cid
                    or (observed.place_id and observed.place_id in (listing.get('place_id'), listing.get('observed_place_id')))):
                raise EvidenceHold('google-business-already-belongs-to-another-venue')
        return observed

    def maps_place(self, row, entry, address, public_link, registry, cid=None):
        from venue_owner_maps import listing_cid

        source = entry.get('google_listing') or {}
        saved = listing_cid(public_link.get('maps_url'))
        # A prior published naming decision supplies an alias only for that CID.
        alias = source.get('matched_name') if saved and cid == saved else ''
        observed = self.google_pin(dict(row, pub_name=alias or row['pub_name']), entry,
                                  {'address': address['address'], 'postcode': address['postcode'], 'google_cid': cid},
                                  public_link, registry)
        if cid and observed.cid != cid:
            raise EvidenceHold('maps-observed-cid-differs-from-approved-cid')
        return observed

    def pin(self, case, row, entry, scope):
        urls = case_urls(case, entry)
        camra_id, url = source_route(urls, CAMRA)
        fsa_id, fsa_url = source_route(urls, FSA)
        canonical, source, _ = self.premises(url, camra_id)
        record = self.fsa(fsa_id)
        code, address = scope['postcode'], scope['address']
        lines = [record.get(key) for key in ('AddressLine1', 'AddressLine2', 'AddressLine3', 'AddressLine4')]
        geo = record.get('geocode')
        try:
            fsa_point = {'lat': float(geo['latitude']), 'lng': float(geo['longitude'])}
            if any(isinstance(geo[key], bool) for key in ('latitude', 'longitude')):
                raise ValueError('invalid FSA coordinate')
        except (TypeError, ValueError, KeyError) as error:
            raise EvidenceHold('fsa-premises-coordinate-missing') from error
        point = {key: source[key] for key in ('lat', 'lng')}
        name = record.get('BusinessName')
        if (not isinstance(name, str) or norm(name) != norm(row['pub_name'])
                or camra_name(source) != norm(row['pub_name']) or not exact_street(address, source, code, lines)
                or not isinstance(record.get('PostCode'), str) or pc_in(record['PostCode']) != code
                or not any(isinstance(line, str) and words(line) == words(source['address']) for line in lines)):
            raise EvidenceHold('premises-name-or-address-mismatch')
        if (point != scope['point'] or not point_valid(fsa_point) or distance_metres(point, fsa_point) > 25):
            raise EvidenceHold('premises-point-not-corroborated')
        for proposal in (case.get('record', {}).get('research') or {}).get('proposals', []):
            match = re.fullmatch(CAMRA, proposal.get('url') or '')
            if (match and match[1] == camra_id
                    and (not point_valid(proposal) or distance_metres(point, proposal) > 25
                         or words(proposal.get('address') or '') != words(source['address'])
                         or pc_in(proposal.get('postcode') or '') != code)):
                raise EvidenceHold('current-case-premises-snapshot-changed')
        return dict(point=point, camra=source, camra_url=canonical, camra_id=camra_id,
                    fsa_point=fsa_point, fsa_name=name, fsa_url=fsa_url, fsa_id=fsa_id)

    def trading(self, old, row, entry, scope, today):
        old_closure = NOTICE_CLOSURE.fullmatch(old['text'])
        action = scope['action']
        if action in ('trading-withdraw', 'trading-keep') and not old_closure:
            raise EvidenceHold('notice-is-not-a-simple-closure')
        urls = case_urls({}, entry) | {old['source_url']}
        source_id, url = source_route(urls, CAMRA)
        canonical, source, page = self.premises(url, source_id)
        code = row['postcode']
        addresses = {item['reference_address'] for item in active_evidence(entry.get('verified_pin'))
                     if item.get('reference_address') and (pc_in(item['reference_address'])
                         or item.get('reference_postcode')) == code}
        reviewed = entry.get('reviewed_postal_address') or {}
        if reviewed.get('postcode') == code and reviewed.get('street'):
            addresses.add(reviewed['street'])
        if (camra_name(source) != norm(row['pub_name']) or not addresses
                or not all(exact_street(address if pc_in(address) else f'{address}, {code}', source, code)
                           for address in addresses)):
            raise EvidenceHold('trading-premises-name-or-address-mismatch')
        status, since = camra_status(page, today)
        if action == 'trading-withdraw':
            if status != 'reopened' or since <= date.fromisoformat(old['published_at']):
                raise EvidenceHold('reopening-does-not-postdate-notice')
            return canonical, '', since.isoformat()
        expected = scope['status'] if action == 'trading-amend' else old_closure[1].lower()
        if status != expected:
            raise EvidenceHold('trading-status-disagrees-with-reply')
        return canonical, f'CAMRA reports the premises as {status} (since {since}). Check before travelling.', since.isoformat()
