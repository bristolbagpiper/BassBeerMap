"""Read-only presentation for anchored, named-listing Maps issues."""

import base64
from datetime import date
from html import unescape
import re

from bass_maps_assessment import published_postcode, same_street, visitor_approval
from bass_maps_case_evidence import RELEASE_LINK, link, literal, linked_sources, plain, references, source
from bass_maps_case_intake import EVIDENCE, MARKER, PRESENTATION, RECORD, case_identity, issue_comment, issue_number
from bass_maps_cases import HEX, MAX_RECHECKS, REPO, SHA, UUID, parse_utc, signatures
from bass_maps_direct import FIELD_NAMES, intent as direct_intent
from bass_maps_followthrough import JOURNAL, SETTLED, accepted_cid, actual_check, journal_states
from bass_maps_lifecycle import MAX_ATTEMPTS, next_step
from bass_maps_owner import (CLOSED_REASSESSMENT, ELIGIBLE, approval_failure, changes_field, closed_reassessment_token,
                             comment_order, investigation, pin_move_reply, question_current, question_introduction,
                             question_scope, released_effect, reply_scope)
from bass_pin_review import AUDIT_END as PIN_REVIEW_END, TRAILER as PIN_REVIEW_TRAILER
from directory_release import distance_metres, point_valid
from venue_owner_intent import RECEIPT, bot, digest, google_cid, latest_owner, original, postcode, receipt_key, words
from venue_owner_maps import MapsHold, NamedPlace, cid_url


HISTORY = '\n\n<details>\n<summary>Earlier audit evidence</summary>\n\n'
ENVELOPE = '<!-- bass-maps-inbox:v1:'
CLOSING = '\n\n</details>\n\n' + ENVELOPE
TRAILER = re.compile(
    rf'\n\n(?:<!-- bass-maps-audit-browser:{UUID} release:{HEX} -->|{PIN_REVIEW_TRAILER})'
    rf'\n\n{EVIDENCE.pattern[1:-1]}(?:\n{PRESENTATION.pattern[1:-1]})?\n{MARKER.pattern[1:-1]}\Z'
)
MARKDOWN_LINK = re.compile(r'(?<!!)\[[^\[\]<>\r\n]+\]\(<([^<>\s]+)>\)')
UNSAFE_MARKDOWN = re.compile(r'[\[\]<>@\\\r]|\w+://|www\.|[\x00-\x08\x0b\x0c\x0e-\x1f]|\x60{3}|~{3}', re.I)
AUDIT_END = ('The owner decision will appear below on this issue when a specific change or retention '
             'is ready for review.')
FIELDS = {'postal_directions': 'directions address', 'maps_link': 'Maps link', 'maps_point': 'saved pin'}
HOUSE_NUMBER = re.compile(r'^\d+[A-Za-z]?(?:\s*[-–]\s*\d+[A-Za-z]?)?(?=\s|$)')
EXHAUSTED_TOPIC = 'review Maps evidence'


def safe_markdown(value):
    """Preserve the audit renderer's markup and allow only its evidence destinations."""
    for match in MARKDOWN_LINK.finditer(value):
        url = unescape(match[1])
        safe_source = source(url)
        if not ((safe_source and safe_source[1] == url) or url == RELEASE_LINK
                or re.fullmatch(rf'https://github\.com/{re.escape(REPO)}/blob/{SHA}/venue-registry\.json', url)
                or re.fullmatch(r'https://www\.google\.com/maps/search/\?api=1&query=[\w%+.-]+', url, re.ASCII)):
            return False
    return not UNSAFE_MARKDOWN.search(MARKDOWN_LINK.sub('', value))


def unpack(issue):
    body = issue['body']
    trailer = TRAILER.search(body)
    if not trailer:
        raise ValueError('missing Maps issue trailer')
    history, suffix = body[:trailer.start()], trailer[0]
    title = issue['title']
    if ENVELOPE in history:
        opening, separator, folded = history.partition(HISTORY)
        evidence, ending, token = folded.partition(CLOSING)
        match = re.fullmatch(rf'([A-Za-z0-9_-]{{1,1200}}):({HEX}) -->', token)
        if not separator or not ending or not match or not safe_markdown(opening):
            raise ValueError('invalid Maps presentation')
        original_title = base64.urlsafe_b64decode(match[1] + '=' * (-len(match[1]) % 4)).decode()
        binding = [issue['number'], issue['id'], title, opening, original_title, evidence + suffix]
        if match[1] != title_token(original_title) or digest(binding) != match[2]:
            raise ValueError('Maps presentation changed')
        title, history = original_title, evidence
    audit_end = PIN_REVIEW_END if re.search(PIN_REVIEW_TRAILER, suffix) else AUDIT_END
    if (not title or len(title) > 256 or not history.endswith('\n\n' + audit_end)
            or not safe_markdown(history)):
        raise ValueError('unsafe Maps audit history')
    return title, history, suffix


def original_issue(issue):
    """Recover the exact title/body for the existing historical fingerprint check."""
    if ENVELOPE not in (issue.get('body') or ''):
        return issue
    title, history, suffix = unpack(issue)
    return dict(issue, title=title, body=history + suffix)


def title_token(title):
    return base64.urlsafe_b64encode(title.encode()).decode('ascii').rstrip('=')


def validate_archive(issue, comments, states, title, history):
    expected = CLOSED_REASSESSMENT.get(issue['number'])
    if expected is None:
        return True
    assessment = next((state['google_reassessment'] for state in states if state.get('google_reassessment')), {})
    first_five = sorted(comments, key=comment_order)[:5]
    saved = dict(issue, title=title, body=history, closed_at=assessment.get('closed_at'))
    return (assessment.get('original') == expected and len(first_five) == 5
            and all(bot(comment.get('user')) and comment['created_at'] == comment['updated_at']
                    for comment in first_five)
            and closed_reassessment_token(saved, first_five) == expected)


def current_setting(field, location, row):
    if field == 'postal_directions':
        address = location.get('directions_address') or {}
        if address:
            return literal(f"{address['street']}, {address['postcode']}")
        return literal(f"{row['place_name']}, {row['postcode']}") + ' (no directions street)'
    if field == 'maps_point':
        return literal(f"{location['lat']}, {location['lng']}")
    listing = location.get('google_listing') or {}
    return (linked_sources([listing.get('maps_url')]) or
            (f"Google Place ID {literal(listing['place_id'])}" if listing.get('place_id') else 'Google Maps search'))


def postal_change(proposal, row, location, entry):
    published = location.get('directions_address') or {}
    current = published.get('street', '')
    street, code = proposal['street'], proposal['postcode']
    before, after = HOUSE_NUMBER.match(current), HOUSE_NUMBER.match(street)
    same_code = code == published.get('postcode', row['postcode'])
    cid = proposal.get('cid')
    google = link('Google', cid_url(cid)) if google_cid(cid) and proposal.get('named_place') else None
    if before and after and before[0] != after[0]:
        title = f"change {plain(before[0], 15)} to {plain(street, 55)}?"
        if words(current[before.end():]) == words(street[after.end():]):
            if not same_code:
                return title, f"{google or 'The checked address'} shows a different house number and postcode."
            reason = f"{google or 'The checked address'} shows {literal(after[0])}."
            for (provider, url), _, ref_street, ref_code, _ in references(entry, row):
                if (provider == 'CAMRA' and ref_code == code and same_street(ref_street, current)
                        and (recorded := HOUSE_NUMBER.match(ref_street)) and recorded[0] == before[0]):
                    reason += f" {link('CAMRA', url)} shows {literal(before[0])}."
                    break
            return title, reason
    else:
        target = code if current == street else street
        title = f"change directions to {plain(target, 55)}?"
    source_name = google or 'The checked address'
    if not current:
        reason = ('supplies a street address.' if same_code else 'supplies a street and a different postcode.')
    elif same_street(current, street):
        reason = 'shows a different postcode.' if not same_code else 'supplies the proposed address.'
    else:
        reason = 'shows a different street.' if same_code else 'shows a different street and postcode.'
    return title, f'{source_name} {reason}'


def checked_listing(state, cid, expected):
    if not google_cid(cid) or not re.fullmatch(HEX, expected or ''):
        raise ValueError('invalid checked Maps listing')
    panels = [panel for panel in (state.get('google_primary') or {}).get('panels', []) if panel.get('cid') == cid]
    if not panels:
        return f'Maps CID {cid}', None
    panel, = panels
    place = NamedPlace(cid, panel['name'], panel['address'], panel['marker']['lat'], panel['marker']['lng'],
                       panel['place_id'])
    try:
        if digest(visitor_approval(place)) == expected:
            return place.title, place.point
    except MapsHold:
        pass
    raise ValueError('Maps panel differs from the checked proposal')


def pin_measurement(issue, state, *, revalidation=None):
    """Render the recorded comparison without changing its decision scope."""
    if not state.get('pin_review') or not re.search(PIN_REVIEW_TRAILER, issue.get('body', '')):
        return None, False
    primary = state.get('google_primary') or {}
    saved = (primary.get('current') or {}).get('marker', {})
    panels = primary.get('panels') or []
    if len(panels) == 1 and not revalidation:
        panel, = panels
        marker, verified = panel.get('marker', {}), bool(panel.get('postcode'))
    else:
        problems = [revalidation.get('problem') or {}] if revalidation else primary.get('problems') or []
        marker = next((point for problem in problems
                       if point_valid(point := (problem.get('observation') or {}).get('marker', {}))), {})
        verified = False
    if not point_valid(saved) or not point_valid(marker):
        return None, False
    return f'{distance_metres(saved, marker):.2f}'.rstrip('0').rstrip('.'), verified


def action_view(found, question, *, retry=False):
    issue, state, _, row, location, entry = found
    field, proposal = question['field'], question['proposal']
    action = proposal['action']
    if action == 'compare' or proposal.get('observed'):
        title = 'is the saved pin in the right place?'
        if field == 'postal_directions':
            title = 'which directions address should visitors use?'
            street, code = proposal.get('street'), proposal.get('postcode')
            current = (location.get('directions_address') or {}).get('street')
            if current and street and code:
                before, after = HOUSE_NUMBER.match(current), HOUSE_NUMBER.match(street)
                if (same_street(current, street)
                        and words(before[0] if before else '') == words(after[0] if after else '')
                        and postcode(code) != postcode(published_postcode(row, location))):
                    title = 'which postcode should visitors use?'
                elif words(current) != words(street):
                    title, _ = postal_change(proposal, row, location, entry)
        if proposal.get('premises_retention'):
            title = 'keep the reviewed pin?'
        return 'Action required', title, question['text'].split('\n\n')[1:]
    current = current_setting(field, location, row)
    choices = [pin_move_reply(proposal) if proposal.get('explicit_pin_cid') else 'approve', 'keep existing']
    alternative = ''
    if action == 'choose-maps-link':
        listings = {cid: checked_listing(state, cid, binding)[0] for cid, binding in proposal['choices'].items()}
        if not listings:
            raise ValueError('invalid Maps choices')
        proposed = ' or '.join(link(literal(name, 65), cid_url(cid)) for cid, name in listings.items())
        choices = [*listings, 'keep existing']
        title = 'which Maps listing should we use?'
        reason = 'Multiple listings match the checked address.'
    elif field == 'postal_directions':
        proposed = literal(f"{proposal['street']}, {proposal['postcode']}")
        title, reason = postal_change(proposal, row, location, entry)
        alternative = ', or give the correct address'
    else:
        cid = proposal['cid']
        name, point = checked_listing(state, cid, proposal['named_place'])
        url = cid_url(cid)
        name_link = link(literal(name, 100), url)
        if field == 'maps_link':
            proposed = name_link
            title = 'use the named Maps link?'
            reason = ('Opens the checked business directly instead of a search.' if current == 'Google Maps search'
                      else 'Opens the checked business at a different Maps link.')
            if not proposal.get('pin_review'):
                alternative = ', or give the correct link'
        else:
            proposed = link(literal(f"{point['lat']}, {point['lng']}"), url) if point else f'Marker for {name_link}'
            title = 'move the saved pin to the Maps marker?'
            reason = 'The checked marker differs from the saved pin.'
        metres, verified = pin_measurement(issue, state)
        if proposal.get('explicit_pin_cid') and point:
            metres, verified = f'{distance_metres(location, point):.2f}'.rstrip('0').rstrip('.'), True
        if metres is not None and verified and proposal.get('pin_review'):
            measured = f'The verified Maps marker for the named business is {metres} m from the saved pin.'
            if field == 'maps_link':
                title = f'use the named Maps link ({metres} m pin gap)?'
                reason = f'{reason} {measured}'
            else:
                title = f'move the saved pin {metres} m to the Maps marker?'
                reason = measured
    if any(not reply_scope(choice, question, location=location) for choice in choices):
        raise ValueError('invalid Maps reply option')
    choices = ' or '.join(f'`{choice}`' for choice in choices)
    lead = 'Post a new comment: ' if retry else ''
    return 'Action required', title, [f'**Current:** {current}', f'**Proposed:** {proposed}', f'**Why:** {reason}',
                                      f'**Reply:** {lead}{choices}{alternative}.']


def status_view(label, title, next_step, reason):
    return label, title, [f'**Next.** {next_step} No reply needed.', f'**Why.** {reason}']


def investigating(title, next_step, reason):
    return 'Investigating', title, [f'**No reply needed.** {next_step}', reason]


def blocked(title, next_step, reason):
    return status_view('Blocked', title, next_step, reason)


def retry_day(record):
    return f"on or after {date.fromisoformat(record['retry_on']).isoformat()} UTC"


def receipt_stages(issue, comments, reply):
    key = receipt_key(issue, reply)
    seen = {}
    for comment in comments:
        if bot(comment.get('user')):
            for stage, binding, extra in RECEIPT.findall(comment['body']):
                if binding == key and stage in ('staged', 'pages', 'public', 'ack'):
                    if stage in seen or not comment['body'].endswith(
                            f'<!-- bass-owner-decision:v1:{stage}:{key}{":" + extra if extra else ""} -->'):
                        raise ValueError('ambiguous Maps receipt')
                    if stage in ('staged', 'public') and not re.fullmatch(SHA, extra):
                        raise ValueError('invalid Maps publication receipt')
                    if stage == 'ack' and not re.fullmatch(HEX, extra):
                        raise ValueError('invalid Maps clarification receipt')
                    seen[stage] = extra
    return key, seen


def journal_question(issue, comments, states, venue, question):
    introduction = question_introduction(comments, question)
    if not introduction:
        return None
    initial = journal_states(issue, [c for c in comments if comment_order(c) <= comment_order(introduction)],
                             venue)[-1]
    if (initial not in states or initial.get('question') != question or question['id'] !=
            digest([issue['id'], initial['revision'], question['field'], question['scope'],
                    question['proposal'], question['text']])):
        return None
    return introduction


def retained_directions(found, states, reply):
    issue, state, comments, row, location, _ = found
    field = 'postal_directions'
    decision = state.get('last_owner_disposition') or {}
    if (decision.get('action') != 'retained' or decision.get('field') != field
            or state['fields'][field] != 'owner_retained' or not original(reply)
            or decision.get('url') != reply['html_url'] or decision.get('owner') != receipt_key(issue, reply)):
        return None
    # Bind the disposition to the question active when the original reply arrived.
    history = journal_states(issue, [c for c in comments if comment_order(c) < comment_order(reply)], state['venue'])
    previous = history[-1] if history else {}
    question = previous.get('question') or {}
    if (previous.get('status') != 'owner_question' or question.get('field') != field or question.get('maps_ai')
            or (question.get('proposal') or {}).get('action') not in ('compare', 'maps-directions')
            or previous['fields'][field] in SETTLED or previous['binding'] != state['binding']
            or not question_current(found, question)
            or not journal_question(issue, comments, history, state['venue'], question)):
        return None
    settled = next((record for record in states[len(history):] if record.get('question') != question), {})
    if (settled.get('last_owner_disposition') != decision or settled.get('question')
            or settled['binding'] != state['binding'] or settled['generation'] != state['generation']
            or settled['fields'][field] != 'owner_retained'):
        return None
    scope = reply_scope(reply['body'], question, location=location)
    if scope and (scope['action'] == 'retain' or not changes_field(scope, location)):
        return f'**Directions kept.** {current_setting(field, location, row)}.'
    return None


def question_view(found, states, question, reply, revalidation):
    issue, state, comments, _, location, entry = found
    field, proposal = question['field'], question.get('proposal') or {}
    if proposal.get('action') == 'retain' or not proposal or field not in FIELDS or state['fields'][field] in SETTLED:
        raise ValueError('not a current scoped Maps question')
    introduction = journal_question(issue, comments, states, state['venue'], question)
    if not introduction:
        raise ValueError('missing or invalid original Maps question')
    if proposal['action'] not in ({'maps-link', 'choose-maps-link'} if field == 'maps_link' else
                                  {'compare', 'maps-directions' if field == 'postal_directions' else 'maps-point'}):
        raise ValueError('cross-field Maps question')
    title = f'checking the {FIELDS[field]}'
    if field == 'postal_directions' and (location.get('directions_address') or {}).get('policy_verified'):
        return investigating(title, 'The publisher will review the question against the checked directions policy.',
                             'The current release already has policy-verified directions.')
    if revalidation:
        _, retry = investigation(found, question=True)
        step = next_step(retry) if retry else 'The publisher needs a fresh check of the Google evidence.'
        metres, _ = pin_measurement(issue, state, revalidation=revalidation)
        if metres is not None:
            return blocked(f'recheck an unverified Maps marker ({metres} m)', step,
                           f'An unverified Maps marker is {metres} m from the saved pin.')
        return blocked(title, step,
                       'The latest revalidation could not confirm the proposed change.')
    fresh = question_current(found, question)
    if reply and comment_order(reply) > comment_order(introduction):
        if not original(reply):
            if fresh:
                return blocked(title, 'The publisher is holding the existing reply.',
                               'GitHub did not confirm an unedited original reply for this decision.')
        else:
            key, seen = receipt_stages(issue, comments, reply)
            scope = reply_scope(reply['body'], question, location=location)
            if fresh and proposal.get('review_only'):
                from bass_maps_owner_pin import coordinates

                if coordinates(reply['body']):
                    return blocked(title, 'Use **request pin review** if you want the publisher to compare arrival evidence.',
                                   'The saved pin was checked against the building. This comparison cannot authorise a move.')
            if fresh and scope and scope['action'] == 'review-pin' and seen.get('ack') == question['id']:
                return blocked(title, 'Entrance or arrival-point evidence on the original issue can restart the review.',
                               'The review request is recorded. The published pin has a premises review.'
                               if proposal.get('premises_retention') else
                               'The review request is recorded. The existing pin is tied to a reviewed building.')
            if failure := approval_failure(found, key):
                if failure['owner'] == key and fresh:
                    step = (f"The publisher retries the evidence check {retry_day(failure)}."
                            if failure['attempts'] < 3 else
                            'The evidence retry limit was reached. The publisher needs fresh evidence.')
                    return blocked(title, step, 'The publisher could not verify the change in the owner reply.')
            effect = released_effect(field, entry, location, reply['html_url'])
            if 'public' in seen and 'staged' in seen:
                if effect:
                    return investigating(f'finishing the {FIELDS[field]} review', 'The publisher will finish the issue.',
                                         'The change has been verified in the public release.')
                return blocked(title, 'The publisher needs to check the release against the recorded readback.',
                               'The current directory no longer shows the verified effect of this reply.')
            if 'staged' in seen and scope and scope['action'] != 'retain' and (effect or (fresh and changes_field(scope, location))):
                failure = state.get('readback_failure') or {}
                if failure.get('owner') == key and failure['field'] == field:
                    if failure['attempts'] >= 3:
                        return blocked(title, 'The publisher will check the published change again.',
                                       'The approved change reached its public verification retry limit.')
                    step = f"The publisher retries public verification {retry_day(failure)}."
                elif not effect:
                    return investigating(f'validate the staged {FIELDS[field]}',
                                         'The publisher will check protected validation and publication.',
                                         'A candidate was staged for the owner reply. Publication is unconfirmed.')
                else:
                    step = 'The publisher will verify the public change.'
                return status_view('Approved', f'verify the approved {FIELDS[field]}', step,
                                   'The publisher has recorded a candidate for this reply.')
            if fresh:
                if not scope and seen.get('ack') == question['id']:
                    return action_view(found, question, retry=True)
                return investigating(title, 'The publisher will check the owner reply.',
                                     'An owner reply is on the issue and processing is pending.')
    if not fresh:
        return investigating(title, 'The publisher needs fresh evidence before using this question.',
                             'The earlier question no longer matches the published details.')
    return action_view(found, question)


def scheduled_view(state, evidence, location, entry):
    due = parse_utc(state['due'])
    step = f"Automated recheck eligible from {due:%d %b %Y, %H:%M} UTC."
    result = state.get('result')
    if result and not actual_check(result):
        return blocked('retry the Maps check', step, 'The last browser check returned no usable evidence.')
    fields = state['fields']
    audit = evidence.partition('\n\n### Google Maps audit\n\n')[2].partition('\n\n')[0]
    labels = set(re.findall(r'URL label “(.*?)”\. This label comes from the URL\.', audit))
    if fields['maps_name'] == 'recorded_name_comparison':
        published = (location.get('google_listing') or {}).get('maps_url')
        saved = entry.get('google_listing') or {}
        if len(labels) == 1 and published and published == saved.get('maps_url'):
            observed = literal(unescape(next(iter(labels))), 80)
            name = literal(saved.get('matched_name') or saved.get('pub_name'), 80)
            name_type = 'Saved Maps name' if saved.get('matched_name') else 'Directory name'
            reason = f"{name_type}: {name}. Audit URL label: {observed}." if name else f"Audit URL label: {observed}."
        else:
            reason = 'The audit candidate matches the saved listing ID.'
        return investigating('checking the Maps link', step, reason)
    if fields['maps_point'] == 'check_marker_disagreement':
        return investigating('checking the Maps marker', step,
                             'The audit recorded a possible marker discrepancy.')
    if len(labels) == 1:
        reason = f"Audit URL label: {literal(unescape(next(iter(labels))), 80)}. Business address unverified."
    elif labels:
        reason = 'The audit found candidate links without a verified business address.'
    else:
        reason = 'The audit found no unique business match.'
    return investigating('checking the Maps listing', step, reason)


def view(found, states, evidence, reply, kept):
    issue, state, comments, row, location, entry = found
    status = state['status']
    primary = state.get('google_primary') or {}
    outcome = primary.get('outcome')
    revalidation = state.get('google_revalidation')
    from bass_maps_interpretation import blocks
    from bass_maps_owner_pin import approval_for, coordinates, disposed

    review_only = ((state.get('question') or {}).get('proposal') or {}).get('review_only')
    if reply and original(reply) and coordinates(reply['body']) and not review_only:
        key = receipt_key(issue, reply)
        if approval_for(entry, issue, reply) and not disposed(state, key):
            failure = state.get('readback_failure') or {}
            return investigating('verify the owner’s exact pin',
                                 f'Public verification retry {retry_day(failure)}.' if failure.get('owner') == key
                                 else 'The publisher will check the exact public release.',
                                 'The original pin choice and publication receipts are on the issue.')
        if not disposed(state, key) and (state.get('question') or {}).get('field') == 'maps_point':
            return investigating('verify the owner’s exact pin', 'The original reply is on this issue.',
                                 'Publication requires the same checked business and exact marker.')

    if blocks(issue, comments, state):
        return 'Investigating', 'review the owner reply', [
            'The original reply and its recorded outcome or confirmation request are in the comments.']
    if (question := state.get('question') or {}).get('maps_ai'):
        introduction = question_introduction(comments, question)
        if not introduction:
            raise ValueError('missing original address proposal')
        if reply and comment_order(reply) > comment_order(introduction):
            return 'Investigating', 'check the visitor directions reply', [
                'The confirmation and any publication readback are recorded in the comments.']
        return 'Action required', 'confirm the proposed visitor directions address', [
            'The exact current and proposed address and the confirmation question are in the comments.']
    if state.get('direct_directions'):
        pending = state['direct_directions']
        if reply and receipt_key(issue, reply) == pending['owner'] and 'ack' in receipt_stages(issue, comments, reply)[1]:
            return blocked('verify the visitor directions address',
                           'The latest reply and clarification are on this issue.',
                           'The supplied street and postcode still require independent confirmation.')
        return investigating('verify the visitor directions address',
                             'Publication requires an evidence match and public readback.',
                             'The original address reply is recorded on this issue.')
    if direct := state.get('direct_decision'):
        if direct.get('identity_check') and not state.get('question'):
            pending = ', '.join(FIELD_NAMES[field] for field in direct['remaining'])
            return investigating('review the remaining Maps details', f'Still open · {pending}.',
                                 'A technical failure left the Maps business identity check incomplete.')
        if direct.get('material_hold'):
            return investigating('review the recorded discrepancy', 'The discrepancy still needs review.',
                                 'The owner decision applies only to its recorded field.')
        if not direct['remaining']:
            return investigating('finish the Maps issue', 'The publisher will finish the issue.',
                                 'The owner decision is recorded.')
        pending = ', '.join(FIELD_NAMES[field] for field in direct['remaining'])
        if not state.get('question'):
            return investigating('review the remaining Maps details', f'Still open · {pending}.',
                                 'The owner decision already recorded on this issue still applies.')
        if reply and receipt_key(issue, reply) == (state.get('last_owner_disposition') or {}).get('owner'):
            reply = None
    if (reply and direct_intent(reply['body']) and original(reply)
            and receipt_key(issue, reply) != (state.get('last_owner_disposition') or {}).get('owner')
            and status != 'complete'):
        return investigating('review the original Maps reply', 'See the original reply on this issue.',
                             'The workflow checks the reply and records its scoped outcome here.')
    if status == 'complete':
        if not all(value in SETTLED for value in state['fields'].values()):
            return investigating('checking remaining Maps details', 'The publisher will review the remaining fields.',
                                 'The case still has unresolved checks.')
        return investigating('finishing the Maps review', 'The publisher will finish the issue.',
                             'The recorded evidence review is complete.')
    if status == 'retained_readback':
        pending = state['retained_readback']
        field, decision = pending['field'], state['last_owner_disposition']
        if (not original(reply) or decision['action'] != 'retained' or decision['field'] != field
                or receipt_key(issue, reply) != decision['owner']
                or pending['scope'] != question_scope(state, location, field)
                or not released_effect(field, entry, location, pending['publication_reply_url'])):
            return investigating('checking the retained setting', 'The publisher will review the retained setting.',
                                 'The recorded readback needs to be checked against the current release and reply.')
        return status_view('Approved', f'verify the retained {FIELDS[field]}',
                           f'The publisher checks the live setting {retry_day(pending)}.',
                           'The owner chose to retain the published setting and readback is pending.')
    if status == 'owner_question':
        question = state['question']
        label, title, lines = question_view(found, states, question, reply, revalidation)
        if kept and label == 'Action required' and question['field'] != 'postal_directions':
            if (question['field'] == 'maps_point' and question['proposal']['action'] == 'compare'
                    and len(lines) == 5 and lines[1].startswith('**Published visitor directions:**')
                    and lines[2].startswith('**Google Maps, ')
                    and lines[-1].startswith('Is the saved pin in the right spot for visitors? Reply ')):
                _, _, instruction = lines[-1].partition('? ')
                lines = [f'**Saved pin.** {current_setting("maps_point", location, row)}.', lines[2], instruction]
            return label, title, [kept, *lines]
        return label, title, lines
    if state.get('question'):
        raise ValueError('Maps question outside the active question status')
    if status == 'scheduled':
        return scheduled_view(state, evidence, location, entry)
    recorded_reason = primary['reasons'][-1] if primary.get('reasons') else ''
    reason = literal(recorded_reason, 320)
    _, retry = investigation(found)
    step = next_step(retry) if retry else None
    decision = state.get('last_owner_disposition') or {}
    link_followup = (state.get('pin_review') and decision.get('field') == 'maps_link'
                     and decision.get('action') == 'published'
                     and state['pin_review'].get('link') != accepted_cid(location))
    if retry and retry['attempts'] >= MAX_ATTEMPTS and not link_followup:
        reasons = {
            'ambiguous': 'The checks could not establish a unique named business at the published premises.',
            'unavailable': 'The checks did not return usable named-business evidence.',
            'partial': 'Google supplied only part of the business postcode.',
            'technical': 'A browser or provider failure prevented verification.',
            'conflict': 'The checked evidence still leaves a material discrepancy unresolved.',
        }
        latest = (outcome or '').removeprefix('google_primary_')
        explanation = reasons.get(latest, reasons.get(retry['outcome'], 'The evidence is incomplete.'))
        if latest == 'technical':
            step = next_step(dict(retry, outcome='technical'))
        if reason:
            explanation = f'{explanation} {reason}'
        return blocked(EXHAUSTED_TOPIC, step, explanation)
    fields = state['fields']
    if (kept and status == 'publisher_review' and outcome == 'owner_question'
            and not (retry or revalidation or state['material'] or state.get('investigation')
                     or state.get('exact_visitor') or state.get('evidence_failure') or state.get('readback_failure'))
            and fields['maps_name'] == 'primary_agrees' and fields['maps_link'] == 'candidate_matches_saved_cid'
            and fields['maps_point'] == 'awaiting_exact_marker_comparison'):
        return 'Investigating', 'check the Maps link and saved pin', [
            kept, '**No reply needed.** The publisher still needs to verify the Maps link and compare the '
            'exact Google marker with the saved pin.']
    if state.get('pin_review'):
        title = 'checking the Maps marker'
        metres = None
        if link_followup:
            return investigating(title, 'The scheduled pin review checks the marker after link readback.',
                                 'The publisher has verified the approved Maps link.')
        if re.search(PIN_REVIEW_TRAILER, issue.get('body', '')):
            metres, verified = pin_measurement(issue, state)
            if outcome == 'google_primary_ambiguous':
                reason = ('Google Maps supplied only part of the business postcode.' if primary.get('panels') else
                          'Google Maps did not confirm that the marker belongs to this pub.')
            elif outcome == 'google_primary_technical':
                reason = 'Google Maps did not return a usable business panel.'
            elif recorded_reason == 'The panel does not yet support a pin decision.':
                reason = 'The publisher still needs to review the remaining listing details.'
            if metres is not None:
                title = f'checking the {"verified" if verified else "unverified"} Maps marker ({metres} m)'
                marker = 'The verified named Maps marker' if verified else 'An unverified Maps marker'
                reason = f'{marker} is {metres} m from the saved pin. {reason}'.strip()
        if outcome in ('google_primary_technical', 'google_primary_unavailable'):
            return blocked(title if metres is not None else 'retry the Maps panel',
                           step or 'The scheduled pin review can check the panel again.', reason)
        return investigating(title, step or 'The scheduled pin review can reassess the evidence on this issue.',
                             reason or 'The current comparison needs further investigation.')
    if outcome == 'google_primary_conflict':
        return blocked('resolve conflicting Maps evidence', step or 'The scheduled publisher can reassess the evidence.',
                       reason or 'The recorded evidence conflicts with the published visitor details.')
    if outcome in ('google_primary_technical', 'google_primary_unavailable'):
        return blocked('retry the Maps assessment', step or 'The publisher can retry on its next scheduled review.',
                       reason or 'A technical failure interrupted the latest assessment.')
    if status == 'owner_reply_preserved':
        return blocked('review the existing owner reply', 'The publisher needs to review the original reply.',
                       'The reply is outside the automated Maps route.')
    if outcome == 'google_primary_ambiguous' and state['visits'] >= MAX_RECHECKS:
        return investigating('checking the Maps identity', step or 'The scheduled publisher can reassess the evidence.',
                             reason or 'The completed checks did not establish a unique business.')
    return investigating('assessing the Maps evidence', step or 'The publisher can check the evidence on a scheduled review.',
                         reason or 'The current evidence still needs a publisher assessment.')


def present(issue, comments, bundle, registry):
    """Render the first screen from the latest authenticated record, or defer the case."""
    try:
        number = issue_number(issue)
        if (not number or issue['state'] != 'open' or issue.get('locked') or not bot(issue.get('user'))
                or not isinstance(comments, list) or issue.get('comments', len(comments)) != len(comments)
                or any(issue_comment(comment) != number or not isinstance(comment['body'], str)
                       for comment in comments) or len({comment['id'] for comment in comments}) != len(comments)):
            return None
        keys, valid, anchored, body_evidence = case_identity(issue, comments)
        if not valid or len(keys) != 1:
            return None
        (venue, kind), = keys
        if (kind != 'named-listing' or MARKER.findall(issue['body']) != [(venue, kind)]
                or len(body_evidence) != 1 or not body_evidence <= anchored
                or any(bot(comment.get('user')) and comment['created_at'] != comment['updated_at']
                       and any(marker.search(comment['body']) for marker in (EVIDENCE, RECORD, JOURNAL))
                       for comment in comments)):
            return None
        title, evidence, suffix = unpack(issue)
        states = journal_states(issue, comments, venue)
        if not states or not validate_archive(issue, comments, states, title, evidence + suffix):
            return None
        state = states[-1]
        entry, location = registry['venues'][venue], bundle['locations'][venue]
        row = dict(entry['listing'], venue_id=venue)
        # Interrupted legacy reconciliations still bind the issue's exact current bytes.
        if (state.get('reconciled_notice') or [item for item in bundle['rows'] if item['venue_id'] == venue] != [row]
                or state['status'] not in ELIGIBLE | {'complete'}
                or (not state.get('question') and state['binding'] != signatures(row, location)['binding_signature'])):
            return None
        name = plain(row['pub_name'], 65)
        town = re.sub(r'\s*:\s*', ' – ', plain(row['place_name'], 55))
        if not name or not town:
            return None
        found = issue, state, comments, row, location, entry
        reply = latest_owner(issue, comments)
        kept = retained_directions(found, states, reply) if state['status'] in ('owner_question', 'publisher_review') else None
        label, topic, lines = view(found, states, evidence, reply, kept)
        if (topic != EXHAUSTED_TOPIC and not state.get('question') and not state.get('direct_directions')
                and not kept
                and state['status'] in ('scheduled', 'publisher_review', 'assessment', 'exhausted', 'postal_evidence_held')):
            lines.append('You can reply here in your own words. Say which detail should stay or change. '
                         'For a visitor address, include the street and full UK postcode.')
        new_title = f'{name}, {town}: {topic}'
        opening = '\n\n'.join(lines)
        if not safe_markdown(opening):
            return None
        seal = digest([number, issue['id'], new_title, opening, title, evidence + suffix])
        body = f'{opening}{HISTORY}{evidence}{CLOSING}{title_token(title)}:{seal} -->{suffix}'
        return {'label': label, 'title': new_title, 'body': body}
    except (KeyError, ValueError, TypeError, IndexError, AttributeError):
        return None
