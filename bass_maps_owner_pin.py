"""The explicit coordinate reply to a recorded named Maps comparison."""

from datetime import date, timedelta
import json
from decimal import Decimal
import re
from subprocess import run

from bass_maps_assessment import (DIRECTIONS, FULL_POSTCODE, PIN_REVIEW_METRES, checked_panel, locality_name,
                                  published_details, same_street, street_parts, street_text)
from bass_maps_case_evidence import link, literal, source
from bass_maps_case_intake import issue_comment
from bass_maps_cases import parse_utc
from bass_maps_followthrough import SETTLED, journal_comment, journal_states, known_reference
from directory_release import (RELEASE_FILES, active_evidence, distance_metres, named_marker_approval,
                               point_valid, premises_review_valid, read_json, venue_key)
from google_listings import norm, public_link
from request_pages_release import ASSET_PATHS, LIVE_URL, PagesReleaseError, _git_bytes
from venue_owner_intent import OWNER_ID, POSTCODE, RECEIPT, body_hash, bot, digest, latest_owner, receipt_key, receipts
from venue_owner_maps import MapsHold, cid_url, publishable_maps_point, verify_pin_only


ACTION = 'maps-owner-pin'
PIN = r'(?:the )?(?:(?:saved|published|map|directory) )?pin(?: location)?'
PAIR = r'([+-]?[0-9]{1,3}\.[0-9]{1,16}) *, *([+-]?[0-9]{1,3}\.[0-9]{1,16})'
EXPLICIT = re.compile(
    rf'(?:yes, +)?(?:please +)?(?:use (?:the coordinates )?{PAIR}(?: (?:as|for) {PIN})?|'
    rf'(?:set|move|put|place) {PIN} (?:at|to) {PAIR}|'
    rf'(?:i want {PIN} at|{PIN} should be(?: at)?) {PAIR})'
    r'(?:,? please)?[.!]?', re.I)
SUGGESTED = re.compile(rf'approve suggested pin {PAIR}', re.I)
SITE_FIELDS = dict(directory_postcode='source_preserved', maps_link='evidence_retained',
                   maps_name='primary_agrees', maps_point='checked_marker_disagreement',
                   postal_directions='source_preserved')


def coordinates(body):
    match = SUGGESTED.fullmatch(body.strip()) or EXPLICIT.fullmatch(re.sub(r'[ \t]+', ' ', body.strip()))
    return tuple(Decimal(value) for value in match.groups() if value is not None) if match else None


def original_reply(workflow, found):
    import bass_maps_owner as owner

    issue, _, comments, *_ = found
    reply = latest_owner(issue, comments)
    if (reply and coordinates(reply['body']) and type(reply['user']['id']) is int
            and 0 < reply['id'] < 2**53 and isinstance(reply.get('node_id'), str) and reply['node_id']
            and 'performed_via_github_app' in reply and reply['performed_via_github_app'] is None
            and not any((item.get('user') or {}).get('id') == OWNER_ID and
                        owner.comment_order(item) > owner.comment_order(reply) for item in comments)
            and owner.verified_original(workflow, issue, reply)):
        return reply
    return None


def comment_proof(comment):
    proof = {key: comment.get(key) for key in ('id', 'node_id', 'body', 'user', 'created_at', 'updated_at',
                                              'html_url', 'issue_url', 'performed_via_github_app')}
    user, app = proof['user'], proof['performed_via_github_app']
    if (isinstance(user, dict) and type(user.get('id')) is int and bot(user)
            and isinstance(app, dict) and type(app.get('id')) is int and app['id'] == 15368
            and app.get('slug') == 'github-actions' and isinstance(app.get('node_id'), str) and app['node_id'].strip()
            and isinstance(app.get('client_id'), str)):
        # GitHub lists this Actions app field but omits it on the single-comment endpoint.
        proof['performed_via_github_app'] = {key: value for key, value in app.items() if key != 'client_id'}
    return proof


def exact_bot(workflow, issue, comment):
    return (bot(comment.get('user')) and comment.get('created_at') == comment.get('updated_at')
            and issue_comment(comment) == issue['number']
            and comment_proof(workflow.api.request('GET', f'/comments/{comment["id"]}')) == comment_proof(comment)
            and workflow.api.unedited(comment))


def pending_comments(comments, reply):
    marker = re.compile(rf'^<!-- bass-maps-ai:[a-z0-9.-]+:[a-z0-9.-]+:pending:{reply["id"]}:', re.M)
    return [item for item in comments if marker.search(item['body'])]


def stale_receipt(workflow, issue, comments, reply, queued):
    from bass_maps_interpretation import Thread, audit, pending

    thread = Thread(issue, comments, reply, '', {})
    parsed = pending(comments, reply, thread.key)
    if not parsed:
        return None
    head, binding = parsed
    marker = re.compile(r'^<!-- bass-maps-ai:[a-z0-9.-]+:[a-z0-9.-]+:result:([a-f0-9]{64}):', re.M)
    results = [item for item in comments if
               (tokens := marker.findall(item['body'])) and
               (thread.key in tokens or (item['created_at'], item['id']) > (reply['created_at'], reply['id']))]
    expected = audit(thread, binding, 'stale', 'The case changed before interpretation could be applied. No change made. '
                     'Please confirm what you want for the current listing.')
    if (len(results) != 1 or results[0]['body'] != expected or not exact_bot(workflow, issue, results[0])
            or (results[0]['created_at'], results[0]['id']) <= (queued['created_at'], queued['id'])):
        return None
    return head, binding, digest([comment_proof(queued), comment_proof(results[0])])


def pending_proof(workflow, found, reply, *, replay, site=False):
    from bass_maps_interpretation import MARKER, evidence, named_thread, outcome, pending, reviewed_pin_release

    issue, _, comments, *_ = found
    matches = pending_comments(comments, reply)
    if not matches and not site:
        return False
    from venue_owner_candidate import EXTRAS, OVERRIDES
    if not replay or len(matches) != 1 or not exact_bot(workflow, issue, matches[0]):
        raise ValueError('original pending receipt is held')
    thread = named_thread(workflow, found, reply)
    if site:
        proof = stale_receipt(workflow, issue, comments, reply, matches[0])
        if not proof or not reviewed_pin_release(workflow, thread, *proof[:2]):
            raise ValueError('original site interpretation evidence changed')
        head, _, seal = proof
        try:
            paths = ('index.html', 'latest-bass-directory.pdf', 'audit/closed-review-decisions.json',
                     *(path for path in EXTRAS if path != OVERRIDES))
            key = venue_key(found[3])
            old, new = (json.loads(_git_bytes(commit, OVERRIDES))['venues'] for commit in (head, workflow.head))
            if (any(_git_bytes(head, path) != _git_bytes(workflow.head, path) for path in paths)
                    or (key in old) != (key in new) or old.get(key) != new.get(key)
                    or (key in new and not isinstance(new[key], dict))):
                raise ValueError('original site release inputs changed')
        except PagesReleaseError as error:
            raise ValueError('original site release inputs are unavailable locally') from error
        return seal, new.get(key)
    queued = pending(comments, reply, thread.key)
    if not queued or not matches[0]['body'].splitlines()[-1].startswith(MARKER):
        raise ValueError('original pending receipt is malformed')
    head, binding = queued
    if (evidence(workflow, thread, head) != binding or outcome(thread, binding, api=workflow.api)
            or (head != workflow.head and run(
                ['git', 'merge-base', '--is-ancestor', head, workflow.head], capture_output=True).returncode)):
        raise ValueError('original interpretation evidence changed')
    try:
        paths = dict.fromkeys((*RELEASE_FILES, *EXTRAS, *ASSET_PATHS, 'audit/closed-review-decisions.json'))
        if head != workflow.head and any(_git_bytes(head, path) != _git_bytes(workflow.head, path) for path in paths):
            raise ValueError('original release inputs changed')
    except PagesReleaseError as error:
        raise ValueError('original release inputs are unavailable locally') from error
    return digest(comment_proof(matches[0]))


def retained_directions(workflow, found, introduction, *, panel=None):
    """Find the authenticated postal retention already bound to these directions."""
    import bass_maps_owner as owner

    issue, state, comments, _, location, _ = found
    if state['fields']['postal_directions'] != 'owner_retained':
        return False
    history = journal_states(issue, comments, state['venue'])
    for index in range(len(history) - 1, -1, -1):
        record = history[index]
        decision = record.get('last_owner_disposition') or {}
        if decision.get('field') == 'postal_directions':
            break
    else:
        return False
    if decision.get('action') != 'retained':
        return False
    prior = next((item for item in comments if item.get('html_url') == decision.get('url')), None)
    if (not prior or latest_owner(issue, [prior]) != prior or receipt_key(issue, prior) != decision.get('owner')
            or owner.comment_order(prior) >= owner.comment_order(introduction)
            or not owner.verified_original(workflow, issue, prior)):
        return False
    first = next(i for i, item in enumerate(history[:index + 1])
                 if item.get('last_owner_disposition') == decision)
    if any(item['generation'] != state['generation'] or item['binding'] != state['binding']
           for item in history[first:]):
        return False
    if panel is not None:
        retained = history[first]
        token = owner.JOURNAL.findall(journal_comment(retained))[0]
        receipts = [item for item in comments if bot(item.get('user')) and token in owner.JOURNAL.findall(item['body'])]
        report = retained.get('google_primary') or {}
        if (retained['status'] != 'publisher_review' or retained.get('question') is not None
                or retained['fields']['postal_directions'] != 'owner_retained'
                or report.get('panels') != [panel] or report.get('problems') != []
                or len(receipts) != 1 or not exact_bot(workflow, issue, receipts[0])
                or not owner.comment_order(prior) < owner.comment_order(receipts[0]) < owner.comment_order(introduction)):
            return False
    direct = history[first].get('direct_decision') or {}
    interpreted = history[first].get('maps_ai_result') or {}
    if (panel is None and direct.get('action') == 'keep-directions'
            and direct.get('listing') == owner.listing_snapshot(found[3], location)):
        instruction = owner.direct_intent(prior['body']) or {}
        saved = location['directions_address']
        return (instruction.get('action') == 'maps-directions'
                and instruction.get('address') == f'{saved["street"]}, {saved["postcode"]}')
    if (panel is None and interpreted.get('owner') == decision['owner'] and interpreted.get('field') == 'postal_directions'
            and interpreted.get('intent') == 'maps-ai-retain'):
        return direct.get('listing') == owner.listing_snapshot(found[3], location)
    question = (history[first - 1].get('question') or {}) if first else {}
    if panel is not None:
        proposal = question.get('proposal') or {}
        if not ((proposal.get('action') == 'compare' and proposal.get('evidence') == digest(panel))
                or (proposal.get('action') == 'maps-directions' and proposal.get('postcode') == panel['postcode']
                    and proposal.get('street') == panel['street'] and proposal.get('cid') in (None, panel['cid']))):
            return False
    return (question.get('field') == 'postal_directions' and owner.question_current(found, question)
            and (opening := owner.question_introduction(comments, question))
            and exact_bot(workflow, issue, opening) and owner.comment_order(opening) < owner.comment_order(prior)
            and owner.reply_scope(prior['body'], question, location=location) ==
            {'action': 'retain', 'field': 'postal_directions'})


def pin_anchors(comments, reply):
    import bass_maps_owner as owner

    return [item for item in sorted(comments, key=owner.comment_order) if bot(item.get('user')) and (
            owner.EVIDENCE.search(item['body']) or owner.RECORD.search(item['body'])
            or '<!-- bass-pin-panel-lead:' in item['body']
            or (owner.JOURNAL.search(item['body']) and owner.comment_order(item) < owner.comment_order(reply)))]


def thread_proof(found, reply):
    from bass_maps_interpretation import issue_evidence

    issue, state, comments, *_ = found
    anchors = [(item['id'], body_hash(item['body'])) for item in pin_anchors(comments, reply)]
    return digest([issue['id'], issue_evidence(issue), state['question'], state['google_primary'],
                   state['fields'], state['material'], state['generation'], state['binding'],
                   state.get('last_owner_disposition'), state.get('direct_decision'), state.get('pin_review'),
                   state.get('google_material_hold'), anchors])


def retained_pin_review_hold(found, panel):
    """Recognize the pin producer's address-only hold and its stamped assessment."""
    from bass_pin_review import DIRECTORY_ADDRESS_HOLD, TRAILER
    from venue_inbox_maps import unpack

    issue, state, comments, _, location, _ = found
    report = state['google_primary']
    if (not state.get('pin_review') or report['outcome'] != 'google_primary_conflict'
            or report['reasons'] != [DIRECTORY_ADDRESS_HOLD] or state['material']
            or state.get('google_material_hold') is not True
            or state['fields'] != dict(directory_postcode='source_preserved', maps_link='evidence_retained',
                                      maps_name='primary_agrees', maps_point='checked_marker_disagreement',
                                      postal_directions='owner_retained')):
        return False
    _, _, suffix = unpack(issue)
    if not re.search(TRAILER, suffix):
        return False
    binding = state['binding']
    fingerprint = digest([binding, location.get('google_listing'), location['directions_address'],
                          panel, None, 'gap', DIRECTORY_ADDRESS_HOLD])
    pin = {'fingerprint': fingerprint, 'link': None}
    generation = digest(['pin-review', binding, fingerprint])
    return (state['pin_review'] == pin and state['generation'] == generation
            and any(prior.get('pin_review') == pin and prior.get('google_primary') == report
                    and prior['generation'] == generation and prior['binding'] == binding
                    and prior['status'] == 'publisher_review' and prior.get('question') is None
                    for prior in journal_states(issue, comments, state['venue'])))


def same_destination(row, location, entry, panel):
    """The saved registry and visitor destination both bind the observed CID."""
    listing = entry.get('google_listing') or {}
    expected = {'maps_url': cid_url(panel['cid'])}
    return (panel['link'] == expected['maps_url'] and location.get('google_listing') == expected
            and not listing.get('place_id') and public_link(row, listing) == expected)


def existing_cid_comparison(workflow, found, introduction, panel):
    from bass_pin_review import TRAILER
    from venue_inbox_maps import unpack

    issue, state, _, row, location, entry = found
    report = state['google_primary']
    directions = location['directions_address']
    saved, checked = (street_parts(street) for street in (directions['street'], panel['street']))
    # A registered alias may omit the house number from its rendered address.
    # Bind it to the already approved destination and the retained numbered street.
    alias = (entry.get('google_listing') or {}).get('matched_name') == panel['name']
    omitted_number = bool(saved and checked and alias and saved[0] and not checked[0])
    if (not same_destination(row, location, entry, panel) or not saved or not checked
            or not (omitted_number and re.fullmatch(r'[0-9]+[a-z]?(?: - [0-9]+[a-z]?)?', saved[0])
                    or not saved[0] and re.fullmatch(r'[0-9]+[a-z]?', checked[0]))
            or saved[1:] != checked[1:]
            or not directions['postcode'] == panel['postcode'] == row['postcode']
            or report['outcome'] != 'owner_question' or state['material'] or report['problems']
            or state['fields'] != dict(directory_postcode='source_preserved', maps_link='evidence_retained',
                                      maps_name='primary_agrees', maps_point='checked_marker_disagreement',
                                      postal_directions='owner_retained')):
        return False
    # Require the checked street and the directory town in the full address.
    # Additional postal towns may follow the directory town.
    address = panel['address']
    codes = list(FULL_POSTCODE.finditer(address))
    if len(codes) != 1 or codes[0][0] != panel['postcode'] or address[codes[0].end():] not in ('', ', UK', ', United Kingdom'):
        return False
    street, *localities = address[:codes[0].start()].strip(' ,').split(',')
    towns = [street_text(town) for town in localities]
    if (street_parts(street) != checked or not towns or towns[0] != street_text(row['place_name'].split(':')[0])
            or not all(locality_name(town) and town.split()[0] not in DIRECTIONS for town in towns)):
        return False
    pin = entry.get('verified_pin') or {}
    current_point = report['current']['marker']
    if any(item.get('google_point') == current_point for item in entry.get('maps_point_approvals', [])):
        return False
    if ('premises_review' in pin and (not premises_review_valid(row, pin)
            or pin['premises_review']['precision'] != 'reference' or pin['premises_review'].get('visitor_hint'))):
        return False
    code = row['postcode'].replace(' ', '')
    if any((item.get('reference_address') and street_parts(item['reference_address']) not in (saved, checked))
           or (item.get('reference_postcode') and item['reference_postcode'].upper().replace(' ', '') != code)
           or (item.get('source') == 'google-maps-named-place' and item.get('provider_premises_id') != panel['cid'])
           for item in active_evidence(pin)):
        return False
    if omitted_number:
        unpack(issue)
        return (state['visits'] == 0 and retained_directions(workflow, found, introduction)
                and all(exact_bot(workflow, issue, item) for item in pin_anchors(found[2], introduction)))
    _, _, suffix = unpack(issue)
    binding = state['binding']
    fingerprint = digest([binding, location.get('google_listing'), directions, panel, None, 'gap', None])
    return (bool(re.search(TRAILER, suffix)) and state.get('pin_review') == dict(fingerprint=fingerprint, link=panel['cid'])
            and state['generation'] == digest(['pin-review', binding, fingerprint])
            and retained_directions(workflow, found, introduction, panel=panel))


def site_baseline(row, location, entry, panel):
    """Return the independent numbered CAMRA sources for this saved site and CID."""
    pin = entry.get('verified_pin') or {}
    review = pin.get('premises_review') or {}
    saved = location.get('directions_address') or {}
    listing = entry.get('google_listing') or {}
    identity = entry.get('google_identity_review') or {}
    parts = street_parts(panel['street'])
    if (not same_destination(row, location, entry, panel)
            or entry.get('current_key') != venue_key(row)
            or location.get('precision') != 'venue' or location.get('premises_precision') != 'site'
            or pin.get('source') not in {'openstreetmap-gb-extract', 'camra-pubs-location-audit'}
            or any(location.get(axis) != pin.get(axis) for axis in ('lat', 'lng'))
            or not premises_review_valid(row, pin) or review.get('precision') != 'site'
            or 'visitor_hint' in review or 'visitor_hint' in location
            or not parts or not re.fullmatch(r'(?:[0-9]+[a-z]?|[0-9]+ - [0-9]+)', parts[0])
            or street_parts(saved.get('street', '')) != parts or saved.get('policy_verified')
            or not saved.get('postcode') == panel['postcode'] == row['postcode']
            or not re.fullmatch(POSTCODE, row['postcode'])
            or (listing.get('matched_name') is not None and listing['matched_name'] != panel['name'])
            or (norm(panel['name']) != norm(row['pub_name']) and not (
                listing.get('matched_name') == panel['name']
                and identity.get('decision') == 'verified_directory_identity'
                and identity.get('conclusion') == 'same_venue'))):
        return set()
    address = panel['address']
    codes = list(FULL_POSTCODE.finditer(address))
    if len(codes) != 1 or codes[0][0] != row['postcode'] or address[codes[0].end():] not in ('', ', UK', ', United Kingdom'):
        return set()
    street, *localities = address[:codes[0].start()].strip(' ,').split(',')
    if street_parts(street) != parts or not all(locality_name(street_text(town)) for town in localities):
        return set()
    camra = set()
    for item in active_evidence(pin):
        if item.get('source') == 'google-maps-named-place' and item.get('provider_premises_id') != panel['cid']:
            return set()
        origin = source(item.get('url'))
        if not origin or origin[0] != 'CAMRA' or not item.get('reference_address'):
            continue
        if item.get('reference_postcode') != row['postcode'] or street_parts(item['reference_address']) != parts:
            return set()
        camra.add(item['url'])
    return camra


def site_override(override, pin, camra_urls):
    """Recognize only the prior automated CAMRA correction for this exact point."""
    return (isinstance(override, dict)
            and set(override) == {'lat', 'lng', 'source', 'source_url', 'checked_at', 'audit_reason',
                                  'previous_lat', 'previous_lng', 'previous_source', 'previous_difference_metres'}
            and override['source'] == pin['source'] == 'camra-pubs-location-audit'
            and override['audit_reason'] == 'existing_pin_over_50m_from_matching_venue'
            and override['source_url'] in camra_urls
            and type(override['previous_difference_metres']) in (int, float)
            and override['previous_difference_metres'] > 50
            and all(override[axis] == pin[axis] for axis in ('lat', 'lng')))


def reference_override(row, location, entry, panel, override):
    """Prove the automated postcode fallback and its current numbered CAMRA evidence."""
    pin = entry.get('verified_pin') or {}
    review = pin.get('premises_review') or {}
    street = street_parts((location.get('directions_address') or {}).get('street', ''))
    checked = street_parts(panel['street'])
    if (not isinstance(override, dict)
            or set(override) != {'lat', 'lng', 'source', 'source_url', 'checked_at', 'audit_reason',
                                  'previous_lat', 'previous_lng', 'previous_source', 'previous_difference_metres'}
            or override['source'] != pin.get('source') or override['source'] != 'camra-pubs-location-audit'
            or override['audit_reason'] != 'postcode_fallback_replaced' or override['previous_source'] != 'postcode'
            or location.get('precision') != 'venue' or location.get('premises_precision') != 'reference'
            or not premises_review_valid(row, pin) or review['precision'] != 'reference'
            or 'visitor_hint' in review or 'visitor_hint' in location
            or not same_destination(row, location, entry, panel)
            or (entry.get('google_listing') or {}).get('matched_name') != panel['name']
            or not street or not re.fullmatch(r'[0-9]+[a-z]? - [0-9]+[a-z]?', street[0])
            or not checked or checked[0] or checked[1:] != street[1:]
            or not row['postcode'] == panel['postcode'] == location['directions_address']['postcode']
            or any(override[axis] != pin.get(axis) or override[axis] != location[axis] for axis in ('lat', 'lng'))):
        return False
    fallback = {axis: override['previous_' + axis] for axis in ('lat', 'lng')}
    if (not point_valid(fallback) or fallback != location.get('postcode_location')
            or not 0 < (gap := distance_metres(fallback, override)) <= PIN_REVIEW_METRES
            or type(override['previous_difference_metres']) not in (float, int)
            or override['previous_difference_metres'] != round(gap, 1)
            or source(override['source_url']) != ('CAMRA', override['source_url'])
            or override['source_url'] not in review['sources']):
        return False
    stamp = override['checked_at']
    try:
        if date.fromisoformat(stamp).isoformat() != stamp:
            return False
    except (TypeError, ValueError):
        return False
    return any(item.get('source') == 'camra' and item.get('url') == override['source_url']
               and stamp <= (item.get('checked_at') or '') <= review['checked_at']
               and item.get('reference_postcode') == row['postcode']
               and street_parts(item.get('reference_address') or '') == street
               and item.get('reference_coordinate') == review['point']
               for item in active_evidence(pin))


def scope(workflow, found, reply, *, replay):
    import bass_maps_owner as owner
    from bass_pin_review import TRAILER, duplicate_leads, open_duplicate_case
    from venue_inbox_maps import unpack

    issue, state, comments, row, location, entry = found
    question = state.get('question') or {}
    proposal = question.get('proposal') or {}
    report = state.get('google_primary') or {}
    panels = report.get('panels', [])
    saved_directions = location.get('directions_address') or {}
    pin = entry.get('verified_pin') or {}
    site = bool(SUGGESTED.fullmatch(reply['body'].strip()))
    if (state['status'] != 'owner_question' or question.get('field') != 'maps_point'
            or proposal.get('action') != 'compare' or proposal.get('review_only') or proposal.get('premises_retention')
            or question.get('maps_ai') or not owner.question_current(found, question)
            or state['fields']['maps_point'] not in {'check_marker_disagreement', 'checked_marker_disagreement'}
            or any(state.get(key) for key in ('direct_directions', 'readback_failure', 'retained_readback',
                                              'google_revalidation', 'evidence_failure'))
            or any(source.get(key) for source, keys in (
                (location, ('metadata_issue', 'alternate_name', 'search_aliases', 'visitor_hint')),
                (entry, ('google_marker_review', 'google_conflict')),
                (pin, ('metadata_issue', 'review_required', 'alternate_name')),
                (saved_directions, ('policy_verified',))) for key in keys)
            or location.get('precision') != 'venue'
            or location.get('premises_precision') != ('site' if site else 'reference')
            or report.get('current') != published_details(row, location) or len(panels) != 1 or report.get('problems')
            or owner.named_original(workflow, found) != reply):
        return None
    introduction = owner.question_introduction(comments, question)
    if (not introduction or not exact_bot(workflow, issue, introduction)
            or owner.comment_order(reply) <= owner.comment_order(introduction)
            or any(bot(item.get('user')) and owner.comment_order(item) > owner.comment_order(reply)
                   and owner.JOURNAL.search(item['body']) for item in comments)):
        return None
    panel, = panels
    marker = panel['marker']
    distance = distance_metres(location, marker)
    chosen = coordinates(reply['body'])
    if (question['proposal']['evidence'] != digest(panel)
            or f'Marker `{marker["lat"]}, {marker["lng"]}`' not in question['text']
            or f'{link(literal(panel["name"]), panel["link"])} at {literal(panel["address"])}' not in question['text']
            or chosen != tuple(Decimal(str(marker[axis])) for axis in ('lat', 'lng'))
            or not PIN_REVIEW_METRES < distance <= 50
            or owner.observed_cids(state) - {panel['cid']}
            or any(cid != panel['cid'] or name and name != norm(panel['name'])
                   or [lat, lng] not in ([None, None], [marker['lat'], marker['lng']])
                   for _, cid, name, lat, lng, _ in state['material'])):
        return None
    street, code = saved_directions.get('street', ''), saved_directions.get('postcode', '')
    parts = street_parts(panel['street'])
    has_listing = bool(location.get('google_listing') or entry.get('google_listing'))
    if (not parts or (not site and parts[0] and not re.fullmatch(r'[0-9]+[a-z]?', parts[0]))
            or (not site and norm(panel['name']) != norm(row['pub_name'])
                and (parts[0] or not same_destination(row, location, entry, panel)
                     or (entry.get('google_listing') or {}).get('matched_name') != panel['name']))
            or not all(re.fullmatch(POSTCODE, value or '') for value in (code, panel['postcode'], row['postcode']))
            or code != row['postcode']):
        return None
    codes = {value.replace(' ', '') for value in (code, panel['postcode'])}
    if (set(known_reference(entry, row)) - codes
            or any(set(filter(None, item[5].split(','))) - codes for item in state['material'])
            or (code != panel['postcode'] and
                (code.split()[0] != panel['postcode'].split()[0]
                 or not retained_directions(workflow, found, introduction)))):
        return None
    if site:
        pin_review = state.get('pin_review') or {}
        fingerprint = pin_review.get('fingerprint')
        camra = site_baseline(row, location, entry, panel)
        if (not camra or state['fields'] != SITE_FIELDS or state['material'] or state.get('maps_ai_result')
                or report['outcome'] != 'owner_question' or pin_review.get('link') != panel['cid']
                or not re.search(TRAILER, unpack(issue)[2])
                or any(kind == 'public' and key == receipt_key(issue, reply) for item in comments
                       for kind, key, _ in RECEIPT.findall(item['body']))
                or not isinstance(fingerprint, str) or not re.fullmatch(r'[a-f0-9]{64}', fingerprint)
                or state['generation'] != digest(['pin-review', state['binding'], fingerprint])
                or any(item.get('google_point') == report['current']['marker']
                       for item in entry.get('maps_point_approvals', []))
                or distance_metres(location['postcode_location'], marker) > 6000
                or not all(exact_bot(workflow, issue, item) for item in pin_anchors(comments, reply))):
            return None
    elif has_listing:
        if not existing_cid_comparison(workflow, found, introduction, panel):
            return None
    elif not parts[0] or pin.get('premises_review') or not same_street(street, panel['street'], locality=row['place_name']):
        return None
    elif state.get('pin_review') or report.get('outcome') == 'google_primary_conflict':
        if code == panel['postcode'] or not retained_pin_review_hold(found, panel):
            return None
    elif report.get('outcome') not in {'owner_question', 'complete'}:
        return None
    if (not parse_utc(report['at']) <= parse_utc(introduction['created_at'])
            or not timedelta(0) <= parse_utc(reply['created_at']) - parse_utc(report['at'])
            or open_duplicate_case(workflow.api, row['venue_id'])
            or any(row['venue_id'] in pair for pair in duplicate_leads(
                workflow.bundle, workflow.registry, {row['venue_id']: {'panel': panel}}))):
        return None
    for other, other_location in workflow.bundle['locations'].items():
        if other == row['venue_id']:
            continue
        address = other_location.get('directions_address') or {}
        if (other_location.get('precision') == 'venue' and
                marker == {axis: other_location[axis] for axis in ('lat', 'lng')}
                or address.get('postcode') in (code, panel['postcode'])
                and (same_street(address.get('street') or '', street, locality=row['place_name'])
                     or has_listing and same_street(address.get('street') or '', panel['street'], locality=row['place_name']))):
            return None
    for other, other_entry in workflow.registry['venues'].items():
        if other != row['venue_id'] and (
                ((site or has_listing) and (other_entry.get('google_listing') or {}).get('maps_url') == panel['link'])
                or any(item.get('source') == 'google-maps-named-place' and item.get('provider_premises_id') == panel['cid']
                       for item in active_evidence(other_entry.get('verified_pin')))):
            return None
    override = None
    if not site and not parts[0] and pin.get('source') == 'camra-pubs-location-audit':
        from venue_owner_candidate import OVERRIDES

        # Protected recheck runs with the candidate checked out and main still at workflow.head.
        try:
            parent = json.loads(_git_bytes(workflow.head, OVERRIDES))
        except PagesReleaseError as error:
            raise ValueError('Original reference override is unavailable locally') from error
        key = venue_key(row)
        if key in parent['venues']:
            override = parent['venues'][key]
            retired = dict(parent, venues={name: record for name, record in parent['venues'].items() if name != key})
            if (not reference_override(row, location, entry, panel, override)
                    or distance_metres(location['postcode_location'], marker) > 6000
                    or read_json(workflow.root / OVERRIDES) not in (parent, retired)):
                return None
    if not site and override is None and not publishable_maps_point(workflow.root, row, marker):
        return None
    pending = pending_proof(workflow, found, reply, replay=replay, site=site)
    if site:
        pending, override = pending
        if override is not None and not site_override(override, pin, camra):
            return None
    point = dict(zip(('lat', 'lng'), map(float, chosen)))
    seal = dict(previous=location, thread=thread_proof(found, reply), introduction=digest(comment_proof(introduction)),
                pending=pending, owner=receipt_key(issue, reply))
    result = dict(action=ACTION, panel=panel, point=point, owner_pin=seal)
    if site or override is not None:
        result['previous_override'] = override
    return result


def fresh_panel(evidence, row, previous, entry, registry, panel):
    # Use the authenticated question's CID. The primary reader independently
    # verifies the named premises, CID reopen and any other venue's binding.
    existing_cid = same_destination(row, previous, entry, panel)
    _, observed = checked_panel(evidence, row, previous, entry, registry, panel['cid'], full=True,
                                allow_country_suffix=True, allow_uk_suffix=existing_cid)
    suffix = r', (?:UK|United Kingdom)$' if existing_cid else r', United Kingdom$'
    address = re.sub(suffix, '', panel['address'])
    observed_address = re.sub(suffix, '', observed['address'])
    if not address or address != observed_address or dict(observed, address=panel['address']) != panel:
        raise MapsHold('explicit-pin-fresh-named-panel-differs-from-original')


def approval_for(entry, issue, reply):
    key = receipt_key(issue, reply)
    matches = [item for item in entry.get('maps_point_approvals', [])
               if (item.get('owner_pin') or {}).get('owner') == key]
    return matches[0] if len(matches) == 1 else None


def disposed(state, key):
    return ((state.get('direct_decision') or {}).get('action') == ACTION
            and (state.get('last_owner_disposition') or {}).get('owner') == key)


def published_text(reply, head):
    return f'The pin chosen in {link("the original reply", reply["html_url"])} was read back at `{head}`.'


def public_receipt(workflow, issue, comments, reply, key):
    matches = [(item, head) for item in comments if bot(item.get('user'))
               for kind, receipt, head in RECEIPT.findall(item['body']) if kind == 'public' and receipt == key]
    if not matches:
        return None
    if len(matches) != 1:
        return False
    comment, head = matches[0]
    return (bool(re.fullmatch(r'[0-9a-f]{40}', head)) and exact_bot(workflow, issue, comment)
            and comment['body'] == f'{published_text(reply, head)}\n\n<!-- bass-owner-decision:v1:public:{key}:{head} -->')


def recover(workflow, found, reply, day):
    import bass_maps_owner as owner

    issue, state, comments, row, location, entry = found
    approval = approval_for(entry, issue, reply)
    if not approval:
        return None
    key = receipt_key(issue, reply)
    number = issue['number']
    seal = approval['owner_pin']
    point = approval['google_point']
    staged = receipts(comments).get(('staged', key))
    stage_comments = [item for item in comments if bot(item.get('user'))
                      and any(kind == 'staged' and receipt == key for kind, receipt, _ in RECEIPT.findall(item['body']))]
    queued = pending_comments(comments, reply)
    pending_current = ((not queued and not seal['pending']) or
                       (len(queued) == 1 and digest(comment_proof(queued[0])) == seal['pending']
                        and exact_bot(workflow, issue, queued[0])))
    site = seal['previous'].get('premises_precision') == 'site'
    if site:
        from venue_owner_candidate import OVERRIDES

        try:
            pending_current = (len(queued) == 1 and exact_bot(workflow, issue, queued[0])
                               and (proof := stale_receipt(workflow, issue, comments, reply, queued[0]))
                               and proof[2] == seal['pending'])
        except (KeyError, TypeError, ValueError):
            pending_current = False
        if (named_marker_approval(row, entry) != approval
                or venue_key(row) in read_json(workflow.root / OVERRIDES)['venues']
                or not all(exact_bot(workflow, issue, item) for item in pin_anchors(comments, reply))):
            return 'explicit-pin-publication-held'
    if not site and 'previous_override' in approval:
        from venue_owner_candidate import OVERRIDES

        if (named_marker_approval(row, entry) != approval
                or venue_key(row) in read_json(workflow.root / OVERRIDES)['venues']):
            return 'explicit-pin-publication-held'
    intro = owner.question_introduction(comments, state.get('question') or {}) if state.get('question') else None
    # A previously staged candidate may have been superseded before promotion, so the
    # single staged receipt can be edited by Workflow.record. Its direct read must agree.
    if (not staged or len(stage_comments) != 1 or
            comment_proof(workflow.api.request('GET', f'/comments/{stage_comments[0]["id"]}'))
            != comment_proof(stage_comments[0])
            or stage_comments[0]['body'] != (f'Candidate `{staged}` is staged for protected validation.\n\n'
                                            f'<!-- bass-owner-decision:v1:staged:{key}:{staged} -->')
            or not pending_current
            or approval['review_url'] != reply['html_url']
            or location != dict(seal['previous'], **point, checked_at=approval['checked_at'])
            or coordinates(reply['body']) != tuple(Decimal(str(point[axis])) for axis in ('lat', 'lng'))
            or not workflow.effect_on_main(staged, ('maps-audit', row['venue_id'], None), key, explicit_pin=approval)):
        return 'explicit-pin-publication-held'
    verified_public = public_receipt(workflow, issue, comments, reply, key)
    if verified_public is False:
        return 'explicit-pin-publication-held'
    if disposed(state, key):
        if not verified_public:
            return 'explicit-pin-publication-held'
        return owner.close(workflow, number, state) if state['status'] == 'complete' else 'already-recorded'
    if (not intro or not exact_bot(workflow, issue, intro) or digest(comment_proof(intro)) != seal['introduction']
            or thread_proof(found, reply) != seal['thread']):
        return 'explicit-pin-publication-held'
    if site and state['fields'] != SITE_FIELDS:
        return 'explicit-pin-publication-held'
    if location.get('google_listing') and not site:
        panel, = state['google_primary']['panels']
        baseline = (*found[:4], seal['previous'], dict(entry, verified_pin=approval['previous_pin']))
        parts = street_parts(panel['street'])
        if not retained_directions(workflow, baseline, intro, panel=None if parts and not parts[0] else panel):
            return 'explicit-pin-publication-held'
    failure = state.get('readback_failure') or {}
    if failure.get('owner') == key and day.isoformat() < failure['retry_on']:
        return 'awaiting-readback'
    reason = None
    if not workflow.public():
        reason = 'release-assets'
    try:
        if not reason:
            verify_pin_only(row, location, LIVE_URL + '/')
    except MapsHold:
        reason = 'rendered-maps'
    live = owner.context(workflow, number)
    if live != found or original_reply(workflow, live) != reply:
        return 'superseded'
    if reason:
        return owner.pending_readback(workflow, live, key, 'maps_point', day, reason)
    workflow.assert_main()
    if not verified_public:
        workflow.record(number, 'public', key, published_text(reply, workflow.head), workflow.head)
    live = owner.context(workflow, number)
    if (not live or live[0]['body'] != issue['body'] or live[1] != state or live[3:] != found[3:]
            or original_reply(workflow, live) != reply or not public_receipt(workflow, live[0], live[2], reply, key)):
        return 'superseded'
    fields = dict(state['fields'], maps_point='exact_visitor_readback')
    if fields['maps_name'] == 'check_named_business':
        fields['maps_name'] = 'primary_agrees'
    if fields['maps_link'] == 'no_verified_public_link':
        fields['maps_link'] = 'evidence_retained'
    previous = state.get('direct_decision') or {}
    outstanding = (set(previous.get('remaining', [])) - {'maps_point'}
                   | {field for field, status in fields.items() if status not in SETTLED})
    material_hold = bool(previous.get('material_hold'))
    return owner.dispose(workflow, live, fields, decision=dict(owner=key, field='maps_point', action='published',
                         url=reply['html_url']), direct_decision=dict(action=ACTION, field='maps_point',
                         listing=owner.listing_snapshot(row, location), remaining=sorted(outstanding),
                         material_hold=material_hold), status='publisher_review' if outstanding or material_hold
                         else 'complete', google_material_hold=bool(outstanding or material_hold))
