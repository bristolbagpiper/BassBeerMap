"""Scope of the approved directions policy pilot and its durable evidence."""

from datetime import date
import re


RULE = 'confirmed-building-operator-and-independent-address-v1'
ISSUE = 55
ISSUE_ID = 6906820619
VENUE = 'v-082c00f2-cff9-55ca-ac80-fb375cbc5f78'
CASE_URL = 'https://github.com/bristolbagpiper/BassBeerMap/issues/55'
NAME = 'Waveney'
LOCALITY = 'Lowestoft: Oulton Broad'
DIRECTORY_POSTCODE = 'NR32 3LN'
STREET = '132-134 Bridge Road'
POSTCODE = 'NR33 9JT'
POINT = {'lat': 52.473285139999994, 'lng': 1.70988504}
OPERATOR = 'https://www.craftunionpubs.com/pubs/waveney-oulton-broad'
OPERATOR_CONTACT = OPERATOR + '/contact'
OPERATOR_URLS = (OPERATOR, OPERATOR_CONTACT)
FSA_ID = '1592613'
FSA = f'https://ratings.food.gov.uk/business/{FSA_ID}'
CAMRA_ID = '133832'
CAMRA = f'https://camra.org.uk/pubs/{CAMRA_ID}'
CAMRA_CANONICAL = f'https://camra.org.uk/pubs/waveney-oulton-broad-{CAMRA_ID}'


def same_listing(row):
    return (row.get('venue_id'), row.get('pub_name'), row.get('place_name'), row.get('postcode')) == (
        VENUE, NAME, LOCALITY, DIRECTORY_POSTCODE)


def building_confirmation(row, entry, location):
    pin = entry.get('verified_pin') or {}
    premises = pin.get('premises_review') or {}
    if (not same_listing(row) or location.get('precision') != 'venue' or location.get('premises_precision') != 'building'
            or {axis: location.get(axis) for axis in POINT} != POINT or premises.get('point') != POINT
            or {axis: pin.get(axis) for axis in POINT} != POINT):
        return None
    reviews = [item for item in entry.get('location_approvals', []) if
               (item.get('approved_coordinate'), item.get('pub_name'), item.get('listed'), item.get('reference'),
                item.get('reviewed_by'), item.get('owner_instruction')) == (
                    POINT, NAME, DIRECTORY_POSTCODE, POSTCODE, 'bristolbagpiper', 'correct')]
    if len(reviews) == 1:
        return {key: reviews[0][key] for key in ('approved_coordinate', 'checked_at', 'reviewed_by', 'review_map_url')}
    return None


def public_address(row, entry, review, key):
    """Publish a policy decision only on the same listing and confirmed building."""
    if not same_listing(row) or review.get('venue_key') != key:
        return None
    pin = entry.get('verified_pin') or {}
    building = building_confirmation(row, entry, dict(pin, precision='venue', premises_precision='building'))
    sources = review['sources']
    operator = sources['operator']
    google = sources['google']
    fsa = sources['fsa']
    camra = sources['camra']
    unavailable = {'status': 'unavailable'}
    checked = date.fromisoformat(review['checked_at'])
    if (review.get('policy') != RULE or review.get('case') != {'number': ISSUE, 'id': ISSUE_ID, 'url': CASE_URL}
            or review.get('directory_postcode') != DIRECTORY_POSTCODE or review.get('street') != STREET
            or review.get('postcode') != POSTCODE or not building or review.get('building') != building
            or checked.isoformat() != review['checked_at'] or checked > date.today()
            or operator.get('url') not in OPERATOR_URLS
            or operator != {'url': operator['url'], 'street': STREET, 'postcode': POSTCODE}
            or fsa not in (unavailable, {'url': FSA, 'street': STREET, 'postcode': POSTCODE})
            or (camra != unavailable and (camra.get('street') != STREET or camra.get('postcode') != POSTCODE
                or not re.fullmatch(rf'https://camra\.org\.uk/pubs/(?:[a-z0-9-]+-)?{CAMRA_ID}/?', camra.get('url', ''))))
            or (google != unavailable and (google.get('status') != 'agrees'
                or google.get('street') != STREET or google.get('postcode') != POSTCODE
                or not isinstance(google.get('address'), str) or not google.get('title')
                or not re.fullmatch(r'https://www\.google\.com/maps/place/[^\s]+', google.get('url', ''))))
            or fsa == camra == google == unavailable):
        raise ValueError('Invalid automatic directions evidence')
    return {'street': STREET, 'postcode': POSTCODE, 'checked_at': review['checked_at'],
            'policy_verified': True, 'directory_postcode': DIRECTORY_POSTCODE}
