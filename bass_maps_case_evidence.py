"""Render the verified release, retained Maps URLs and recorded review evidence."""

import re
import unicodedata
from urllib.parse import unquote_plus, urlencode, urlsplit

from bass_maps_cases import IDENTITY, NUMBER, PERMANENT, PIN, REPO, TEMPORARY, TRADING, google_result
from directory_release import active_evidence
from hermes_google_browser import _point_from_url


RELEASE_LINK = 'https://bassbeermap.com/directory-release.json'
SOURCE_PATHS = {
    'camra.org.uk': ('CAMRA', r'/pubs/[a-z0-9-]+/?'),
    'www.camra.org.uk': ('CAMRA', r'/pubs/[a-z0-9-]+/?'),
    'ratings.food.gov.uk': ('Food Standards Agency', r'/business/\d+(?:/[a-zA-Z0-9-]+)?/?'),
    'api.ratings.food.gov.uk': ('Food Standards Agency', r'/establishments/\d+/?'),
    'www.openstreetmap.org': ('OpenStreetMap', r'/(?:node|way|relation)/\d+/?'),
    'openstreetmap.org': ('OpenStreetMap', r'/(?:node|way|relation)/\d+/?'),
    'historicengland.org.uk': ('Historic England', r'/listing/the-list/list-entry/\d+/?'),
    'find-and-update.company-information.service.gov.uk': ('Companies House', r'/company/[A-Z0-9]{8}/?'),
    'www.craftunionpubs.com': ('Pub operator', r'/[a-z0-9-]+/?'),
    'www.wigan.gov.uk': ('Wigan Council', r'/Docs/PDF/Council/Disclosure-Logs/\d{4}/\d+\.pdf'),
    'www.theredlionhollington.co.uk': ('Pub menu', r'/[a-z0-9-]+\.pdf'),
    'www.belpertowncouncil.gov.uk': ('Belper Town Council', r'/wp-content/uploads/sites/\d+/\d{4}/\d\d/[A-Za-z0-9-]+\.pdf'),
}
MAP_HOSTS = ('google.com', 'www.google.com', 'maps.google.com')
MARKDOWN = re.compile(r'[!#&()*+.\-:<=>@\[\]\\_`{|}~]')


def plain(value, limit=320):
    if not isinstance(value, str):
        return ''
    value = ' '.join(''.join(char for char in value if not unicodedata.category(char).startswith('C')).split())
    return value if len(value) <= limit else value[:limit - 1] + '…'


def literal(value, limit=320):
    # Entities keep input inert in GitHub Markdown, including mentions,
    # issue references, GFM autolinks and hidden comments.
    return MARKDOWN.sub(lambda match: f'&#{ord(match[0])};', plain(value, limit))


def link(label, url):
    return f'[{label}](<{url.replace("&", "&amp;")}>)'


def source(value):
    if not isinstance(value, str) or len(value) > 640 or not value.isascii() or re.search(r'[\s<>\\]', value):
        return None
    if google_result(value) not in ('search', 'unavailable'):
        return 'Maps view', google_result(value)
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme != 'https':
        return None
    if parsed.netloc in MAP_HOSTS:
        if parsed.path == '/maps' and re.fullmatch(r'cid=\d{1,20}', parsed.query):
            return 'Google Maps listing', f'https://{parsed.netloc}/maps?{parsed.query}'
        if parsed.path == '/maps/@' and re.fullmatch(
                r'api=1&map_action=pano&pano=[A-Za-z0-9_-]{16,40}&heading=\d{1,3}&pitch=-?\d{1,2}&fov=\d{1,3}',
                parsed.query):
            return 'Street View', f'https://{parsed.netloc}/maps/@?{parsed.query}'
        if ((parsed.path in ('/maps', '/') and re.fullmatch(rf'q={NUMBER}(?:,|%2C){NUMBER}(?:&z=\d\d&t=k)?',
                                                            parsed.query))
                or (parsed.path == '/maps/search/' and re.fullmatch(rf'api=1&query={NUMBER}%2C{NUMBER}', parsed.query))):
            return 'Maps point view', f'https://{parsed.netloc}{parsed.path}?{parsed.query}'
    description, path = SOURCE_PATHS.get(parsed.netloc, ('', r'(?!)'))
    if re.fullmatch(path, parsed.path):
        return description, f'https://{parsed.netloc}{parsed.path}'
    return None


def references(entry, row):
    pin = entry.get('verified_pin') or {}
    verification = entry.get('verification_attempt') or {}
    independent = entry.get('independent_location_check') or {}
    reference = independent.get('reference') or {}
    candidates = active_evidence(pin)
    if verification.get('status') == 'confirmed':
        candidates.append(verification.get('evidence') or {})
    if reference.get('status') in ('nearby', 'coordinate_agreement') and independent.get('listing') == {
            'pub_name': row['pub_name'], 'postcode': row['postcode']}:
        candidates.append(dict(url=reference.get('url'), reference_name=reference.get('name'),
                               reference_address=reference.get('address'), reference_postcode=reference.get('postcode'),
                               checked_at=independent.get('checked_at')))
    selected = {}
    for item in sorted(candidates, key=lambda item: plain(item.get('checked_at')), reverse=True):
        origin = source(item.get('url'))
        if origin and origin[0] in ('CAMRA', 'Food Standards Agency', 'OpenStreetMap'):
            values = tuple(plain(item.get(key), 160) for key in
                           ('reference_name', 'reference_address', 'reference_postcode'))
            if any(values):
                selected.setdefault(origin[0], (origin, *values, item.get('checked_at')))
    return [selected[name] for name in ('CAMRA', 'Food Standards Agency', 'OpenStreetMap') if name in selected]


def linked_sources(values, limit=4):
    links = dict.fromkeys(safe for url in values if (safe := source(url)))
    return ' · '.join(link(*safe) for safe in list(links)[:limit])


def prior_review(entry, location, checked_registry):
    point = dict(lat=location.get('lat'), lng=location.get('lng'))
    pin = entry.get('verified_pin') or {}
    notes = []
    approvals = [item for item in entry.get('location_approvals', []) if item.get('approved_coordinate') == point]
    if approvals:
        latest = max(approvals, key=lambda item: plain(item.get('checked_at')))
        notes.append(f'- {literal(latest.get("checked_at"))} · Location approval for the published point. '
                     f'{literal(latest.get("conclusion"), 450)} '
                     + linked_sources([latest.get('source_url'), latest.get('review_map_url'),
                                       *latest.get('supporting_address_urls', [])]))
    reviews = entry.get('identity_reviews') or []
    if reviews:
        latest = max(reviews, key=lambda item: (plain(item.get('checked_at')), bool(item.get('use_reference_for_directions'))))
        notes.append(f'- {literal(latest.get("checked_at"))} · Recorded address review. '
                     f'Reference postcode {literal(latest.get("reference_postcode"))}. '
                     + linked_sources([latest.get('source_url')]))
    for field, decision, summary in (
            ('google_identity_review', 'verified_directory_identity', 'Recorded identity decision for an earlier Maps comparison'),
            ('google_marker_review', 'keep_saved_pin', 'Recorded decision to keep the published pin for an earlier Maps comparison')):
        record = entry.get(field) or {}
        if record.get('decision') == decision:
            notes.append(f'- {literal(record.get("reviewed_at"))} · {summary}. '
                         + linked_sources(record.get('source_urls', [])))
    premises = pin.get('premises_review') or {}
    if (premises.get('point') == point and premises.get('venue_key') == entry.get('current_key')
            and premises.get('precision') in ('site', 'building')):
        checks = premises.get('external_premises_checks') or {}
        # Prefer the named/numbered address and geometry over generic data
        # download links. Keep the registry's recorded limits in its own words.
        urls = [premises.get('building_url'), *checks.get('numbered_address', []),
                *premises.get('identity_sources', []), *premises.get('sources', [])]
        notes.append(f'- {literal(premises.get("checked_at"))} · Published pin has '
                     f'{literal(premises["precision"])}-level premises review. {literal(premises.get("basis"))} '
                     + linked_sources(urls))
    if not notes:
        return ''
    return '### Previous review\n\n' + '\n'.join(note.rstrip() for note in notes) + f'\n\n{checked_registry}'


def coordinate(point):
    return ', '.join(str(point[field]) for field in ('lat', 'lng'))


def appraised_observation(flag, url):
    if url == 'search':
        return ('Only a Maps search URL was retained. The audit did not establish a unique named business, '
                'a Google street address or postcode, or a point for that business.')
    if url == 'unavailable':
        return 'The retained evidence supplies no safe Maps candidate link or verifiable Google address to show here.'
    name = unquote_plus(urlsplit(url).path.split('/')[3])
    google = (f'{link("Observed Maps candidate", url)} · URL label “{literal(name, 160)}”. '
              'This label comes from the URL. The audit retained no separate panel address or postcode.')
    if flag & PIN and (point := _point_from_url(url)):
        google += f' Candidate marker {coordinate(point)}.'
    if flag & TRADING:
        state = ('temporarily closed' if flag & TEMPORARY else 'permanently closed' if flag & PERMANENT else 'possible closure')
        google += f' The audit recorded “{state}” from Maps. Trading and Bass availability require separate evidence.'
    return google


def describe(case, row, location, entry, notice, payload, head, question):
    _, _, _, codes, observations = case
    name, published = plain(row['pub_name'], 80), plain(row['postcode'], 20)
    compared = references(entry, row)
    postcode_difference = next(((source_name, postcode) for (source_name, _), _, _, postcode, _ in compared
                                if source_name in ('CAMRA', 'Food Standards Agency') and postcode
                                and postcode.replace(' ', '').casefold() != published.replace(' ', '').casefold()), None)
    named = next((unquote_plus(urlsplit(url).path.split('/')[3]) for flag, _, url in observations
                  if flag & IDENTITY and url.startswith('https://')), '')
    if codes & TRADING:
        summary = 'Maps flagged a possible closure'
    elif named and plain(named).casefold() != name.casefold():
        summary = f'Maps URL label “{plain(named, 100)}”'
    elif codes & PIN:
        summary = 'Maps marker comparison is over 50 m from the published pin'
    elif postcode_difference:
        source_name, postcode = postcode_difference
        summary = f'directory postcode {published}, {source_name} reference {postcode}'
    elif codes & IDENTITY:
        summary = 'Maps candidate identity was not established'
    elif any(url.startswith('https://') for _, _, url in observations):
        summary = 'Maps candidate did not establish a unique business'
    elif any(url == 'search' for _, _, url in observations):
        summary = 'Maps search did not establish a unique business'
    else:
        summary = 'Maps evidence did not establish a unique business'

    opening = f'{name} — {summary}'
    body = [f'**{literal(opening, 220)}**']
    registry = link('Registry at the checked GitHub commit', f'https://github.com/{REPO}/blob/{head}/venue-registry.json')
    street = location.get('directions_address') or {}
    published_name = ', '.join(literal(row[key]) for key in ('pub_name', 'place_name', 'postcode'))
    address = (f'Directions address {literal(street.get("street"))}, {literal(street.get("postcode"))}.'
               if street.get('street') and street.get('postcode')
               else 'The release gives the locality and postcode without a street address.')
    body.append(f'**Published now.** {published_name}. {address} '
                f'Pin {coordinate(location)}. {link("Live directory release", RELEASE_LINK)}')
    if notice.get('review_by'):
        body.append(f'**Published trading notice.** Review date {literal(notice.get("review_by"))}.')

    observed = [f'- {literal(day)} UTC · {appraised_observation(flag, url)}' for flag, day, url in observations]
    if any(url == 'search' for _, _, url in observations):
        search = 'https://www.google.com/maps/search/?' + urlencode({
            'api': '1', 'query': ', '.join(row[key] for key in ('pub_name', 'place_name', 'postcode'))})
        observed.append(f'- {link("Search Maps using the published listing", search)}')
    body.append('### Google Maps audit\n\n' + '\n'.join(observed))

    accepted = (location.get('google_listing') or {}).get('maps_url')
    if accepted and (accepted_source := source(accepted)):
        listing = entry.get('google_listing') or {}
        label = f' as “{literal(listing["matched_name"])}”' if accepted == listing.get('maps_url') and listing.get('matched_name') else ''
        body.append(f'**Accepted Maps link in the release.** {link(*accepted_source)}{label}.')
    else:
        body.append('**Accepted Maps link in the release.** None published.')

    if compared:
        items = []
        for origin, ref_name, ref_address, ref_postcode, day in compared:
            value = ', '.join(literal(field) for field in (ref_name, ref_address, ref_postcode) if field)
            items.append(f'- {link(*origin)} · {value}' + (f' · recorded {literal(day)}' if day else ''))
        body.append('### Reference evidence\n\n' + '\n'.join(items))
    if previous := prior_review(entry, location, registry):
        body.append(previous)
    else:
        body.append(registry)
    body.append(f'**Owner decision requested.** {question} Please reply here with the evidence.' if question
                else '**No owner action requested.**')
    body.append(f'<!-- bass-maps-audit-browser:{payload["browser"]} release:{payload["release"]} -->')
    return opening[:220], '\n\n'.join(body)
