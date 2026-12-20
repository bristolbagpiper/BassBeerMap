"""Field-level disposition and durable follow-up for an authenticated Maps issue."""

import base64
from datetime import timedelta
import re
from urllib.parse import unquote_plus, urlsplit

from bass_maps_case_evidence import link, linked_sources, literal, references
from bass_maps_cases import (IDENTITY, MAX_RECHECKS, PIN, TRIAGE_ONLY, digest, encode, feature, load_strict,
                             named_marker, parse_utc)
from bass_maps_direct import FIELD_NAMES, listing_snapshot, new_point, observed_delta
from bass_maps_lifecycle import MAX_ATTEMPTS, next_step
from bass_maps_recheck import on_demand_start, target
from directory_release import distance_metres
from google_listings import norm
from hermes_google_review import identity_review_signature, marker_signature
from venue_owner_intent import POSTCODE, bot, latest_owner


JOURNAL_TOKEN = re.compile(r'[A-Za-z0-9_-]{1,24000}')
JOURNAL = re.compile(rf'^<!-- bass-maps-followup:v1:({JOURNAL_TOKEN.pattern}) -->$', re.M)
SETTLED = {'source_preserved', 'reviewed_directions', 'no_discrepancy', 'approved_saved_point',
           'retained_reviewed_point', 'exact_visitor_readback', 'owner_retained', 'directions_readback',
           'evidence_retained', 'primary_agrees', 'primary_partial_agrees'}


def accepted_cid(location):
    url = (location.get('google_listing') or {}).get('maps_url', '')
    return url.partition('=')[2] if re.fullmatch(r'https://www\.google\.com/maps\?cid=[1-9]\d{0,19}', url) else None


def candidate(flag, url):
    cid = feature(url)
    if not cid:
        return None
    label = unquote_plus(urlsplit(url).path.split('/')[3])
    codes = sorted({value.upper().replace(' ', '') for value in re.findall(rf'\b{POSTCODE}\b', label, re.I)})
    return [flag, cid, norm(label.split(',')[0]), named_marker(url), codes]


def known_reference(entry, row):
    compared = {code for _, _, _, code, _ in references(entry, row) if code}
    metadata = (entry.get('verified_pin') or {}).get('metadata_issue') or {}
    if metadata.get('field') == 'postcode' and metadata.get('listed') == row['postcode'] and metadata.get('reference'):
        compared.add(metadata['reference'])
    keys = {code.upper().replace(' ', '') for code in compared} - {row['postcode'].upper().replace(' ', '')}
    return sorted(keys)


def field_decisions(case, row, location, entry):
    _, binding, _, _, observations = case
    published_pin = {key: location[key] for key in ('lat', 'lng')}
    premises = (entry.get('verified_pin') or {}).get('premises_review') or {}
    same_pin = any((item.get('approved_coordinate') or item.get('approved_point')) == published_pin
                   for item in entry.get('location_approvals', []))
    same_pin |= (premises.get('venue_key') == entry.get('current_key') and premises.get('point') == published_pin
                 and premises.get('precision') == 'building')
    postal = known_reference(entry, row)
    directions = location.get('directions_address') or {}
    reference = (entry.get('verified_pin') or {}).get('metadata_issue') or {}
    postal_hold = 'follow-up' in ((reference.get('owner_review') or {}).get('owner_instruction') or '').casefold()
    reviewed_address = (directions.get('street') and not directions.get('policy_verified') and not postal_hold
                        and postal == [directions.get('postcode', '').replace(' ', '').upper()])
    owner_address = (entry.get('reviewed_postal_address') or {}).get('scope') == 'maps-directions' and directions.get('owner_reviewed')
    point_conflicts = [url for flag, _, url in observations if flag & PIN and not flag & TRIAGE_ONLY]
    identity = entry.get('google_identity_review') or {}
    point = entry.get('google_marker_review') or {}
    alias = norm((entry.get('google_listing') or {}).get('matched_name') or row['pub_name'])
    accepted = accepted_cid(location)
    place_id = (location.get('google_listing') or {}).get('place_id')
    named = [(flag, url, item) for flag, _, url in observations
             if not flag & TRIAGE_ONLY and (item := candidate(flag, url))]
    reviewed_codes = {row['postcode'].replace(' ', '').upper(), directions.get('postcode', '').replace(' ', '').upper()}
    exact_name = bool(named and accepted and identity.get('decision') == 'verified_directory_identity' and all(
        item[1] == accepted and (identity.get('identity_review_signature') == identity_review_signature(binding, url)
                                 or (identity.get('conclusion') == 'same_venue' and item[2] == alias
                                     and set(item[4]) <= reviewed_codes))
        for _, url, item in named))
    for _, url, item in named:
        if item[1] == accepted and item[3] and distance_metres(published_pin, item[3]) > 50 and url not in point_conflicts:
            point_conflicts.append(url)
    exact_point = bool(point_conflicts and point.get('decision') == 'keep_saved_pin' and all(
        named_marker(url) and point.get('marker_signature') == marker_signature(binding, url) for url in point_conflicts))
    fields = {
        'directory_postcode': 'source_preserved',
        'postal_directions': ('reviewed_directions' if reviewed_address or owner_address else 'no_discrepancy' if not postal
                              else 'independent_postal_evidence_needed'),
        'maps_name': 'recorded_name_comparison' if exact_name else 'check_named_business',
        'maps_link': ('candidate_matches_saved_cid' if exact_name else 'check_saved_link' if accepted
                      else 'saved_place_id_needs_verification' if place_id else 'no_verified_public_link'),
        'maps_point': ('approved_saved_point' if same_pin and directions.get('policy_verified') else
                       'retained_reviewed_point' if exact_point else 'check_marker_disagreement' if point_conflicts
                       else 'approved_saved_point' if same_pin else 'check_marker'),
    }
    # Ignore dates, search failure wording and camera coordinates. A change in an
    # exact business ID, normalized name or identity-bound marker is material.
    material = sorted({(item[0], item[1], item[2], (item[3] or {}).get('lat'),
                        (item[3] or {}).get('lng'), ','.join(item[4])) for _, _, item in named
                       if item[0] & (IDENTITY | PIN)}, key=encode)
    material = [list(item) for item in material]
    basis = digest([binding, postal, directions.get('street'), directions.get('postcode'), postal_hold,
                    accepted, place_id, alias, identity.get('identity_review_signature'), point.get('marker_signature'),
                    same_pin])
    return fields, basis, material, {'directory': row['postcode'], 'references': postal,
                                     'directions': directions.get('postcode')}


def next_due(now):
    # The installed browser starts at 07:40 Europe/London. A task eligible at
    # 06:00 UTC can be selected by that job on either side of the clock change.
    return (now + timedelta(days=1)).replace(hour=6, minute=0, second=0, microsecond=0).isoformat()


def request_for(state):
    if state['status'] != 'scheduled':
        return None
    request = {key: state[key] for key in ('issue', 'issue_id', 'generation', 'due')}
    request['attempt'] = state['attempts'] + 1
    request['token'] = digest([state['venue'], state['binding'], request['issue'], request['issue_id'],
                               request['generation'], request['attempt'], request['due']])
    return target(request, state['venue'], state['binding'])


def initial_state(issue, case, row, location, entry, previous):
    fields, basis, material, postcodes = field_decisions(case, row, location, entry)
    direct = (previous or {}).get('direct_decision')
    pending = (previous or {}).get('direct_directions')
    if pending:
        return previous
    if direct:
        same_listing = direct['listing'] == listing_snapshot(row, location)
        new_material = observed_delta(previous, material)
        if same_listing and not new_material and postcodes['references'] == previous['postcodes']['references']:
            return previous
        if (previous['fields']['maps_point'] == 'owner_retained'
                and direct['listing'][4] == listing_snapshot(row, location)[4]
                and not any(item[0] & PIN and new_point(previous, item[3:5]) for item in new_material)):
            fields['maps_point'] = 'owner_retained'
    if previous and not direct and (previous.get('question') or previous.get('retained_readback')) and previous['basis'] == basis and (
            not material or all(item in previous['material'] for item in material)):
        return previous
    if previous and not direct and previous['basis'] == basis:
        known = previous['material']
        if not material or all(item in known for item in material):
            return previous
        if previous.get('pin_review') and not observed_delta(previous, material):
            return previous
    generation = digest([basis, material, listing_snapshot(row, location)] if direct else [basis, material])
    if previous and generation in previous['generations']:
        return previous
    state = dict(issue=issue['number'], issue_id=issue['id'], venue=case[0], binding=case[1],
                basis=basis, material=material, generation=generation,
                generations=[*(previous['generations'] if previous else []), generation][-16:],
                fields=fields,
                last_owner_disposition=previous.get('last_owner_disposition') if previous else None,
                postcodes=postcodes, attempts=0, visits=0, due=None, result=None,
                status='assessment', event=None, revision=(previous['revision'] + 1 if previous else 1))
    if previous and not direct and previous['basis'] == basis:
        for field in ('postal_directions', 'maps_point'):
            if previous['fields'][field] in SETTLED - {'evidence_retained'}:
                fields[field] = previous['fields'][field]
    if previous and previous['binding'] == state['binding']:
        if previous.get('google_material_hold'):
            state['google_material_hold'] = True
        if previous.get('google_reassessment'):
            state['google_reassessment'] = previous['google_reassessment']
    readback = (previous or {}).get('directions_policy_readback')
    if (readback and (location.get('directions_address') or {}).get('policy_verified')
            and readback['evidence'] == digest(entry.get('reviewed_postal_address'))):
        state['fields']['postal_directions'] = 'directions_readback'
        state['directions_policy_readback'] = readback
    return state


def resolve_state(state, location, check, now, *, finished=None):
    due, observed = parse_utc(check['due']), parse_utc(check['observed'])
    result = {'at': check['observed'], 'observations': check['results']}
    if 'on_demand' in check:
        if finished is None or finished > now:
            return None
        if not on_demand_start(check['on_demand'], check['token'], due, finished) <= observed <= finished:
            return None
        if check['results'] == [['not_reached', 'unavailable']]:
            return None
        result.update(on_demand=check['on_demand']['issued_at'], digest=check['on_demand']['digest'],
                      original_due=check['due'])
    elif not due <= observed <= now:
        return None
    if state.get('event') == check['token']:
        return state if 'on_demand' not in check or state['result'] == result else None
    current = request_for(state)
    if not current or any(current[key] != check[key] for key in ('issue', 'issue_id', 'token', 'due')):
        return None
    visits = state['visits']
    if ('checks' not in state and visits and state.get('result')
            and state['result']['observations'] == [['unavailable', 'unavailable']]):
        visits -= 1  # Older journals counted this driver/provider failure as a visit.
    if not actual_check(result):
        # Rotate the token for the next browser run without spending an
        # evidence attempt. A replay of this token returns the same receipt.
        retry = dict(state, event=check['token'], result=result, attempts=visits, visits=visits,
                     checks=check_history(state), revision=state['revision'] + 1)
        if now < due:
            # An early technical failure leaves the original scheduled slot in place.
            retry['generation'] = digest([state['generation'], check['token']])
        else:
            retry['due'] = next_due(now)
        return retry
    fields = dict(state['fields'])
    accepted = accepted_cid(location)
    good = next((url for category, url in check['results']
                 if category == 'identity_and_pin_consistent' and named_marker(url)), '')
    if good:
        if fields['maps_name'] not in SETTLED:
            fields['maps_name'] = 'candidate_needs_exact_panel_check'
        if fields['maps_link'] not in SETTLED:
            fields['maps_link'] = ('candidate_matches_saved_cid' if feature(good) == accepted
                                   else 'candidate_differs_from_public_link')
        if fields['maps_point'] not in SETTLED:
            fields['maps_point'] = 'awaiting_exact_marker_comparison'
    return dict(state, fields=fields, event=check['token'], attempts=visits + 1, visits=visits + 1,
                status='assessment', revision=state['revision'] + 1,
                result=result, checks=[*check_history(state), result][-MAX_RECHECKS:])


def actual_check(result):
    return any(category not in ('not_reached', 'unavailable') for category, _ in result['observations'])


def check_history(state):
    result = state.get('result')
    return state.get('checks', [result] if result and actual_check(result) else [])


def journal_states(issue, comments, venue):
    records = []
    for comment in comments:
        if not bot(comment.get('user')):
            continue
        markers = JOURNAL.findall(comment.get('body') or '')
        if not markers:
            continue
        if len(markers) != 1:
            raise ValueError('ambiguous_followup_journal')
        token = markers[0]
        state = load_strict(base64.urlsafe_b64decode(token + '=' * (-len(token) % 4)))
        if (state['issue'] != issue['number'] or state['issue_id'] != issue['id'] or state['venue'] != venue
                or type(state['revision']) is not int or state['revision'] < 1):
            raise ValueError('wrong_followup_journal_binding')
        records.append(state)
    records.sort(key=lambda state: state['revision'])
    if any(state['revision'] != index for index, state in enumerate(records, 1)):
        raise ValueError('followup_journal_gap')
    return records


def read_journal(issue, comments, venue):
    records = journal_states(issue, comments, venue)
    return records[-1] if records else None


def receipt_followup(state):
    return {key: value for key, value in state.items()
            if key not in ('google_primary', 'google_reassessment', 'google_revalidation', 'google_material_hold',
                           'pin_review', 'investigation', 'approval_basis', 'direct_decision', 'direct_directions',
                           'maps_ai_result')}


def journal_comment(state, *, checkpoint=False):
    token = base64.urlsafe_b64encode(encode(state).encode('ascii')).decode('ascii').rstrip('=')
    if not JOURNAL_TOKEN.fullmatch(token):
        raise ValueError('oversize_followup_journal')
    trailer = f'<!-- bass-maps-followup:v1:{token} -->'
    if checkpoint:
        record = state['investigation']
        return (f'Investigation check {record["attempts"]} of {MAX_ATTEMPTS} recorded. '
                f'{next_step(record)}\n\n{trailer}')
    postcodes = state['postcodes']
    report = ['### Maps audit follow-through',
              f"Directory source postcode {literal(postcodes['directory'])}.",
              f"Reference postcodes {literal(', '.join(f'{code[:-3]} {code[-3:]}' for code in postcodes['references']) or 'none recorded')}.",
              f"Published directions postcode {literal(postcodes['directions'] or 'none recorded')}."]
    report.extend(f"- {field.replace('_', ' ').capitalize()} · {status.replace('_', ' ')}."
                  for field, status in state['fields'].items())
    if proof := state.get('directions_policy_readback'):
        report.append(f"The directions policy was verified in the rendered map at `{proof['release']}`. "
                      'This decision covers the directions postcode.')
        report.extend(link(f'{label} address evidence', source['url']) for label, source in proof['sources'].items()
                      if source.get('url'))
    checks = check_history(state)
    if state['result'] and state['result'] not in checks:
        checks = [*checks, state['result']]
    for result in checks:
        categories = ', '.join(kind.replace('_', ' ') for kind, _ in result['observations'])
        if issued := result.get('on_demand'):
            report.append(f"Early on-demand Maps check authorized at {issued}. "
                          f"The original check was due at {result['original_due']}.")
        report.append(f"Targeted audit result at {result['at']} · {categories}.")
        for url in dict.fromkeys(url for _, url in result['observations'] if url.startswith('https://')):
            report.append(link('Observed Maps result', url))
        if not actual_check(result):
            report.append('The browser returned no evidence. This result did not use a check.')
    if primary := state.get('google_primary'):
        current = primary['current']
        marker = current['marker']
        report.append(f"**Google Maps assessment at {literal(primary['at'])}.** "
                      f"The published directory lists {literal(current['name'])}. "
                      f"Visitor directions use {literal(current['street'] or 'directory locality')} and "
                      f"{literal(current['postcode'])}. Saved point `{marker['lat']}, {marker['lng']}`.")
        destination = linked_sources([current['link']])
        report.append(f'Published Maps destination {destination or literal(current["place_id"] or "directory search")}.')
        for panel in primary['panels']:
            marker = panel['marker']
            code = (f"Postcode {literal(panel['postcode'])}" if panel['postcode'] else
                    f"Outward postcode {literal(panel['outward_postcode'])} (partial evidence)")
            report.append(f"Exact panel {link(literal(panel['name']), panel['link'])} at {literal(panel['address'])}. "
                          f"{code}, CID `{panel['cid']}`, marker "
                          f"`{marker['lat']}, {marker['lng']}`."
                          + (f" Place ID `{panel['place_id']}`." if panel['place_id'] else ''))
        for problem in primary['problems']:
            target = f"CID `{problem['cid']}`" if problem['cid'] else 'Saved listing or bounded discovery'
            report.append(f"{target} returned {literal(problem['kind'])} "
                          f"(`{problem['reason']}`).")
            if observed := problem.get('observation'):
                parts = [literal(observed['kind'].capitalize())]
                parts += [literal(observed[key], 300) for key in ('name', 'address') if observed.get(key)]
                if cid := observed.get('cid'):
                    parts.append(f'CID `{cid}`')
                if marker := observed.get('marker'):
                    parts.append(f"marker `{marker['lat']}, {marker['lng']}`")
                report.append('Non-authoritative Google observation · ' + ' · '.join(parts) + '.')
        report.extend(literal(reason, 500) for reason in primary['reasons'])
        if primary['supplementary'] or primary.get('supplementary_urls'):
            report.append('Supplementary references recorded earlier in the venue review.')
            report.extend(literal(reason, 500) for reason in primary['supplementary'])
            if links := linked_sources(primary.get('supplementary_urls', []), limit=6):
                report.append(links)
    direct = state.get('direct_decision') if not state.get('direct_directions') else None
    if direct:
        messages = {
            'keep-listing': 'The owner kept the published listing as displayed. Third-party business identity '
                            'and any unverified Maps link retain their existing verification status.',
            'keep-pin': 'The owner retained the saved pin. The public address, name and link were left as displayed.',
            'keep-field': 'The owner retained the published ' + FIELD_NAMES.get(direct.get('field'), 'setting') + '.',
            'dismiss': 'The owner dismissed the discrepancy recorded on this issue. This decision applies to this evidence.',
            'keep-directions': 'The owner supplied the existing visitor directions address. It remains in place.',
            'maps-directions': 'The owner-approved visitor directions address passed rendered readback. '
                              'The PDF directory listing remains in place.',
            'maps-owner-pin': 'The exact marker chosen by the owner passed desktop and mobile directory readback.',
        }
        summary = messages[direct['action']]
        if direct['remaining']:
            summary += ' Still open: ' + ', '.join(FIELD_NAMES[field] for field in direct['remaining']) + '.'
            if direct.get('identity_check'):
                summary += ' A technical failure left the separate Maps business identity check incomplete.'
        elif direct.get('material_hold'):
            summary += ' A recorded discrepancy still needs review.'
        elif state['status'] == 'complete':
            summary += ' The recorded review is settled.'
    elif state.get('direct_directions'):
        summary = 'The owner supplied a visitor directions address. Publication requires independent evidence and public readback.'
    else:
        summary = None
    if direct or state.get('direct_directions'):
        pass
    elif state['status'] == 'scheduled':
        report.append(f"Targeted browser check {state['attempts'] + 1} of {MAX_RECHECKS} eligible from {state['due']}.")
    elif state['status'] == 'publisher_review' and state.get('investigation'):
        report.append(next_step(state['investigation']))
    elif state['status'] == 'publisher_review' and (state.get('google_primary') or {}).get('outcome', '').startswith('google_primary_'):
        report.append(f"Assessment held · {state['google_primary']['outcome'].removeprefix('google_primary_')}.")
    elif state['status'] in ('exhausted', 'publisher_review') and state['visits'] >= MAX_RECHECKS:
        report.append('Both targeted evidence checks are recorded. The publisher will assess the remaining fields.')
    elif state['status'] == 'complete' and not direct:
        outcome = (state.get('google_primary') or {}).get('outcome')
        if outcome == 'google_primary_inconclusive':
            report.append('Evidence review complete. The checks established no supported correction.')
        elif outcome == 'google_primary_partial_agreement':
            report.append('Evidence review complete. The bound partial match supports retaining the visitor details.')
        else:
            report.append('Closing because every recorded field is settled by the current release or verified evidence.')
    elif state['status'] == 'owner_reply_preserved':
        report.append('Existing owner reply preserved. Review of this reply is outside this automated route.')
    elif state['status'] == 'postal_evidence_held':
        report.append('The checked publisher will resolve the remaining directions question.')
    elif state['status'] == 'publisher_review':
        report.append('The next scheduled publisher review checks the remaining fields.')
    elif state['status'] == 'retained_readback':
        report.append('The owner has chosen to retain the change. The case stays open until the published field '
                      'passes rendered readback.')
    if assessment := state.get('evidence_retention'):
        report.append('**Evidence-only disposition.** This records what the evidence supports.')
        report.extend(literal(reason, 500) for reason in assessment['reasons'])
        if links := linked_sources(assessment['urls'], limit=12):
            report.append(f'Recorded evidence {links}.')
    if decision := state.get('last_owner_disposition'):
        if decision.get('url', '').startswith('https://github.com/'):
            report.append(f"Owner disposition for {decision['field'].replace('_', ' ')} was recorded from "
                          + link('the original reply', decision['url']) + '.')
    if failure := state.get('evidence_failure'):
        if failure['attempts'] >= 3:
            report.append('The original decision reached its evidence retry limit. The original reply remains '
                          'on record while the publisher waits for fresh independent evidence.')
        else:
            report.append(f"The publisher will retry the independent check on or after {failure['retry_on']} UTC.")
    if revalidation := state.get('google_revalidation'):
        problem = revalidation['problem']
        report.append(f"Google revalidation at {literal(revalidation['at'])} returned {literal(problem['kind'])} "
                      f"(`{problem['reason']}`). The question is held until a fresh check succeeds.")
    if readback := state.get('readback_failure'):
        if readback['reason'] != 'release-assets' and readback['attempts'] >= 3:
            report.append('The rendered change failed three readbacks. The publisher will keep checking the published '
                          'field using the existing approval.')
        elif readback['attempts'] >= 3:
            report.append('The publisher will check for the exact public release on its daily run. '
                          'The Pages retry budget is exhausted.')
        else:
            report.append(f"Public readback is pending. The next check is due {readback['retry_on']} UTC.")
    status = state['status']
    if not summary and status == 'scheduled':
        due = parse_utc(state['due'])
        summary = f'No owner action yet. The next Maps check is eligible from {due:%d %b %Y at %H:%M} UTC.'
    elif not summary and status == 'owner_question':
        summary = 'See the top of this issue for any current owner decision.'
        if state.get('readback_failure'):
            summary = f'Publication verification is pending. {summary}'
        elif state.get('evidence_failure'):
            summary = f'Independent evidence is still needed. {summary}'
        elif state.get('google_revalidation'):
            summary = f'The earlier question is on hold for a fresh Maps check. {summary}'
    elif not summary and status == 'complete':
        summary = {
            'google_primary_inconclusive': 'Evidence review complete. The checks found no supported correction.',
            'google_primary_partial_agreement': 'Evidence review complete. The partial match supports keeping the visitor details.',
        }.get(outcome, 'Evidence review complete for the recorded fields.')
    elif not summary:
        summary = {
            'assessment': 'Maps evidence is under assessment.',
            'exhausted': 'Targeted Maps checks have ended. Publisher review remains open.',
            'owner_reply_preserved': 'The existing owner reply remains on record.',
            'postal_evidence_held': 'Directions evidence is awaiting publisher review.',
            'publisher_review': 'Publisher review remains open.',
            'retained_readback': 'Owner decision recorded. The published field still needs verification.',
        }.get(status, 'Maps audit updated.')
    details = '\n\n'.join(report)
    return (f'{summary}\n\n<details>\n<summary>Evidence and check history</summary>\n\n'
            f'{details}\n\n</details>\n\n{trailer}')
