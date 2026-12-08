"""Stage a single proven venue effect using the existing release builders."""
import hashlib
import shutil
from pathlib import Path

from approve_location import approve, validate_google_place
from convert_pdf_to_csv import PdfReader, parse_pdf_rows
from directory_release import (FIELDS, RELEASE_FILES, read_json, read_rows, reconcile, validate_pdf_listings,
                               validate_release, venue_key, write_json, write_release)
from ingest_directory import postcode_coordinates
from trading_notice_candidate import stage as stage_trading
from venue_owner_evidence import NeedsOwner


EXTRAS = ('venue-coordinate-overrides.json', 'audit/manual-place-checks.csv', 'ingestion-decisions.json',
          'trading-notices.json', 'postcode-overrides.json')
PDF = 'latest-bass-directory.pdf'
MUTABLE = set(RELEASE_FILES) - {PDF, 'directory-meta.json'} | set(EXTRAS[:4])


def assert_only(mapping, previous, allowed, label):
    if {key for key in mapping.keys() | previous.keys() if mapping.get(key) != previous.get(key)} - allowed:
        raise ValueError(f'The candidate changes another {label}')


def stage_postcode(root, baseline, case, row, scope, postal, reply, owner, today, lookup=postcode_coordinates):
    identifier = row['venue_id']
    target = scope['postcode']
    decisions = read_json(root / 'ingestion-decisions.json')
    registry = read_json(root / 'venue-registry.json')
    rows = read_rows(root / 'pubs.csv')
    pdf = root / PDF
    pdf_hash = hashlib.sha256(pdf.read_bytes()).hexdigest()
    raw = parse_pdf_rows(PdfReader(str(pdf)), [])
    entry = registry['venues'][identifier]
    key = entry['current_key']
    url, _, corroborating = postal
    review = dict(checked_at=today.isoformat(), reviewed_by=owner, source_url=url, review_url=reply['html_url'],
                  address=scope['address'], reason='Owner approved the corroborated postcode for the same premises.')
    if corroborating:
        review['corroborating_source_url'] = corroborating
    if case['kind'] == 'pdf-postcode':
        detail = case['detail']
        incoming_key = detail['venue_key']
        hold = decisions.get('pdf_postcode_holds', {}).get(incoming_key)
        if (not hold or hold['observation']['postcode'] != target or hold['previous_key'] != key
                or details_row(raw, incoming_key) != hold['observation'] or incoming_key in decisions.get('identity_aliases', {})):
            raise NeedsOwner('address')
        del decisions['pdf_postcode_holds'][incoming_key]
        decisions.setdefault('identity_aliases', {})[incoming_key] = dict(review, previous_key=key,
            reference_postcode=target, competing_sources=[{'postcode': hold['reference_postcode'],
                                                          'source_url': hold['reference_source_url']}])
    else:
        observation = details_row(raw, key)
        if not observation or key in decisions.get('pdf_postcode_corrections', {}):
            raise NeedsOwner('address')
        decisions.setdefault('pdf_postcode_corrections', {})[key] = dict(review, pdf_sha256=pdf_hash,
            observation=observation, venue_id=identifier, postcode=target)
    projected, updated, report = reconcile(raw, registry, decisions, rows, pdf_sha256=pdf_hash)
    if report['errors']:
        raise ValueError('The exact postcode decision did not reconcile with the current PDF')
    target_row = next((item for item in projected if item['venue_id'] == identifier), {})
    if target_row != dict(row, postcode=target):
        raise ValueError('The source projection did not preserve the venue and all non-postcode fields')
    old_point = registry['venues'][identifier].get('verified_pin') or {}
    pin = updated['venues'][identifier].get('verified_pin') or {}
    if pin and not any(item.get('reference_postcode') == target for item in pin.get('evidence', [])):
        # Keep the existing coordinate's independent address provenance. The postal
        # correction is stored separately and confers no new coordinate evidence.
        prior = old_point.get('metadata_issue') or {}
        if prior.get('reference') and prior.get('source_url'):
            pin['metadata_issue'] = dict(prior, listed=target)
        else:
            old_evidence = next((item for item in pin['evidence'] if item.get('reference_postcode') == row['postcode']), None)
            if old_evidence:
                pin['metadata_issue'] = {'field': 'postcode', 'listed': target, 'reference': row['postcode'],
                                         'source_url': old_evidence['url']}
    coordinates = read_json(root / 'pub-coordinates.json')['coordinates']
    if target not in coordinates:
        found = lookup([target_row], coordinates)
        if target not in found:
            raise NeedsOwner('address')
        coordinates[target] = found[target]
    coordinates = {code: point for code, point in coordinates.items() if code in {item['postcode'] for item in projected}}
    write_json(root / 'ingestion-decisions.json', decisions)
    write_release(root, projected, updated, read_json(root / 'directory-meta.json'), coordinates, source_root=baseline)
    return target_row


def details_row(rows, key):
    matches = [{field: row[field] for field in FIELDS} for row in rows if venue_key(row) == key]
    return matches[0] if len(matches) == 1 else None


def stage(root, target, tag, case, row, scope, evidence, reply, owner, today, *, lookup=postcode_coordinates):
    identifier = row['venue_id']
    for path in (*RELEASE_FILES, *EXTRAS):
        destination = target / path
        destination.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(root / path, destination)
    previous_bundle = read_json(root / 'directory-release.json')
    previous_point = previous_bundle['locations'][identifier]
    registry = read_json(root / 'venue-registry.json')
    entry = registry['venues'][identifier]
    action = scope['action']
    if action.startswith('trading-'):
        old = tag[2]['notice']
        if 'review_by' in scope and scope['review_by'] <= today.isoformat():
            raise NeedsOwner('trading')
        source_url, wording = evidence.trading(old, row, entry, scope)
        expected = None if action == 'trading-withdraw' else dict(old, text=wording, source='Google Maps',
            source_url=source_url, published_at=today.isoformat(), review_by=scope['review_by'])
        stage_trading(target, [{'old': old, 'expected': expected}], today)
        effect = {'notice': expected}
    else:
        postal = evidence.postal(case, row, scope['address'])
        corrected = scope['postcode'] != row['postcode']
        google = evidence.google(row, scope['address'], entry) if action == 'pin' else None
        if corrected:
            row = stage_postcode(target, root, case, row, scope, postal, reply, owner, today, lookup=lookup)
        if action == 'pin':
            if not case['can_place']:
                raise NeedsOwner('marker')
            command = dict(kind='google', venue_id=identifier, lat=google['lat'], lng=google['lng'],
                           url=google['url'], reference_name=google['name'], reference_address=google['address'])
            centre = read_json(target / 'pub-coordinates.json')['coordinates'][row['postcode']]
            try:
                validate_google_place(command, row, centre)
            except ValueError as error:
                raise NeedsOwner('marker') from error
            intermediate = target / 'approved'
            approve(target, intermediate, [command], reply, owner)
            approved = read_json(intermediate / 'venue-registry.json')
            venue = approved['venues'][identifier]
            venue['google_listing'] = {key: row[key] for key in ('pub_name', 'place_name', 'postcode')} | {
                'place_id': google['place_id'], 'checked_at': today.isoformat()}
            venue['verified_pin']['evidence'][0].update(provider_place_id=google['place_id'],
                provider_url=google['provider_url'], corroborating_address_url=postal[0], corroborating_address=postal[1])
            write_release(intermediate, read_rows(intermediate / 'pubs.csv'), approved,
                          read_json(intermediate / 'directory-meta.json'),
                          read_json(intermediate / 'pub-coordinates.json')['coordinates'], source_root=root)
            for path in (*RELEASE_FILES, *EXTRAS[:2]):
                shutil.copyfile(intermediate / path, target / path)
        else:
            updated = read_json(target / 'venue-registry.json')
            updated['venues'][identifier]['reviewed_postal_address'] = {
                'venue_key': venue_key(row), 'street': scope['address'], 'postcode': row['postcode'],
                'checked_at': today.isoformat(), 'reviewed_by': owner, 'source_url': postal[0],
                'review_url': reply['html_url']}
            if postal[2]:
                updated['venues'][identifier]['reviewed_postal_address']['corroborating_source_url'] = postal[2]
            write_release(target, read_rows(target / 'pubs.csv'), updated, read_json(target / 'directory-meta.json'),
                          read_json(target / 'pub-coordinates.json')['coordinates'], source_root=root)
        point = read_json(target / 'directory-release.json')['locations'][identifier]
        coords = {key: point[key] for key in ('lat', 'lng', 'precision')}
        if google:
            if coords != {'lat': google['lat'], 'lng': google['lng'], 'precision': 'venue'}:
                raise ValueError('The candidate does not show the exact verified named pin')
        elif coords != {key: previous_point[key] for key in coords}:
            raise NeedsOwner('postcode-pin')
        if not google and point['directions_address']['street'] != scope['address']:
            raise ValueError('The candidate does not show the approved street address')
        effect = {'postcode': row['postcode'], 'point': coords}
    verify_candidate(root, target, tag, action, identifier)
    return effect


def verify_candidate(root, target, tag, action, identifier):
    changes = {path for path in (*RELEASE_FILES, *EXTRAS) if (target / path).read_bytes() != (root / path).read_bytes()}
    allowed = {'trading-notices.json', 'directory-release.json'} if tag[0] == 'trading' else MUTABLE - {'trading-notices.json'}
    if not changes or not changes <= allowed or tag[0] == 'trading' and changes != allowed:
        raise ValueError('Candidate paths exceed the named venue decision')
    old, new = (read_json(base / 'directory-release.json') for base in (root, target))
    assert_only(new, old, {'release_id', 'locations', 'trading_notices', 'rows'}, 'public bundle field')
    assert_only(new['locations'], old['locations'], set() if tag[0] == 'trading' else {identifier}, 'public venue')
    assert_only(new['trading_notices'], old['trading_notices'], {identifier} if tag[0] == 'trading' else set(), 'public notice')
    if tag[0] != 'trading':
        old_rows, new_rows = ({r['venue_id']: r for r in read_rows(base / 'pubs.csv')} for base in (root, target))
        if set(old_rows) != set(new_rows):
            raise ValueError('The candidate changes permanent venue IDs')
        assert_only(new_rows, old_rows, {identifier}, 'PDF venue row')
        assert_only(new_rows[identifier], old_rows[identifier], {'postcode'}, 'PDF field')
        for path, field in (('venue-registry.json', 'venues'), ('location-review.json', 'records')):
            before, after = (read_json(base / path)[field] for base in (root, target))
            assert_only(after, before, {identifier}, path)
        if action in ('address', 'postcode'):
            if changes & set(EXTRAS[:2]):
                raise ValueError('An address decision cannot change stored pin overrides or manual audit')
            for path, field in (('venue-coordinates.json', 'venues'), ('pub-coordinates.json', 'coordinates')):
                old_values, new_values = (read_json(base / path)[field] for base in (root, target))
                allowed_keys = ({venue_key(old_rows[identifier]), venue_key(new_rows[identifier])} if field == 'venues'
                                else {old_rows[identifier]['postcode'], new_rows[identifier]['postcode']})
                assert_only(new_values, old_values, allowed_keys, path)
            previous_pin, updated_pin = ((read_json(base / 'venue-registry.json')['venues'][identifier].get('verified_pin') or {})
                                         for base in (root, target))
            assert_only(updated_pin, previous_pin, {'metadata_issue'}, 'saved pin field')
        if 'ingestion-decisions.json' in changes:
            prior, updated = (read_json(base / 'ingestion-decisions.json') for base in (root, target))
            fields = {'pdf_postcode_corrections', 'pdf_postcode_holds', 'identity_aliases'}
            assert_only(updated, prior, fields, 'PDF decision group')
            for field in fields:
                assert_only(updated.get(field, {}), prior.get(field, {}),
                            {venue_key(old_rows[identifier]), venue_key(new_rows[identifier])}, 'PDF decision venue')
    errors = validate_release(target, root)
    errors += validate_pdf_listings(target / PDF, read_rows(target / 'pubs.csv'),
                                   read_json(target / 'directory-meta.json'), registry=read_json(target / 'venue-registry.json'))
    if errors:
        raise ValueError('Candidate failed the directory and exact PDF checks: ' + '; '.join(errors))
