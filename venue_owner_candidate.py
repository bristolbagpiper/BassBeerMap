"""Stage a single proven venue effect using the existing release builders."""
import hashlib
import shutil
from pathlib import Path

from bass_maps_assessment import PIN_REVIEW_METRES, checked_panel, visitor_approval
from convert_pdf_to_csv import PdfReader, parse_pdf_rows
from directory_release import (FIELDS, RELEASE_FILES, distance_metres, premises_review_valid, read_json, read_rows, reconcile,
                               named_marker_approval, owner_site_review, validate_pdf_listings, validate_release,
                               venue_key, write_json, write_release)
from google_listings import IDENTITY
from trading_notice_candidate import stage as stage_trading
from venue_owner_evidence import EvidenceHold, NeedsOwner, pc_in
from venue_owner_intent import REPOSITORY, digest, google_cid, original, words
from venue_owner_maps import MapsHold, publishable_maps_point


OVERRIDES = 'venue-coordinate-overrides.json'
EXTRAS = (OVERRIDES, 'audit/manual-place-checks.csv', 'ingestion-decisions.json',
          'trading-notices.json', 'postcode-overrides.json')
PDF = 'latest-bass-directory.pdf'
MUTABLE = set(RELEASE_FILES) - {PDF, 'directory-meta.json'} | {'ingestion-decisions.json', 'trading-notices.json', OVERRIDES}


def assert_only(mapping, previous, allowed, label):
    if {key for key in mapping.keys() | previous.keys() if mapping.get(key) != previous.get(key)} - allowed:
        raise ValueError(f'The candidate changes another {label}')


def stage_postcode(root, baseline, case, row, scope, postal, reply, owner, today, lookup):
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
            raise EvidenceHold('current-pdf-postcode-hold-mismatch')
        del decisions['pdf_postcode_holds'][incoming_key]
        decisions.setdefault('identity_aliases', {})[incoming_key] = dict(review, previous_key=key,
            reference_postcode=target, competing_sources=[{'postcode': hold['reference_postcode'],
                                                          'source_url': hold['reference_source_url']}])
    else:
        observation = details_row(raw, key)
        if not observation or key in decisions.get('pdf_postcode_corrections', {}):
            raise EvidenceHold('current-pdf-postcode-correction-mismatch')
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
        coordinates[target] = lookup(target)
    coordinates = {code: point for code, point in coordinates.items() if code in {item['postcode'] for item in projected}}
    write_json(root / 'ingestion-decisions.json', decisions)
    write_release(root, projected, updated, read_json(root / 'directory-meta.json'), coordinates, source_root=baseline)
    return target_row


def details_row(rows, key):
    matches = [{field: row[field] for field in FIELDS} for row in rows if venue_key(row) == key]
    return matches[0] if len(matches) == 1 else None


def stage_pin(target, root, row, pin, google, reply, owner, today):
    identifier, key = row['venue_id'], venue_key(row)
    registry = read_json(target / 'venue-registry.json')
    entry = registry['venues'][identifier]
    postcodes = read_json(target / 'pub-coordinates.json')['coordinates']
    centre = postcodes[row['postcode']]
    point = google.point if google else pin['point']
    distance = distance_metres(centre, point)
    if distance > 6000 or (pin and (distance <= 2 or distance_metres(centre, pin['fsa_point']) <= 2)):
        raise EvidenceHold('pin-does-not-establish-premises-precision')
    overrides = read_json(target / 'venue-coordinate-overrides.json')['venues']
    original = read_json(root / 'venue-registry.json')['venues'][identifier]
    if key in overrides or original['current_key'] in overrides:
        raise EvidenceHold('existing-manual-pin-override')
    review = dict(review_url=reply['html_url'], reviewed_by=owner, checked_at=today.isoformat())
    previous = entry.get('verified_pin')
    approval = dict(review, comment_id=reply['id'], previous_pin=original.get('verified_pin'),
                    approved_point=point, venue_key=key)
    if google:
        record = dict(review, source='google-maps-named-place', url=google.link, provider_premises_id=google.cid,
                      match='owner_approved_current_named_panel_and_exact_google_marker', reference_coordinate=point,
                      reference_name=google.title, reference_address=google.address, reference_postcode=row['postcode'])
        saved = previous if previous and all(previous.get(k) == value for k, value in point.items()) else {}
        entry['verified_pin'] = dict(saved, **point, source='owner-reviewed-google-maps',
                                     evidence=[record, *saved.get('evidence', [])])
        approval.update(source_url=google.link, google_link={'maps_url': google.link}, google_title=google.title,
                        google_address=google.address, google_place_id=google.place_id,
                        previous_google_listing=original.get('google_listing'))
        if conflict := entry.pop('google_conflict', None):
            approval['previous_google_conflict'] = conflict
        entry['google_listing'] = dict({k: row[k] for k in IDENTITY}, maps_url=google.link,
                                       checked_at=review['checked_at'], matched_name=google.title)
        if google.place_id:
            entry['google_listing']['observed_place_id'] = google.place_id
    else:
        camra = pin['camra']
        entry['verified_pin'] = dict(point, source='owner-reviewed-camra', evidence=[
            dict(review, source='camra', url=pin['camra_url'], provider_premises_id=pin['camra_id'],
                 match='owner_approved_point_matches_named_camra_premises', reference_coordinate=point,
                 reference_name=camra['name'], reference_address=camra['address'], reference_locality=camra['locality'],
                 reference_postcode=row['postcode']),
            dict(review, source='food-standards-agency', url=pin['fsa_url'], provider_premises_id=pin['fsa_id'],
                 match='same_named_street_address_and_nearby_premises_point', reference_coordinate=pin['fsa_point'],
                 reference_name=pin['fsa_name'], reference_address=camra['address'], reference_postcode=row['postcode']),
        ])
        approval['source_url'] = pin['camra_url']
    entry.setdefault('location_approvals', []).append(approval)
    write_release(target, read_rows(target / 'pubs.csv'), registry, read_json(target / 'directory-meta.json'),
                  postcodes, source_root=root)


def stage(root, target, tag, case, row, scope, evidence, reply, owner, today):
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
    if tag[0] == 'maps-audit':
        effect = stage_maps(target, root, row, scope, evidence, reply, owner, today, registry, previous_point)
    elif action.startswith('trading-'):
        old = tag[2]['notice']
        if 'review_by' in scope and scope['review_by'] <= today.isoformat():
            raise NeedsOwner('trading')
        source_url, wording, evidence_date = evidence.trading(old, row, entry, scope, today)
        expected = None if action == 'trading-withdraw' else dict(old, text=wording, source='CAMRA',
            source_url=source_url, published_at=today.isoformat(), review_by=scope['review_by'])
        stage_trading(target, [{'old': old, 'expected': expected}], today)
        effect = {'notice': expected, 'source_url': source_url, 'evidence_date': evidence_date}
    else:
        pin = google = None
        if action == 'pin':
            if not case['can_place'] and not scope.get('google_cid'):
                raise EvidenceHold('verified-pin-requires-dedicated-review')
            if scope['pin_source'] == 'google':
                google = evidence.google_pin(row, entry, scope, previous_point.get('google_listing') or {}, registry)
                postal = (google.link, google.address, '')
            else:
                pin = evidence.pin(case, row, entry, scope)
                postal = (pin['camra_url'], pin['camra']['address'], pin['fsa_url'])
        else:
            postal = evidence.postal(case, row, scope['address'])
        corrected = scope['postcode'] != row['postcode']
        if corrected:
            row = stage_postcode(target, root, case, row, scope, postal, reply, owner, today,
                                 evidence.postcode_point)
        if pin or google:
            stage_pin(target, root, row, pin, google, reply, owner, today)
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
        if pin or google:
            if coords != dict(google.point if google else pin['point'], precision='venue'):
                raise ValueError('The candidate does not show the exact approved premises point')
        elif coords != {key: previous_point[key] for key in coords}:
            raise NeedsOwner('postcode-pin')
        if not (pin or google) and point['directions_address']['street'] != scope['address']:
            raise ValueError('The candidate does not show the approved street address')
        effect = {'postcode': row['postcode'], 'point': coords}
        if google:
            link = {'maps_url': google.link}
            if point.get('google_listing') != link:
                raise EvidenceHold('candidate-named-google-link-not-published')
            effect['google_link'] = link
    verify_candidate(root, target, tag, action, identifier)
    return effect


def stage_maps(target, root, row, scope, evidence, reply, owner, today, registry, previous):
    identifier = row['venue_id']
    entry = registry['venues'][identifier]
    action = scope['action']
    if action == 'maps-owner-pin':
        return stage_owner_pin(target, root, row, scope, evidence, reply, owner, today, registry, previous)
    if action not in ('maps-directions', 'maps-link', 'maps-point') or not reply or not owner:
        raise EvidenceHold('unsupported-maps-audit-publication')
    if scope.get('pin_review'):
        from bass_pin_review import duplicate_leads

        bundle = read_json(root / 'directory-release.json')
        if any(identifier in pair for pair in duplicate_leads(bundle, registry, {})):
            raise EvidenceHold('pin-review-has-an-unresolved-duplicate-lead')
    if action != 'maps-directions' and not google_cid(scope.get('cid')):
        raise EvidenceHold('maps-audit-publication-requires-an-exact-cid')
    review = dict(checked_at=today.isoformat(), reviewed_by=owner, review_url=reply['html_url'])
    if action != 'maps-directions' or 'named_place' in scope or 'street' not in scope:
        try:
            google, panel = checked_panel(evidence, row, previous, entry, registry, scope.get('cid'), full=True)
        except MapsHold as error:
            raise EvidenceHold(str(error)) from error
        if 'named_place' in scope and digest(visitor_approval(google)) != scope['named_place']:
            raise EvidenceHold('the-named-maps-proposal-changed')
    if action == 'maps-directions':
        if 'street' in scope:
            proof = {'street': scope['street'], 'postcode': scope['postcode']}
        else:
            address = scope['address']
            if (not panel['street'] or pc_in(address) != panel['postcode']
                    or words(address.split(',')[0]) != words(panel['street'])):
                raise EvidenceHold('maps-directions-reply-differs-from-checked-panel')
            proof = {key: panel[key] for key in ('street', 'postcode')}
        review.update(source_url=reply['html_url'], scope='maps-directions')
        if 'named_place' in scope or 'street' not in scope:
            if proof != {key: panel[key] for key in proof}:
                raise EvidenceHold('maps-directions-reply-differs-from-checked-panel')
            review['google_panel'] = panel
        entry['reviewed_postal_address'] = dict(review, venue_key=venue_key(row), street=proof['street'],
                                              postcode=proof['postcode'], directory_postcode=row['postcode'])
        expected = {'directions_address': {'street': proof['street'], 'postcode': proof['postcode'],
                                           'checked_at': review['checked_at'], 'owner_reviewed': True,
                                           'directory_postcode': row['postcode']}}
    elif action in ('maps-link', 'maps-point'):
        public_link = previous.get('google_listing') or {}
        review['source_url'] = google.link
        expected = {'google_listing': {'maps_url': google.link}}
        approval = dict(
            review, google_link=expected['google_listing'], google_title=google.title, google_address=google.address,
            google_postcode=panel['postcode'], google_point=google.point, google_place_id=google.place_id,
            previous_google_listing=entry.get('google_listing'))
        if action == 'maps-link':
            entry.setdefault('maps_link_approvals', []).append(approval)
            entry['google_listing'] = dict({key: row[key] for key in IDENTITY}, maps_url=google.link,
                                           checked_at=review['checked_at'], matched_name=google.title)
            if google.place_id:
                entry['google_listing']['observed_place_id'] = google.place_id
        else:
            if public_link != expected['google_listing'] or not publishable_maps_point(target, row, google.point):
                raise EvidenceHold('maps-point-must-match-the-current-link-and-respect-existing-override')
            previous_pin = entry.get('verified_pin') or {}
            if scope.get('pin_review'):
                if (scope.get('named_place') != digest(visitor_approval(google))
                        or distance_metres(previous, google.point) <= PIN_REVIEW_METRES
                        or panel['postcode'] != row['postcode'] or previous.get('premises_precision') in ('building', 'site')
                        or 'visitor_hint' in previous):
                    raise EvidenceHold('named-marker-no-longer-supports-a-pin-only-change')
                approval.update(venue_key=venue_key(row), comment_id=reply['id'],
                                previous_directions=previous.get('directions_address'))
                expected.update(checked_at=review['checked_at'], premises_precision='reference')
            entry.setdefault('maps_point_approvals', []).append(dict(approval, previous_pin=previous_pin))
            entry['verified_pin'] = dict(google.point, source='owner-reviewed-google-maps', evidence=[
                dict(review, source='google-maps-named-place', url=google.link, provider_premises_id=google.cid,
                     match='owner_approved_current_named_panel_and_exact_google_marker',
                     reference_coordinate=google.point, reference_name=google.title, reference_address=google.address,
                     reference_postcode=panel['postcode'])])
            if previous_pin.get('metadata_issue'):
                entry['verified_pin']['metadata_issue'] = previous_pin['metadata_issue']
            expected.update(google.point, precision='venue')
    rows = read_rows(target / 'pubs.csv')
    metadata = read_json(target / 'directory-meta.json')
    coordinates = read_json(target / 'pub-coordinates.json')['coordinates']
    write_release(target, rows, registry, metadata, coordinates, source_root=root)
    location = read_json(target / 'directory-release.json')['locations'][identifier]
    if location != dict(previous, **expected) or read_rows(target / 'pubs.csv') != read_rows(root / 'pubs.csv'):
        raise EvidenceHold('maps-audit-candidate-exceeds-approved-field')
    old = read_json(root / 'venue-registry.json')['venues'][identifier]
    allowed = {'maps-directions': {'reviewed_postal_address'}, 'maps-link': {'google_listing', 'maps_link_approvals'},
               'maps-point': {'verified_pin', 'maps_point_approvals'}}[action]
    assert_only(entry, old, allowed, 'Maps review venue field')
    return expected


def stage_owner_pin(target, root, row, scope, evidence, reply, owner, today, registry, previous):
    from decimal import Decimal

    from bass_maps_owner_pin import (SUGGESTED, coordinates, fresh_panel, reference_override, same_destination,
                                     site_baseline, site_override)

    entry = registry['venues'][row['venue_id']]
    pin = entry['verified_pin']
    panel, seal = scope['panel'], scope['owner_pin']
    point = scope['point']
    has_listing = bool(previous.get('google_listing') or entry.get('google_listing'))
    premises = pin.get('premises_review')
    site = previous.get('premises_precision') == 'site'
    overrides = read_json(target / OVERRIDES)
    key = venue_key(row)
    old_override = overrides['venues'].get(key)
    retire_override = 'previous_override' in scope
    if site:
        camra = site_baseline(row, previous, entry, panel)
        if (not camra or not SUGGESTED.fullmatch(reply['body'].strip())
                or coordinates(reply['body']) != tuple(Decimal(str(point[axis])) for axis in ('lat', 'lng'))
                or 'previous_override' not in scope or scope['previous_override'] != old_override
                or (key in overrides['venues'] and not site_override(old_override, pin, camra))):
            raise EvidenceHold('explicit-site-pin-baseline-or-override-changed')
    elif retire_override and (scope['previous_override'] != old_override
                              or not reference_override(row, previous, entry, panel, old_override)
                              or coordinates(reply['body']) != tuple(Decimal(str(point[axis])) for axis in ('lat', 'lng'))):
        raise EvidenceHold('explicit-reference-pin-fallback-or-baseline-changed')
    if (not original(reply) or owner != REPOSITORY.split('/')[0]
            or previous != seal['previous'] or (has_listing and not same_destination(row, previous, entry, panel))
            or (not site and 'premises_review' in pin and (not has_listing or not premises_review_valid(row, pin)
                or premises['precision'] != 'reference' or previous.get('premises_precision') != 'reference'
                or premises.get('visitor_hint')))
            or point != panel['marker']):
        raise EvidenceHold('explicit-pin-baseline-or-override-changed')
    try:
        fresh_panel(evidence, row, previous, entry, registry, panel)
    except MapsHold as error:
        raise EvidenceHold(str(error)) from error
    if retire_override and old_override is not None:
        del overrides['venues'][key]
        write_json(target / OVERRIDES, overrides)
    if not publishable_maps_point(target, row, point):
        raise EvidenceHold('explicit-pin-baseline-or-override-changed')
    review = dict(checked_at=today.isoformat(), reviewed_by=owner, review_url=reply['html_url'],
                  source_url=panel['link'])
    approval = dict(review, owner_pin=seal, previous_pin=pin, comment_id=reply['id'], venue_key=venue_key(row),
                    google_title=panel['name'], google_address=panel['address'], google_postcode=panel['postcode'],
                    google_point=point, google_place_id=panel['place_id'])
    if has_listing:
        approval.update(google_link=previous['google_listing'], previous_directions=previous['directions_address'])
    if retire_override:
        approval['previous_override'] = old_override
    entry.setdefault('maps_point_approvals', []).append(approval)
    # The full panel address belongs to the decision receipt. It supplies no new directions evidence.
    observed = dict(review, source='google-maps-named-place', url=panel['link'], provider_premises_id=panel['cid'],
                    match='owner_approved_current_named_panel_and_exact_google_marker', reference_coordinate=point,
                    reference_name=panel['name'], reference_postcode=panel['postcode'])
    entry['verified_pin'] = dict(pin, **point, source='owner-reviewed-google-maps',
                                 evidence=[*pin['evidence'], observed])
    if site:
        entry['verified_pin']['premises_review'] = owner_site_review(approval)
    elif premises:
        # The reference review describes the old coordinates in previous_pin.
        entry['verified_pin'].pop('premises_review')
    metadata = read_json(target / 'directory-meta.json')
    rows = read_rows(target / 'pubs.csv')
    coordinates = read_json(target / 'pub-coordinates.json')['coordinates']
    write_release(target, rows, registry, metadata, coordinates, source_root=root)
    expected = dict(point, checked_at=review['checked_at'])
    if read_json(target / 'directory-release.json')['locations'][row['venue_id']] != dict(previous, **expected):
        raise EvidenceHold('explicit-pin-candidate-changes-other-public-venue-fields')
    old = read_json(root / 'venue-registry.json')['venues'][row['venue_id']]
    assert_only(entry, old, {'verified_pin', 'maps_point_approvals'}, 'explicit pin registry field')
    return expected


def verify_candidate(root, target, tag, action, identifier):
    changes = {path for path in (*RELEASE_FILES, *EXTRAS) if (target / path).read_bytes() != (root / path).read_bytes()}
    allowed = {'trading-notices.json', 'directory-release.json'} if tag[0] == 'trading' else MUTABLE - {'trading-notices.json', OVERRIDES}
    if tag[0] == 'maps-audit' and action != 'maps-point':
        allowed = {'venue-registry.json', 'directory-release.json'}
    if tag[0] == 'maps-audit' and action == 'maps-owner-pin':
        allowed |= {'venue-coordinates.json', 'coordinate-verification.json', 'location-review.json', OVERRIDES}
    if (not changes or not changes <= allowed
            or tag[0] == 'trading' and changes != allowed):
        raise ValueError('Candidate paths exceed the named venue decision')
    old, new = (read_json(base / 'directory-release.json') for base in (root, target))
    assert_only(new, old, {'release_id', 'locations', 'trading_notices', 'rows'}, 'public bundle field')
    assert_only(new['locations'], old['locations'], set() if tag[0] == 'trading' else {identifier}, 'public venue')
    assert_only(new['trading_notices'], old['trading_notices'], {identifier} if tag[0] == 'trading' else set(), 'public notice')
    if tag[0] == 'maps-audit' and action == 'maps-owner-pin':
        if new['rows'] != old['rows']:
            raise ValueError('The explicit pin candidate changes a directory row')
        before, after = (read_json(base / 'coordinate-verification.json')['records'] for base in (root, target))
        row = next(row for row in old['rows'] if row['venue_id'] == identifier)
        key = venue_key(row)
        assert_only(after, before, {key}, 'coordinate evidence record')
        if OVERRIDES in changes:
            from bass_maps_owner_pin import site_baseline, site_override

            previous, current = (read_json(base / OVERRIDES) for base in (root, target))
            old_entry, entry = (read_json(base / 'venue-registry.json')['venues'][identifier] for base in (root, target))
            approval = named_marker_approval(row, entry) or {}
            prior = old['locations'][identifier]
            override = previous['venues'].get(key)
            # The archived directions and panel address supply the same premises checked at staging.
            panel = dict(cid=(approval.get('source_url') or '').partition('?cid=')[2],
                         link=approval.get('source_url'), name=approval.get('google_title'),
                         postcode=approval.get('google_postcode'), address=approval.get('google_address'),
                         street=prior['directions_address']['street'])
            if (not approval or override is None or approval.get('previous_pin') != old_entry['verified_pin']
                    or (approval.get('owner_pin') or {}).get('previous') != prior
                    or approval.get('previous_override') != override
                    or (prior.get('premises_precision') == 'site'
                        and not site_override(override, old_entry['verified_pin'], site_baseline(row, prior, old_entry, panel)))
                    or new['locations'][identifier] != dict(prior, **approval['google_point'], checked_at=approval['checked_at'])
                    or current != dict(previous, venues={k: value for k, value in previous['venues'].items() if k != key})):
                raise ValueError('The explicit pin candidate must retire exactly its archived automated override')
    if tag[0] != 'trading':
        old_rows, new_rows = ({r['venue_id']: r for r in read_rows(base / 'pubs.csv')} for base in (root, target))
        if set(old_rows) != set(new_rows):
            raise ValueError('The candidate changes permanent venue IDs')
        assert_only(new_rows, old_rows, {identifier}, 'PDF venue row')
        assert_only(new_rows[identifier], old_rows[identifier], {'postcode'}, 'PDF field')
        for path, field in (('venue-registry.json', 'venues'), ('location-review.json', 'records')):
            before, after = (read_json(base / path)[field] for base in (root, target))
            assert_only(after, before, {identifier}, path)
        old_row, new_row = old_rows[identifier], new_rows[identifier]
        for path, field, allowed_keys in (
                ('venue-coordinates.json', 'venues', {venue_key(old_row), venue_key(new_row)}),
                ('pub-coordinates.json', 'coordinates',
                 {old_row['postcode'], new_row['postcode']} if old_row['postcode'] != new_row['postcode'] else set())):
            old_values, new_values = (read_json(base / path)[field] for base in (root, target))
            assert_only(new_values, old_values, allowed_keys, path)
        if action in ('address', 'postcode'):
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
