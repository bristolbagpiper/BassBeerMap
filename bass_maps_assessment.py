"""Compare an identity-bound Google panel with the published visitor details."""

from datetime import datetime, timezone
import re

from bass_maps_case_evidence import plain
from directory_release import distance_metres, point_valid
from venue_owner_intent import POSTCODE, google_cid, postcode, words
from venue_owner_maps import PLACE_ID, MapsHold, cid_url, listing_cid


OUTWARD = re.compile(r'\b[A-Z]{1,2}\d[A-Z\d]?(?=\s*(?:,\s*(?:UK|United Kingdom))?$)', re.I)
PIN_REVIEW_METRES = 10
STREET_TYPE = re.compile(r'\b(?:alley|avenue|bank|brae|broadway|close|court|crescent|drive|gate|green|grove|'
                         r'heol|hill|lane|mews|parade|passage|place|quay|road|row|square|street|stryd|terrace|'
                         r'track|walk|way|wharf|wynd|yard)\b')


def address_street(value, title=''):
    first, *rest = [item.strip() for item in value.strip(' ,').split(',')]
    if rest and words(first) == words(title):
        first = rest.pop(0)
    if rest and re.fullmatch(r'\d+[A-Za-z]?(?:\s*[-–]\s*\d+[A-Za-z]?)?', first):
        first = f'{first} {rest[0]}'
    key = words(first)
    if len(key.split()) < 2 or key == words(title):
        return ''
    return first if re.match(r'^\d', key) or STREET_TYPE.search(key) else ''


def panel_details(place):
    title, address = plain(place.title, 160), plain(place.address, 300)
    codes = list(re.finditer(rf'\b{POSTCODE}\b', address, re.I))
    code = codes[0] if len(codes) == 1 else OUTWARD.search(address) if not codes else None
    if (not google_cid(place.cid) or place.link != cid_url(place.cid) or not title
            or title != place.title or address != place.address or code is None
            or words(address[code.end():]) or not point_valid(place.point)
            or (place.place_id and not re.fullmatch(PLACE_ID, place.place_id))):
        raise MapsHold('google-primary-ambiguous-invalid-panel-details')
    return {'cid': place.cid, 'name': title, 'address': address, 'postcode': postcode(code[0]) if codes else None,
            'outward_postcode': None if codes else code[0].upper(), 'place_id': place.place_id,
            'link': place.link, 'marker': place.point, 'street': address_street(address[:code.start()], title)}


def require_full_panel(panel):
    if not panel['postcode']:
        raise MapsHold('google-primary-ambiguous-outward-postcode-only')


def checked_panel(evidence, row, location, entry, registry, cid=None, *, full=False):
    place = evidence.maps_primary(row, location, entry, registry, cid)
    details = panel_details(place)
    if cid is not None and details['cid'] != cid:
        raise MapsHold('google-primary-ambiguous-requested-cid-changed')
    if not details['postcode']:
        directions = location.get('directions_address') or {}
        saved = listing_cid((location.get('google_listing') or {}).get('maps_url'))
        if (saved != place.cid or details['outward_postcode'] != published_postcode(row, location).split()[0].upper()
                or words(details['street']) != words(directions.get('street') or '')
                or not re.match(r'^\d', details['street'])
                or location.get('precision') != 'venue' or location.get('premises_precision') != 'building'
                or not point_valid(location) or distance_metres(location, place.point) > 25):
            raise MapsHold('google-primary-ambiguous-outward-panel-binding-unconfirmed')
        if full:
            require_full_panel(details)
    return place, details


def visitor_approval(place):
    panel = panel_details(place)
    require_full_panel(panel)
    return dict(google_link={'maps_url': place.link}, google_title=place.title, google_address=place.address,
                google_postcode=panel['postcode'], google_place_id=place.place_id,
                google_point=place.point)


def address_from_panel(panel):
    return {key: panel[key] for key in ('street', 'postcode', 'address', 'cid', 'link')}


def same_street(left, right):
    a, b = words(left), words(right)
    if a == b:
        return True
    # Added house numbers and trailing locality text alone do not change a route.
    number = r'^([0-9]+[a-z]?(?: [0-9]+[a-z]?)?) '
    na, nb = re.match(number, a), re.match(number, b)
    if na and nb and na[1] != nb[1]:
        return False
    a, b = re.sub(number, '', a), re.sub(number, '', b)
    return bool(a and b and (a == b or a.startswith(b + ' ') or b.startswith(a + ' ')))


def published_postcode(row, location):
    return (location.get('directions_address') or {}).get('postcode') or row['postcode']


def different_directions(row, location, panel):
    current = (location.get('directions_address') or {}).get('street')
    return (published_postcode(row, location).replace(' ', '').upper() != panel['postcode'].replace(' ', '').upper()
            or bool(current and panel['street'] and not same_street(current, panel['street'])))


def published_details(row, location):
    listing = location.get('google_listing') or {}
    directions = location.get('directions_address') or {}
    return {'name': plain(row['pub_name'], 160), 'directory_postcode': plain(row['postcode'], 16),
            'postcode': plain(published_postcode(row, location), 16), 'street': plain(directions.get('street'), 300),
            'link': listing.get('maps_url'), 'place_id': listing.get('place_id'),
            'marker': {axis: location[axis] for axis in ('lat', 'lng')}}


def observation_time():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')
