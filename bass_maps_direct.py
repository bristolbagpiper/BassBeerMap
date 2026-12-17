"""Explicit owner replies and the evidence covered by a named Maps decision."""

import re

from bass_maps_assessment import address_street, different_directions, published_postcode
from google_listings import norm
from venue_owner_intent import POSTCODE, postcode, words
from venue_owner_maps import listing_cid


COMMANDS = {
    'everything is correct': 'keep-listing',
    'the pin is correct': 'keep-pin',
    'these are duplicates': 'duplicates',
    'ignore this discrepancy': 'dismiss',
    'use this address instead': 'missing-address',
}
ADDRESS = re.compile(
    r'use this address instead(?: *: *(?:\n *)*| *(?:\n *)+)'
    r'([\w .&’\x27-]{5,180}?)(?:[ \t]*,[ \t]*|[ \t]*\n[ \t]*|[ \t]+)'
    r'([A-PR-UWYZ][A-HK-Y]?\d[A-Z\d]?\s*\d[ABD-HJLNP-UW-Z]{2})',
    re.I,
)
ADDRESS_QUALIFIER = re.compile(
    r"\b(?:maybe|perhaps|possibly|if|unless|but|whether|could|might|would|should|think|guess|"
    r"not|never|without|or|\w+n['’]t)\b", re.I,
)
SURVIVOR = re.compile(r'keep listing (v-[a-f0-9-]{36}) as the survivor')
FIELD_NAMES = {
    'postal_directions': 'visitor directions address',
    'maps_name': 'Maps business identity',
    'maps_link': 'visitor Maps link',
    'maps_point': 'saved pin',
}


def intent(body):
    value = re.sub(r'[ \t]+', ' ', body.strip().replace('\r\n', '\n')).rstrip('.!').strip()
    normalized = value.casefold()
    if action := COMMANDS.get(re.sub(r'\s+', ' ', normalized)):
        return {'action': action}
    if normalized == 'use this address instead:':
        return {'action': 'missing-address'}
    if match := SURVIVOR.fullmatch(normalized):
        return {'action': 'duplicate-survivor', 'venue': match[1]}
    if match := ADDRESS.fullmatch(value):
        street = match[1].strip()
        if (address_street(street) == street and '_' not in street and not ADDRESS_QUALIFIER.search(street)
                and not re.search(r'\b(?:instead|please|use|ignore|maps|pdf)\b', street, re.I)
                and not re.search(rf'\b{POSTCODE}\b', street, re.I)):
            return {'action': 'maps-directions', 'address': f'{street}, {postcode(match[2])}'}
        return {'action': 'invalid-address'}
    if re.match(r'use this address instead(?: *:| *\n)', normalized):
        return {'action': 'invalid-address'}
    return None


def listing_snapshot(row, location):
    address = location.get('directions_address') or {}
    return [*[row[key] for key in ('pub_name', 'place_name', 'postcode')],
            [address.get(key) for key in ('street', 'postcode')],
            [location.get(key) for key in ('lat', 'lng', 'precision')],
            location.get('google_listing')]


def panel_fact(panel):
    marker = panel.get('marker') or {}
    return [panel.get('cid'), norm(panel.get('name') or ''), words(panel.get('street') or ''),
            (panel.get('postcode') or '').replace(' ', ''), marker.get('lat'), marker.get('lng')]


def observed_delta(state, material):
    """Compare browser observations with the evidence already on this issue."""
    panels = [panel_fact(panel) for panel in (state.get('google_primary') or {}).get('panels', [])]
    return [item for item in material if item[1:] not in [old[1:] for old in state['material']]
            and not any(item[1] == cid and (not item[2] or item[2] == name)
                        and (item[3:5] == [None, None] or item[3:5] == [lat, lng])
                        and (not item[5] or item[5] == code)
                        for cid, name, _, code, lat, lng in panels)]


def new_point(state, point):
    return (None not in point
            and not any(item[3:5] == point for item in state['material'])
            and not any(panel_fact(panel)[4:] == point
                        for panel in (state.get('google_primary') or {}).get('panels', [])))


def identity_check_pending(state, settled):
    """A failed check leaves identity unassessed, without establishing a conflict."""
    return ('maps_name' not in settled and state['fields'].get('maps_name') == 'check_named_business'
            and (state.get('google_primary') or {}).get('outcome') == 'google_primary_technical')


def same_published_name(row, location, panel):
    current, observed = row['pub_name'], panel.get('name') or ''
    if norm(current) == norm(observed):
        return True
    street = words((location.get('directions_address') or {}).get('street') or '')
    saved = listing_cid((location.get('google_listing') or {}).get('maps_url'))
    if (not street or words(panel.get('street') or '') != street
            or not saved or panel.get('cid') != saved
            or (panel.get('marker') or {}) != {axis: location.get(axis) for axis in ('lat', 'lng')}
            or panel.get('postcode') != published_postcode(row, location)):
        return False
    # Expand only a terminal legal suffix, with the public CID and premises unchanged.
    legal_suffix = r'(?i)\s+ltd\.?$'
    return norm(re.sub(legal_suffix, ' limited', current.strip())) == norm(
        re.sub(legal_suffix, ' limited', observed.strip()))


def remaining(state, row, location, settled):
    """Use recorded conflicts and proposals. An absent link alone is inconclusive."""
    pending = set()
    if question := state.get('question'):
        pending.add(question['field'])
    for field, value in state['fields'].items():
        if value.startswith(('checked_', 'independent_postal_')) or value == 'check_marker_disagreement':
            pending.add(field)
    primary = state.get('google_primary') or {}
    panels = primary.get('panels', [])
    material = state['material']
    published_code = published_postcode(row, location).replace(' ', '').upper()
    if (any(panel.get('postcode') and different_directions(row, location, panel) for panel in panels)
            or any(code and code != published_code for item in material for code in item[5].split(','))):
        pending.add('postal_directions')
    listing = location.get('google_listing') or {}
    saved = listing_cid(listing.get('maps_url'))
    observed_cids = {item[1] for item in material} | {panel['cid'] for panel in panels}
    if ((saved or listing.get('place_id')) and any(panel.get('link') != listing.get('maps_url')
            and (not listing.get('place_id') or panel.get('place_id') != listing['place_id'])
            for panel in panels)
            or (saved and observed_cids - {saved}) or len(observed_cids) > 1):
        pending.add('maps_link')
    name = norm(row['pub_name'])
    corroborated_names = {(panel['cid'], norm(panel.get('name') or '')) for panel in panels
                          if same_published_name(row, location, panel)}
    if (len({panel['cid'] for panel in panels}) > 1 or
            any(not same_published_name(row, location, panel) for panel in panels) or
            any(item[2] and item[2] != name and (item[1], item[2]) not in corroborated_names for item in material)):
        pending.add('maps_name')
    return [field for field in FIELD_NAMES if field in pending and field not in settled]
