"""Compare an identity-bound Google panel with the published visitor details."""

from datetime import datetime, timezone
import re

from bass_maps_case_evidence import plain
from directory_release import distance_metres, point_valid
from venue_owner_intent import POSTCODE, google_cid, postcode, words
from venue_owner_maps import PLACE_ID, MapsHold, cid_url, listing_cid


OUTWARD = re.compile(r'\b[A-Z]{1,2}\d[A-Z\d]?(?=\s*(?:,\s*(?:UK|United Kingdom))?$)', re.I)
FULL_POSTCODE = re.compile(rf'\b{POSTCODE}\b', re.I)
PIN_REVIEW_METRES = 10
STREET_TYPES = ('alley|avenue|bank|brae|broadway|close|court|crescent|drive|gate|green|grove|'
                'heol|hill|lane|mews|parade|passage|place|quay|road|row|square|street|stryd|terrace|'
                'track|walk|way|wharf|wynd|yard')
STREET_TYPE = re.compile(rf'\b(?:{STREET_TYPES})\b')
STREET_ABBREVIATIONS = dict(ave='avenue', cl='close', ct='court', cres='crescent', dr='drive',
                            ln='lane', pl='place', rd='road', sq='square', st='street', ter='terrace')
DIRECTIONS = {form: short for short, full in (
    ('n', 'north'), ('e', 'east'), ('s', 'south'), ('w', 'west'),
    ('ne', 'north east'), ('nw', 'north west'), ('se', 'south east'), ('sw', 'south west'))
              for form in (short, full, full.replace(' ', ''))}
STREET_END = re.compile(
    rf'(?P<name>.+?) (?P<kind>{STREET_TYPES}|{"|".join(STREET_ABBREVIATIONS)})'
    rf'(?: (?P<direction>{"|".join(DIRECTIONS)}))?$')
HOUSE = re.compile(r'^(\d+[a-z]?(?: - \d+[a-z]?)?) (.+)$')
UNIT = re.compile(r'\b(?:flat|apartment|apt|suite|unit|floor|room|building|block|shop)\b')


def street_text(value):
    # Ignore punctuation between words but preserve separators in house and unit numbers.
    text = re.sub(r'(?<=\d)\s*([./#:-])\s*(?=\d)', r'\1', value.casefold().replace('\u2013', '-'))
    return ' '.join(re.findall(r'[^\W_]+|(?<=\d)[./#:-](?=\d)', text))


def street_parts(value):
    text = street_text(value)
    number = HOUSE.fullmatch(text)
    street = number[2] if number else text
    suffix = STREET_END.fullmatch(street)
    if not suffix or not suffix['name'][0].isalpha() or UNIT.search(text) or re.search(r'[,/#]', value):
        return None
    kind = suffix['kind']
    return (number[1] if number else '',
            suffix['name'], STREET_ABBREVIATIONS.get(kind, kind), DIRECTIONS.get(suffix['direction']))


def locality_name(text):
    return (bool(text) and text not in DIRECTIONS and not UNIT.search(text)
            and all(word.isalpha() for word in text.split()) and not street_parts(text))


def street_line(value, locality):
    first, *rest = value.strip(' ,').split(',')
    if rest and street_parts(first) and all(locality_name(street_text(part)) for part in rest):
        return first
    text = street_text(value)
    if locality and locality.split()[0] not in DIRECTIONS and text.endswith(' ' + locality):
        prefix = text[:-(len(locality) + 1)]
        if street_parts(prefix):
            return prefix
    return value


def address_title_prefix(value, title):
    prefix, name = words(value), words(title)
    return (bool(name and prefix) and not prefix[0].isdigit() and not street_parts(value)
            and prefix.removeprefix('the ') == name.removeprefix('the '))


def address_street(value, title=''):
    first, *rest = [item.strip() for item in value.strip(' ,').split(',')]
    if rest and address_title_prefix(first, title):
        first = rest.pop(0)
    if rest and re.fullmatch(r'\d+[A-Za-z]?(?:\s*[-–]\s*\d+[A-Za-z]?)?', first):
        first = f'{first} {rest[0]}'
    key = words(first)
    if len(key.split()) < 2 or (key == words(title) and not street_parts(first)):
        return ''
    return first if re.match(r'^\d', key) or STREET_TYPE.search(key) or street_parts(first) else ''


def split_panel_street(value):
    """Recover a comma-delimited direction between a street and a locality."""
    street, *rest = [part.strip() for part in value.strip(' ,').split(',')]
    parts = street_parts(street)
    if (parts and parts[-1] is None and len(rest) >= 2
            and street_text(rest[0]) in DIRECTIONS
            and re.fullmatch(r'[^\W\d_]+\.?', rest[0])
            and all(locality_name(street_text(part)) for part in rest[1:])):
        return f'{street} {rest[0]}'
    return ''


def panel_details(place, *, allow_country_suffix=False):
    title, address = plain(place.title, 160), plain(place.address, 300)
    codes = list(FULL_POSTCODE.finditer(address))
    code = codes[0] if len(codes) == 1 else OUTWARD.search(address) if not codes else None
    tail = address[code.end():] if code else ''
    prefix = address[:code.start()] if code else ''
    street = address_street(prefix, title)
    split_street = (split_panel_street(prefix) if codes and street
                    and street == prefix.partition(',')[0].strip() else '')
    if (not google_cid(place.cid) or place.link != cid_url(place.cid) or not title
            or title != place.title or address != place.address or code is None
            or (words(tail) and not ((allow_country_suffix or split_street) and codes and tail == ', United Kingdom'))
            or not point_valid(place.point)
            or (place.place_id and not re.fullmatch(PLACE_ID, place.place_id))):
        raise MapsHold('google-primary-ambiguous-invalid-panel-details')
    return {'cid': place.cid, 'name': title, 'address': address, 'postcode': postcode(code[0]) if codes else None,
            'outward_postcode': None if codes else code[0].upper(), 'place_id': place.place_id,
            'link': place.link, 'marker': place.point,
            'street': split_street or street}


def require_full_panel(panel):
    if not panel['postcode']:
        raise MapsHold('google-primary-ambiguous-outward-postcode-only')


def checked_panel(evidence, row, location, entry, registry, cid=None, *, full=False, allow_country_suffix=False):
    place = evidence.maps_primary(row, location, entry, registry, cid)
    details = panel_details(place, allow_country_suffix=allow_country_suffix)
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


def visitor_approval(place, *, allow_country_suffix=False):
    panel = panel_details(place, allow_country_suffix=allow_country_suffix)
    require_full_panel(panel)
    return dict(google_link={'maps_url': place.link}, google_title=place.title, google_address=place.address,
                google_postcode=panel['postcode'], google_place_id=place.place_id,
                google_point=place.point)


def address_from_panel(panel):
    return {key: panel[key] for key in ('street', 'postcode', 'address', 'cid', 'link')}


def same_street(left, right, *, locality=''):
    if street_text(left) == street_text(right):
        return True
    locality = street_text(locality)
    locality = locality if locality_name(locality) else ''
    a, b = (street_parts(street_line(value, locality)) for value in (left, right))
    return a is not None and a == b


def published_postcode(row, location):
    return (location.get('directions_address') or {}).get('postcode') or row['postcode']


def street_with_known_locality(value, localities):
    if parts := street_parts(value):
        return parts
    street, comma, tail = value.partition(',')
    if comma:
        if ',' not in tail and street_text(tail) in localities:
            return street_parts(street)
        return None
    for town in localities:
        if parts := street_parts(street_line(value, town)):
            return parts
    return None


def different_directions(row, location, panel):
    current = (location.get('directions_address') or {}).get('street')
    effective = postcode(published_postcode(row, location))
    if effective != postcode(panel['postcode']):
        return True
    if not current:
        return False
    embedded = list(FULL_POSTCODE.finditer(current))
    if not embedded:
        return bool(panel['street'] and not same_street(current, panel['street'], locality=row.get('place_name', '')))
    if any(postcode(code[0]) != effective for code in embedded):
        return True
    if not panel['street']:
        return False
    return not repeated_postcode_agrees(row, current, panel)


def repeated_postcode_agrees(row, current, panel):
    embedded = list(FULL_POSTCODE.finditer(current))
    if len(embedded) != 1:
        return False
    code = embedded[0]
    effective = postcode(panel['postcode'])
    if postcode(code[0]) != effective or current[code.end():].strip():
        return False
    # An address stored in the street field may repeat the published postcode.
    # Compare both street segments before their postcodes. The parsed panel
    # street alone cannot rule out a separate unit, direction or locality.
    prefix = current[:code.start()].strip().removesuffix(',').rstrip()
    checked = street_parts(panel['street'])
    address = panel.get('address', '')
    observed = FULL_POSTCODE.search(address)
    if checked is None or not observed or postcode(observed[0]) != effective:
        return False
    towns = {street_text(part) for part in row.get('place_name', '').split(':')}
    towns = sorted((town for town in towns if locality_name(town) and town.split()[0] not in DIRECTIONS),
                   key=lambda town: (-len(town), town))
    panel_prefix = address[:observed.start()].strip().removesuffix(',').rstrip()
    return street_with_known_locality(prefix, towns) == checked == street_with_known_locality(panel_prefix, towns)


def published_details(row, location):
    listing = location.get('google_listing') or {}
    directions = location.get('directions_address') or {}
    return {'name': plain(row['pub_name'], 160), 'directory_postcode': plain(row['postcode'], 16),
            'postcode': plain(published_postcode(row, location), 16), 'street': plain(directions.get('street'), 300),
            'link': listing.get('maps_url'), 'place_id': listing.get('place_id'),
            'marker': {axis: location[axis] for axis in ('lat', 'lng')}}


def observation_time():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')
