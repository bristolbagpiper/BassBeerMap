"""Reconcile venue identity and build one internally consistent map release.

The registry owns permanent IDs and evidence-backed pins. A PDF supplies listing
metadata, never permission to move a previously reviewed venue.
"""
import copy
import csv
import hashlib
import json
import math
import re
import uuid
from collections import Counter
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from build_coordinate_verification import venue_key
from validate_csv import POSTCODE_RE, validate as validate_csv, validate_source

MAX_EVIDENCE_AGE_DAYS = 400
FIELDS = ['country', 'area', 'pub_name', 'place_name', 'postcode', 'pg', 'last', 'dispense', 'notes']
RELEASE_FILES = ['pubs.csv', 'directory-meta.json', 'pub-coordinates.json',
                 'venue-coordinates.json', 'coordinate-verification.json',
                 'venue-registry.json', 'directory-release.json', 'location-review.json', 'latest-bass-directory.pdf']

REDIRECTS = 'reviewed_redirects'
ID = r'v-[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}'
SHA = r'[a-f0-9]{40}'
HASH = r'[a-f0-9]{64}'
CAMRA_PREMISES = re.compile(r'https://camra\.org\.uk/pubs/(?:[\w-]*-)?([1-9][0-9]*)/?')


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, sort_keys=True,
                                     separators=(',', ':')).encode('ascii')).hexdigest()


def references(value, identifiers):
    if isinstance(value, dict):
        return any(key in identifiers or references(item, identifiers) for key, item in value.items())
    if isinstance(value, list):
        return any(references(item, identifiers) for item in value)
    return isinstance(value, str) and value in identifiers


def carried_premises(record, retired, *, allow_expired=True):
    """Derive the two carried fields from the original, differently bound records."""
    from bass_pin_review import PAIR_CID, checked_pair_anchor, issue_comment, pair_binding

    survivor = record['survivor']
    old, keep = (record['observations'][key] for key in (retired, survivor))
    donor, original = record['retired_entry'], record['survivor_entry']
    building, reference = donor['verified_pin'], original['verified_pin']
    review, listing = building['premises_review'], donor['google_listing']
    old_location, keep_location = (record['locations'][key] for key in (retired, survivor))
    street = old_location['directions_address']['street']
    postcode = old['postcode']
    link = listing['maps_url']
    town, colon, district = keep['place_name'].partition(':')
    locality = district.strip() if colon else keep['place_name']
    point = {field: reference[field] for field in ('lat', 'lng')}
    identity = ('pub_name', 'place_name', 'postcode')
    check_binding = [keep[field] for field in identity] + [point['lat'], point['lng']]
    link_match = re.fullmatch(r'https://www\.google\.com/maps\?cid=([1-9][0-9]{0,19})', link)
    proof = record['authority']
    pair = tuple(sorted((retired, survivor)))
    anchor = proof['premises_anchor']
    facts = checked_pair_anchor(proof['issue_id'], pair, anchor)
    bundle = dict(rows=[dict(row, venue_id=key) for key, row in record['observations'].items()],
                  locations=record['locations'])
    if (issue_comment(anchor) != proof['issue'] or type(anchor['id']) is not int
            or not 0 < anchor['id'] < proof['proposal']
            or {match[1] for fact in facts if (match := PAIR_CID.fullmatch(fact))} != {proof['premises_cid']}
            or pair_binding(bundle, pair, [anchor]) != proof['binding']):
        raise ValueError('The carried premises lack the original bound CID evidence')
    if (not keep['pub_name'].strip() or old['pub_name'] != keep['pub_name'] + ' Inn'
            or (colon and not town.strip())
            or not locality or old['place_name'] != locality
            or any(old[field] != keep[field] for field in FIELDS if field not in ('pub_name', 'place_name', 'last'))
            or not link_match or proof['premises_cid'] != link_match[1]
            or 'place_id' in listing
            or any(listing.get(field) != old[field] for field in identity)
            or original.get('google_listing') or original.get('google_priority_pending')
            or original['google_check'].get('outcome') != 'identity_conflict'
            or original['google_check'].get('binding') != check_binding
            or 'premises_review' in reference
            or any(pin.get('metadata_issue') or location.get('metadata_issue')
                   or location['precision'] != 'venue' or location['premises_precision'] != precision
                   or location.get('google_listing') != business
                   or location['directions_address']['street'] != street
                   or location['directions_address']['postcode'] != postcode
                   or any(location[field] != value or pin[field] != value for field, value in point.items())
                   for pin, location, precision, business in (
                       (building, old_location, 'building', {'maps_url': link}),
                       (reference, keep_location, 'reference', None)))
            or not isinstance(street, str) or not street.strip()
            or not premises_review_valid(old, building) or review['precision'] != 'building'):
        raise ValueError('The original reference, building, listing or pair CID does not agree')

    sources = []
    for pin in (building, reference):
        items = [item for item in active_evidence(pin) if item.get('source') == 'camra']
        if len(items) != 1:
            raise ValueError('Each original pin must have one active CAMRA premises reference')
        item, = items
        if (not CAMRA_PREMISES.fullmatch(item.get('url', ''))
                or item.get('reference_name', '').partition(',')[0] != old['pub_name']
                or item.get('reference_locality', locality) != locality
                or item.get('reference_address') != street or item.get('reference_postcode') != postcode
                or item.get('reference_coordinate') != point
                or not evidence_valid(dict(pin, evidence=[item]), allow_expired=allow_expired)):
            raise ValueError('The active CAMRA evidence does not prove the exact named premises')
        sources.append(item['url'])
    if sources[0] != sources[1] or sources[0] not in review['identity_sources']:
        raise ValueError('The original pins and building review cite different premises')
    return dict(reference, premises_review=review), listing, sources[0]


def checked_redirects(registry):
    """Keep retired evidence outside the active venue and identity indexes."""
    redirects = registry.get(REDIRECTS, {})
    endpoints, issues = set(), set()
    if not isinstance(redirects, dict):
        raise ValueError('Invalid reviewed venue redirects')
    if not redirects:
        return redirects
    venues = registry['venues']
    survivor_ids = {record['survivor'] for record in redirects.values()}
    claimed_keys = {key for identifier, entry in venues.items() for key in
                    (entry['aliases'] if identifier in survivor_ids else [entry['current_key'], *entry['aliases']])}
    for retired, record in redirects.items():
        survivor = record['survivor']
        pair = {retired, survivor}
        proof = record['authority']
        archived = record['locations']
        if (len(pair) != 2 or pair & endpoints or retired in venues or survivor not in venues
                or not all(re.fullmatch(ID, item) for item in pair)
                or proof['issue'] in issues
                or set(record['observations']) != pair or set(archived) != pair
                or not re.fullmatch(SHA, record['base'])
                or not re.fullmatch(HASH, record['source_sha256'])
                or not all(type(proof[name]) is int and proof[name] > 0 for name in
                           ('issue', 'issue_id', 'proposal', 'reply', 'confirmation'))
                or not proof['proposal'] < proof['reply'] < proof['confirmation']
                or not all(re.fullmatch(HASH, proof[name]) for name in ('binding', 'originals'))):
            raise ValueError('Invalid, overlapping or chained venue redirect')
        endpoints.update(pair)
        issues.add(proof['issue'])
        retired_entry = record['retired_entry']
        retired_key = retired_entry['current_key']
        if retired_key in claimed_keys:
            raise ValueError('A retired venue key has been claimed again')
        claimed_keys.add(retired_key)
        left, right = (record['observations'][item] for item in (retired, survivor))
        entry = venues[survivor]
        keep_key = venue_key(right)
        if (any(set(row) != set(FIELDS) or row != listing_fields(row) for row in (left, right))
                or retired_key != venue_key(left) or retired_entry['aliases'] != [retired_key]
                or listing_fields(retired_entry['listing']) != left
                or entry['aliases'] != [keep_key]
                or entry['current_key'] not in (keep_key, retired_key)
                or venue_key(entry['listing']) != entry['current_key']):
            raise ValueError('Reviewed venue redirect was rebound')
        if 'survivor_entry' in record:
            original = record['survivor_entry']
            pin, listing, source = carried_premises(record, retired)
            label = right if entry['current_key'] == keep_key else left
            if (original['current_key'] != keep_key or original['aliases'] != [keep_key]
                    or listing_fields(original['listing']) != right
                    or any(entry['listing'][field] != label[field] for field in ('pub_name', 'place_name', 'postcode'))
                    or fingerprint(original) != record['survivor_record_sha256']
                    or fingerprint(retired_entry) != record['retired_record_sha256']
                    or entry.get('verified_pin') != pin or entry.get('google_listing') != listing):
                raise ValueError('Carried premises differ from the original survivor and building evidence')
            from bass_maps_panel import _place_id_feature
            camra_id = CAMRA_PREMISES.fullmatch(source)[1]
            building = pin['premises_review']['building_url']
            for other_id, other in venues.items():
                if other_id == survivor:
                    continue
                saved = other.get('google_listing') or {}
                feature = _place_id_feature(saved.get('place_id'))
                other_pin = other.get('verified_pin') or {}
                if (saved.get('maps_url') == listing['maps_url']
                        or (feature and str(feature[1]) == proof['premises_cid'])
                        or (other_pin.get('premises_review') or {}).get('building_url') == building
                        or (other_pin.get('lat'), other_pin.get('lng')) == (pin['lat'], pin['lng'])
                        or any(match[1] == camra_id for item in active_evidence(other_pin)
                               if (match := CAMRA_PREMISES.fullmatch(item.get('url') or '')))):
                    raise ValueError('Another venue claims the carried CAMRA or Google premises')
            continue
        if ({'premises_cid', 'premises_anchor'} & proof.keys()
                or {'survivor_record_sha256', 'survivor_review'} & record.keys()):
            raise ValueError('Incomplete carried premises provenance')
        first, second = archived[retired], archived[survivor]
        link = first['google_listing']['maps_url']
        street = first['directions_address']['street']
        retired_pin = retired_entry['verified_pin']
        retired_listing = retired_entry['google_listing']
        if (left['place_name'] == right['place_name'] or venue_key(left) == venue_key(right)
                or any(left[field] != right[field] for field in FIELDS if field not in ('place_name', 'last'))
                or not re.fullmatch(r'https://www\.google\.com/maps\?cid=[1-9][0-9]{0,19}', link)
                or retired_listing.get('maps_url') != link
                or any(retired_listing.get(field) != left[field] for field in ('pub_name', 'place_name', 'postcode'))
                or not street.strip()
                or any(location['precision'] != 'venue' or location['premises_precision'] != 'building'
                       or location['google_listing'] != {'maps_url': link}
                       or location['directions_address']['street'] != street
                       or location['directions_address']['postcode'] != left['postcode']
                       or any(location[field] != retired_pin[field] for field in ('lat', 'lng'))
                       for location in (first, second))
                or fingerprint(retired_entry) != record['retired_record_sha256']):
            raise ValueError('Reviewed venue redirect lost its original identity or evidence')
    return redirects


def check_transition(old, new, previous_rows):
    before, after = checked_redirects(old), checked_redirects(new)
    if any(after.get(key) != value for key, value in before.items()):
        raise ValueError('A reviewed venue redirect was removed or changed')
    additions = after.keys() - before.keys()
    if not additions:
        return after
    for retired in additions:
        record = after[retired]
        survivor = record['survivor']
        previous_pair = [row for row in previous_rows if row.get('venue_id') in (retired, survivor)]
        old_survivor = old['venues'].get(survivor)
        expected = new['venues'][survivor]
        if 'survivor_entry' in record:
            pin, listing, _ = carried_premises(record, retired, allow_expired=False)
            if (old_survivor != record['survivor_entry']
                    or record['survivor_review'] != old['location_review']['records'].get(survivor)
                    or expected != dict(old_survivor, verified_pin=pin, google_listing=listing)):
                raise ValueError('Carried premises differ from the previously published pair')
        elif old_survivor != expected:
            raise ValueError('New redirect differs from the previously published pair')
        if (len(previous_pair) != 2
                or {row['venue_id']: listing_fields(row) for row in previous_pair} != record['observations']
                or old['venues'].get(retired) != record['retired_entry']):
            raise ValueError('New redirect differs from the previously published pair')
    return after


def project_groups(groups, redirects, decisions, pdf_sha256):
    from pdf_identity import identity_comparison
    from validate_csv import quarter_key

    bindings, choices, disputes, questions = {}, {}, {}, {}
    for retired, record in redirects.items():
        survivor = record['survivor']
        old, keep = (record['observations'][item] for item in (retired, survivor))
        old_key, keep_key = venue_key(old), venue_key(keep)
        exact = {old_key: old, keep_key: keep}
        scope = {retired, survivor, *exact}
        if references(decisions, scope):
            raise ValueError('A reviewed venue redirect has a conflicting ingestion decision')
        if pdf_sha256 == record['source_sha256'] and any(groups.get(key) != [row] for key, row in exact.items()):
            raise ValueError('Archived redirect observations disagree with the original PDF')
        present = exact.keys() & groups.keys()
        bindings.update(dict.fromkeys(present, survivor))
        competing = {key for key, group in groups.items() if key not in exact and
                     any(identity_comparison(row, observed)[0] for observed in exact.values() for row in group)}
        repeated = any(len(groups[key]) != 1 for key in present)
        carried = 'survivor_entry' in record
        fields = sorted({field for key in present if carried and not repeated
                         for field in ('pub_name', 'place_name', 'postcode')
                         if groups[key][0][field] != exact[key][field]})
        if len(present) == 2 and not repeated:
            primary, alternate = groups[keep_key][0], groups[old_key][0]
            fields.extend(field for field in FIELDS if field not in ('place_name', 'last')
                          and (field != 'pub_name' or not carried) and primary[field] != alternate[field])
        if competing or repeated or fields:
            for key in present | competing:
                disputes.setdefault(key, set()).add(survivor)
            questions[survivor] = {'competing_keys': sorted(competing), 'repeated_key': repeated,
                                   'differing_fields': fields}
        elif len(present) == 2:
            # Retain the approved primary on the original sightings, including
            # reordered reprints. A new sighting can come from either locality.
            if primary != keep or alternate != old:
                primary = dict(primary, last=max((primary['last'], alternate['last']), key=quarter_key))
            choices[survivor] = (keep_key, primary)
        elif present:
            key = next(iter(present))
            choices[survivor] = (key, groups[key][0])
    return bindings, choices, disputes, questions


def read_json(path, default=None):
    path = Path(path)
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else copy.deepcopy(default)


_CREDENTIAL_KEYS = {'api_key', 'access_token', 'refresh_token', 'password', 'authorization', 'client_secret'}


def _reject_credential_fields(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and key.lower().replace('-', '_') in _CREDENTIAL_KEYS:
                raise ValueError('JSON output contains a credential field')
            _reject_credential_fields(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_credential_fields(item)


def write_json(path, value):
    output = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + '\n'
    _reject_credential_fields(value)
    Path(path).write_text(output, encoding='utf-8', newline='\n')


def read_rows(path):
    with Path(path).open(encoding='utf-8', newline='') as handle:
        return list(csv.DictReader(handle))


def write_rows(path, rows):
    with Path(path).open('w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS + ['venue_id'], lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def validate_pdf_listings(pdf, rows, metadata=None, *, registry=None, previous=None, decisions=None):
    """Compare every source field and retain the count of repeated rows."""
    from convert_pdf_to_csv import PdfReader, parse_pdf_rows

    def listing_counts(listings):
        return Counter(tuple(row[field] for field in FIELDS) for row in listings)

    highlights = [] if metadata is not None else None
    observations = parse_pdf_rows(PdfReader(str(pdf)), highlights)
    if metadata is not None and sorted(highlights) != sorted(metadata.get("new_or_returning", [])):
        return ["New or returning listings disagree with PDF highlighting"]
    if registry is not None:
        _, errors, _ = validate_source(previous[0] if previous is not None else [], observations)
        if errors:
            return errors
        evidence = registry.get('pdf_duplicates', {})
        if previous is None:
            # A decision PR can land before a reindex. Verify the decisions
            # actually applied to this release against its archived source.
            decisions = {'pdf_duplicate_reviews': {key: item['approval'] for key, item in evidence.items()
                                                  if 'approval' in item},
                         'pdf_postcode_holds': {key: item['approval'] for key, item in
                                                registry.get('pdf_postcode_holds', {}).items()},
                         'pdf_postcode_corrections': registry.get('pdf_postcode_corrections', {}),
                         'identity_aliases': {key: decision for hold in registry.get('pdf_identity_holds', {}).values()
                                              for key, decision in hold.get('identity_aliases', {}).items()}}
            baseline_rows, baseline_registry = rows, registry
        else:
            baseline_rows, baseline_registry = previous
            try:
                redirects = check_transition(baseline_registry, registry, baseline_rows)
            except (ValueError, TypeError, KeyError) as error:
                return [f'Reviewed venue redirects: {error}']
            additions = redirects.keys() - baseline_registry.get(REDIRECTS, {}).keys()
            if additions:
                source_sha256 = hashlib.sha256(Path(pdf).read_bytes()).hexdigest()
                if any(redirects[key]['source_sha256'] != source_sha256 for key in additions):
                    return ['New reviewed venue redirect does not match the exact source PDF']
                venues = {identifier: entry for identifier, entry in baseline_registry['venues'].items()
                          if identifier not in additions}
                for retired in additions:
                    record = redirects[retired]
                    if 'survivor_entry' in record:
                        pin, listing, _ = carried_premises(record, retired)
                        venues[record['survivor']] = dict(record['survivor_entry'], verified_pin=pin,
                                                          google_listing=listing)
                baseline_registry = {**baseline_registry, 'venues': venues, REDIRECTS: redirects}
        pdf_sha256 = (hashlib.sha256(Path(pdf).read_bytes()).hexdigest()
                      if registry.get(REDIRECTS) or (decisions and decisions.get('pdf_postcode_corrections')) else None)
        projected, rebuilt, report = reconcile(observations, baseline_registry, decisions, baseline_rows,
                                               pdf_sha256=pdf_sha256)
        if report['errors']:
            return report['errors']
        if rebuilt.get('pdf_duplicates', {}) != evidence:
            return ['Published duplicate evidence disagrees with the PDF and reconciliation']
        if rebuilt.get('pdf_postcode_holds', {}) != registry.get('pdf_postcode_holds', {}):
            return ['Published postcode hold evidence disagrees with the PDF and reconciliation']
        if rebuilt.get('pdf_postcode_corrections', {}) != registry.get('pdf_postcode_corrections', {}):
            return ['Published postcode correction evidence disagrees with the PDF and reconciliation']
        if rebuilt.get('pdf_postcode_correction_history', {}) != registry.get('pdf_postcode_correction_history', {}):
            return ['Published postcode correction history disagrees with reconciliation']
        if rebuilt.get('pdf_identity_holds', {}) != registry.get('pdf_identity_holds', {}):
            return ['Published identity hold evidence disagrees with the PDF and reconciliation']
        for record in registry.get(REDIRECTS, {}).values():
            identifier = record['survivor']
            if any(rebuilt['venues'][identifier][field] != registry['venues'][identifier][field]
                   for field in ('current_key', 'listing')):
                return ['Reviewed survivor listing disagrees with the reconciled PDF and baseline']
        if {venue_key(row): row['venue_id'] for row in projected} != {venue_key(row): row['venue_id'] for row in rows}:
            return ['Published venue identities disagree with the reconciled PDF']
        observations = projected
    source = listing_counts(observations)
    published = listing_counts(rows)
    if source == published:
        return []
    return [f'Directory does not match the PDF: {(source - published).total()} missing source rows, '
            f'{(published - source).total()} added or altered rows']


def permanent_id(key):
    # Used once at creation. Future metadata changes retain the stored ID.
    return 'v-' + str(uuid.uuid5(uuid.NAMESPACE_URL, 'https://bassbeermap.com/venue/' + key))


def point_valid(value):
    try:
        if any(not isinstance(value[field], (int, float)) or isinstance(value[field], bool) for field in ('lat', 'lng')):
            return False
        lat, lng = float(value['lat']), float(value['lng'])
        return math.isfinite(lat) and math.isfinite(lng) and 49 <= lat <= 61 and -9 <= lng <= 3
    except (KeyError, TypeError, ValueError):
        return False


def direct_postcode_lookups(cache):
    codes = cache.get('direct_lookup_postcodes', [])
    points = cache.get('coordinates', {})
    if (not isinstance(codes, list) or any(not isinstance(code, str) or not point_valid(points.get(code)) for code in codes)
            or len(codes) != len(set(codes))):
        raise ValueError('Invalid direct postcode lookup provenance')
    return set(codes)


def distance_metres(left, right):
    lat1, lng1, lat2, lng2 = map(math.radians, (left['lat'], left['lng'], right['lat'], right['lng']))
    a = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return 6371000 * 2 * math.asin(min(1, math.sqrt(a)))


def active_evidence(pin):
    """Read current evidence without removing historical records from the pin.

    The current schema marks inactive records with a disposition. Only an
    absent disposition carries current authority; unknown explicit values fail
    closed rather than silently reviving superseded or rejected evidence.
    """
    evidence = pin.get('evidence', []) if isinstance(pin, dict) else []
    if not isinstance(evidence, list):
        return []
    return [item for item in evidence if isinstance(item, dict) and 'disposition' not in item]


def evidence_valid(pin, today=None, allow_expired=False):
    today = today or date.today()
    evidence = active_evidence(pin)
    if not point_valid(pin) or not evidence or pin.get('review_required'):
        return False
    valid = []
    for item in evidence:
        try:
            checked = date.fromisoformat(item['checked_at'])
            reference = item.get('reference_coordinate')
            valid.append(bool(item.get('source') and str(item.get('url', '')).startswith('https://')
                              and reference and point_valid(reference) and distance_metres(pin, reference) <= 50
                              and 0 <= (today - checked).days
                              and (allow_expired or (today - checked).days <= MAX_EVIDENCE_AGE_DAYS)))
        except (KeyError, TypeError, ValueError):
            valid.append(False)
    return any(valid)


def bootstrap_registry(root):
    """Migrate the existing reviewed ledger without reinterpreting OSM candidates."""
    root = Path(root)
    existing = read_json(root / 'venue-registry.json', None)
    if existing is not None:
        return existing
    if read_json(root / 'directory-release.json', {}).get('release_id'):
        raise ValueError('Published directory is missing its venue registry; restore it before importing')
    registry = {'schema_version': 1, 'venues': {}}
    ledger = read_json(root / 'coordinate-verification.json', {'records': {}})['records']
    for key, record in ledger.items():
        identifier = permanent_id(key)
        pin = None
        if record.get('status') == 'verified_venue' and point_valid(record):
            pin = {field: copy.deepcopy(record[field]) for field in ('lat', 'lng', 'evidence')}
            pin['source'] = record.get('coordinate_source', '')
            for item in pin['evidence']:
                # Historical audit evidence attests to this exact ledger point;
                # preserve the point so later resolver changes cannot reuse it.
                item['reference_coordinate'] = {'lat': record['lat'], 'lng': record['lng']}
                item['reference_postcode'] = item.get('reference_postcode') or record['postcode']
            if record.get('metadata_issue'):
                pin['metadata_issue'] = copy.deepcopy(record['metadata_issue'])
        registry['venues'][identifier] = {
            'aliases': [key], 'current_key': key,
            'listing': {field: record.get(field, '') for field in ('pub_name', 'place_name', 'postcode')},
            'verified_pin': pin,
        }
    return registry


def listing_fields(row):
    return {field: str(row.get(field, '')).strip() for field in FIELDS}


def sorted_observations(rows):
    return sorted(rows, key=lambda row: tuple(row[field] for field in FIELDS))


def duplicate_approval(decision, observations, identifier):
    """Use an owner-reviewed source row only for the exact observed multiset."""
    if not decision or decision.get('observations') != observations:
        return None
    selected = decision.get('publish_observation')
    try:
        checked = date.fromisoformat(decision.get('checked_at', ''))
        valid = (type(selected) is int and 1 <= selected <= len(observations)
                 and checked.isoformat() == decision['checked_at']
                 and all(isinstance(decision.get(field), str) and decision[field].strip()
                         for field in ('reviewed_by', 'reason'))
                 and urlsplit(decision.get('source_url', '')).scheme == 'https'
                 and bool(urlsplit(decision.get('source_url', '')).netloc)
                 and ('venue_id' not in decision or decision['venue_id'] == identifier))
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError('PDF duplicate approval has incomplete or invalid evidence')
    return decision


def postcode_hold_matches(hold, group, previous, entry):
    if not (previous and entry and all(hold.get('observation') == row for row in group)):
        return False
    source = group[0]
    reference = (entry.get('verified_pin') or {}).get('metadata_issue') or {}
    return (venue_key(previous) == hold.get('previous_key')
            and all(source[field] == previous[field] for field in FIELDS if field != 'postcode')
            and len({source['postcode'], previous['postcode'], hold.get('reference_postcode')}) == 3
            and hold.get('reference_postcode') == reference.get('reference')
            and hold.get('reference_source_url') == reference.get('source_url')
            and all(hold.get(field) for field in ('checked_at', 'reviewed_by', 'reason', 'source_url')))


def duplicate_pin_companions(row, identifier, previous, venues, reserved):
    """Keep an absent duplicate pin when it already has the same named, verified point."""
    pin = venues[identifier].get('verified_pin') or {}
    if not evidence_valid(pin, allow_expired=True):
        return []
    companions = []
    for old_id, old in previous.items():
        if (old_id == identifier or old_id in reserved or old_id not in venues
                or old['pub_name'].casefold() != row['pub_name'].casefold() or old['postcode'] != row['postcode']):
            continue
        other = venues[old_id].get('verified_pin') or {}
        if evidence_valid(other, allow_expired=True) and all(pin[field] == other[field] for field in ('lat', 'lng')):
            companions.append(old_id)
    return sorted(companions)


def documented_postcode_correction(key, correction, aliases):
    try:
        checked = date.fromisoformat(correction['checked_at'])
        links = [urlsplit(correction[field]) for field in ('source_url', 'review_url')]
        observation, postcode = correction['observation'], correction['postcode']
        target = venue_key(dict(observation, postcode=postcode))
        return (checked.isoformat() == correction['checked_at'] and checked <= date.today()
                and re.fullmatch(HASH, correction['pdf_sha256'])
                and all(url.scheme == 'https' and url.netloc for url in links)
                and all(isinstance(correction[field], str) and correction[field].strip()
                        for field in ('address', 'reason', 'reviewed_by'))
                and observation == listing_fields(observation) and key == venue_key(observation)
                and POSTCODE_RE.fullmatch(postcode) and postcode in correction['address'] and target != key
                and aliases.get(key) == correction['venue_id']
                and aliases.get(target) in (None, correction['venue_id']))
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def applied_alias(key, decision):
    if decision.get('preserve_premises_review') or decision.get('search_aliases'):
        return dict(decision, source_key=key)
    return decision


def owner_postcode_reference_matches(row, old, entry):
    """Recognize the exact postcode alias recorded by a named CAMRA approval."""
    key = venue_key(row)
    pin = entry.get('verified_pin') or {}
    issue = pin.get('metadata_issue') or {}
    if (key not in entry['aliases'] or entry['current_key'] != venue_key(old)
            or key != venue_key(dict(old, postcode=row['postcode'])) or not POSTCODE_RE.fullmatch(row['postcode'])
            or pin.get('source') != 'owner-reviewed-camra' or issue.get('field') != 'postcode'
            or issue.get('listed') != old['postcode'] or issue.get('reference') != row['postcode']
            or issue.get('use_reference_for_directions') is True):
        return False

    approval = (entry.get('location_approvals') or [{}])[-1]
    point = {axis: pin.get(axis) for axis in ('lat', 'lng')}
    comment = approval.get('comment_id')
    url = approval.get('review_url') or ''
    source = issue.get('source_url')
    if (approval.get('venue_key') != entry['current_key'] or approval.get('approved_point') != point
            or not re.fullmatch(r'https://camra\.org\.uk/pubs/[a-z0-9-]+', str(source or ''))
            or approval.get('source_url') != source or not approval.get('reviewed_by')
            or type(comment) is not int or comment < 1
            or not re.fullmatch(rf'https://github\.com/[^/\s]+/[^/\s]+/issues/[1-9]\d*#issuecomment-{comment}', url)):
        return False

    for item in active_evidence(pin):
        if (item.get('source') == 'camra' and item.get('url') == source
                and item.get('reference_postcode') == row['postcode'] and item.get('reference_coordinate') == point
                and all(item.get(field) == approval.get(field) for field in ('review_url', 'reviewed_by', 'checked_at'))
                and item.get('reference_name')
                and ((item.get('match') == 'owner_reviewed_named_address_and_map' and item.get('reference_address'))
                     or (item.get('match') == 'owner_reviewed_named_locality_and_map'
                         and (item.get('reference_locality') or '').strip().casefold() == row['place_name'].casefold()))
                and evidence_valid(dict(pin, evidence=[item]))):
            return True
    return False


def reconcile(rows, registry, decisions, previous_rows=(), *, pdf_sha256=None):
    """Project the source while keeping unresolved identities local to their venues."""
    from pdf_identity import compact, normal, plan_identity_changes

    decisions = decisions or {}
    registry = copy.deepcopy(registry)
    venues = registry['venues']
    errors, changes = [], []
    selected, groups = [], {}
    for original in rows:
        row = listing_fields(original)
        groups.setdefault(venue_key(row), []).append(row)
    try:
        redirects = checked_redirects(registry)
        redirect_bindings, choices, forced, questions = project_groups(groups, redirects, decisions, pdf_sha256)
    except (ValueError, TypeError, KeyError) as error:
        return [], registry, {'errors': [f'Reviewed venue redirects: {error}']}
    duplicates = {key: {'observations': sorted_observations(group), 'disposition': 'unreconciled'}
                  for key, group in groups.items() if len(group) > 1}

    # Historical duplicate selections and listing corrections remain evidence.
    aliases = {}
    for identifier, entry in venues.items():
        for alias in entry['aliases']:
            if alias in aliases and aliases[alias] != identifier:
                errors.append(f'{alias}: registry alias belongs to multiple venues')
            aliases[alias] = identifier
    # The staging baseline can still contain the original published CSV rows.
    retired_keys = {record['retired_entry']['current_key'] for record in redirects.values()}
    previous = {identifier: row for row in previous_rows
                if (identifier := row.get('venue_id') or aliases.get(venue_key(row))) not in redirects}
    survivor_ids = {record['survivor'] for record in redirects.values()}
    correction_history = registry.get('pdf_postcode_correction_history', {}).copy()
    correction_decisions = decisions.get('pdf_postcode_corrections', {})
    exact_corrections = {key for key, record in correction_decisions.items() if record.get('pdf_sha256') == pdf_sha256}
    for key, record in registry.get('pdf_postcode_corrections', {}).items():
        if correction_decisions.get(key) != record or record.get('pdf_sha256') != pdf_sha256:
            correction_history[key] = record
    for key, record in correction_history.items():
        if (not documented_postcode_correction(key, record, aliases)
                or aliases.get(venue_key(dict(record['observation'], postcode=record['postcode']))) != record['venue_id']):
            errors.append(f'{key}: invalid historical PDF postcode correction evidence')
    bound, reviewed, manual_holds = {}, {}, {}
    for key, group in groups.items():
        identifier = redirect_bindings.get(key) or aliases.get(key)
        decision = decisions.get('identity_aliases', {}).get(key)
        hold = decisions.get('pdf_postcode_holds', {}).get(key)
        if hold and all(hold.get('observation') == row for row in group):
            held_id = aliases.get(hold.get('previous_key'))
            if (decision or identifier is not None
                    or not postcode_hold_matches(hold, group, previous.get(held_id), venues.get(held_id))):
                errors.append(f'{key}: reviewed postcode hold does not match the source and published venue')
                continue
            bound[key] = held_id
            manual_holds[key] = hold
        elif decision:
            previous_id = aliases.get(decision.get('previous_key'))
            if (not previous_id or not all(decision.get(f) for f in ('reason', 'source_url', 'checked_at', 'reference_postcode'))
                    or identifier not in (None, previous_id)):
                errors.append(f'{key}: identity alias has incomplete review evidence')
                continue
            bound[key] = previous_id
            reviewed[key] = decision
        elif identifier is not None:
            bound[key] = identifier

        identifier = bound.get(key)
        if identifier is None or key in redirect_bindings or key in manual_holds or key in exact_corrections:
            continue
        entry = venues[identifier]
        old = previous.get(identifier, entry['listing'])
        address = entry.get('reviewed_postal_address')
        changed_key = key != entry['current_key']
        decision = reviewed.get(key)
        corrected = correction_history.get(key)
        fresh_alias = (decision and decision['previous_key'] == entry['current_key']
                       and applied_alias(key, decision) not in entry.get('identity_reviews', [])
                       and (not corrected or compact(decision['reference_postcode']) == compact(group[0]['postcode'])))
        catches_up = (changed_key and len(group) == 1 and not corrected and key not in correction_decisions and not hold
                      and owner_postcode_reference_matches(group[0], old, entry))
        # Remember the identity without silently replacing its accepted address.
        if ((changed_key and (not (fresh_alias or catches_up) or (address and address['venue_key'] != key)))
                or (any(normal(row['country']) != normal(old.get('country')) for row in group)
                    and (address or entry.get('verified_pin')))):
            forced.setdefault(key, set()).add(identifier)

    automatic, disputes = plan_identity_changes(groups, venues, previous, bound,
                                                 projected=survivor_ids, forced=forced)
    for key, (identifier, review) in automatic.items():
        bound[key] = identifier
        reviewed[key] = review

    corrections = {}
    correction_targets = set()
    disputed_keys = {key for keys, _ in disputes for key in keys}
    for key, correction in correction_decisions.items():
        digest = correction.get('pdf_sha256')
        if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
            errors.append(f'{key}: reviewed postcode correction is missing its PDF digest')
            continue
        if digest != pdf_sha256:
            continue
        group = groups.get(key, [])
        identifier = correction.get('venue_id')
        if not (documented_postcode_correction(key, correction, aliases) and len(group) == 1
                and group[0] == correction['observation']
                and identifier in venues and aliases.get(key) == bound.get(key) == identifier
                and key not in manual_holds and key not in disputed_keys):
            errors.append(f'{key}: reviewed postcode correction does not match the exact source and venue')
            continue
        target = venue_key(dict(group[0], postcode=correction['postcode']))
        if (target in groups or target in correction_targets or target in retired_keys
                or aliases.get(target) not in (None, identifier)):
            errors.append(f'{key}: reviewed postcode correction conflicts with {target}')
            continue
        corrections[key] = correction
        correction_targets.add(target)

    held_keys, claimed, identity_holds, postcode_holds = set(), set(), {}, {}
    retained_at_source = {}
    for keys, identifiers in disputes:
        held_keys.update(keys)
        candidates = {}
        for identifier in identifiers:
            prior = previous.get(identifier)
            entry = venues[identifier]
            pin = entry.get('verified_pin') or {}
            issue = pin.get('metadata_issue') or {}
            candidate = {'listing': listing_fields(prior or entry['listing']), 'published': prior is not None,
                         'reference_postcode': issue.get('reference'), 'reference_source_url': issue.get('source_url')}
            candidates[identifier] = candidate
            address = entry.get('reviewed_postal_address')
            historical = next((record for key, record in sorted(correction_history.items())
                               if record['venue_id'] == identifier and
                               (key in keys or record['postcode'] == candidate['listing']['postcode'])), None)
            if address:
                candidate['reviewed_address'] = {key: address[key] for key in ('street', 'postcode', 'venue_key')}
                if source := address.get('source_url') or (address.get('case') or {}).get('url'):
                    candidate['reviewed_address']['source_url'] = source
            elif historical:
                candidate['reviewed_address'] = {'street': historical['address'], 'postcode': historical['postcode'],
                                                 'source_url': historical['source_url']}
            if prior is not None:
                claimed.add(identifier)
                retained = dict(listing_fields(prior), venue_id=identifier)
                if len(keys) == len(identifiers) == 1 and identifier not in questions:
                    retained_at_source[keys[0]] = retained
                else:
                    selected.append(retained)
        identity_holds[keys[0]] = {'observations': {key: sorted_observations(groups[key]) for key in keys},
                                  'candidates': candidates}
        if pending := {key: reviewed[key] for key in keys if key in reviewed and key not in aliases}:
            identity_holds[keys[0]]['identity_aliases'] = pending
        if scoped := {identifier: questions[identifier] for identifier in identifiers if identifier in questions}:
            identity_holds[keys[0]]['reviewed_pairs'] = scoped
        for key in set(keys) & duplicates.keys():
            duplicates[key]['disposition'] = 'identity_hold'

    reserved = set(bound.values()) | claimed
    for key, group in groups.items():
        if key in held_keys:
            if key in retained_at_source:
                selected.append(retained_at_source[key])
            continue
        row = group[0]
        identifier = bound.get(key) or permanent_id(key)
        if key in redirect_bindings:
            primary_key, row = choices[identifier]
            if key != primary_key:
                continue
        decision = reviewed.get(key)
        if identifier in redirects:
            errors.append(f'{key}: derived venue ID is reserved by a reviewed redirect')
            continue
        if key not in bound and identifier in venues:
            errors.append(f'{key}: derived venue ID already exists without an identity binding')
            continue
        if key in manual_holds:
            postcode_holds[key] = {'venue_id': identifier, 'approval': copy.deepcopy(manual_holds[key])}
            selected.append(dict(listing_fields(previous[identifier]), venue_id=identifier))
            if key in duplicates:
                duplicates[key]['disposition'] = 'identity_hold'
            continue
        claimed.add(identifier)
        if key in duplicates:
            evidence = duplicates[key]
            observations = evidence['observations']
            if all(item == row for item in observations):
                evidence['disposition'] = 'agreed'
            else:
                try:
                    approval = duplicate_approval(decisions.get('pdf_duplicate_reviews', {}).get(key),
                                                  observations, identifier)
                except ValueError as error:
                    errors.append(f'{key}: {error}')
                    continue
                if approval:
                    row = observations[approval['publish_observation'] - 1]
                    evidence.update(disposition='approved', approval=copy.deepcopy(approval))
                elif identifier in previous:
                    evidence.update(disposition='retained', venue_id=identifier)
                    selected.append(dict(listing_fields(previous[identifier]), venue_id=identifier))
                    companions = duplicate_pin_companions(row, identifier, previous, venues, reserved | claimed)
                    if companions:
                        evidence['also_retained_venue_ids'] = companions
                        claimed.update(companions)
                        selected.extend(dict(listing_fields(previous[old_id]), venue_id=old_id) for old_id in companions)
                    continue
                else:
                    evidence['disposition'] = 'withheld'
                    continue
            evidence['venue_id'] = identifier
        if identifier not in venues:
            venues[identifier] = {'aliases': [key], 'current_key': key, 'listing': row, 'verified_pin': None}
            changes.append({'venue_id': identifier, 'type': 'new', 'venue_key': key})
        entry = venues[identifier]
        if decision:
            if key not in entry['aliases']:
                entry['aliases'].append(key)
            reviews = entry.setdefault('identity_reviews', [])
            applied = copy.deepcopy(applied_alias(key, decision))
            if applied not in reviews:
                reviews.append(applied)
        if decision and entry.get('verified_pin') and row['postcode'] != decision['reference_postcode']:
            # A reviewed correction to listing metadata is not a coordinate move.
            issue = entry['verified_pin'].setdefault('metadata_issue', {
                'field': 'postcode', 'listed': row['postcode'],
                'reference': decision['reference_postcode'], 'source_url': decision['source_url'],
            })
            if (decision.get('use_reference_for_directions') is True and issue['listed'] == row['postcode']
                    and issue['reference'] == decision['reference_postcode']):
                issue['use_reference_for_directions'] = True
        current_key = key
        if key in corrections:
            row = dict(row, postcode=corrections[key]['postcode'])
            current_key = venue_key(row)
            if current_key not in entry['aliases']:
                entry['aliases'].append(current_key)
        if entry['current_key'] != current_key:
            changes.append({'venue_id': identifier, 'type': 'identity_change', 'previous_key': entry['current_key'], 'venue_key': current_key})
        entry['current_key'] = current_key
        entry['listing'] = copy.deepcopy(row)
        issue = (entry.get('verified_pin') or {}).get('metadata_issue')
        if issue:
            if compact(row['postcode']) == compact(issue.get('reference')):
                entry['verified_pin'].pop('metadata_issue', None)
            else:
                issue['listed'] = row['postcode']
        selected.append(dict(row, venue_id=identifier))
    for field, value in (('pdf_duplicates', duplicates), ('pdf_postcode_holds', postcode_holds),
                         ('pdf_postcode_corrections', corrections),
                         ('pdf_postcode_correction_history', correction_history),
                         ('pdf_identity_holds', identity_holds)):
        if value:
            registry[field] = value
        else:
            registry.pop(field, None)
    if errors:
        selected = [listing_fields(row) for row in rows]
    return selected, registry, {'errors': errors, 'changes': changes, 'pdf_duplicates': duplicates,
                                'pdf_postcode_holds': postcode_holds, 'pdf_postcode_corrections': corrections,
                                'pdf_identity_holds': identity_holds,
                                'pdf_equivalences': {key: {'venue_id': item[0], **item[1]} for key, item in automatic.items()}}


def building_identity_documented(review, sources):
    """Require a cited occupancy check in addition to the building geometry."""
    identity = review.get('identity_sources')
    if not (review.get('building_url') in sources and review.get('geometry_feature')
            and isinstance(identity, list) and identity):
        return False
    geometry_domains = ('openstreetmap.org', 'osm.org', 'osdatahub.os.uk',
                        'minedbuildings.z5.web.core.windows.net', 'overturemaps.org')
    for url in identity:
        if not isinstance(url, str) or url not in sources:
            return False
        parsed = urlsplit(url)
        host = (parsed.hostname or '').lower().rstrip('.')
        if any(host == domain or host.endswith('.' + domain) for domain in geometry_domains):
            return False
        if url == review['building_url']:
            checks = review.get('external_premises_checks')
            outlines = checks.get('council_premises_outline') if isinstance(checks, dict) else None
            if not isinstance(outlines, list) or url not in outlines:
                return False
        if host.endswith('.arcgisonline.com') and '/world_imagery/' in parsed.path.lower():
            return False
        if host in ('maps.app.goo.gl', 'goo.gl'):
            return False
        if (host.startswith('maps.google.') or
                (host in ('google.co.uk', 'www.google.co.uk', 'google.com', 'www.google.com')
                 and parsed.path.startswith('/maps'))):
            query = parse_qs(parsed.query)
            if query.get('map_action') != ['pano'] or not query.get('pano'):
                return False
    return True


def premises_review_valid(row, pin):
    review = pin.get('premises_review')
    if not isinstance(review, dict):
        return False
    try:
        dated = date.fromisoformat(review['checked_at']) <= date.today()
    except (KeyError, ValueError, TypeError):
        return False
    sources = review.get('sources')
    return (dated and review.get('venue_key') == venue_key(row)
            and review.get('point') == {k: pin.get(k) for k in ('lat', 'lng')}
            and review.get('precision') in ('building', 'site', 'reference')
            and isinstance(review.get('basis'), str) and bool(review['basis'].strip())
            and isinstance(sources, list) and bool(sources)
            and all(isinstance(url, str) and re.fullmatch(r'https://[A-Za-z0-9.-]+(?::[0-9]+)?(?:[/?#][^\s]*)?', url) for url in sources)
            and (review['precision'] != 'building' or building_identity_documented(review, sources)))


def reviewed_trading_name(row, entry):
    for review in entry.get('listing_reviews', []):
        if review.get('kind') == 'correction' and review.get('original_key') == venue_key(row):
            name = review.get('decision', {}).get('changes', {}).get('pub_name')
            if name and name != row['pub_name']:
                return name
    return None


def same_postcode_identity_reviews(row, entry):
    pending, examined = [venue_key(row)], set()
    while pending:
        key = pending.pop()
        if key in examined:
            continue
        examined.add(key)
        for review in entry.get('identity_reviews', []):
            previous_key = review.get('previous_key', '')
            if (review.get('source_key') == key and previous_key in entry['aliases']
                    and previous_key.rsplit('|', 1)[-1] == row['postcode'].lower()
                    and review.get('reference_postcode') == row['postcode']):
                yield review
                if review.get('preserve_premises_review') is True:
                    pending.append(previous_key)


def redirect_counterpart(row, redirects):
    """Find the other confirmed label, usable only for this survivor's premises evidence."""
    for retired, record in redirects.items():
        survivor = record['survivor']
        if survivor == row['venue_id']:
            first, second = (record['observations'][item] for item in (survivor, retired))
            key = venue_key(row)
            if key == venue_key(first):
                return second
            if key == venue_key(second):
                return first
    return None


def premises_review_valid_for_listing(row, entry):
    pin = entry.get('verified_pin') or {}
    review = pin.get('premises_review') or {}
    key = review.get('venue_key') if isinstance(review, dict) else None
    if key != venue_key(row) and any(identity.get('preserve_premises_review') is True
                                     and identity['previous_key'] == key
                                     for identity in same_postcode_identity_reviews(row, entry)):
        name, locality, postcode = key.rsplit('|', 2)
        row = dict(row, pub_name=name, place_name=locality, postcode=postcode)
    return premises_review_valid(row, pin)


def build_ledger(rows, registry, allow_expired=False):
    records = {}
    for row in rows:
        entry = registry['venues'][row['venue_id']]
        pin = entry.get('verified_pin')
        # Ageing a source does not move a physical building to its postcode.
        verified = bool(pin and evidence_valid(pin, allow_expired=True))
        record = {
            'venue_id': row['venue_id'], 'pub_name': row['pub_name'], 'place_name': row['place_name'], 'postcode': row['postcode'],
            'status': 'verified_venue' if verified else 'venue_coordinate_requires_review' if pin else 'postcode_approximate',
            'display_precision': 'venue' if verified else 'postcode',
            'premises_precision': 'reference' if verified else 'postcode',
            'coordinate_source': pin.get('source', '') if pin else 'postcode',
            'evidence': copy.deepcopy(pin.get('evidence', [])) if pin else [],
        }
        if pin:
            record.update(lat=pin['lat'], lng=pin['lng'])
            review = pin.get('premises_review', {})
            counterpart = redirect_counterpart(row, registry.get(REDIRECTS, {}))
            if verified and (premises_review_valid_for_listing(row, entry)
                             or (counterpart and premises_review_valid(counterpart, pin))):
                record['premises_precision'] = review['precision']
                if review.get('visitor_hint'):
                    record['visitor_hint'] = review['visitor_hint']
            if pin.get('metadata_issue'):
                record['metadata_issue'] = dict(pin['metadata_issue'], listed=row['postcode'])
        alternate_name = reviewed_trading_name(row, entry)
        if alternate_name:
            record['alternate_name'] = alternate_name
        records[venue_key(row)] = record
    evidence_dates = [e['checked_at'] for r in records.values() for e in active_evidence(r) if e.get('checked_at')]
    return {
        'schema_version': 2, 'generated_at': max(evidence_dates, default=''),
        'policy': {'max_evidence_age_days': MAX_EVIDENCE_AGE_DAYS, 'venue_pin': 'Building, site and reference positions have separate precision labels. Missing positions use the listed postcode.'},
        'counts': dict(Counter(r['status'] for r in records.values())),
        'premises_counts': dict(Counter(r['premises_precision'] for r in records.values())), 'records': records,
    }


def directions_address(record):
    """Choose a street address supported by the evidence for this venue pin."""
    issue = record.get('metadata_issue') or {}
    postcode = record['postcode']
    if issue:
        if (issue.get('use_reference_for_directions') is not True or issue.get('listed') != postcode
                or not issue.get('source_url') or not issue.get('reference')):
            return None
        postcode = issue['reference']
    compact_postcode = ''.join(postcode.upper().split())
    candidates = []
    for item in active_evidence(record):
        street = item.get('reference_address')
        if not isinstance(street, str):
            continue
        street = ' '.join(street.split())
        reference_postcode = ''.join(str(item.get('reference_postcode') or '').upper().split())
        if (street and reference_postcode == compact_postcode
                and evidence_valid(dict(record, evidence=[item]), allow_expired=True)):
            candidates.append({'street': street, 'postcode': postcode, 'checked_at': item['checked_at']})
    # The browser checks the address date separately from the pin's date.
    return max(candidates, key=lambda address: address['checked_at'], default=None)


def reviewed_directions_address(row, entry):
    """Publish an explicitly reviewed postal address independently of pin evidence."""
    review = entry.get('reviewed_postal_address')
    if not review or review.get('venue_key') != venue_key(row):
        return None
    if 'policy' in review:
        from directions_policy import public_address

        return public_address(row, entry, review, venue_key(row))
    source = urlsplit(review.get('source_url', ''))
    comment = urlsplit(review.get('review_url', ''))
    street = review.get('street')
    checked = date.fromisoformat(review.get('checked_at', ''))
    code = review.get('postcode')
    owner_directions = (review.get('scope') == 'maps-directions'
                        and review.get('reviewed_by') == 'bristolbagpiper'
                        and review.get('source_url') == review.get('review_url')
                        and comment.netloc == 'github.com' and not comment.query
                        and bool(re.fullmatch(r'/bristolbagpiper/BassBeerMap/issues/[1-9][0-9]*', comment.path))
                        and bool(re.fullmatch(r'issuecomment-[1-9][0-9]*', comment.fragment)))
    fsa_source = (source.netloc == 'ratings.food.gov.uk' and bool(re.fullmatch(r'/business/[1-9][0-9]{0,11}', source.path))
                  and not source.query and not source.fragment)
    source_bound = code == row['postcode'] and 'scope' not in review if 'directory_postcode' not in review else (
        review['directory_postcode'] == row['postcode']
        and isinstance(code, str) and bool(re.fullmatch(r'[A-Z]{1,2}\d[A-Z\d]? \d[A-Z]{2}', code))
        and (owner_directions if 'scope' in review else fsa_source))
    if (not source_bound or checked.isoformat() != review['checked_at']
            or checked > date.today() or not isinstance(street, str) or not 5 <= len(street) <= 300
            or not review.get('reviewed_by') or source.scheme != 'https' or not source.hostname
            or comment.scheme != 'https' or comment.netloc != 'github.com' or not comment.fragment.startswith('issuecomment-')):
        raise ValueError('Invalid reviewed postal address evidence')
    result = {'street': street, 'postcode': code, 'checked_at': review['checked_at'], 'owner_reviewed': True}
    if 'directory_postcode' in review:
        result['directory_postcode'] = row['postcode']
    return result


def owner_site_review(approval):
    return dict(venue_key=approval['venue_key'], point=approval['google_point'], precision='site',
                checked_at=approval['checked_at'], sources=[approval['source_url']],
                basis='The owner approved the checked Maps business marker for the previously reviewed site.')


def named_marker_approval(row, entry):
    """Identify the exact current pin receipt from the protected pin-only reviewer."""
    approval = (entry.get('maps_point_approvals') or [{}])[-1]
    pin = entry.get('verified_pin') or {}
    url = approval.get('review_url', '')
    comment = approval.get('comment_id')
    source = approval.get('source_url', '')
    if seal := approval.get('owner_pin'):
        from google_listings import public_link

        previous = seal.get('previous') or {}
        archived = approval.get('previous_pin') or {}
        premises = archived.get('premises_review')
        precision = previous.get('premises_precision')
        if (previous.get('google_listing') != {'maps_url': source}
                or public_link(row, entry.get('google_listing')) != previous['google_listing']
                or previous.get('directions_address') != approval.get('previous_directions')
                or precision not in ('reference', 'site')
                or any(previous.get(axis) != archived.get(axis) for axis in ('lat', 'lng'))
                or (premises is not None and (not premises_review_valid(row, archived)
                                               or premises['precision'] != precision))):
            return None
        if precision == 'site' and (not premises or 'visitor_hint' in premises or 'visitor_hint' in previous
                                    or previous.get('precision') != 'venue' or 'previous_override' not in approval
                                    or not premises_review_valid(row, pin)
                                    or pin['premises_review'] != owner_site_review(approval)):
            return None
        if precision == 'reference' and 'previous_override' in approval:
            from bass_maps_assessment import panel_details
            from bass_maps_owner_pin import reference_override
            from venue_owner_maps import MapsHold, NamedPlace

            try:
                point = approval['google_point']
                place = NamedPlace(source.partition('?cid=')[2], approval['google_title'], approval['google_address'],
                                   point['lat'], point['lng'], approval['google_place_id'])
                panel = panel_details(place, allow_country_suffix=True, allow_uk_suffix=True)
                if not reference_override(row, previous, dict(entry, verified_pin=archived), panel,
                                          approval['previous_override']):
                    return None
            except (MapsHold, KeyError, TypeError, ValueError):
                return None
    if (approval.get('venue_key') == venue_key(row) and approval.get('reviewed_by') == 'bristolbagpiper'
            and type(comment) is int and comment > 0
            and re.fullmatch(r'https://github\.com/bristolbagpiper/BassBeerMap/issues/[1-9]\d*#issuecomment-' + str(comment), url)
            and approval.get('google_point') == {axis: pin.get(axis) for axis in ('lat', 'lng')}
            and approval.get('google_postcode') == row['postcode']
            and re.fullmatch(r'https://www\.google\.com/maps\?cid=[1-9]\d{0,19}', source)
            and approval.get('google_link') == {'maps_url': source}
            and pin.get('source') == 'owner-reviewed-google-maps'
            and any(item.get('review_url') == url and item.get('url') == source
                    and item.get('reference_coordinate') == approval['google_point']
                    for item in active_evidence(pin)) and 'previous_directions' in approval):
        return approval
    return None


def held_postcode_highlights(rows, registry, source_highlights):
    """Carry the current PDF highlight through a confirmed postcode hold."""
    history = registry.get('pdf_postcode_correction_history', {})
    holds = registry.get('pdf_identity_holds', {})
    keys = source_highlights & history.keys() & holds.keys()
    if not keys:
        return set()
    published = {row['venue_id']: row for row in rows}
    highlighted_ids = set()
    for key in keys:
        hold, correction = holds[key], history[key]
        observations, candidates = hold['observations'], hold['candidates']
        if (hold.get('reviewed_pairs') or observations.keys() != {key} or len(observations[key]) != 1
                or venue_key(observations[key][0]) != key or len(candidates) != 1):
            continue
        identifier, candidate = next(iter(candidates.items()))
        row = published.get(identifier)
        if row is None or candidate['published'] is not True or candidate['listing'] != listing_fields(row):
            continue
        entry = registry['venues'][identifier]
        aliases = dict.fromkeys(entry['aliases'], identifier)
        if not documented_postcode_correction(key, correction, aliases):
            continue
        corrected_key = venue_key(dict(correction['observation'], postcode=correction['postcode']))
        if venue_key(row) == entry['current_key'] == corrected_key and corrected_key in aliases:
            highlighted_ids.add(identifier)
    return highlighted_ids


def build_bundle(rows, metadata, postcodes, ledger, notices=None, registry=None):
    from google_listings import public_link, same_premises
    locations = {}
    business_owners = {}
    redirects = checked_redirects(registry) if registry else {}
    carried = {record['survivor'] for record in redirects.values() if 'survivor_entry' in record}
    highlighted = set(metadata.get('new_or_returning', []))
    highlighted_ids = held_postcode_highlights(rows, registry, highlighted) if registry else set()
    if registry:
        highlighted.update(venue_key(dict(item['observation'], postcode=item['postcode']))
                           for key, item in registry.get('pdf_postcode_corrections', {}).items()
                           if key in highlighted)
    for row in rows:
        record = ledger['records'][venue_key(row)]
        precision = record['display_precision']
        point = record if precision == 'venue' else postcodes.get(row['postcode'])
        if not point_valid(point or {}):
            raise ValueError(f'{venue_key(row)}: no usable {precision} location')
        locations[row['venue_id']] = {'lat': point['lat'], 'lng': point['lng'], 'precision': precision}
        if registry:
            entry = registry['venues'][row['venue_id']]
            counterpart = redirect_counterpart(row, redirects)
            listing = entry.get('google_listing')
            search_aliases = {alias for review in same_postcode_identity_reviews(row, entry)
                              for alias in review.get('search_aliases', []) if isinstance(alias, str) and alias.strip()}
            if row['venue_id'] in carried and counterpart:
                search_aliases.add(counterpart['pub_name'])
            if search_aliases:
                locations[row['venue_id']]['search_aliases'] = sorted(search_aliases)
            link = public_link(row, listing)
            if not link and counterpart:
                link = public_link(counterpart, listing)
            if not link and listing:
                # The existing named listing is still bound to the same reviewed premises.
                for review in same_postcode_identity_reviews(row, entry):
                    if (review.get('preserve_premises_review') is True and all(listing.get(f) for f in ('pub_name', 'place_name', 'postcode'))
                            and venue_key(listing) == review['previous_key']):
                        link = public_link(listing, listing)
                        break
            if link:
                identifier = listing.get('maps_url') or link['place_id']
                business_owners.setdefault(identifier, []).append(row['venue_id'])
                locations[row['venue_id']]['google_listing'] = link
        if venue_key(row) in highlighted or row['venue_id'] in highlighted_ids:
            locations[row['venue_id']]['new_or_returning'] = True
        fallback = postcodes.get(row['postcode'])
        if not point_valid(fallback or {}):
            raise ValueError(f'{venue_key(row)}: postcode fallback is invalid or unavailable')
        locations[row['venue_id']]['postcode_location'] = fallback
        if precision == 'venue':
            locations[row['venue_id']]['premises_precision'] = record.get('premises_precision', 'reference')
            if record.get('visitor_hint'):
                locations[row['venue_id']]['visitor_hint'] = record['visitor_hint']
            locations[row['venue_id']]['checked_at'] = max(e['checked_at'] for e in active_evidence(record))
            address = directions_address(record)
            if registry and (approval := (named_marker_approval(row, entry)
                                          or (counterpart and named_marker_approval(counterpart, entry)))):
                address = approval['previous_directions']
            if address:
                locations[row['venue_id']]['directions_address'] = address
        if registry and (address := (reviewed_directions_address(row, entry)
                                     or (counterpart and reviewed_directions_address(counterpart, entry)))):
            locations[row['venue_id']]['directions_address'] = address
        if record.get('metadata_issue'):
            locations[row['venue_id']]['metadata_issue'] = record['metadata_issue']
        if record.get('alternate_name'):
            locations[row['venue_id']]['alternate_name'] = record['alternate_name']
    for owners in business_owners.values():
        if any(not same_premises(registry['venues'][owners[0]], registry['venues'][key]) for key in owners[1:]):
            for key in owners:
                locations[key].pop('google_listing', None)
    payload = {'schema_version': 1, 'metadata': metadata, 'rows': rows, 'locations': locations,
               'max_evidence_age_days': MAX_EVIDENCE_AGE_DAYS}
    if redirects.keys() & locations.keys():
        raise ValueError('A retired permanent venue ID is still published')
    aliases = {retired: item['survivor'] for retired, item in redirects.items()
               if item['survivor'] in locations}
    if aliases:
        payload['venue_id_aliases'] = aliases
    if notices is not None:
        if notices.get('schema_version') != 1 or not isinstance(notices.get('notices'), list) or not isinstance(notices.get('manual_hides'), list):
            raise ValueError('Invalid curated trading notice manifest')
        hidden = set(notices['manual_hides'])
        visible = {}
        seen = set()
        for notice in notices['notices']:
            identifier = notice['venue_id']
            if identifier in seen or not isinstance(notice.get('text'), str) or not notice['text'].strip():
                raise ValueError(f'Invalid or duplicate trading notice: {identifier}')
            for field in ('published_at', 'review_by'):
                if field == 'review_by' and field not in notice:
                    continue
                value = notice.get(field)
                try:
                    valid_date = isinstance(value, str) and date.fromisoformat(value).isoformat() == value
                except ValueError:
                    valid_date = False
                if not valid_date:
                    raise ValueError(f'Invalid trading notice {field}: {identifier}')
            if 'review_by' in notice and notice['review_by'] < notice['published_at']:
                raise ValueError(f'Trading notice review precedes publication: {identifier}')
            seen.add(identifier)
            if identifier in locations and identifier not in hidden:
                visible[identifier] = notice
        payload['trading_notices'] = visible
    payload['release_id'] = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return payload


def write_release(root, rows, registry, metadata, postcodes, *, source_root=None, direct_postcodes=None):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    source_notices = Path(source_root or root) / 'trading-notices.json'
    notices = read_json(source_notices)
    if source_root and source_notices.exists() and source_notices.resolve() != (root / source_notices.name).resolve():
        (root / source_notices.name).write_bytes(source_notices.read_bytes())
    from apply_closed_reviews import apply_decisions
    decisions = read_json(Path(source_root or root) / 'audit/closed-review-decisions.json', {})
    apply_decisions(registry, decisions)
    ledger = build_ledger(rows, registry)
    from location_review import build_review
    registry['location_review'] = build_review(rows, registry, ledger)
    write_json(root / 'location-review.json', registry['location_review'])
    venues = {venue_key(row): {k: v for k, v in registry['venues'][row['venue_id']]['verified_pin'].items() if k in ('lat', 'lng', 'source')}
              for row in rows if registry['venues'][row['venue_id']].get('verified_pin')}
    write_rows(root / 'pubs.csv', rows)
    write_json(root / 'venue-registry.json', registry)
    write_json(root / 'directory-meta.json', metadata)
    postcode_cache = {'coordinates': postcodes, 'unmapped_postcodes': []}
    if direct_postcodes is None:
        previous_cache = read_json(Path(source_root or root) / 'pub-coordinates.json', {})
        direct_postcodes = {code for code in direct_postcode_lookups(previous_cache)
                            if postcodes.get(code) == previous_cache['coordinates'][code]}
    if direct := sorted(postcodes.keys() & direct_postcodes):
        postcode_cache['direct_lookup_postcodes'] = direct
    write_json(root / 'pub-coordinates.json', postcode_cache)
    write_json(root / 'venue-coordinates.json', {'venues': venues, 'unresolved_venues': [k for k, r in ledger['records'].items() if r['display_precision'] != 'venue']})
    write_json(root / 'coordinate-verification.json', ledger)
    write_json(root / 'directory-release.json', build_bundle(rows, metadata, postcodes, ledger, notices, registry))
    return ledger


def validate_release(root, previous_root=None, allow_review_downgrades=False, allow_expired=False):
    root = Path(root)
    rows = read_rows(root / 'pubs.csv')
    registry = read_json(root / 'venue-registry.json')
    metadata = read_json(root / 'directory-meta.json')
    postcode_cache = read_json(root / 'pub-coordinates.json')
    postcodes = postcode_cache['coordinates']
    ledger = read_json(root / 'coordinate-verification.json')
    bundle = read_json(root / 'directory-release.json')
    errors = []
    try:
        direct_postcode_lookups(postcode_cache)
    except ValueError as error:
        errors.append(str(error))
    try:
        redirects = checked_redirects(registry)
    except (ValueError, TypeError, KeyError) as error:
        return [f'Reviewed venue redirects: {error}']
    review = read_json(root / 'location-review.json')
    if review != registry.get('location_review') or review is None:
        errors.append('Location review register is missing or disagrees with the registry')
    elif not allow_expired:
        expected = {record['venue_id'] for record in ledger['records'].values() if record['display_precision'] != 'venue'}
        tracked = {identifier for identifier, record in review['records'].items() if record['active'] and record['unverified']}
        if expected != tracked:
            errors.append('Unverified locations are missing from the active review register')
    from location_review import pending_pdf_duplicates, pending_pdf_identities, pending_pdf_postcodes
    if review is not None and review.get('pdf_duplicate_reviews', {}) != pending_pdf_duplicates(registry):
        errors.append('PDF duplicate questions disagree with the registry evidence')
    if review is not None and review.get('pdf_postcode_reviews', {}) != pending_pdf_postcodes(registry):
        errors.append('PDF postcode questions disagree with the registry evidence')
    if review is not None and review.get('pdf_identity_reviews', {}) != pending_pdf_identities(registry):
        errors.append('PDF identity questions disagree with the registry evidence')
    ids = [row.get('venue_id') for row in rows]
    if not all(ids) or len(ids) != len(set(ids)):
        errors.append('Permanent venue IDs are missing or duplicated')
    keys = [venue_key(row) for row in rows]
    if len(keys) != len(set(keys)):
        errors.append('Duplicate venue identities in candidate directory')
    if any(identifier not in registry['venues'] for identifier in ids):
        return errors + ['Directory references a missing registry venue']
    owned_aliases = {}
    for identifier, entry in registry['venues'].items():
        for alias in entry['aliases']:
            if alias in owned_aliases and owned_aliases[alias] != identifier:
                errors.append(f'{alias}: multiple permanent IDs claim the same identity')
            owned_aliases[alias] = identifier
    for row in rows:
        entry = registry['venues'][row['venue_id']]
        key = venue_key(row)
        if entry['current_key'] != key or (key not in entry['aliases'] and not redirect_counterpart(row, redirects)):
            errors.append(f'{row["venue_id"]}: registry does not agree with listing identity')
        if any(entry['listing'].get(field, '') != row.get(field, '') for field in FIELDS):
            errors.append(f'{row["venue_id"]}: registry listing metadata does not match the CSV')
        if entry.get('verified_pin') and not point_valid(entry['verified_pin']):
            errors.append(f'{row["venue_id"]}: invalid stored venue coordinate')
    expected = build_ledger(rows, registry, allow_expired=allow_expired)
    if ledger != expected:
        errors.append('Verification ledger does not match the candidate registry and listings')
    venues = read_json(root / 'venue-coordinates.json', {'venues': {}})['venues']
    overrides = read_json(root / 'venue-coordinate-overrides.json', {'venues': {}})['venues']
    for row in rows:
        pin = registry['venues'][row['venue_id']].get('verified_pin') or {}
        review = pin.get('premises_review')
        counterpart = redirect_counterpart(row, redirects)
        reviewed_rows = (row, counterpart) if counterpart else (row,)
        if review is not None and (not isinstance(review, dict) or any(
                review.get('venue_key') == venue_key(label) and not premises_review_valid(label, pin)
                for label in reviewed_rows)):
            errors.append(f"{row['venue_id']}: incomplete or stale evidence for reviewed premises")
    for key, record in expected['records'].items():
        if record['display_precision'] == 'venue':
            rendered = overrides.get(key) or venues.get(key)
            if not rendered or rendered.get('lat') != record['lat'] or rendered.get('lng') != record['lng']:
                errors.append(f'{key}: stored coordinate differs from the evidence-backed pin')
            postcodes_match = lambda left, right: str(left).replace(' ', '').upper() == str(right).replace(' ', '').upper()
            issue = record.get('metadata_issue', {})
            accepted_postcodes = [record['postcode']]
            if issue.get('listed') == record['postcode'] and issue.get('source_url'):
                accepted_postcodes.append(issue.get('reference', ''))
            if not any(any(postcodes_match(e.get('reference_postcode'), pc) for pc in accepted_postcodes) for e in active_evidence(record)):
                errors.append(f'{key}: coordinate evidence belongs to a different address')
    try:
        if bundle != build_bundle(rows, metadata, postcodes, expected, read_json(root / 'trading-notices.json'), registry):
            errors.append('Map release does not match candidate listings, evidence and coordinates')
    except (ValueError, TypeError, KeyError) as error:
        errors.append(str(error))
    previous_rows = read_rows(Path(previous_root) / 'pubs.csv') if previous_root else []
    valid, csv_errors, _ = validate_csv(previous_rows, rows)
    errors.extend(csv_errors)
    from validate_coordinate_verification import validate as validate_coordinate_files
    errors.extend(validate_coordinate_files(root))
    if previous_root:
        old = bootstrap_registry(previous_root)
        try:
            redirects = check_transition(old, registry, previous_rows)
            additions = redirects.keys() - old.get(REDIRECTS, {}).keys()
            if old.get(REDIRECTS) and (root / 'latest-bass-directory.pdf').exists():
                old_source = Path(previous_root) / 'latest-bass-directory.pdf'
                if old_source.exists() and old_source.read_bytes() == (root / 'latest-bass-directory.pdf').read_bytes():
                    survivors = {record['survivor'] for record in old[REDIRECTS].values()}
                    if ({row['venue_id']: row for row in rows if row['venue_id'] in survivors} !=
                            {row['venue_id']: row for row in previous_rows if row['venue_id'] in survivors}):
                        raise ValueError('Unchanged PDF changed a reviewed survivor listing')
            if additions:
                archived_bundle = read_json(Path(previous_root) / 'directory-release.json')
                old_pdf = (Path(previous_root) / 'latest-bass-directory.pdf').read_bytes()
                for retired in additions:
                    record = redirects[retired]
                    if (record['locations'] != {identifier: archived_bundle['locations'][identifier]
                                                for identifier in record['observations']}
                            or record['retired_review'] != old['location_review']['records'].get(retired)
                            or record['source_sha256'] != hashlib.sha256(old_pdf).hexdigest()
                            or (root / 'latest-bass-directory.pdf').read_bytes() != old_pdf):
                        raise ValueError('New redirect differs from previous public premises, review or PDF evidence')
        except (ValueError, TypeError, KeyError) as error:
            errors.append(f'Reviewed venue redirects: {error}')
        previous_locations = read_json(Path(previous_root) / 'directory-release.json', {}).get('locations', {})
        previously_published = {row.get('venue_id') for row in previous_rows}
        for row in rows:
            identifier = row['venue_id']
            old_pin = old['venues'].get(identifier, {}).get('verified_pin')
            new_pin = registry['venues'][identifier].get('verified_pin')
            if old_pin and evidence_valid(old_pin, allow_expired=True):
                if not new_pin or not evidence_valid(new_pin, allow_expired=True):
                    reviewed = bool(new_pin and new_pin.get('review_required') and new_pin.get('review_reason'))
                    may_downgrade = allow_review_downgrades or identifier not in previously_published
                    if not may_downgrade or not reviewed:
                        errors.append(f'{identifier}: previously verified pin lost verification')
                elif (distance_metres(old_pin, new_pin) > 50 or
                      (old_pin.get('premises_review') and any(old_pin[k] != new_pin[k] for k in ('lat', 'lng')))):
                    review = new_pin.get('premises_review') or {}
                    previous = {k: old_pin[k] for k in ('lat', 'lng')}
                    latest = (registry['venues'][identifier].get('location_approvals') or [{}])[-1]
                    explicit = (latest.get('previous_pin') == old_pin and latest.get('venue_key') == venue_key(row)
                                and latest.get('approved_point') == {k: new_pin[k] for k in ('lat', 'lng')}
                                and bool(latest.get('reviewed_by') and latest.get('comment_id'))
                                and str(latest.get('review_url', '')).startswith('https://github.com/')
                                and any(e.get('url') == latest.get('source_url') for e in active_evidence(new_pin)))
                    named = named_marker_approval(row, registry['venues'][identifier])
                    previous_location = previous_locations.get(identifier)
                    exact_named = (named and previous_location and named.get('previous_pin') == old_pin
                                   and named['google_link'] == previous_location.get('google_listing')
                                   and named['previous_directions'] == previous_location.get('directions_address'))
                    if exact_named and named.get('owner_pin'):
                        key = venue_key(row)
                        old_overrides = read_json(Path(previous_root) / 'venue-coordinate-overrides.json', {'venues': {}})['venues']
                        if previous_location.get('premises_precision') == 'site' or key in old_overrides or 'previous_override' in named:
                            exact_named = (named['owner_pin']['previous'] == previous_location and key not in overrides
                                           and 'previous_override' in named
                                           and named['previous_override'] == old_overrides.get(key))
                    if not explicit and not exact_named and not (premises_review_valid(row, new_pin) and review.get('precision') in ('building', 'site')
                            and review.get('previous_point') == previous and len({url.split('/')[2] for url in review['sources']}) >= 2):
                        errors.append(f'{identifier}: previously verified pin moved more than 50 metres or changed a premises-reviewed point; review required')
    return errors
