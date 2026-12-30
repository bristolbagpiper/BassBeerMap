"""Maps cases in the existing authenticated owner publisher."""

from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
import re
import tempfile

from bass_maps_assessment import (PIN_REVIEW_METRES, address_from_panel, address_street, checked_panel, different_directions,
                                  observation_time, panel_details, published_details, published_postcode,
                                  reviewed_building_gap, reviewed_building_pin,
                                  repeated_postcode_agrees, same_street, split_panel_street, visitor_approval)
from bass_maps_case_evidence import link, linked_sources, literal, plain, references, source
from bass_maps_case_intake import EVIDENCE, MARKER, PRESENTATION, RECORD, case_identity, issue_comment, issue_number
from bass_maps_cases import HEX, MAX_RECHECKS, UUID, feature, named_marker, parse_utc, signatures, valid_recheck
from bass_maps_direct import (ADDRESS_QUALIFIER, identity_check_pending, intent as direct_intent, listing_snapshot,
                              remaining, same_published_name)
from bass_maps_followthrough import (JOURNAL, SETTLED, accepted_cid, actual_check, check_history, field_decisions,
                                    initial_state, journal_comment, journal_states, read_journal, request_for)
from bass_maps_lifecycle import MAX_ATTEMPTS, advance, due, evidence_scope, journal_retry
from bass_maps_panel import saved_pub_title_variant
import bass_maps_owner_pin as owner_pin
from directory_release import distance_metres, point_valid, venue_key
import directions_policy as directions
from google_listings import norm
from request_pages_release import LIVE_URL
from venue_owner_evidence import Evidence, EvidenceHold, ProviderHTTP, pc_in
from venue_owner_intent import (GOOGLE_CID, POSTCODE, RECEIPT, automation, body_hash, bot, digest, google_cid, latest_owner, original,
                               postcode, receipt_key, receipts, words)
from venue_owner_maps import MapsHold, NamedPlace, cid_url, listing_cid, publishable_maps_point


ELIGIBLE = {'assessment', 'scheduled', 'exhausted', 'postal_evidence_held', 'owner_reply_preserved',
            'publisher_review', 'owner_question', 'retained_readback'}
MAX_CASES = 4
ADDRESS = r"[\w ,.\x26’'\-]{5,260}"
APPROVAL = re.compile(r'(?:yes[, ]+)?(?:i )?(?:approv(?:e|ed)(?: (?:it|this|the recommendation))?|'
                      r'agreed|yes(?:,? please)?|go ahead)', re.I)
REVIEWED_PIN_RECOMMENDATION = (
    'I recommend keeping the reviewed building pin. The Google marker alone does not establish a '
    'better arrival point for visitors. Reply **keep existing** or **request pin review**. '
    'A review request does not authorise moving the pin. You can add visitor evidence in a separate comment.')
REVIEWED_PIN_APPROVAL = re.compile(r'approve[.!]?', re.I)
REVIEWED_PIN_RETAIN = 'reviewed-pin-retention'
KEEP_POSTCODE = r'(?:please )?keep (?:the )?(?:existing|current|published) (?:directions )?postcode'
OMIT_NUMBER = re.compile(rf'{KEEP_POSTCODE}(?:[.,;]\s*|\s+and\s+|\n\s*)'
                         r'(?:please )?(?:omit|leave out) (?:the )?(?:(?:house|street) )?number[.!]?', re.I)
RAMS_HEAD = (56, 6906821267, 'v-24865350-c8b8-5220-878f-27452e3d1a13')
RAMS_HEAD_REPLY = 7595014844
RAMS_HEAD_CLARIFICATION = 7595029083
# SHA-256 of each original bot case and its five public comments. The canonical
# fields are defined in closed_reassessment_token and exclude mutable API counts.
CLOSED_REASSESSMENT = {
    68: '948eb733905ef3c050a44b6cff3b55f8207157d9369287e7117e1242f0f00a6e',
    69: '721ad363ad065a4dc1effc4e81304d0c2cbb16a07fbc1ba967bb02ce5fd0114f',
    70: 'f53b7f5208e88e8927286c9daa43f915ca056baffad57670670ac1940bee711f',
    71: '4b906a821b1574b434b925c07c6d481e8dc1879bc98f3cd27fc341479409da95',
    72: '45f93d2fc9c6d1cd623adc55f7e794e24feb7ce3f5d5d0ae4d83f0b3cf3409c5',
    73: 'b91d98018862698e0935f6acf9fcb67b08fde7992e91724817337ab6a6091801',
    74: '1b805c3cb5cd74ef5e83b0600f01b2b3b610f0b955247c2ed80fd13b69736c2a',
    75: '6262d395780eb95459a77152fd353d95b5ba539d7956ec40c20f69776eab7a46',
    76: '7c1744fb290a7b19f56096932fc382bde208b9d0baa053da2b83f70c8a8ce564',
}


def candidates(api, *, include_closed=False, excluded=None):
    issues, threads = {}, {}
    for issue in api.pages(query='state=all&'):
        if (number := issue_number(issue)) and bot(issue.get('user')):
            issues[number] = issue
    for comment in api.pages('/comments'):
        if bot(comment.get('user')) and (RECORD.search(comment.get('body') or '') or EVIDENCE.search(comment.get('body') or '')):
            number = issue_comment(comment)
            if number in issues:
                threads.setdefault(number, []).append(comment)
    found, conflicted = {}, set()
    for number, issue in issues.items():
        keys, valid, anchored, _ = case_identity(issue, threads.get(number, []))
        if not valid or not anchored:
            conflicted.update(venue for venue, kind in keys if kind == 'named-listing')
            if excluded is not None and issue['state'] == 'open' and any(kind == 'named-listing' for _, kind in keys):
                excluded[number] = 'case-binding-held'
        if valid and anchored and len(keys) == 1 and (key := next(iter(keys)))[1] == 'named-listing':
            found.setdefault(key[0], []).append(number)
    if excluded is not None:
        for venue, numbers in found.items():
            if venue in conflicted or len(numbers) > 1:
                excluded.update((number, 'case-identity-conflict') for number in numbers
                                if issues[number]['state'] == 'open')
    return {numbers[0]: venue for venue, numbers in found.items() if len(numbers) == 1 and venue not in conflicted
            and (include_closed or issues[numbers[0]]['state'] == 'open')}


def context(workflow, number):
    venue = candidates(workflow.api).get(number)
    return bound_context(workflow, number, venue)


def bound_context(workflow, number, venue, *, expected_issue_id=None, allow_closed=False):
    if venue not in workflow.bundle['locations']:
        return None
    issue = workflow.api.request('GET', f'/{number}')
    comments = list(workflow.api.pages(f'/{number}/comments'))
    if (issue_number(issue) != number or (expected_issue_id is not None and issue['id'] != expected_issue_id)
            or (issue['state'] != 'open' and not allow_closed) or not bot(issue.get('user'))
            or issue.get('locked') or issue.get('comments', len(comments)) != len(comments)
            or len({comment['id'] for comment in comments}) != len(comments)
            or any(issue_comment(comment) != number or
                   (bot(comment.get('user')) and comment.get('created_at') != comment.get('updated_at')
                    and (any(marker.search(comment.get('body') or '') for marker in (JOURNAL, RECORD, EVIDENCE))
                         or '<!-- bass-pin-panel-lead:' in (comment.get('body') or '')))
                   for comment in comments)):
        return None
    keys, valid, anchored, _ = case_identity(issue, comments)
    if not valid or not anchored or keys != {(venue, 'named-listing')}:
        return None
    state = read_journal(issue, comments, venue)
    entry = workflow.registry['venues'][venue]
    row = dict(entry['listing'], venue_id=venue)
    location = workflow.bundle['locations'][venue]
    binding = signatures(row, location)['binding_signature']
    if not state:
        # Adopt a pre-journal issue in place. Its immutable anchor already identifies the venue.
        state = initial_state(issue, [venue, binding, None, 0, []], row, location, entry, None)
        state.update(revision=0, status='publisher_review')
    if state['status'] not in ELIGIBLE | {'complete'} or (binding != state['binding'] and not state.get('question')):
        return None
    return issue, state, comments, row, location, entry


def question_scope(state, location, field):
    return digest([state['generation'], field, {key: location.get(key) for key in
                                               ('directions_address', 'google_listing', 'lat', 'lng', 'precision')}])


def question_current(found, question):
    _, state, _, row, location, entry = found
    current = (state['binding'] == signatures(row, location)['binding_signature']
               and question_scope(state, location, question['field']) == question['scope'])
    proposal = question.get('proposal') or {}
    if current and proposal.get('premises_retention'):
        from bass_pin_review import retained_premises_gap

        report = state.get('google_primary') or {}
        panels = report.get('panels', [])
        return (not state.get('google_revalidation') and not state['material'] and state['visits'] == 0
                and report.get('current') == published_details(row, location)
                and report.get('outcome') == 'owner_question' and report.get('problems') == []
                and len(panels) == 1 and proposal['evidence'] == digest(panels[0])
                and (review := retained_premises_gap(row, location, entry, panels[0]))
                and proposal['premises_retention'] == digest(review))
    if current and proposal.get('review_only'):
        report = state.get('google_primary') or {}
        panels = report.get('panels', [])
        return (report.get('current') == published_details(row, location) and not report.get('problems')
                and len(panels) == 1 and proposal['evidence'] == digest(panels[0])
                and bool(reviewed_building_gap(row, location, entry, panels[0])))
    if not current or not (question.get('proposal') or {}).get('explicit_pin_cid'):
        return current
    report = state.get('google_primary') or {}
    panels = report.get('panels', [])
    _, basis, _, _ = field_decisions([state['venue'], state['binding'], None, 0, []], row, location, entry)
    return (state['basis'] == basis and report.get('current') == published_details(row, location)
            and len(panels) == 1 and split_pin_identity(row, location, entry, panels[0]))


def prior_proposal(states, binding, question, *, generation=None):
    reply_rules = {'pin_review', 'explicit_pin_cid'}
    proposal = {key: value for key, value in question['proposal'].items() if key not in reply_rules}
    return any(record['binding'] == binding and prior.get('field') == question['field']
               and (generation is None or record['generation'] == generation)
               and {key: value for key, value in (prior.get('proposal') or {}).items() if key not in reply_rules} == proposal
               for record in states if (prior := record.get('question')))


def authenticated_reply(workflow, found):
    issue, state, comments, *_ = found
    question = state.get('question')
    if not question:
        return None
    introduction = question_introduction(comments, question)
    if not introduction:
        return False
    reply = latest_owner(issue, comments)
    if not reply or (reply['created_at'], reply['id']) <= comment_order(introduction):
        return None
    if reviewed_pin_approval(reply['body'], question):
        # This admits the original pair for replay. Only the event handler may
        # settle it, after independently proving any pending receipt.
        return (question_current(found, question) and owner_pin.exact_bot(workflow, issue, introduction)
                and named_original(workflow, found)) or False
    from bass_maps_interpretation import mentions, newer_interpretation

    if newer_interpretation(comments, introduction) and question['field'] not in mentions(reply['body']):
        return False
    if state.get('direct_decision') and receipt_key(issue, reply) == (state.get('last_owner_disposition') or {}).get('owner'):
        return None
    return verified_original(workflow, issue, reply)


def comment_order(comment):
    return comment['created_at'], comment['id']


def question_introduction(comments, question):
    ending = f'\n\n{question["text"]}\n\n<!-- bass-maps-owner-question:{question["id"]} -->'
    matches = [comment for comment in comments if bot(comment.get('user'))
               and JOURNAL.search(comment.get('body') or '') and comment['body'].endswith(ending)]
    return matches[0] if len(matches) == 1 else None


def verified_original(workflow, issue, reply):
    if not original(reply) or automation(reply):
        return False
    direct = workflow.api.request('GET', f'/comments/{reply["id"]}')
    fields = ('id', 'node_id', 'created_at', 'updated_at', 'body', 'html_url', 'user', 'performed_via_github_app')
    return reply if (all(direct.get(key) == reply.get(key) for key in fields)
                     and issue_comment(direct) == issue['number'] and workflow.api.unedited(direct)) else False


def same_event(event, issue, reply):
    comment = event['comment']
    return (event['issue'].get('id') == issue['id'] and issue_number(event['issue']) == issue['number']
            and not event['issue'].get('locked') and issue_comment(comment) == issue['number']
            and all(comment.get(key) == reply.get(key)
                    for key in ('id', 'node_id', 'body', 'created_at', 'updated_at', 'performed_via_github_app'))
            and all((comment.get('user') or {}).get(key) == reply['user'].get(key) for key in ('id', 'login', 'type')))


def named_original(workflow, found, *, event=None, captured=False):
    issue, state, comments, row, location, entry = found
    _, _, anchored, body_evidence = case_identity(issue, comments)
    if (MARKER.findall(issue['body']) != [(state['venue'], 'named-listing')]
            or not body_evidence or not body_evidence <= anchored
            or state['binding'] != signatures(row, location)['binding_signature']
            or any(marker in issue['body'] for marker in (
                '<!-- bass-pin-duplicate:', '<!-- bassbeermap-trading-review:', '<!-- bass-venue-review:'))
            or [item for item in workflow.bundle['rows'] if item['venue_id'] == state['venue']] != [row]):
        return None
    reply = latest_owner(issue, comments)
    if not reply or (event and not same_event(event, issue, reply)):
        return None
    # An automated or malformed later owner-account message must not select an older reply.
    if any((comment.get('user') or {}).get('id') == reply['user']['id']
           for comment in comments if comment['id'] > reply['id']):
        return None
    key = receipt_key(issue, reply)
    pending = state.get('direct_directions') or {}
    consumed = state.get('direct_decision') and key == (state.get('last_owner_disposition') or {}).get('owner')
    anchors = [item for item in comments if bot(item.get('user')) and (
        JOURNAL.search(item['body']) or EVIDENCE.search(item['body']) or '<!-- bass-pin-panel-lead:' in item['body'])]
    # Before the first journal revision, the original bot trailer must bind
    # the entire public release. Later revisions carry their own field binding.
    if not state['revision'] and re.findall(
            rf'^<!-- (?:bass-maps-audit-browser:{UUID} release:|bass-pin-panel-review:v1:)({HEX}) -->$',
            issue['body'], re.M) != [workflow.bundle['release_id']]:
        return None
    if not anchors:
        return None
    if not captured and not consumed and pending.get('owner') != key:
        if comment_order(reply) <= max(map(comment_order, anchors)):
            return None
        _, basis, _, _ = field_decisions([state['venue'], state['binding'], None, 0, []], row, location, entry)
        current = (state.get('google_primary') or {}).get('current')
        snapshot = (state.get('direct_decision') or {}).get('listing')
        if (state['basis'] != basis or (snapshot and snapshot != listing_snapshot(row, location))
                or (not snapshot and current and current != published_details(row, location))):
            return None
    return verified_original(workflow, issue, reply) or None


def direct_original(workflow, found, *, event=None):
    reply = latest_owner(found[0], found[2])
    scope = direct_intent(reply['body']) if reply else None
    verified = named_original(workflow, found, event=event) if scope else None
    return (verified, scope) if verified else (None, None)


def evidence_anchor(comments):
    return digest([(item['id'], body_hash(item['body'])) for item in sorted(comments, key=comment_order)
                   if bot(item.get('user')) and (EVIDENCE.search(item['body']) or
                                                '<!-- bass-pin-panel-lead:' in item['body'])])


def direct_pending(workflow, found, payload=None):
    """Bind publication and recovery to the same author, listing and journal."""
    issue, state, comments, row, location, entry = found
    pending = state.get('direct_directions')
    if not pending:
        return None
    reply, scope = direct_original(workflow, found)
    if (not reply or scope['action'] != 'maps-directions' or pending['owner'] != receipt_key(issue, reply)
            or state['generation'] != pending['generation'] or pending['anchor'] != evidence_anchor(comments)):
        return None
    current, previous = listing_snapshot(row, location), pending['listing']
    if payload:
        _, basis, _, _ = field_decisions([state['venue'], state['binding'], None, 0, []], row, location, entry)
        if (current != previous or basis != state['basis']
                or payload['comment'] != reply['id'] or payload['hash'] != body_hash(reply['body'])
                or payload['evidence'] != digest(pending) or payload['intent'] != {'action': 'maps-directions'}):
            return None
    elif (current[:3] + current[4:] != previous[:3] + previous[4:]
          or changes_field(scope, location) or not released_effect('postal_directions', entry, location, reply['html_url'])):
        return None
    return reply, scope


def keeps_postcode_without_number(body):
    return bool(OMIT_NUMBER.fullmatch(body.strip()))


def reviewed_pin_approval(body, question):
    proposal = question.get('proposal') or {}
    return (REVIEWED_PIN_APPROVAL.fullmatch(body.strip()) and question.get('field') == 'maps_point'
            and not question.get('maps_ai') and question.get('retain') == 'Keep the published pin'
            and set(proposal) == {'action', 'review_only', 'evidence'}
            and proposal['action'] == 'compare' and proposal['review_only'] is True
            and question['text'].endswith('\n\n' + REVIEWED_PIN_RECOMMENDATION))


def reply_scope(body, question, *, location=None):
    if reviewed_pin_approval(body, question):
        return {'action': REVIEWED_PIN_RETAIN, 'field': 'maps_point'}
    if question.get('maps_ai'):
        from bass_maps_interpretation import confirmation

        return confirmation(body, question)
    if question['field'] == 'postal_directions' and keeps_postcode_without_number(body):
        if location is not None and not re.search(r'\d', (location.get('directions_address') or {}).get('street') or ''):
            return {'action': 'retain', 'field': 'postal_directions'}
        return None
    if question.get('proposal') is not None:
        return scoped_reply(body, question)
    # Older questions remain usable with their original explicit reply format.
    lines = body.strip().splitlines()
    first = lines[0].strip().rstrip('.') if lines else ''
    field = question['field']
    if len(lines) == 1 and first.casefold() == question['retain'].casefold():
        return {'action': 'retain', 'field': field}
    fsa_id = ''
    if len(lines) == 2:
        match = re.fullmatch(r'FSA establishment ([1-9][0-9]{0,11})\.?', lines[1].strip(), re.I)
        if not match:
            return None
        fsa_id = match[1]
    elif len(lines) != 1:
        return None
    if field == 'postal_directions':
        address = re.fullmatch(rf'Use directions address: ({ADDRESS})', first, re.I)
        if address and not ADDRESS_QUALIFIER.search(address[1]):
            return dict(action='maps-directions', address=address[1], fsa_id=fsa_id)
        return None
    verb = 'Use Maps CID' if field == 'maps_link' else 'Replace the saved pin with the exact marker for Maps CID'
    match = re.fullmatch(rf'{verb} ({GOOGLE_CID})', first, re.I)
    if match and google_cid(match[1]) and (match[1] in question['cids'] or field == 'maps_link'):
        return dict(action='maps-link' if field == 'maps_link' else 'maps-point', cid=match[1], fsa_id=fsa_id)
    return None


def scoped_reply(body, question):
    reply = body.strip().rstrip('.!').strip()
    proposal = question['proposal']
    if (proposal.get('review_only') or proposal.get('premises_retention')) and re.fullmatch(
            r'(?:please )?request (?:a )?pin review', reply, re.I):
        return {'action': 'review-pin', 'field': 'maps_point'}
    if '\n' in reply or '\r' in reply:
        return None
    field = question['field']
    retain = {'action': 'retain', 'field': field}
    setting = {'postal_directions': r'directions(?: (?:postcode|address))?',
               'maps_link': r'(?:Maps )?link', 'maps_point': r'(?:saved )?pin'}[field]
    if re.fullmatch(rf'(?:please )?(?:reject|no|keep (?:the )?(?:existing|current)(?: (?:one|setting|{setting}))?|'
                    r'keep it(?: as is| unchanged)?|leave (?:it|this) (?:alone|unchanged|as is)|do not change (?:it|anything))', reply, re.I
                    ) or reply.casefold() == question['retain'].casefold():
        return retain
    if APPROVAL.fullmatch(reply):
        if proposal.get('explicit_pin_cid') or proposal['action'] in ('choose-maps-link', 'compare'):
            return None
        return dict(proposal)
    reply = re.sub(r'^(?:actually|no),\s*', '', reply, count=1, flags=re.I)

    if field == 'postal_directions':
        if re.match(rf'{KEEP_POSTCODE}\b', reply, re.I):
            return None  # A different or additional instruction is not a directions address.
        correction = re.fullmatch(
            rf'(?:(?:please )?(?:use (?:the )?(?:(?:directions )?(?:address|postcode)\s*(?:of|to|as|:)?\s*)?'
            rf'|(?:set|change|correct|update) (?:the )?(?:(?:directions )?(?:address|postcode)|it)\s*(?:to|:|=)\s*)'
            rf'|(?:the )?(?:directions )?(?:address|postcode) (?:is|should be) )?({ADDRESS})', reply, re.I)
        if not correction:
            return None
        address = correction[1].strip()
        codes = list(re.finditer(rf'\b{POSTCODE}\b', address, re.I))
        if len(codes) != 1 or codes[0].end() != len(address) or ADDRESS_QUALIFIER.search(address) or re.search(
                r'\b(?:and (?:also |please )?(?:move|change|update|replace|set|use|keep|rename)|'
                r'pdf|\bmaps (?:link|pin)|directory postcode|instead of)\b', address, re.I):
            return None
        street = address[:codes[0].start()].strip(' ,').split(',')[0]
        if not street:
            street = question.get('street') or ''
        if len(street) < 5 or len(words(street).split()) < 2:
            return None
        return dict(action='maps-directions', street=street, postcode=postcode(codes[0][0]))

    if question['proposal']['action'] == 'compare':
        return None
    value = rf'({GOOGLE_CID}|https://(?:www\.)?google\.com/maps(?:\?cid={GOOGLE_CID}|/place/[^\s<>]+))'
    if field == 'maps_link':
        match = re.fullmatch(rf'(?:(?:please )?(?:use|set|change|replace) (?:(?:the )?(?:Google )?Maps '
                             rf'(?:link|CID)(?: (?:to|with))?\s*:?\s*)?)?{value}', reply, re.I)
    else:
        match = re.fullmatch(rf'(?:please )?(?:move|replace) (?:the )?(?:saved |published )?pin (?:to|with) '
                             rf'(?:the (?:exact )?marker (?:for|at) )?(?:Maps CID )?{value}', reply, re.I)
    if not match:
        return None
    value = match[1].replace('https://google.com/', 'https://www.google.com/', 1)
    cid = value if google_cid(value) else listing_cid(value) or feature(value)
    if not cid or (field == 'maps_point' and cid != question.get('current_cid')):
        return None
    scope = dict(action='maps-link' if field == 'maps_link' else 'maps-point', cid=cid)
    proposal = question['proposal']
    if proposal.get('pin_review') is True:
        if cid != proposal['cid']:
            return None
        return {key: value for key, value in proposal.items() if key != 'explicit_pin_cid'}
    named = (proposal.get('choices', {}).get(cid) or
             (proposal.get('named_place') if proposal.get('cid') == cid else None))
    return dict(scope, named_place=named) if named else scope


def changes_field(scope, location):
    if scope['action'] == 'maps-link':
        return scope['cid'] != accepted_cid(location)
    if scope['action'] == 'maps-directions':
        current = location.get('directions_address') or {}
        code = scope['postcode'] if 'postcode' in scope else pc_in(scope['address'])
        street = scope['street'] if 'street' in scope else scope['address'].split(',')[0]
        return code != current.get('postcode') or words(street) != words(current.get('street') or '')
    return True


def update(workflow, found, *, checkpoint=False, audit=None, **changes):
    issue, state, *_ = found
    workflow.assert_main()
    updated = dict(state, **changes, revision=state['revision'] + 1)
    text = journal_comment(updated, checkpoint=checkpoint)
    question = changes.get('question')
    if question and question != state.get('question'):
        text += f'\n\n{question["text"]}\n\n<!-- bass-maps-owner-question:{question["id"]} -->'
    if audit:
        from bass_maps_interpretation import post

        post(workflow, issue, f'{audit}\n\n{text}')
        return updated
    response = workflow.api.request('POST', f'/{issue["number"]}/comments', {'body': text})
    if issue_comment(response) != issue['number'] or not bot(response.get('user')) or response['body'] != text:
        raise RuntimeError('Maps owner journal receipt did not match')
    return updated


def checked_address(workflow, found, evidence):
    return assess_address(workflow, found, evidence)[0]


def assess_address(workflow, found, evidence):
    _, state, _, row, location, entry = found
    proposal = (state.get('question') or {}).get('proposal') or {}
    try:
        place, panel = checked_panel(evidence, row, location, entry, workflow.registry, proposal.get('cid'), full=True)
        return dict(address_from_panel(panel), named_place=digest(visitor_approval(place)), panel=panel), None
    except (EvidenceHold, MapsHold) as error:
        return None, error


def pin_move_reply(proposal):
    return f'Move the pin to Maps CID {proposal["cid"]}'


def make_question(found, field, *, address=None, checked=None, point=None, pin_review=False, observation=None,
                  explicit_pin_cid=False, reviewed_pin=None, premises_retention=None):
    issue, state, _, row, location, entry = found
    current_cid = accepted_cid(location)
    listing = location.get('google_listing') or {}
    published = location.get('directions_address') or {}
    public_link = linked_sources([listing.get('maps_url')])
    if not public_link:
        public_link = (f'uses Google place ID {literal(listing["place_id"])}' if listing.get('place_id')
                       else 'uses a directory search')
    facts = (f'**Published for {literal(row["pub_name"])}.** Directory postcode {literal(row["postcode"])}. '
             f'Directions {literal(published["street"] + ", " + published["postcode"]) if published else "use the directory locality and postcode"}. '
             f'Pin `{location["lat"]}, {location["lng"]}`. Maps link {public_link}.')
    sources = []
    street = published.get('street') or (address or {}).get('street')
    if observation and (field == 'maps_point' and not point or field == 'postal_directions' and not address):
        label = FIELD_NAMES_FOR_QUESTION[field]
        keep = 'Keep the published pin' if field == 'maps_point' else 'Keep the published directions'
        call = ('Is the saved pin in the right spot for visitors?' if field == 'maps_point'
                else 'Which street and postcode should visitors use?')
        proposal = dict(action='compare', evidence=digest(observation['panel']))
        text = f'{call} Reply **keep existing** or describe what needs correcting on this issue.'
        if reviewed_pin:
            proposal['review_only'] = True
            text = REVIEWED_PIN_RECOMMENDATION
        if premises_retention:
            proposal['premises_retention'] = digest(premises_retention)
            uncertainty = ('Google does not show a street address for this business. The full postcode matches the directory.'
                           if not observation['panel']['street'] else
                           'Google shows the same address, but the marker does not establish the visitor arrival point.')
            text = (f'{uncertainty} I recommend keeping the reviewed {premises_retention["precision"]} pin. '
                    'Reply **keep existing**, or **request pin review** and add entrance or arrival-point evidence. '
                    'The published pin stays in place pending any further review.')
        alternative = ''
    elif field == 'postal_directions':
        keep = 'Keep the published directions' if published else 'Leave the directions address blank'
        if not address or not address['street'] or not address['postcode']:
            return None
        proposal = dict(action='maps-directions', street=address['street'], postcode=address['postcode'])
        if not different_directions(row, location, address):
            return None
        if address.get('named_place'):
            proposal.update(cid=address['cid'], named_place=address['named_place'])
        if observation:
            proposal['observed'] = True
        sources = [address.get('link')]
        text = f"Show **{literal(address['street'])}, {address['postcode']}** as the directions address."
        if published:
            for (provider, url), _, reference_street, code, _ in references(entry, row):
                if (provider == 'CAMRA' and code == published['postcode'] and reference_street
                        and same_street(reference_street, published['street'])):
                    text += (f" Google shows **{literal(address['street'])}**. "
                             f"{link('CAMRA', url)} records **{literal(reference_street)}**, "
                             "which matches the published directions.")
                    break
        alternative = 'supply a corrected directions address'
        if street:
            alternative += f' (a postcode alone uses {literal(street)})'
        else:
            alternative += ' (include the street if known)'
        label = 'Directions address'
    elif field == 'maps_link':
        keep = 'Keep the published Maps link' if listing else 'Leave the Maps link unpublished'
        alternatives = {cid: place for cid, place in (checked or {}).items() if cid != current_cid}
        if not alternatives:
            return None
        if len(alternatives) == 1:
            cid, place = next(iter(alternatives.items()))
            proposal = dict(action='maps-link', cid=cid, named_place=digest(visitor_approval(place)))
            text = f'Use {link(literal(place.title), place.link)} at {literal(place.address)} as the Maps link.'
        else:
            proposal = dict(action='choose-maps-link', choices={
                cid: digest(visitor_approval(place)) for cid, place in alternatives.items()})
            text = 'These listings match the checked business address.\n\n' + '\n'.join(
                f'- {link(literal(place.title), place.link)} at {literal(place.address)} (CID `{cid}`)'
                for cid, place in alternatives.items())
        alternative = 'give the correct full Google Maps link or listing CID'
        label = 'Maps visitor link'
    else:
        limit = PIN_REVIEW_METRES if pin_review else 50
        if not current_cid or not point or point['google_link'] != listing or distance_metres(location, point['google_point']) <= limit:
            return None
        keep = 'Keep the published pin'
        proposal = dict(action='maps-point', cid=current_cid, named_place=digest(point))
        marker = point['google_point']
        summary = 'The proposed pin is' if explicit_pin_cid else 'Move the saved pin to'
        text = (f'{summary} `{marker["lat"]}, {marker["lng"]}`, the exact checked marker for '
                f'{link(literal(point["google_title"]), cid_url(current_cid))} at {literal(point["google_address"])}.')
        alternative = f'ask to move the pin to the marker for Maps CID {current_cid}'
        label = 'Saved BassBeerMap pin'
    if address and field != 'postal_directions':
        sources = [address.get('link')]
    scope = question_scope(state, location, field)
    source_links = linked_sources(sources)
    if source_links:
        text += f' Sources: {source_links}.'
    if pin_review:
        proposal['pin_review'] = True
    if explicit_pin_cid:
        proposal['explicit_pin_cid'] = True
    prompt = ('' if proposal['action'] == 'compare' else
              'Which postcode should visitors use? Reply with the postcode or **keep existing**.' if
              observation and field == 'postal_directions' and street and same_street(street, address['street']) else
              f'Reply **{pin_move_reply(proposal)}** or **keep existing** on this issue.' if explicit_pin_cid else
              'Reply **approve** or **keep existing** on this issue.' if pin_review else
              'Which Maps listing should the directory link to? Reply with one Maps CID or **keep existing**.'
              if proposal['action'] == 'choose-maps-link' else
              f'**Should I follow this recommendation for the {label.lower()}?** '
              f'Reply **approve**, **keep existing**, or {alternative}.')
    if observation:
        panel = observation['panel']
        marker = panel['marker']
        current_address = ', '.join(filter(None, [published.get('street') or row['place_name'],
                                                  published_postcode(row, location)]))
        observed = (f'**Published visitor directions:** {literal(current_address)}.\n\n'
                    f'**Google Maps, {literal(observation["at"])}:** '
                    f'{link(literal(panel["name"]), panel["link"])} at {literal(panel["address"])}. '
                    f'Marker `{marker["lat"]}, {marker["lng"]}` '
                    f'({distance_metres(location, marker):.2f} m from the saved pin).')
        if field == 'postal_directions':
            observed += '\n\nThis decision covers visitor directions only. The PDF listing, pin and Maps link stay as published.'
        elif field == 'maps_point':
            if reviewed_pin:
                saved_point = link('Saved point', f'https://www.google.com/maps?q={location["lat"]},{location["lng"]}')
                evidence = link('building reviewed for the saved pin', reviewed_pin['building_url'])
                observed += f'\n\n**Premises evidence:** The {saved_point} was checked against the {evidence}.'
            elif premises_retention:
                if premises_retention.get('building_url'):
                    evidence = link('building recorded in the premises review', premises_retention['building_url'])
                    observed += f'\n\n**Premises evidence:** The saved pin has a review for the {evidence}.'
                observed += '\n\nVisitor directions and the Maps link stay as published.'
            else:
                observed += '\n\nThe PDF listing, visitor directions and Maps link stay as published.'
        facts = f'{facts}\n\n{observed}'
    text = f'### Owner decision — {label}\n\n{facts}\n\n{text}\n\n{prompt}'.rstrip()
    identifier = digest([issue['id'], state['revision'] + 1, field, scope, proposal, text])
    return dict(id=identifier, scope=scope, field=field, retain=keep, proposal=proposal,
                street=street, current_cid=current_cid, text=text)


FIELD_NAMES_FOR_QUESTION = {'postal_directions': 'Directions address', 'maps_point': 'Saved BassBeerMap pin'}


def mail_slot(found, question):
    # Preserve historical reservations. Exact pin review decisions have their
    # own evidence binding, including when the proposal materially changes.
    key = digest([found[0]['id'], question['field']])
    reconciled = any(state.get('reconciled_field') == question['field']
                     for state in journal_states(found[0], found[2], found[1]['venue']))
    slot = delivery_slot(found[2], key)
    if not reconciled and slot[0] in ('already-accepted', 'uncertain'):
        return slot
    if question['proposal'].get('pin_review'):
        key = digest([key, question['proposal'], question['scope']])
    elif question['proposal'].get('observed') or question['proposal']['action'] == 'compare':
        key = digest([key, question['proposal'], question['scope']])
    if reconciled:
        # Delivery of the retired retention notice used the legacy slot.
        key = digest([key, 'actionable-after-reconciliation'])
    return delivery_slot(found[2], key)


def delivery_slot(comments, key):
    stages = receipts(comments)
    for ordinal in range(3):
        delivery = digest([key, ordinal])
        outcome = stages.get(('mail', delivery))
        if outcome in ('accepted', 'uncertain'):
            return ('already-accepted' if outcome == 'accepted' else 'uncertain'), key, None
        if ('reserved', delivery) in stages and not outcome:
            return 'uncertain', key, None
        if not outcome:
            return 'available', key, delivery
    return 'failed-pre-send', key, None


def mail_current(workflow, found, question, *, expected_pin=None):
    if not found or found[1].get('question') != question or not question_current(found, question):
        return False
    issue, state, comments, *_ = found
    if question['field'] in ('maps_link', 'maps_point'):
        from bass_pin_review import open_duplicate_case

        if open_duplicate_case(workflow.api, state['venue']):
            return False
    if question['proposal'].get('pin_review'):
        pin = state.get('pin_review') or {}
        if (state['status'] != 'owner_question' or issue.get('locked') or state.get('google_revalidation')
                or issue.get('comments', len(comments)) != len(comments)
                or (expected_pin is not None and (issue['id'], pin.get('fingerprint')) != expected_pin)):
            return False
    return authenticated_reply(workflow, found) is None


def mail(workflow, number, question, *, expected_pin=None):
    if question.get('maps_ai'):
        return 'no-owner-decision-needed'
    if (question.get('proposal') or {}).get('action') not in (
            'maps-directions', 'maps-link', 'maps-point', 'choose-maps-link', 'compare'):
        return 'no-owner-decision-needed'
    found = context(workflow, number)
    if not mail_current(workflow, found, question, expected_pin=expected_pin):
        return 'superseded'
    if not workflow.public():
        return 'awaiting-public-readback'
    return deliver_question(workflow, number, question['text'], mail_slot(found, question),
                            lambda: ((current[2] if mail_current(workflow, current, question, expected_pin=expected_pin)
                                      else None) if (current := context(workflow, number)) else None))


def deliver_question(workflow, number, question_text, slot, read_current):
    status, key, delivery = slot
    if not delivery:
        return status
    workflow.assert_main()
    reserved = workflow.record(number, 'reserved', delivery, 'One owner question email reserved.')
    if not reserved:
        return 'uncertain'
    try:
        comments = read_current()
    except (OSError, ValueError, RuntimeError, LookupError):
        return 'uncertain'
    stages = receipts(comments) if comments is not None else {}
    if ('reserved', delivery) not in stages or ('mail', delivery) in stages:
        return 'uncertain'
    workflow.assert_main()
    try:
        message = re.sub(r'\[([^]]+)\]\(<([^>]+)>\)', r'\1 (\2)', question_text)
        message = unescape(message.replace('### ', '').replace('**', '').replace('`', ''))
        result = workflow.send({'subject': f'BassBeerMap case #{number} needs a decision',
                                'body': f'{message}\n\n{workflow.api.url(number)}\n',
                                'messageId': f'<bass-maps-owner-{key}@bassbeermap.com>'})
    except (OSError, ValueError):
        result = 'uncertain'
    if result not in ('accepted', 'failed_pre_send'):
        result = 'uncertain'
    workflow.record(number, 'mail', delivery, f'Owner question delivery {result.replace("_", " ")}.', result)
    return result.replace('_', '-')


def mark_point_disagreement(fields, location, approval):
    if (fields['maps_point'] not in SETTLED
            and distance_metres(location, approval['google_point']) > 50):
        fields['maps_point'] = 'check_marker_disagreement'


def observed_cids(state):
    ids = {item[1] for item in state['material'] if len(item) > 1 and google_cid(item[1])}
    ids.update(cid for check in check_history(state) for category, url in check['observations']
               if category != 'trading_conflict' and (cid := feature(url)))
    return ids


def dispose(workflow, found, fields, *, evidence=None, decision=None, close_case=True, audit=None, **assessment):
    _, state, _, row, location, entry = found
    binding = signatures(row, location)['binding_signature']
    _, basis, _, postcodes = field_decisions([row['venue_id'], binding, None, 0, []], row, location, entry)
    updates = {'fields': fields, 'status': 'complete' if close_case and all(value in SETTLED for value in fields.values())
               else 'publisher_review', 'question': None, 'due': None, 'reopen': False,
               'evidence_failure': None, 'readback_failure': None, 'retained_readback': None,
               'google_revalidation': None,
               'binding': binding, 'basis': basis,
               'postcodes': postcodes}
    if evidence:
        updates['exact_visitor'] = evidence
    if decision:
        updates['last_owner_disposition'] = decision
        updates['evidence_retention'] = None
        if state.get('direct_decision') and 'direct_decision' not in assessment:
            outstanding = [field for field in state['direct_decision']['remaining'] if field != decision['field']]
            updates['direct_decision'] = dict(state['direct_decision'], listing=listing_snapshot(row, location),
                                             remaining=outstanding)
            if decision['field'] == 'maps_name':
                updates['direct_decision'].pop('identity_check', None)
            updates['status'] = ('complete' if close_case and not outstanding and not state['direct_decision'].get('material_hold')
                                 else 'publisher_review')
    updates.update(assessment)
    if updates['status'] == 'complete' or fields != state['fields'] or state.get('question') or assessment:
        updated = update(workflow, found, audit=audit, **updates)
        if updates['status'] == 'complete':
            return close(workflow, found[0]['number'], updated)
        previous = (state.get('question') or {}).get('proposal') or {}
        if (decision and decision['field'] == 'postal_directions' and not updated.get('question')
                and (previous.get('observed') or previous.get('action') == 'compare')):
            from bass_pin_review import duplicate_members

            current = context(workflow, found[0]['number'])
            if current and current[1] == updated:
                next_work = recorded_work(current, duplicate_members(workflow.api))
                if next_work and next_work[1]:
                    resolve_recorded(workflow, current, next_work, allow_mail=False, notice_only=False)
    return updates['status']


def closure_current(current, workflow=None):
    issue, state, comments, *_ = current
    if state.get('reconciled_notice') and not same_reconciliation_snapshot(current, state['reconciled_notice']):
        return False
    owner = latest_owner(issue, comments)
    decision = state.get('last_owner_disposition') or {}
    if direct := state.get('direct_decision'):
        if (direct['remaining'] or direct.get('material_hold') or direct['listing'] != listing_snapshot(current[3], current[4])
                or not owner or receipt_key(issue, owner) != decision.get('owner')
                or not workflow or not verified_original(workflow, issue, owner)
                or any((item.get('user') or {}).get('id') == owner['user']['id'] and item['id'] > owner['id']
                       for item in comments)):
            return False
    assessment = state.get('evidence_retention') or {}
    if (assessment and owner and receipt_key(issue, owner) not in
            (assessment.get('owner_seen'), decision.get('owner'))):
        return False
    if owner and decision.get('owner') != receipt_key(issue, owner):
        # An older, unbound reply stays in the record. A reply which arrived
        # after this verified disposition must be read before closing.
        last_revision = max((comment['created_at'], comment['id']) for comment in comments
                            if bot(comment.get('user')) and JOURNAL.search(comment.get('body') or ''))
        if (owner['created_at'], owner['id']) >= last_revision:
            return False
    return True


def close(workflow, number, state, *, reconciliation=None):
    if (state.get('reconciled_notice') and not state.get('reconciled_field')
            and reconciliation != state['reconciled_notice']):
        return 'reconciliation-held'
    current = context(workflow, number)
    if not current or current[1] != state:
        return 'superseded'
    if not workflow.public():
        return 'awaiting-readback'
    if state.get('direct_decision'):
        current = context(workflow, number)
        if not current or current[1] != state:
            return 'superseded'
    if not closure_current(current, workflow):
        return 'superseded'
    if (state.get('maps_ai_result') and state['maps_ai_result'].get('owner') ==
            (state.get('last_owner_disposition') or {}).get('owner')):
        from bass_maps_interpretation import applied_receipt_current

        if not applied_receipt_current(workflow, current):
            return 'interpretation-readback-held'
    workflow.assert_main()
    response = workflow.api.request('PATCH', f'/{number}', {'state': 'closed', 'state_reason': 'completed'})
    if (issue_number(response) != number or response['id'] != current[0]['id']
            or (response['state'], response['state_reason']) != ('closed', 'completed')):
        raise RuntimeError('Maps owner closure receipt did not match')
    if state.get('maps_ai_result') or (state.get('direct_decision') or {}).get('action') == owner_pin.ACTION:
        exact = workflow.api.request('GET', f'/{number}')
        if any(exact.get(key) != response.get(key) for key in ('id', 'state', 'state_reason')):
            raise RuntimeError('Maps closure readback did not match')
    if state.get('maps_ai_result'):
        from bass_maps_interpretation import closure_receipt

        closure_receipt(workflow, (exact, *current[1:]))
    return 'closed'


def retention(found, reasons, *, extra_urls=()):
    issue, state, comments, row, location, entry = found
    directions_address = location.get('directions_address')
    directions_text = (f'{directions_address["street"]}, {directions_address["postcode"]}'
                       if directions_address else 'directory locality and postcode')
    listing = location.get('google_listing') or {}
    destination = listing.get('maps_url') or listing.get('place_id') or 'directory search'
    facts = [f'Published directions use {directions_text}. Saved pin {location["lat"]}, {location["lng"]}. '
             f'Published Maps destination {destination}.']
    urls = [listing.get('maps_url'), *extra_urls]
    for (provider, url), name, address, code, checked in references(entry, row):
        summary = ', '.join(part for part in (name, address, code) if part)
        facts.append(f'{provider} recorded {summary}' + (f' on {checked}.' if checked else '.'))
        urls.append(url)
    owner = latest_owner(issue, comments)
    return dict(reasons=[*reasons, *facts], urls=list(dict.fromkeys(url for url in urls if url)),
                owner_seen=receipt_key(issue, owner) if owner else None)


def reconciliation_token(found):
    issue, _, comments, row, location, entry = found
    thread_fields = ('id', 'body', 'created_at', 'updated_at', 'issue_url', 'html_url', 'user', 'performed_via_github_app')
    thread = [[comment.get(key) for key in thread_fields] for comment in sorted(comments, key=comment_order)]
    return digest([[issue.get(key) for key in ('number', 'id', 'body', 'title', 'user')], thread, row, location, entry])


def same_reconciliation_snapshot(found, expected):
    comments = found[2]
    revisions = [comment for comment in comments if bot(comment.get('user')) and JOURNAL.search(comment['body'])]
    if not revisions:
        return False
    disposition = max(revisions, key=comment_order)
    return reconciliation_token((*found[:2], [comment for comment in comments if comment != disposition],
                                 *found[3:])) == expected


def reconcile(workflow, number, expected, *, evidence=None):
    """Retire one already delivered obsolete notice from a checked inventory."""
    if not re.fullmatch(HEX, expected):
        return 'reconciliation-held'

    def fetch():
        venue = candidates(workflow.api, include_closed=True).get(number)
        return bound_context(workflow, number, venue, allow_closed=True)

    found = fetch()
    if not found:
        return 'reconciliation-held'
    issue, state, comments, _, location, _ = found
    if state.get('reconciled_notice') == expected and state['status'] == 'complete':
        if not same_reconciliation_snapshot(found, expected):
            return 'reconciliation-held'
        if not state.get('reconciled_field') and workflow.api.head() != workflow.head:
            return 'superseded'
        if not state.get('reconciled_field') and not state.get('pin_review'):
            *history, completion = sorted(comments, key=comment_order)
            original = (issue, read_journal(issue, history, state['venue']), history, *found[3:])
            return reconcile_publisher_directions(workflow, original, expected, evidence, fetch, found, completion)
        if issue['state'] == 'closed':
            return 'already-reconciled' if issue.get('state_reason') == 'completed' and bot(issue.get('closed_by')) else 'reconciliation-held'
        if not state.get('reconciled_field'):
            *history, completion = sorted(comments, key=comment_order)
            original = (issue, read_journal(issue, history, state['venue']), history, *found[3:])
            return reconcile_formatting_notice(workflow, original, expected, evidence, fetch, found, completion)
        return close(workflow, number, state)
    question = state.get('question') or {}
    if (question.get('proposal') or {}).get('action') == 'maps-directions':
        if reconciliation_token(found) != expected:
            return 'reconciliation-held'
        retire = reconcile_formatting_notice if state.get('pin_review') else reconcile_publisher_directions
        return retire(workflow, found, expected, evidence, fetch, found)
    if (issue['state'] != 'open' or issue.get('state_reason') is not None or state['status'] != 'owner_question'
            or state['attempts'] != MAX_RECHECKS or state['visits'] != MAX_RECHECKS
            or not check_history(state) or state.get('due') or state.get('retained_readback')
            or state.get('readback_failure') or state.get('evidence_failure')
            or latest_owner(issue, comments)
            or question.get('proposal') != {'action': 'retain', 'field': question.get('field')}
            or question.get('field') not in ('postal_directions', 'maps_link', 'maps_point')
            or state['fields'][question['field']] in SETTLED or not question_current(found, question)
            or reconciliation_token(found) != expected):
        return 'reconciliation-held'
    checks = {item['event']: item['result'] for item in journal_states(issue, comments, state['venue'])
              if item['generation'] == state['generation'] and item.get('event') and item.get('result')
              and actual_check(item['result'])}
    if len(checks) != MAX_RECHECKS:
        return 'reconciliation-held'
    introduction = question_introduction(comments, question)
    if not introduction or introduction['updated_at'] != introduction['created_at']:
        return 'reconciliation-held'
    after = sorted((comment for comment in comments if comment_order(comment) > comment_order(introduction)),
                   key=comment_order)
    mail_key = digest([issue['id'], question['field']])
    for ordinal in range(3):
        delivery = digest([mail_key, ordinal])
        pair = after[ordinal * 2:ordinal * 2 + 2]
        if len(pair) != 2 or any(not bot(comment.get('user')) or comment['updated_at'] != comment['created_at']
                                 for comment in pair):
            return 'reconciliation-held'
        result = RECEIPT.findall(pair[1]['body'])
        if RECEIPT.findall(pair[0]['body']) != [('reserved', delivery, '')] or len(result) != 1:
            return 'reconciliation-held'
        if result == [('mail', delivery, 'accepted')] and len(after) == (ordinal + 1) * 2:
            break
        if result != [('mail', delivery, 'failed_pre_send')]:
            return 'reconciliation-held'
    else:
        return 'reconciliation-held'
    if not workflow.public():
        return 'awaiting-readback'
    if fetch() != found:
        return 'superseded'
    fields = {key: value if value in SETTLED else 'evidence_retained' for key, value in state['fields'].items()}
    observed = sorted(observed_cids(state), key=int)
    saved = accepted_cid(location)
    if observed and set(observed) == {saved}:
        maps_reason = f'The retained Google result uses the already published CID {saved}.'
    elif observed:
        maps_reason = f'The retained Google observations include CID {", ".join(observed)} as comparison evidence.'
    else:
        maps_reason = 'The retained Google observations supply no exact listing candidate.'
    assessment = retention(found, [
        f'Two targeted evidence checks were recorded. The earlier {question["field"].replace("_", " ")} notice '
        'recommended retaining the existing setting and presented no distinct correction for approval.',
        maps_reason,
        'The recorded sources and Maps comparisons leave the published settings in place. '
        'This closes the follow-up on the available evidence.',
    ], extra_urls=[cid_url(cid) for cid in observed])
    return dispose(workflow, found, fields, evidence_retention=assessment, reconciled_notice=expected,
                   reconciled_field=question['field'], checks=list(checks.values()))


def reconcile_formatting_notice(workflow, original, expected, evidence, refresh, snapshot, completion=None):
    from bass_pin_review import TRAILER, duplicate_leads, open_duplicate_case
    from venue_inbox_maps import journal_question, unpack

    issue, state, comments, row, location, entry = original
    hold = 'reconciliation-held'
    if (not state or issue['state'] != 'open' or issue.get('state_reason') is not None
            or issue.get('comments') != len(snapshot[2]) or len(comments) != 4):
        return hold
    venue, question = state['venue'], state.get('question') or {}
    report = state.get('google_primary') or {}
    panels = report.get('panels', [])
    cid = accepted_cid(location)
    saved = location.get('google_listing') or {}
    registered = entry.get('google_listing') or {}
    directions = location.get('directions_address') or {}
    if (len(panels) != 1 or report.get('outcome') != 'owner_question' or report.get('problems') != []
            or report.get('supplementary') != [] or report.get('supplementary_urls') != []
            or report.get('reasons') != ['The panel does not yet support a pin decision.']
            or not cid or saved != {'maps_url': cid_url(cid)} or registered.get('maps_url') != saved['maps_url']
            or any(registered.get(field) != row[field] for field in ('pub_name', 'place_name', 'postcode'))
            or [item for item in workflow.bundle['rows'] if item['venue_id'] == venue] != [row]
            or location.get('precision') != 'venue' or not point_valid(location) or directions.get('policy_verified')
            or directions.get('postcode') != row['postcode'] or not directions.get('street')):
        return hold
    recorded, = panels
    current = published_details(row, location)
    if (report.get('current') != current or recorded.get('marker') != current['marker'] or recorded.get('cid') != cid
            or recorded.get('link') != saved['maps_url'] or not recorded.get('name')
            or recorded['name'] != registered.get('matched_name') or recorded.get('postcode') != row['postcode']
            or recorded.get('place_id') != '' or not recorded.get('street') or not recorded.get('address')
            or not repeated_postcode_agrees(row, directions['street'], recorded)):
        return hold

    binding = signatures(row, location)['binding_signature']
    baseline = initial_state(issue, [venue, binding, None, 0, []], row, location, entry, None)
    if baseline['fields']['maps_point'] != 'approved_saved_point' or baseline['postcodes']['references']:
        return hold
    fingerprint = digest([binding, saved, directions, recorded, None, 'within', None])
    generation = digest(['pin-review', binding, fingerprint])
    fields = dict(directory_postcode='source_preserved', maps_name='primary_agrees', maps_link='evidence_retained',
                  maps_point='approved_saved_point', postal_directions='checked_directions_change')
    # The first pin journal sets this hold from material(result). Its exact
    # producer state proves there is no older assessment or separate hold.
    first = dict(baseline, pin_review=dict(fingerprint=fingerprint, link=cid), generation=generation,
                 status='owner_question', fields=fields, question=question, google_primary=report,
                 google_material_hold=True, google_revalidation=None, reopen=False, evidence_failure=None,
                 evidence_retention=None)
    if 'investigation' in state:
        first['investigation'] = None
    if (state != first or question.get('field') != 'postal_directions' or question.get('current_cid') != cid
            or not question_current(original, question)):
        return hold

    old = NamedPlace(cid, recorded['name'], recorded['address'], place_id=recorded['place_id'], **recorded['marker'])
    try:
        if panel_details(old, allow_country_suffix=True) != recorded:
            return hold
        approval = visitor_approval(old, allow_country_suffix=True)
        title, _, trailer = unpack(issue)
    except (MapsHold, ValueError):
        return hold
    proposal = dict(action='maps-directions', observed=True, cid=cid, named_place=digest(approval),
                    street=recorded['street'], postcode=recorded['postcode'])
    if (question.get('proposal') != proposal or title != f'{plain(row["pub_name"], 120)} — check the Maps marker'
            or not re.search(TRAILER, trailer)):
        return hold
    proof = (venue, 'named-listing', fingerprint)
    _, _, anchored, body_evidence = case_identity(issue, comments)
    anchor, journal, reserve, accepted = sorted(comments, key=comment_order)
    anchor_body = (f'Exact panel review case opened.\n\n'
                   f'<!-- bass-maps-audit-evidence:v1:{venue}:named-listing:{fingerprint} -->\n\n'
                   f'<!-- bass-maps-audit-record:v1:{issue["id"]}:{venue}:named-listing -->')
    key = digest([digest([issue['id'], 'postal_directions']), proposal, question['scope']])
    delivery = digest([key, 0])
    if (anchored != {proof} or body_evidence != {proof} or anchor['body'] != anchor_body
            or journal_question(issue, comments, [state], venue, question) != journal
            or RECEIPT.findall(reserve['body']) != [('reserved', delivery, '')]
            or RECEIPT.findall(accepted['body']) != [('mail', delivery, 'accepted')]
            or not all(owner_pin.exact_bot(workflow, issue, comment) for comment in snapshot[2])):
        return hold

    checked_directions = dict(location, directions_address=dict(directions, street=recorded['street']))
    if secondary_disagreements(row, checked_directions, entry) or open_duplicate_case(workflow.api, venue):
        return hold
    if workflow.api.head() != workflow.head:
        return 'superseded'
    if not workflow.public():
        return 'awaiting-readback'
    try:
        place, panel = checked_panel(evidence if evidence is not None else Evidence(), row, location, entry,
                                     workflow.registry, cid, full=True, allow_country_suffix=True)
    except (EvidenceHold, MapsHold) as error:
        return ('formatting-panel-unverified' if evidence_problem(cid, error)['kind'] == 'ambiguous'
                else 'formatting-evidence-unavailable')
    if (dict(panel, address=panel['address'].removesuffix(', United Kingdom')) !=
            dict(recorded, address=recorded['address'].removesuffix(', United Kingdom'))
            or not repeated_postcode_agrees(row, directions['street'], panel)
            or any(venue in pair for pair in duplicate_leads(workflow.bundle, workflow.registry, {venue: {'panel': panel}}))):
        return 'formatting-panel-changed'
    try:
        workflow.visitor(row, location, visitor_approval(place, allow_country_suffix=True), LIVE_URL + '/',
                         ordinary_directions=True)
    except MapsHold:
        return 'formatting-visitor-readback-held'
    if open_duplicate_case(workflow.api, venue) or refresh() != snapshot or workflow.api.head() != workflow.head:
        return 'superseded'
    if completion:
        return close(workflow, issue['number'], snapshot[1], reconciliation=expected)
    reasons = ['The earlier directions question treated a repeated postcode as a street change. '
               'The fresh named Maps panel and rendered visitor link agree with the saved point and directions. '
               'The question is retired and no owner reply is needed.']
    updated = update(workflow, original, status='complete', question=None, google_material_hold=False,
                     fields=dict(fields, postal_directions='primary_agrees', maps_link='exact_visitor_readback'),
                     google_primary=primary_report(original, [panel], [], 'complete', reasons),
                     evidence_retention=retention(original, reasons), reconciled_notice=expected)
    return close(workflow, issue['number'], updated, reconciliation=expected)


def publisher_directions_history(original, cid):
    """Verify the audit, two targeted checks and the first publisher question."""
    from venue_inbox_maps import journal_question, unpack

    issue, state, comments, row, location, entry = original
    venue = state['venue']
    _, _, anchored, body_evidence = case_identity(issue, comments)
    _, _, trailer = unpack(issue)
    if (not re.search(rf'^<!-- bass-maps-audit-browser:{UUID} release:{HEX} -->$', trailer, re.M)
            or MARKER.findall(issue['body']) != [(venue, 'named-listing')]
            or len(anchored) != 1 or anchored != body_evidence):
        return False
    anchor, first, second, third, journal, reserve, accepted = sorted(comments, key=comment_order)
    _, _, fingerprint = next(iter(anchored))
    evidence_tag = f'<!-- bass-maps-audit-evidence:v1:{venue}:named-listing:{fingerprint} -->'
    record = f'<!-- bass-maps-audit-record:v1:{issue["id"]}:{venue}:named-listing -->'
    presentation = PRESENTATION.findall(trailer)
    if presentation and (len(presentation) != 1 or presentation[0][1] != 'review'):
        return False
    presentation_tag = f'\n<!-- bass-maps-audit-presentation:v2:{presentation[0][0]}:review -->' if presentation else ''
    if anchor['body'] != f'Audit evidence recorded for this case.\n\n{evidence_tag}{presentation_tag}\n\n{record}':
        return False

    states = journal_states(issue, comments, venue)
    _, basis, _, postcodes = field_decisions([venue, state['binding'], None, 0, []], row, location, entry)
    if ([item['status'] for item in states] != ['scheduled', 'scheduled', 'publisher_review', 'owner_question']
            or any(JOURNAL.search(item['body']) for item in (anchor, reserve, accepted))
            or any(journal_states(issue, [first, second, third, journal][:index], venue) != states[:index]
                   for index in range(1, 5))
            or [(item['attempts'], item['visits']) for item in states] != [(0, 0), (1, 1), (2, 2), (2, 2)]
            or any(item.get('question') or item.get('google_primary') or item.get('google_material_hold') for item in states[:-1])
            or any(item['binding'] != state['binding'] or item['basis'] != basis or item['postcodes'] != postcodes
                   or item['generation'] != states[0]['generation'] or item['generations'] != [item['generation']]
                   or item['material'] or any(item.get(key) for key in (
                       'pin_review', 'investigation', 'last_owner_disposition', 'evidence_failure', 'evidence_retention',
                       'google_revalidation', 'google_reassessment', 'exact_visitor', 'reopen', 'approval_basis',
                       'readback_failure', 'retained_readback', 'directions_policy_readback', 'direct_decision',
                       'direct_directions', 'maps_ai_result', 'reconciled_notice', 'reconciled_field')) for item in states)
            or postcodes['references'] or states[0].get('result') or states[0].get('event')
            or states[2]['due'] or state['due']):
        return False
    saved_point = {axis: location[axis] for axis in ('lat', 'lng')}
    for previous, checked in zip(states, states[1:3]):
        request = request_for(previous)
        result = checked.get('result') or {}
        check = dict(issue=issue['number'], issue_id=issue['id'], token=checked.get('event'),
                     due=request['due'], observed=result.get('at'), results=result.get('observations'))
        if (set(result) != {'at', 'observations'} or not valid_recheck(check) or check['token'] != request['token']
                or parse_utc(check['observed']) < parse_utc(check['due']) or not actual_check(result)
                or check_history(checked) != [*check_history(previous), result]
                or any(category not in ('ambiguous', 'identity_and_pin_consistent')
                       or (url.startswith('https://') and feature(url) != cid)
                       or ((point := named_marker(url)) and point != saved_point)
                       for category, url in check['results'])):
            return False
    previous = states[2]
    question = state['question']
    delivery = digest([digest([issue['id'], 'postal_directions']), 0])
    reserved_body = (f'One owner question email reserved.\n\n'
                     f'<!-- bass-owner-decision:v1:reserved:{delivery} -->')
    accepted_body = (f'Owner question delivery accepted.\n\n'
                     f'<!-- bass-owner-decision:v1:mail:{delivery}:accepted -->')
    return (state['event'] == previous['event'] and state['result'] == previous['result']
            and check_history(state) == check_history(previous)
            and state['fields'] == dict(previous['fields'], maps_name='primary_agrees',
                                       postal_directions='checked_directions_change')
            and previous['fields']['maps_link'] in ('check_saved_link', 'candidate_matches_saved_cid')
            and previous['fields']['maps_point'] in ('approved_saved_point', 'check_marker', 'awaiting_exact_marker_comparison')
            and not any(value.startswith('checked_') for value in previous['fields'].values())
            and question_current(original, question) and journal_question(issue, comments, states, venue, question) == journal
            and reserve['body'] == reserved_body and accepted['body'] == accepted_body
            and all(not RECEIPT.search(item['body']) and '<!-- bass-maps-ai:' not in item['body']
                    for item in (anchor, first, second, third, journal))
            and all(not (EVIDENCE.search(item['body']) or RECORD.search(item['body']))
                    for item in (first, second, third, journal)))


def reconcile_publisher_directions(workflow, original, expected, evidence, refresh, snapshot, completion=None):
    from bass_pin_review import duplicate_leads, open_duplicate_case

    issue, state, comments, row, location, entry = original
    hold = 'reconciliation-held'
    if (not state or len(comments) != 7 or issue.get('locked') is not False
            or issue.get('comments') != len(snapshot[2]) or (issue['state'] == 'open' and issue.get('state_reason') is not None)
            or not all(owner_pin.exact_bot(workflow, issue, item) for item in snapshot[2])):
        return hold
    venue = state['venue']
    cid = accepted_cid(location)
    directions = location.get('directions_address') or {}
    report = state.get('google_primary') or {}
    panels = report.get('panels', [])
    question = state.get('question') or {}
    current = published_details(row, location)
    registered = entry.get('google_listing') or {}
    place_id = current['place_id'] or registered.get('place_id')
    if (not cid or location.get('precision') != 'venue' or not point_valid(location)
            or directions.get('postcode') != row['postcode'] or not directions.get('street')
            or directions.get('policy_verified') or directions.get('owner_reviewed')
            or [item for item in workflow.bundle['rows'] if item['venue_id'] == venue] != [row]
            or state.get('google_material_hold') is not True or len(panels) != 1 or report['problems'] != []
            or report['outcome'] != 'owner_question' or report['current'] != current
            or report['reasons'] != ['The checked panel has a materially different postcode or street for visitor directions.']
            or question.get('field') != 'postal_directions' or question.get('maps_ai')
            or question.get('street') != directions['street'] or question.get('current_cid') != cid
            or state['binding'] != signatures(row, location)['binding_signature']):
        return hold
    recorded, = panels
    if (not split_pin_identity(row, location, entry, recorded) or recorded['marker'] != current['marker']
            or (registered.get('maps_url') and registered['maps_url'] != current['link'])
            or (registered.get('place_id') and registered['place_id'] != place_id)
            or (place_id and recorded['place_id'] != place_id)
            or not re.match(r'^\d', recorded.get('street') or '')
            or not repeated_postcode_agrees(row, directions['street'], recorded)):
        return hold
    old = NamedPlace(cid, recorded['name'], recorded['address'], place_id=recorded['place_id'], **recorded['marker'])
    try:
        proposal = dict(action='maps-directions', street=recorded['street'], postcode=recorded['postcode'],
                        cid=cid, named_place=digest(visitor_approval(old, allow_country_suffix=True)))
        if (recorded != panel_details(old, allow_country_suffix=True) or question['proposal'] != proposal
                or not publisher_directions_history(original, cid)):
            return hold
    except (MapsHold, ValueError):
        return hold

    reasons = ['The earlier question compared a shortened street field with the same numbered premises. '
               'The fresh named Maps panel and rendered visitor link agree with the saved directions and point. '
               'The question is retired and no owner reply is needed.']
    fields = dict(state['fields'], postal_directions='primary_agrees', maps_link='exact_visitor_readback')
    if fields['maps_point'] not in SETTLED:
        fields['maps_point'] = 'primary_agrees'
    changes = dict(status='complete', question=None, google_material_hold=False, fields=fields,
                   evidence_retention=retention(original, reasons), reconciled_notice=expected)
    if completion:
        completed = snapshot[1]
        final_report = completed.get('google_primary') or {}
        completed_panels = final_report.get('panels', [])
        if (completed != dict(state, **changes, google_primary=final_report, revision=state['revision'] + 1)
                or len(completed_panels) != 1 or final_report.get('outcome') != 'complete'
                or final_report.get('problems') != [] or final_report.get('reasons') != reasons
                or final_report.get('current') != current
                or dict(completed_panels[0], address=completed_panels[0]['address'].removesuffix(', United Kingdom'))
                != dict(recorded, address=recorded['address'].removesuffix(', United Kingdom'))):
            return hold
        if issue['state'] == 'closed':
            return 'already-reconciled' if issue.get('state_reason') == 'completed' and bot(issue.get('closed_by')) else hold

    checked_directions = dict(location, directions_address=dict(directions, street=recorded['street']))
    if secondary_disagreements(row, checked_directions, entry) or open_duplicate_case(workflow.api, venue):
        return hold
    if workflow.api.head() != workflow.head:
        return 'superseded'
    if not workflow.public():
        return 'awaiting-readback'
    try:
        place, panel = checked_panel(evidence if evidence is not None else Evidence(), row, location, entry,
                                     workflow.registry, cid, full=True, allow_country_suffix=True)
    except (EvidenceHold, MapsHold) as error:
        return ('formatting-panel-unverified' if evidence_problem(cid, error)['kind'] == 'ambiguous'
                else 'formatting-evidence-unavailable')
    if (dict(panel, address=panel['address'].removesuffix(', United Kingdom')) !=
            dict(recorded, address=recorded['address'].removesuffix(', United Kingdom'))
            or not repeated_postcode_agrees(row, directions['street'], panel)
            or any(venue in pair for pair in duplicate_leads(workflow.bundle, workflow.registry, {venue: {'panel': panel}}))):
        return 'formatting-panel-changed'
    try:
        workflow.visitor(row, location, visitor_approval(place, allow_country_suffix=True), LIVE_URL + '/',
                         ordinary_directions=True)
    except MapsHold:
        return 'formatting-visitor-readback-held'
    if open_duplicate_case(workflow.api, venue) or refresh() != snapshot or workflow.api.head() != workflow.head:
        return 'superseded'
    if not completion:
        completed = update(workflow, original, **changes, google_primary=primary_report(original, [panel], [], 'complete', reasons))
    result = close(workflow, issue['number'], completed, reconciliation=expected)
    if result == 'closed':
        exact = refresh()
        if (not exact or exact[0].get('state') != 'closed' or exact[0].get('state_reason') != 'completed'
                or not bot(exact[0].get('closed_by')) or exact[1] != completed
                or not same_reconciliation_snapshot(exact, expected)):
            raise RuntimeError('Publisher directions closure readback did not match')
    return result


def relies_on_postal_proposal(body, question, location, scope):
    return ((question.get('proposal') or {}).get('action') == 'maps-directions'
            and scope and scope['action'] == 'maps-directions'
            and (APPROVAL.fullmatch(body.strip().rstrip('.!').strip())
                 or (not (location.get('directions_address') or {}).get('street')
                     and not reply_scope(body, dict(question, street=None), location=location))))


def supported_proposal(question, address):
    proposal = question['proposal']
    return (address and address['postcode'] == proposal['postcode']
            and words(address['street']) == words(proposal['street'])
            and (not proposal.get('named_place') or address['named_place'] == proposal['named_place']))


def split_direction_proposal(state):
    """Find the historical panel form that could have lost a directional suffix."""
    question = state.get('question') or {}
    if question.get('field') != 'postal_directions' or question.get('maps_ai'):
        return None
    proposal = question.get('proposal') or {}
    if proposal.get('action') != 'maps-directions' or proposal.get('observed'):
        return None
    for panel in (state.get('google_primary') or {}).get('panels', []):
        if code := re.search(rf'\b{POSTCODE}\b', panel.get('address', ''), re.I):
            prefix = panel['address'][:code.start()]
            legacy = address_street(prefix, panel.get('name', ''))
            if split_panel_street(prefix) and legacy in (panel.get('street'), proposal.get('street')):
                return panel
    return None


def relies_on_split_direction_error(state, scope):
    return (scope['action'] == 'maps-directions' and split_direction_proposal(state) is not None
            and words(scope.get('street') or '') == words(state['question']['proposal']['street']))


def split_pin_identity(row, location, entry, panel):
    cid = accepted_cid(location)
    if not cid or panel['cid'] != cid or panel['link'] != cid_url(cid):
        return False
    if norm(panel['name']) == norm(row['pub_name']):
        return True
    saved = entry.get('google_listing') or {}
    return (saved.get('maps_url') == panel['link'] and saved.get('matched_name') == panel['name']
            and all(saved.get(field) == row[field] for field in ('pub_name', 'place_name', 'postcode')))


def refresh_split_direction_question(workflow, found, evidence, recorded, *, allow_mail):
    """Replace an unanswered, delivered parser error with the independent pin question."""
    from bass_pin_review import duplicate_leads, open_duplicate_case, proposal_for
    from venue_inbox_maps import journal_question, unpack

    issue, state, comments, row, location, entry = found
    number, venue, question = issue['number'], state['venue'], state['question']
    hold = 'split-direction-question-held'
    report = state['google_primary']
    _, _, anchored, body_evidence = case_identity(issue, comments)
    states = journal_states(issue, comments, venue)
    introduction = journal_question(issue, comments, states, venue, question)
    _, basis, _, postcodes = field_decisions([venue, state['binding'], None, 0, []], row, location, entry)
    if (issue.get('state_reason') is not None or MARKER.findall(issue['body']) != [(venue, 'named-listing')]
            or len(body_evidence) != 1 or not body_evidence <= anchored
            or [item for item in workflow.bundle['rows'] if item['venue_id'] == venue] != [row]
            or state['status'] != 'owner_question' or not state.get('google_material_hold')
            or not question_current(found, question)
            or state['basis'] != basis or state['postcodes'] != postcodes
            or not introduction or any(not bot(comment.get('user')) for comment in comments)
            or any(state.get(key) for key in (
                'due', 'investigation', 'evidence_failure', 'evidence_retention', 'google_revalidation',
                'approval_basis', 'readback_failure', 'retained_readback', 'directions_policy_readback',
                'last_owner_disposition', 'direct_decision', 'direct_directions', 'maps_ai_result',
                'pin_review', 'google_reassessment', 'reconciled_notice', 'reopen', 'exact_visitor'))
            or state['fields'] != dict(directory_postcode='source_preserved', maps_name='primary_agrees',
                                       maps_link='candidate_matches_saved_cid', maps_point='checked_marker_disagreement',
                                       postal_directions='checked_directions_change')
            or report['outcome'] != 'owner_question' or report['panels'] != [recorded] or report['problems']
            or report['current'] != published_details(row, location)):
        return hold
    try:
        unpack(issue)
    except (ValueError, UnicodeError):
        return hold
    before = [comment for comment in comments if comment_order(comment) < comment_order(introduction)]
    after = sorted((comment for comment in comments if comment_order(comment) > comment_order(introduction)),
                   key=comment_order)
    delivery = digest([digest([issue['id'], 'postal_directions']), 0])
    if (any(RECEIPT.search(comment['body']) or '<!-- bass-maps-ai:' in comment['body'] for comment in before)
            or any(record.get('question') for record in states[:-1])
            or [RECEIPT.findall(comment['body']) for comment in after] !=
                [[('reserved', delivery, '')], [('mail', delivery, 'accepted')]]
            or not all(owner_pin.exact_bot(workflow, issue, comment) for comment in comments)
            or open_duplicate_case(workflow.api, venue)):
        return hold

    cid = accepted_cid(location)
    marker = recorded['marker']
    directions_address = location.get('directions_address') or {}
    if (not split_pin_identity(row, location, entry, recorded) or observed_cids(state) - {cid}
            or not point_valid(marker) or not PIN_REVIEW_METRES < distance_metres(location, marker) <= 50
            or not directions_address.get('street') or directions_address.get('policy_verified')
            or (directions_address.get('owner_reviewed') and (entry.get('reviewed_postal_address') or {}).get('review_url'))
            or any(approval.get('google_point') == report['current']['marker']
                   for approval in entry.get('maps_point_approvals', []))):
        return hold
    old = NamedPlace(cid, recorded['name'], recorded['address'], marker['lat'], marker['lng'], recorded['place_id'])
    try:
        corrected = panel_details(old, allow_country_suffix=True)
        old_proposal = dict(action='maps-directions', street=recorded['street'], postcode=corrected['postcode'],
                            cid=cid, named_place=digest(visitor_approval(old)))
        if (dict(corrected, street=recorded['street']) != recorded or corrected['street'] == recorded['street']
                or question['proposal'] != old_proposal or not different_directions(row, location, recorded)
                or different_directions(row, location, corrected)):
            return hold
        if not workflow.public():
            return 'awaiting-readback'
        _, panel = checked_panel(evidence, row, location, entry, workflow.registry, cid, full=True,
                                 allow_country_suffix=True)
        if (panel['address'].removesuffix(', United Kingdom') != corrected['address'].removesuffix(', United Kingdom')
                or dict(panel, address=corrected['address']) != corrected
                or any(venue in pair for pair in duplicate_leads(workflow.bundle, workflow.registry,
                                                                 {venue: {'panel': panel}}))):
            return hold
        field, proposal, problem = proposal_for(workflow, row, location, panel)
    except (EvidenceHold, MapsHold):
        return hold
    if field != 'maps_point' or problem:
        return hold
    replacement = make_question(found, field, **proposal, pin_review=True, explicit_pin_cid=True,
                                observation=dict(panel=panel, at=observation_time()))
    if not replacement or prior_proposal(states, state['binding'], replacement):
        return hold
    fields = dict(state['fields'], postal_directions='primary_agrees', maps_link='exact_visitor_readback')
    reasons = ['The earlier directions question omitted a directional suffix present in the checked address. '
               'That question is retired. The rendered visitor link resolved to the checked business. '
               'The saved pin still needs its own decision.']
    if open_duplicate_case(workflow.api, venue) or context(workflow, number) != found:
        return 'superseded'
    update(workflow, found, fields=fields, question=replacement,
           google_primary=primary_report(found, [panel], [], 'owner_question', reasons))
    if allow_mail:
        return f'notice-{mail(workflow, number, replacement)}'
    return 'awaiting-original-owner-reply'


def replace_postal_question(workflow, found, address):
    if context(workflow, found[0]['number']) != found:
        return 'superseded'
    question = make_question(found, 'postal_directions', address=address)
    update(workflow, found, status='owner_question' if question else 'publisher_review',
           question=question, due=None, evidence_failure=None, google_revalidation=None,
           google_primary=primary_report(found, [address['panel']] if address else [], [],
                                         'owner_question' if question else 'publisher_review',
                                         ['A fresh Google panel superseded the earlier directions proposal.']))
    return 'superseded'


def authorize(workflow, payload, evidence=None):
    workflow.assert_main()
    found = context(workflow, payload['issue'])
    if not found or payload['head'] != workflow.head:
        return None
    issue, state, _, row, location, _ = found
    if payload['intent'] == {'action': owner_pin.ACTION}:
        reply = owner_pin.original_reply(workflow, found)
        if (not reply or reply['id'] != payload['comment'] or body_hash(reply['body']) != payload['hash']
                or type(payload.get('pin_replay')) is not bool):
            return None
        try:
            scope = owner_pin.scope(workflow, found, reply, replay=payload['pin_replay'])
        except (KeyError, ValueError, TypeError):
            return None
        if scope and payload['evidence'] == digest(scope):
            return found, row, scope
        return None
    if state.get('direct_directions'):
        pending = direct_pending(workflow, found, payload)
        if pending and not (location.get('directions_address') or {}).get('policy_verified') and changes_field(pending[1], location):
            return found, row, pending[1]
        return None
    question = state.get('question')
    reply = authenticated_reply(workflow, found)
    if (not question or not reply or payload['evidence'] != question['id']
            or not question_current(found, question)
            or ((question.get('proposal') or {}).get('pin_review')
                and (issue.get('locked') or state.get('google_revalidation')))
            or reply['id'] != payload['comment'] or body_hash(reply['body']) != payload['hash']):
        return None
    if question.get('maps_ai'):
        from bass_maps_interpretation import proposal_current

        if not proposal_current(workflow, found, reply):
            return None
    scope = reply_scope(reply['body'], question, location=location)
    if (not scope or any((question.get('proposal') or {}).get(key) for key in ('review_only', 'premises_retention'))
            or scope['action'] == 'retain'
            or payload['intent'] != {'action': scope['action']}):
        return None
    if relies_on_split_direction_error(state, scope):
        return None
    if scope['action'] == 'maps-directions' and (location.get('directions_address') or {}).get('policy_verified'):
        return None
    if scope['action'] in ('maps-link', 'maps-point'):
        from bass_pin_review import open_duplicate_case

        if open_duplicate_case(workflow.api, row['venue_id']):
            return None
    if not changes_field(scope, location):
        return None
    observed_postal = (scope['action'] == 'maps-directions' and not question.get('maps_ai')
                       and ((question.get('proposal') or {}).get('observed') or
                            (question.get('proposal') or {}).get('action') == 'compare'))
    if observed_postal or relies_on_postal_proposal(reply['body'], question, location, scope):
        address = checked_address(workflow, found, evidence if evidence is not None else Evidence())
        if observed_postal:
            if (not address or scope.get('postcode') != address['postcode']
                    or words(scope.get('street') or '') != words(address['street'])
                    or (question['proposal'].get('named_place') and
                        question['proposal']['named_place'] != address['named_place'])):
                return None
            scope = dict(scope, street=address['street'], postcode=address['postcode'])
        elif not supported_proposal(question, address):
            return None
        scope = dict(scope, cid=address['cid'], named_place=address['named_place'])
    return found, row, scope


def directions_context(workflow):
    """Fetch only the original, immutable named-listing thread for the pilot."""
    number = directions.ISSUE
    issue = workflow.api.request('GET', f'/{number}')
    if (issue_number(issue) != number or issue['id'] != directions.ISSUE_ID or issue['state'] != 'open'
            or not bot(issue.get('user'))):
        return None
    comments = list(workflow.api.pages(f'/{number}/comments'))
    keys, valid, anchored, _ = case_identity(issue, comments)
    if not valid or not anchored or keys != {(directions.VENUE, 'named-listing')} or any(
            issue_comment(comment) != number for comment in comments):
        return None
    entry = workflow.registry['venues'].get(directions.VENUE)
    location = workflow.bundle['locations'].get(directions.VENUE)
    if not (entry and location):
        return None
    row = dict(entry['listing'], venue_id=directions.VENUE)
    binding = signatures(row, location)['binding_signature']
    state = read_journal(issue, comments, directions.VENUE)
    if state and state['binding'] != binding:
        return None
    return issue, state, comments, row, location, entry


def directions_key():
    return digest([directions.RULE, directions.ISSUE_ID, directions.VENUE])


def recover_directions(workflow, found):
    issue, state, comments, row, location, entry = found
    postal = entry['reviewed_postal_address']
    if location.get('directions_address') != directions.public_address(row, entry, postal, venue_key(row)):
        return 'awaiting-exact-directions-effect'
    key = directions_key()
    proof = digest(postal)
    if (state and (state.get('directions_policy_readback') or {}).get('evidence') == proof
            and state['fields']['postal_directions'] == 'directions_readback'):
        return 'directions-already-verified'
    candidate = receipts(comments).get(('staged', key))
    if not candidate or not workflow.effect_on_main(candidate, ('maps-audit', row['venue_id'], None), key, policy=True):
        return 'awaiting-exact-directions-candidate'
    if not workflow.public():
        return 'awaiting-exact-release-assets'
    try:
        workflow.directions_visitor(row, location, postal, LIVE_URL + '/')
    except MapsHold as error:
        return f'awaiting-rendered-directions: {error}'
    latest = directions_context(workflow)
    if not latest or latest[:3] != found[:3]:
        return 'directions-superseded'
    binding = signatures(row, location)['binding_signature']
    if state is None:
        state = initial_state(issue, [row['venue_id'], binding, None, 0, []], row, location, entry, None)
        found = issue, dict(state, revision=0), comments, row, location, entry
    _, basis, _, postcodes = field_decisions([row['venue_id'], binding, None, 0, []], row, location, entry)
    changes = {'fields': dict(state['fields'], postal_directions='directions_readback'), 'basis': basis,
               'postcodes': postcodes, 'directions_policy_readback': {'policy': directions.RULE, 'candidate': candidate,
               'release': workflow.head, 'evidence': proof, 'sources': postal['sources']}}
    if state['status'] in ('assessment', 'postal_evidence_held') or (state.get('question') or {}).get('field') == 'postal_directions':
        changes.update(status='publisher_review', due=None, question=None, evidence_failure=None, readback_failure=None)
    update(workflow, found, **changes)
    return 'directions-verified-case-open'


def pending_readback(workflow, found, key, field, today, reason):
    state = found[1]
    previous = state.get('readback_failure') or {}
    count = previous['attempts'] if (previous.get('owner'), previous.get('reason')) == (key, reason) else 0
    if count >= 3:
        return 'awaiting-rendered-readback' if reason != 'release-assets' else 'awaiting-exact-release-assets'
    attempts = count + 1
    failure = {'owner': key, 'field': field, 'attempts': attempts, 'reason': reason,
               'retry_on': (today + timedelta(days=1)).isoformat()}
    pending = direct_pending(workflow, found)
    reply = (pending and pending[0]) if state.get('direct_directions') else authenticated_reply(workflow, found)
    if not reply or receipt_key(found[0], reply) != key:
        return 'superseded'
    failure['publication_reply_url'] = reply['html_url']
    update(workflow, found, readback_failure=failure)
    return 'awaiting-readback'


def retained_readback(workflow, found, today):
    issue, state, _, row, location, entry = found
    retained = state['retained_readback']
    field = retained['field']
    owner = verified_original(workflow, issue, latest_owner(issue, found[2]))
    if not owner or receipt_key(issue, owner) != state['last_owner_disposition']['owner']:
        update(workflow, found, status='publisher_review', retained_readback=None)
        return 'superseded'
    if (today.isoformat() < retained['retry_on'] or not workflow.public()
            or retained['scope'] != question_scope(state, location, field)):
        return 'retained-awaiting-readback'
    fields = dict(state['fields'])
    approval = None
    try:
        if field == 'postal_directions':
            postal = entry.get('reviewed_postal_address') or {}
            if postal.get('review_url') != retained['publication_reply_url']:
                return 'retained-awaiting-readback'
            workflow.directions_visitor(row, location, postal, LIVE_URL + '/')
            fields[field] = 'directions_readback'
        else:
            registry_field = 'maps_link_approvals' if field == 'maps_link' else 'maps_point_approvals'
            approval = next((item for item in entry.get(registry_field, [])
                             if item['review_url'] == retained['publication_reply_url']), None)
            if not approval or approval['google_link'] != location.get('google_listing'):
                return 'retained-awaiting-readback'
            if field == 'maps_point' and approval['google_point'] != {axis: location[axis] for axis in ('lat', 'lng')}:
                return 'retained-awaiting-readback'
            workflow.visitor(row, location, approval, LIVE_URL + '/')
            fields.update(maps_link='exact_visitor_readback', maps_name='exact_visitor_readback')
            if field == 'maps_point' or approval['google_point'] == {axis: location[axis] for axis in ('lat', 'lng')}:
                fields['maps_point'] = 'exact_visitor_readback'
            else:
                mark_point_disagreement(fields, location, approval)
    except MapsHold:
        return 'retained-awaiting-readback'
    latest = context(workflow, issue['number'])
    owner = verified_original(workflow, latest[0], latest_owner(latest[0], latest[2])) if latest else None
    if not owner or receipt_key(latest[0], owner) != state['last_owner_disposition']['owner'] or latest[1] != state:
        return 'superseded'
    return dispose(workflow, latest, fields, evidence=approval)


def released_effect(field, entry, location, reply_url):
    if field == 'postal_directions':
        postal, current = entry.get('reviewed_postal_address') or {}, location.get('directions_address') or {}
        return (postal.get('scope') == 'maps-directions' and postal.get('review_url') == reply_url
                and current.get('owner_reviewed') and
                all(postal.get(key) == current.get(key) for key in ('street', 'postcode')))
    approval_key = 'maps_link_approvals' if field == 'maps_link' else 'maps_point_approvals'
    return any(not item.get('owner_pin') and item.get('review_url') == reply_url
               and item.get('google_link') == location.get('google_listing')
               and (field == 'maps_link' or item['google_point'] == {key: location[key] for key in ('lat', 'lng')})
               for item in entry.get(approval_key, []))


def recover(workflow, number, *, today):
    """Recover only the exact previously staged effect for the current original."""
    found = context(workflow, number)
    if not found:
        return None
    issue, state, comments, row, location, entry = found
    latest = latest_owner(issue, comments)
    if latest and owner_pin.approval_for(entry, issue, latest):
        reply = owner_pin.original_reply(workflow, found)
        return owner_pin.recover(workflow, found, reply, today) if reply else 'explicit-pin-original-held'
    pending = direct_pending(workflow, found)
    reply = (pending and pending[0]) if state.get('direct_directions') else authenticated_reply(workflow, found)
    if not reply:
        return None
    key = receipt_key(issue, reply)
    staged = receipts(comments).get(('staged', key))
    question = state['question']
    if question and reviewed_pin_approval(reply['body'], question):
        return None
    if question and question.get('maps_ai'):
        from bass_maps_interpretation import proposal_current

        if not proposal_current(workflow, found, reply, published=True):
            return 'interpretation-publication-held'
    field = 'postal_directions' if pending else question['field']
    tag = ('maps-audit', row['venue_id'], None)
    if not staged or not workflow.effect_on_main(staged, tag, key):
        return None
    failure = state.get('readback_failure') or {}
    if failure.get('owner') == key and today.isoformat() < failure['retry_on']:
        return 'awaiting-readback'
    if not workflow.public():
        if failure.get('owner') == key and failure['attempts'] >= 3:
            return 'awaiting-exact-release-assets'
        published_day = datetime.fromisoformat(workflow.binding_time(staged)).date()
        if (not workflow.pages_retry or not 0 <= (today - published_day).days <= 3
                or not workflow.pages_retry(workflow.head)):
            return pending_readback(workflow, found, key, field, today, 'release-assets')
    approval = None
    fields = dict(state['fields'])
    if field == 'postal_directions':
        postal = entry.get('reviewed_postal_address') or {}
        current = location.get('directions_address') or {}
        if (postal.get('review_url') != reply['html_url'] or not current.get('owner_reviewed')
                or any(current.get(key) != postal.get(key) for key in ('street', 'postcode'))):
            return 'awaiting-readback'
        try:
            workflow.directions_visitor(row, location, postal, LIVE_URL + '/')
        except MapsHold:
            return pending_readback(workflow, found, key, field, today, 'rendered-directions')
        fields[field] = 'directions_readback'
    else:
        registry_field = 'maps_link_approvals' if field == 'maps_link' else 'maps_point_approvals'
        approval = next((item for item in entry.get(registry_field, []) if not item.get('owner_pin')
                         and item['review_url'] == reply['html_url']), None)
        if not approval or approval['google_link'] != location.get('google_listing'):
            return 'awaiting-readback'
        if field == 'maps_point' and approval['google_point'] != {axis: location[axis] for axis in ('lat', 'lng')}:
            return 'awaiting-readback'
        try:
            workflow.visitor(row, location, approval, LIVE_URL + '/')
        except MapsHold:
            return pending_readback(workflow, found, key, field, today, 'rendered-maps')
        fields.update(maps_name='exact_visitor_readback', maps_link='exact_visitor_readback')
        if field == 'maps_point' or approval['google_point'] == {axis: location[axis] for axis in ('lat', 'lng')}:
            fields['maps_point'] = 'exact_visitor_readback'
        else:
            mark_point_disagreement(fields, location, approval)
    latest = context(workflow, number)
    refreshed = direct_pending(workflow, latest) if latest and pending else None
    confirmed = refreshed[0] if refreshed else authenticated_reply(workflow, latest) if latest and not pending else None
    if not confirmed or receipt_key(latest[0], confirmed) != key or latest[1] != state:
        return 'superseded'
    workflow.assert_main()
    workflow.record(number, 'public', key, f'The scoped Maps change was read back from the public release at `{workflow.head}`.',
                    workflow.head)
    if pending:
        latest = context(workflow, number)
        if not latest or latest[1] != state or direct_pending(workflow, latest) != pending:
            return 'superseded'
        return settle_direct(workflow, latest, reply, 'maps-directions', fields=fields)
    if question.get('maps_ai'):
        from bass_maps_interpretation import published_review

        return published_review(workflow, latest, reply, fields)
    return dispose(workflow, latest, fields, evidence=approval, decision={'owner': key, 'field': field, 'action': 'published',
                                                                        'url': reply['html_url']})


def retain_field(workflow, found, reply, field, *, close_case=True):
    state = found[1]
    decision = {'owner': receipt_key(found[0], reply), 'field': field, 'action': 'retained', 'url': reply['html_url']}
    fields = dict(state['fields'], **{field: 'owner_retained'})
    return dispose(workflow, found, fields, decision=decision, close_case=close_case)


def settle_direct(workflow, found, reply, action, *, fields=None):
    issue, state, _, row, location, _ = found
    fields = dict(state['fields']) if fields is None else fields
    field = {'keep-pin': 'maps_point', 'keep-directions': 'postal_directions',
             'maps-directions': 'postal_directions'}.get(action)
    if action == 'keep-listing':
        fields = {name: (value if value in SETTLED else 'owner_retained')
                  for name, value in fields.items()}
    elif action == 'keep-pin':
        fields[field] = 'owner_retained'
    settled = {name for name, value in fields.items() if value in {'owner_retained', 'directions_readback'}}
    outstanding = remaining(state, row, location, settled | {field}) if field else []
    identity_check = bool(field and identity_check_pending(state, settled | {field}))
    if identity_check and 'maps_name' not in outstanding:
        outstanding.append('maps_name')
    question = state.get('question')
    if question and (question['field'] not in outstanding or not question_current(found, question)):
        question = None
    decision = {'owner': receipt_key(issue, reply), 'field': field or 'listing',
                'action': 'published' if action == 'maps-directions' else 'retained', 'url': reply['html_url']}
    return dispose(workflow, found, fields, decision=decision, direct_directions=None,
                   direct_decision={'action': action, 'listing': listing_snapshot(row, location),
                                    'remaining': outstanding, 'identity_check': identity_check},
                   status=('owner_question' if question else 'publisher_review') if outstanding else 'complete',
                   question=question,
                   investigation=state.get('investigation') if identity_check else None)


def handle_direct(workflow, found, reply, scope, evidence, publish, today):
    issue, state, _, row, location, _ = found
    number, key, action = issue['number'], receipt_key(issue, reply), scope['action']
    if key == (state.get('last_owner_disposition') or {}).get('owner'):
        return close(workflow, number, state) if state['status'] == 'complete' else 'already-recorded'
    if (state.get('readback_failure') or state.get('retained_readback')) and (
            (state.get('direct_directions') or {}).get('owner') != key):
        return 'publication-readback-held'
    if not workflow.public():
        return 'awaiting-readback'
    current = context(workflow, number)
    if not current or current != found or direct_original(workflow, current) != (reply, scope):
        return 'superseded'
    workflow.assert_main()
    prompts = {
        'missing-address': 'Please reply with the street and full UK postcode, using `Use this address instead: <street>, <postcode>`.',
        'invalid-address': 'Please give one street and full UK postcode for visitor directions, with no other instructions.',
        'duplicates': 'Please identify the second directory listing by its venue ID or directory link. This issue covers one listing.',
    }
    if action in prompts:
        if any(bot(item.get('user')) and item['body'].startswith(prompts[action] + '\n\n')
               and RECEIPT.search(item['body']) for item in current[2]):
            return 'already-recorded'
        workflow.record(number, 'ack', key, prompts[action], state['generation'])
        return 'clarification-recorded'
    if action in ('keep-listing', 'keep-pin', 'dismiss'):
        return settle_direct(workflow, current, reply, action)
    if action != 'maps-directions':
        return 'direct-reply-held'
    snapshot = listing_snapshot(row, location)
    pending = state.get('direct_directions') or {}
    if (('public', key) in receipts(current[2])
            or (pending.get('owner') == key and pending['listing'] != snapshot)):
        return 'superseded'
    if (location.get('directions_address') or {}).get('policy_verified'):
        workflow.record(number, 'ack', key, 'The published directions use a separately approved policy. '
                        'The address is held for that policy review.', state['generation'])
        return 'directions-policy-held'
    if not changes_field(scope, location):
        fields = dict(state['fields'], postal_directions='owner_retained')
        return settle_direct(workflow, current, reply, 'keep-directions', fields=fields)
    if not publish:
        return 'directions-publication-held'
    if pending.get('owner') != key:
        pending = {'owner': key, 'generation': state['generation'], 'listing': snapshot,
                   'anchor': evidence_anchor(current[2])}
        question = state.get('question')
        update(workflow, current, direct_directions=pending, status='publisher_review', due=None,
               question=question if (question or {}).get('field') != 'postal_directions' else None)
    payload = dict(v=1, issue=number, head=workflow.head, evidence=digest(pending), comment=reply['id'],
                   hash=body_hash(reply['body']), intent={'action': action})
    if not authorize(workflow, payload, evidence):
        return 'superseded'
    from venue_owner_candidate import stage

    tag = ('maps-audit', row['venue_id'], None)
    try:
        with tempfile.TemporaryDirectory(prefix='bass-maps-owner-') as temporary:
            target = Path(temporary)
            effect = stage(workflow.root, target, tag, None, row, scope, evidence, reply, workflow.api.owner, today)
            if not authorize(workflow, payload, evidence):
                return 'superseded'
            return publish(target, key, number, payload, tag, None, row, scope, reply, evidence, effect)
    except EvidenceHold as error:
        latest = context(workflow, number)
        if not latest or not direct_pending(workflow, latest, payload):
            return 'superseded'
        workflow.assert_main()
        if str(error) == 'maps-directions-reply-differs-from-checked-panel':
            message = ('The submitted street and postcode differ from the checked Maps business address. '
                       'Please reply with the confirmed visitor street and full UK postcode.')
        else:
            message = ('The publisher could not verify a full street and postcode against a bound Maps business '
                       'for this listing. The original reply is held for independent evidence.')
        workflow.record(number, 'ack', key, message, state['generation'])
        return 'directions-evidence-held'


def replay_rams_head_reply(workflow):
    """Record the previously clarified original reply without the ordinary publisher."""
    number, issue_id, venue = RAMS_HEAD

    def fetch():
        return bound_context(workflow, number, venue, expected_issue_id=issue_id)

    found = fetch()
    if not found:
        return 'replay-held'
    issue, state, comments, row, location, _ = found
    original_reply = next((comment for comment in comments if comment['id'] == RAMS_HEAD_REPLY), None)
    if not original_reply:
        return 'replay-held'
    key = receipt_key(issue, original_reply)
    decision = {'owner': key, 'field': 'postal_directions', 'action': 'retained', 'url': original_reply['html_url']}
    if any(item.get('last_owner_disposition') == decision for item in journal_states(issue, comments, venue)):
        return 'already-retained'
    question = state.get('question')
    if (not question or state['status'] != 'owner_question' or question['field'] != 'postal_directions'
            or not question_current(found, question) or row['postcode'] != 'WA3 2EY' or location.get('directions_address')
            or state.get('readback_failure') or receipts(comments).keys() & {('staged', key), ('public', key)}):
        return 'replay-held'
    reply = authenticated_reply(workflow, found)
    if (not reply or reply['id'] != RAMS_HEAD_REPLY or not keeps_postcode_without_number(reply['body'])
            or not reply_scope(reply['body'], question, location=location)):
        return 'replay-held'
    clarification = next((comment for comment in comments if comment['id'] == RAMS_HEAD_CLARIFICATION), None)
    if (not clarification or (clarification['created_at'], clarification['id']) <= (reply['created_at'], reply['id'])
            or receipts([clarification]).get(('ack', key)) != question['id']):
        return 'replay-held'
    if not workflow.public():
        return 'awaiting-readback'
    current = fetch()
    if current != found or not authenticated_reply(workflow, current):
        return 'superseded'
    retain_field(workflow, current, reply, 'postal_directions', close_case=False)
    return 'retained'


def record_approval_failure(workflow, found, key, today, error, *, scheduled):
    technical = technical_evidence_error(error)
    if technical and not scheduled:
        return 'evidence-check-unavailable'
    current = context(workflow, found[0]['number'])
    reply = authenticated_reply(workflow, current) if current else None
    if current != found or not reply or receipt_key(current[0], reply) != key:
        return 'superseded'
    scope = approval_basis(current)
    previous = approval_failure(current, key)
    attempts = previous.get('attempts', 0) + 1
    reason = evidence_problem(None, error)['reason'] if technical else str(error)
    update(workflow, current, approval_basis=scope, evidence_failure={
        'owner': key, 'attempts': attempts, 'retry_on': (today + timedelta(days=1)).isoformat(), 'reason': reason})
    return 'awaiting-new-evidence' if attempts >= MAX_ATTEMPTS else 'evidence-retry-due'


def approval_basis(found):
    return digest([found[1]['question']['id'], evidence_scope(*found[3:])])


def approval_failure(found, key):
    issue, state, comments, *_ = found
    scope = approval_basis(found)
    for prior in reversed(journal_states(issue, comments, state['venue'])):
        failure = prior.get('evidence_failure') or {}
        if (failure.get('owner') == key and prior.get('question') == state['question']
                and prior.get('approval_basis', scope) == scope):
            return failure
    return {}


def handle_reply(workflow, found, reply, evidence, publish, today, *, scheduled=False):
    issue, state, _, row, location, _ = found
    number, question = issue['number'], state['question']
    key = receipt_key(issue, reply)
    proposal = question.get('proposal') or {}
    if reviewed_pin_approval(reply['body'], question):
        return 'reviewed-pin-reply-held'
    if not question_current(found, question):
        if not proposal.get('explicit_pin_cid'):
            update(workflow, found, status='publisher_review', question=None)
        return 'superseded'
    scope = reply_scope(reply['body'], question, location=location)
    if scope and scope['action'] == 'review-pin':
        if context(workflow, number) != found:
            return 'superseded'
        workflow.assert_main()
        message = ('The pin review request is recorded. Please add evidence of the visitor entrance or arrival '
                   'point for the publisher to compare with the premises review.' if proposal.get('premises_retention')
                   else 'The request is held for a premises review. The saved point is tied to a reviewed building. '
                   'Please add evidence of the visitor entrance or arrival point on this issue so the publisher '
                   'can compare it with the building review.')
        recorded = workflow.record(number, 'ack', key, message, question['id'])
        return 'clarification-recorded' if recorded else 'already-recorded'
    if not scope:
        label = {'postal_directions': 'directions street and postcode', 'maps_link': 'Maps visitor link',
                 'maps_point': 'saved pin'}[question['field']]
        prompt = (f'Please reply {pin_move_reply(proposal)} or keep existing on this issue.'
                  if proposal.get('explicit_pin_cid') else
                  'Please describe what differs or reply keep existing.' if proposal.get('action') == 'compare' else
                  'Please reply with one of the listed Maps CIDs or keep the current setting.'
                  if proposal.get('action') == 'choose-maps-link' else
                  'Please reply approve or keep existing on this issue.'
                  if proposal.get('pin_review') else
                  'Please approve the recommendation above, keep the current setting, or give one correction for that field.')
        workflow.record(number, 'ack', key, f'Which change do you want for the {label}? {prompt}', question['id'])
        return 'unrecognised-reply'
    if relies_on_split_direction_error(state, scope):
        return 'superseded'
    if not workflow.public():
        return 'awaiting-readback'
    if scope['action'] == 'retain' or not changes_field(scope, location):
        current = context(workflow, number)
        original_reply = authenticated_reply(workflow, current) if current else None
        if not original_reply or receipt_key(current[0], original_reply) != key or current[1] != state:
            return 'superseded'
        field = question['field']
        decision = {'owner': key, 'field': field, 'action': 'retained', 'url': reply['html_url']}
        failed_readback = state.get('readback_failure') or {}
        if failed_readback.get('field') == field and failed_readback.get('publication_reply_url'):
            binding = signatures(row, location)['binding_signature']
            update(workflow, current, question=None, status='retained_readback', binding=binding,
                   last_owner_disposition=decision, retained_readback={
                       'field': field, 'scope': question['scope'],
                       'publication_reply_url': failed_readback['publication_reply_url'],
                       'retry_on': (today + timedelta(days=1)).isoformat()})
            return 'retained-awaiting-readback'
        return retain_field(workflow, current, reply, field, close_case=not keeps_postcode_without_number(reply['body']))
    previous = approval_failure(found, key)
    if previous.get('owner') == key and (previous['attempts'] >= MAX_ATTEMPTS or today.isoformat() < previous['retry_on']):
        return 'awaiting-new-evidence' if previous['attempts'] >= MAX_ATTEMPTS else 'evidence-retry-due'
    payload = dict(v=1, issue=number, head=workflow.head, evidence=question['id'], comment=reply['id'],
                   hash=body_hash(reply['body']), intent={'action': scope['action']})
    authority = authorize(workflow, payload, evidence)
    if not authority:
        if question.get('maps_ai'):
            workflow.record(number, 'ack', key, 'The address confirmation is held. The publisher could not '
                            'reverify the exact proposal and its evidence. No publication was verified.', question['id'])
            return 'interpretation-publication-held'
        if relies_on_postal_proposal(reply['body'], question, location, scope):
            address, error = assess_address(workflow, found, evidence)
            if error:
                if scheduled:
                    return record_approval_failure(workflow, found, key, today, error, scheduled=True)
                return held_revalidation(workflow, found, error)
            if not supported_proposal(question, address):
                return replace_postal_question(workflow, found, address)
        return 'superseded'
    if question.get('maps_ai') and not publish:
        return 'directions-publication-held'
    scope = authority[2]
    from venue_owner_candidate import stage

    tag = ('maps-audit', row['venue_id'], None)
    try:
        with tempfile.TemporaryDirectory(prefix='bass-maps-owner-') as temporary:
            target = Path(temporary)
            effect = stage(workflow.root, target, tag, None, row, scope, evidence, reply, workflow.api.owner, today)
            if not publish:
                return 'directions-publication-held'
            return publish(target, key, number, payload, tag, None, row, scope, reply, evidence, effect)
    except EvidenceHold as error:
        return record_approval_failure(workflow, found, key, today, error, scheduled=scheduled)


ASSESSMENT_PRIORITY = {'google_primary_technical', 'google_primary_unavailable'}
SCHEDULE_PRIORITY = {'approval': 0, 'readback': 0, 'closure': 0, 'technical': 1, 'notice': 2, 'assessment': 2}


def investigation(found, *, question=False):
    issue, state, comments, row, location, entry = found
    scope = evidence_scope(row, location, entry)
    if question:
        scope = digest([scope, 'revalidate', state['question']['id']])
    elif state['material'] and not state.get('pin_review'):
        scope = digest([scope, state['material']])
    return scope, journal_retry(journal_states(issue, comments, state['venue']), scope)


def scheduled_work(workflow, found, day, *, allow_mail, duplicates):
    issue, state, comments, row, location, entry = found
    from bass_maps_interpretation import blocks

    status = state['status']
    reply = latest_owner(issue, comments)
    review_only = ((state.get('question') or {}).get('proposal') or {}).get('review_only')
    if reply and owner_pin.coordinates(reply['body']) and status != 'complete' and not review_only:
        if owner_pin.disposed(state, receipt_key(issue, reply)):
            return 'direct-remaining-held'
        if owner_pin.approval_for(entry, issue, reply):
            failure = state.get('readback_failure') or {}
            return 'readback-not-due' if day.isoformat() < failure.get('retry_on', '') else 'readback'
        if (state.get('question') or {}).get('field') == 'maps_point':
            return 'explicit-pin-reply-held'
    if blocks(issue, comments, state):
        return 'interpretation-held'
    policy = entry.get('reviewed_postal_address') or {}
    if (issue['id'] == directions.ISSUE_ID and policy.get('policy') == directions.RULE
            and (state.get('directions_policy_readback') or {}).get('evidence') != digest(policy)
            and ('staged', directions_key()) in receipts(comments)):
        return 'readback'
    if ((location.get('directions_address') or {}).get('policy_verified')
            and (state.get('question') or {}).get('field') == 'postal_directions'):
        return 'readback'
    if status == 'scheduled':
        return ('decision' if not latest_owner(issue, comments) and (work := recorded_work(found, duplicates))
                and work[1] else 'windows-reserved')
    if status == 'complete':
        return ('closure' if (state.get('direct_decision') or all(value in SETTLED for value in state['fields'].values()))
                and closure_current(found, workflow)
                else 'closure-held')
    if pending := state.get('direct_directions'):
        if ('staged', pending['owner']) in receipts(comments) and direct_pending(workflow, found):
            failure = state.get('readback_failure') or {}
            return 'readback-not-due' if day.isoformat() < failure.get('retry_on', '') else 'readback'
        return 'direct-address-held'
    if state.get('direct_decision') and not state.get('question') and not recorded_work(found, duplicates):
        return 'direct-remaining-held'
    if status == 'retained_readback':
        retained = state['retained_readback']
        reply = latest_owner(issue, comments)
        if (not reply or not verified_original(workflow, issue, reply)
                or receipt_key(issue, reply) != state['last_owner_disposition']['owner']
                or retained['scope'] != question_scope(state, location, retained['field'])
                or not released_effect(retained['field'], entry, location, retained['publication_reply_url'])):
            return 'retained-readback-blocked'
        return 'readback' if day.isoformat() >= retained['retry_on'] else 'readback-not-due'
    if question := state.get('question'):
        proposal = question.get('proposal') or {}
        reply = authenticated_reply(workflow, found)
        if reply is False:
            return 'reply-authentication-held'
        if reply:
            if reviewed_pin_approval(reply['body'], question):
                return 'reply-scope-held'
            key = receipt_key(issue, reply)
            # An exact staged effect may require readback after its publication
            # changes the question binding. recover() verifies it on main.
            staged = receipts(comments).get(('staged', key))
            if staged and released_effect(question['field'], entry, location, reply['html_url']):
                failure = state.get('readback_failure') or {}
                return ('readback-not-due' if failure.get('owner') == key and day.isoformat() < failure['retry_on']
                        else 'readback')
            if not question_current(found, question):
                return 'stale-question'
            scope = reply_scope(reply['body'], question, location=location)
            if not scope or proposal.get('action') == 'retain':
                return 'reply-scope-held'
            if scope['action'] == 'review-pin' and receipts(comments).get(('ack', key)) == question['id']:
                return 'pin-decision-blocked'
            if scope['action'] != 'retain' and (state.get('google_revalidation') and proposal.get('pin_review')
                                               or row['venue_id'] in duplicates and
                                               question['field'] in ('maps_link', 'maps_point')):
                return 'pin-decision-blocked'
            failure = approval_failure(found, key)
            if failure.get('owner') == key:
                if failure['attempts'] >= MAX_ATTEMPTS:
                    return 'approval-evidence-held'
                if day.isoformat() < failure['retry_on']:
                    return 'approval-not-due'
            return 'approval'
        if (not question_current(found, question) or not proposal or proposal.get('action') == 'retain'):
            return 'stale-or-obsolete-notice'
        if question.get('maps_ai'):
            return 'awaiting-original-owner-reply'
        if (proposal.get('pin_review') and state.get('google_revalidation')
                or row['venue_id'] in duplicates and question['field'] in ('maps_link', 'maps_point')):
            return 'pin-notice-blocked'
        if not allow_mail or not mail_slot(found, question)[2]:
            return 'awaiting-owner-or-delivery-held'
        if proposal.get('observed') or proposal.get('action') == 'compare':
            return 'decision'
        _, record = investigation(found, question=True)
        if not due(record, day):
            return 'notice-evidence-held' if record['attempts'] >= MAX_ATTEMPTS else 'notice-not-due'
        return 'notice'
    if status == 'owner_reply_preserved':
        return 'unbound-reply-preserved'
    if (reply := latest_owner(issue, comments)) and not (
            original(reply) and receipt_key(issue, reply) in (
                (state.get('last_owner_disposition') or {}).get('owner'),
                (state.get('evidence_retention') or {}).get('owner_seen'))):
        return 'unbound-reply-preserved'
    if work := recorded_work(found, duplicates):
        return 'decision' if work[1] else 'no-change'
    if row['venue_id'] in duplicates:
        return 'duplicate-evidence-held'
    if state.get('pin_review'):
        return 'pin-review-owned'
    _, record = investigation(found)
    report = state.get('google_primary') or {}
    if (record and record == state.get('investigation') and record['outcome'] == 'conflict'
            and report.get('outcome') == 'google_primary_conflict' and not report.get('problems')
            and any(panel.get('postcode') for panel in report.get('panels', []))
            and report.get('current') == published_details(row, location)):
        return 'checked-conflict-held'
    if not due(record, day):
        return 'investigation-exhausted' if record['attempts'] >= MAX_ATTEMPTS else 'investigation-not-due'
    outcome = report.get('outcome')
    return 'technical' if outcome in ASSESSMENT_PRIORITY else 'assessment'


def publisher_batch(workflow, day, *, allow_mail):
    """Classify the full conflict-checked census before spending review slots."""
    from bass_pin_review import DUPLICATE, duplicate_members, pair_notice_work

    duplicates = duplicate_members(workflow.api)
    cohorts = {}
    for number, venue in sorted(candidates(workflow.api, excluded=cohorts).items()):
        try:
            found = bound_context(workflow, number, venue)
            cohorts[number] = (scheduled_work(workflow, found, day, allow_mail=allow_mail, duplicates=duplicates)
                               if found else 'case-binding-held')
        except (OSError, ValueError, RuntimeError, LookupError, TypeError):
            cohorts[number] = 'case-read-held'
    for issue in workflow.api.pages(query='state=open&'):
        if issue_number(issue) and DUPLICATE.search(issue.get('body') or ''):
            try:
                work = pair_notice_work(workflow, issue['number'], allow_mail=allow_mail)
                pending = work and (not work[3] or 'Action required' not in work[5] or work[6] or work[7])
                cohorts[issue['number']] = 'decision' if pending else 'pair-held-or-settled'
            except (OSError, ValueError, RuntimeError, LookupError, TypeError):
                cohorts[issue['number']] = 'case-read-held'
    return publisher_order(cohorts, day), cohorts


def publisher_order(cohorts, day):
    groups = []
    slots = []
    available = MAX_CASES
    for priority in sorted(set(SCHEDULE_PRIORITY.values())):
        numbers = sorted(number for number, cohort in cohorts.items() if SCHEDULE_PRIORITY.get(cohort) == priority)
        if numbers:
            groups.append(numbers)
            slots.append(min(len(numbers), available))
            available -= slots[-1]

    ordinal = day.toordinal()
    waiting = [index for index, count in enumerate(slots) if not count]
    if waiting:
        # Persistent readback work can fill a priority group without reaching
        # a terminal state. Give an otherwise unrepresented group one slot.
        donor = max(index for index, count in enumerate(slots) if count > 1)
        slots[donor] -= 1
        slots[waiting[ordinal % len(waiting)]] = 1

    batch, remainder = [], []
    for index, (numbers, count) in enumerate(zip(groups, slots)):
        # Daily groups advance by their allocation after the reservation.
        # Waiting groups advance once per turn through the reservation cycle.
        visits = ordinal // len(waiting) if index in waiting else ordinal * count
        offset = visits % len(numbers)
        rotated = numbers[offset:] + numbers[:offset]
        batch.extend(rotated[:count])
        remainder.extend(rotated[count:])
    return batch + remainder


def review(workflow, number, evidence, publish, today, *, event=None, allow_mail=False, notice_only=False, scheduled=False,
           original_pin_replay=False):
    if notice_only:
        if event:
            return 'ignored'
        publish = None
    event_body = (event['issue'].get('body') or '') if event else ''
    if '<!-- bass-pin-duplicate:v1:' in event_body:
        from bass_pin_review import pair_reply
        from bass_maps_interpretation import capture_pair

        result = pair_reply(workflow, number, event)
        if result == 'duplicate-reply-held' and not direct_intent(event['comment'].get('body') or ''):
            return capture_pair(workflow, number, event) or result
        return result
    if notice_only or scheduled:
        from bass_pin_review import DUPLICATE, pair_notice

        issue = workflow.api.request('GET', f'/{number}')
        if DUPLICATE.search(issue.get('body') or ''):
            return pair_notice(workflow, number, allow_mail=allow_mail, notice_only=notice_only, allow_presentation=True)
    if notice_only and number in CLOSED_REASSESSMENT:
        found = reassessment_context(workflow, number)
        if not found:
            return 'reassessment-held'
        if found[0]['state'] == 'closed':
            return reassess_closed(workflow, found, evidence, allow_mail=allow_mail)
    is_direct = (event and any(kind == 'named-listing' for _, kind in MARKER.findall(event_body))
                 and direct_intent(event['comment'].get('body') or ''))
    is_owner_pin = (event and any(kind == 'named-listing' for _, kind in MARKER.findall(event_body))
                    and owner_pin.coordinates(event['comment'].get('body') or ''))
    if number == directions.ISSUE and not notice_only and not is_direct and not is_owner_pin:
        found = directions_context(workflow)
        if found and (found[5].get('reviewed_postal_address') or {}).get('policy') == directions.RULE:
            result = recover_directions(workflow, found)
            if result != 'directions-already-verified':
                return result
    found = context(workflow, number)
    if not found:
        if is_owner_pin:
            venue = candidates(workflow.api, include_closed=True).get(number)
            closed = bound_context(workflow, number, venue, allow_closed=True)
            if (closed and closed[0]['state'] == 'closed' and bot(closed[0].get('closed_by'))
                    and closed[0].get('state_reason') == 'completed'
                    and (closed[1].get('direct_decision') or {}).get('action') == owner_pin.ACTION
                    and (reply := owner_pin.original_reply(workflow, closed)) and same_event(event, closed[0], reply)
                    and receipt_key(closed[0], reply) == (closed[1].get('last_owner_disposition') or {}).get('owner')):
                return 'already-recorded'
            return 'explicit-pin-original-held'
        if is_direct:
            venue = candidates(workflow.api, include_closed=True).get(number)
            closed = bound_context(workflow, number, venue, allow_closed=True)
            if (closed and closed[0]['state'] == 'closed' and bot(closed[0].get('closed_by'))
                    and closed[0].get('state_reason') == 'completed' and closed[1].get('direct_decision')):
                reply, _ = direct_original(workflow, closed, event=event)
                if reply and receipt_key(closed[0], reply) == (closed[1].get('last_owner_disposition') or {}).get('owner'):
                    return 'already-recorded'
            return 'direct-reply-held'
        if event and event.get('action') == 'created' and MARKER.search(event_body):
            from bass_maps_interpretation import recover_closed

            return recover_closed(workflow, number, event) or 'ignored'
        if notice_only:
            venue = candidates(workflow.api, include_closed=True).get(number)
            closed = bound_context(workflow, number, venue, allow_closed=True)
            if (closed and closed[0]['state'] == 'closed' and closed[0].get('state_reason') == 'completed'
                    and bot(closed[0].get('closed_by')) and verified_title_closure(closed)):
                return 'no-owner-decision-needed'
        return 'ignored'
    issue, state, _, row, location, entry = found
    if is_owner_pin:
        return handle_owner_pin(workflow, found, event, evidence, publish, today, replay=original_pin_replay)
    if scheduled and not notice_only:
        latest = latest_owner(issue, found[2])
        if latest and owner_pin.approval_for(entry, issue, latest):
            return recover(workflow, number, today=today)
    if is_direct:
        reply, scope = direct_original(workflow, found, event=event)
        if not reply:
            return 'direct-reply-held'
        return (recover(workflow, number, today=today) if state.get('direct_directions') else None) or handle_direct(
            workflow, found, reply, scope, evidence, publish, today)
    from bass_maps_interpretation import blocks, capture_named, confirm_retention, created, original_event, reviewed_pin_retention

    if event and not scheduled and (result := reviewed_pin_retention(workflow, found, event)):
        return result
    if event and (result := confirm_retention(workflow, found, event)):
        return result
    if event:
        proposal = (state.get('question') or {}).get('proposal') or {}
        if proposal.get('premises_retention'):
            reply = authenticated_reply(workflow, found)
            introduction = question_introduction(found[2], state['question'])
            if not (reply and introduction and owner_pin.exact_bot(workflow, issue, introduction)
                    and question_current(found, state['question'])
                    and (original_event(event, issue, reply) if set(event) == {'issue', 'comment'}
                         else created(workflow, event, issue, reply))
                    and reply_scope(reply['body'], state['question'], location=location)):
                return 'premises-pin-reply-held'
        elif proposal.get('explicit_pin_cid') and APPROVAL.fullmatch(event['comment']['body'].strip().rstrip('.!').strip()):
            reply = authenticated_reply(workflow, found)
            if not reply or not created(workflow, event, issue, reply):
                return 'interpretation-event-held'
        elif result := capture_named(workflow, found, event):
            return result
    if blocks(issue, found[2], state):
        return 'interpretation-held'
    from bass_pin_review import duplicate_members

    duplicates = duplicate_members(workflow.api) if scheduled or not state.get('question') else set()
    if scheduled:
        cohort = scheduled_work(workflow, found, today, allow_mail=allow_mail, duplicates=duplicates)
        if cohort not in SCHEDULE_PRIORITY and cohort not in ('decision', 'no-change'):
            return cohort
    if state.get('direct_directions'):
        if notice_only:
            return 'existing-disposition-or-reply-held'
        return recover(workflow, number, today=today) or 'direct-address-held'
    if ((location.get('directions_address') or {}).get('policy_verified')
            and (state.get('question') or {}).get('field') == 'postal_directions'):
        if notice_only:
            return 'existing-disposition-or-reply-held'
        update(workflow, found, status='publisher_review', question=None,
               fields=dict(state['fields'], postal_directions='directions_readback'))
        return 'published-directions-decision-preserved'
    reply = authenticated_reply(workflow, found)
    if event and (not reply or event['issue'].get('id') != issue['id']
                  or any(event['comment'].get(key) != reply.get(key) for key in ('id', 'body', 'created_at', 'updated_at'))):
        return 'ignored'
    if reply is False:
        return 'edited-reply-held'
    if notice_only and state['status'] == 'complete' and state.get('google_reassessment'):
        return close(workflow, number, state) if all(value in SETTLED for value in state['fields'].values()) else 'reassessment-held'
    if notice_only and state['status'] == 'complete' and verified_title_closure(found):
        return close(workflow, number, state)
    if notice_only and (reply or state['status'] in ('complete', 'retained_readback') or
                        (state.get('google_reassessment') and latest_owner(issue, found[2]))):
        return 'existing-disposition-or-reply-held'
    if state['status'] == 'complete':
        if not state.get('direct_decision') and any(value not in SETTLED for value in state['fields'].values()):
            update(workflow, found, status='publisher_review')
            return 'publisher_review'
        return close(workflow, number, state)
    if state['status'] == 'retained_readback':
        return retained_readback(workflow, found, today)
    if reply:
        return recover(workflow, number, today=today) or handle_reply(
            workflow, found, reply, evidence, publish, today, scheduled=scheduled)
    if state.get('direct_decision') and not state.get('question') and not recorded_work(found, duplicates):
        return 'direct-remaining-held'
    if state.get('question'):
        question = state['question']
        if notice_only and (recorded := split_direction_proposal(state)):
            return refresh_split_direction_question(workflow, found, evidence, recorded, allow_mail=allow_mail)
        if question.get('maps_ai'):
            return 'awaiting-original-owner-reply'
        proposal = question.get('proposal') or {}
        if proposal.get('action') == 'retain':
            return 'obsolete-notice-held'
        if not question_current(found, question):
            if proposal.get('explicit_pin_cid'):
                return 'split-direction-question-held'
            update(workflow, found, status='publisher_review', question=None)
            return 'superseded'
        if proposal:
            recorded = proposal.get('observed') or proposal['action'] == 'compare'
            if question['field'] == 'postal_directions' and not recorded:
                address, error = assess_address(workflow, found, evidence)
                if error:
                    return held_revalidation(workflow, found, error, day=today)
                if not proposal.get('named_place') or not supported_proposal(question, address):
                    if not workflow.public():
                        return 'awaiting-readback'
                    return replace_postal_question(workflow, found, address)
            elif proposal.get('pin_review') and state.get('google_revalidation'):
                return 'pin-review-awaiting-fresh-check'
            elif allow_mail and not recorded and mail_slot(found, question)[2]:
                if hold := revalidate_visitor_question(workflow, found, evidence, proposal, day=today):
                    return hold
            if allow_mail:
                result = mail(workflow, number, question)
                if notice_only:
                    return f'notice-{result}'
            return 'awaiting-original-owner-reply'
    if state['status'] == 'owner_reply_preserved':
        return 'unbound-reply-preserved'
    owner = latest_owner(issue, found[2])
    if not owner or (receipt_key(issue, owner) == (state.get('last_owner_disposition') or {}).get('owner')
                     and verified_original(workflow, issue, owner)):
        if work := recorded_work(found, duplicates):
            return resolve_recorded(workflow, found, work, allow_mail=allow_mail, notice_only=notice_only)
    if state['status'] == 'scheduled':
        return 'evidence-check-scheduled'
    if owner and notice_only:
        return 'existing-disposition-or-reply-held'
    if row['venue_id'] in duplicates:
        return 'duplicate-evidence-held'
    _, record = investigation(found)
    if notice_only and not owner and (recovery := comparison_recovery(found)):
        if not workflow.public():
            return 'awaiting-readback'
        return assess(workflow, found, evidence, allow_mail=allow_mail, notice_only=True, day=today, recovery=recovery)
    if state.get('pin_review'):
        return 'pin-review-awaiting-fresh-check'
    if record and record['attempts'] >= MAX_ATTEMPTS:
        return 'investigation-exhausted'
    if not workflow.public():
        return 'awaiting-readback'
    return assess(workflow, found, evidence, allow_mail=allow_mail, notice_only=notice_only, day=today)


def handle_owner_pin(workflow, found, event, evidence, publish, today, *, replay):
    from bass_maps_interpretation import created, original_event

    issue, _, _, row, _, _ = found
    workflow.assert_main()
    reply = owner_pin.original_reply(workflow, found)
    try:
        authenticated = reply and (original_event(event, issue, reply) if replay
                                   else created(workflow, event, issue, reply))
    except (KeyError, TypeError, ValueError):
        authenticated = False
    if not authenticated:
        return 'explicit-pin-original-held'
    number = issue['number']
    if result := owner_pin.recover(workflow, found, reply, today):
        return result
    try:
        scope = owner_pin.scope(workflow, found, reply, replay=replay)
    except (KeyError, ValueError, TypeError):
        return 'explicit-pin-binding-held'
    if not scope or not publish:
        return 'explicit-pin-evidence-held'
    if not workflow.public():
        return 'awaiting-readback'
    key = receipt_key(issue, reply)
    payload = dict(v=1, issue=number, head=workflow.head, evidence=digest(scope), comment=reply['id'],
                   hash=body_hash(reply['body']), intent={'action': owner_pin.ACTION}, pin_replay=replay)
    authority = authorize(workflow, payload, evidence)
    if not authority or authority[2] != scope:
        return 'superseded'
    tag = ('maps-audit', row['venue_id'], None)
    from venue_owner_candidate import stage

    try:
        with tempfile.TemporaryDirectory(prefix='bass-owner-pin-') as temporary:
            target = Path(temporary)
            effect = stage(workflow.root, target, tag, None, row, scope, evidence, reply, workflow.api.owner, today)
            return publish(target, key, number, payload, tag, None, row, scope, reply, evidence, effect)
    except EvidenceHold:
        return 'explicit-pin-evidence-held'


def technical_cause(error):
    for _ in range(5):
        if error is None:
            break
        if (isinstance(error, ProviderHTTP) and error.status not in (404, 410)
                or str(error).startswith('google-primary-technical-')
                or str(error) in {'provider-unavailable', 'invalid-provider-response', 'stale-evidence-response',
                                  'invalid-fsa-response', 'invalid-camra-premises', 'selenium-unavailable',
                                  'chromedriver-unavailable', 'public-browser-navigation-unavailable',
                                  'blocked-or-untrusted-google-navigation'}):
            return error
        error = getattr(error, '__cause__', None)
    return None


def technical_evidence_error(error):
    return technical_cause(error) is not None


def evidence_problem(cid, error):
    technical = technical_cause(error)
    reason = str(technical or error)
    kind = ('technical' if technical
            else 'ambiguous' if reason.startswith('google-primary-ambiguous-') else 'unavailable')
    if not re.fullmatch(r'[a-z][a-z0-9-]{0,99}', reason):
        reason = 'google-primary-read-failed'
    problem = dict(cid=cid, kind=kind, reason=reason)
    observed = getattr(error, 'observation', None)
    if isinstance(observed, dict) and observed:
        detail = {'kind': observed['kind'] if observed.get('kind') in ('building', 'business', 'hotel', 'unknown')
                  else 'unknown'}
        for key, limit in (('name', 160), ('address', 300)):
            value = plain(observed.get(key), limit)
            if value and not re.search(r'https?://|\bwww\.', value, re.I):
                detail[key] = value
        if google_cid(observed.get('cid')):
            detail['cid'] = observed['cid']
        if point_valid(observed.get('marker')):
            detail['marker'] = {axis: observed['marker'][axis] for axis in ('lat', 'lng')}
        problem['observation'] = detail
    return problem


def held_revalidation(workflow, found, error, *, day=None):
    problem = evidence_problem(None, error)
    changes = {}
    if day is not None:
        scope, record = investigation(found, question=True)
        retry = advance(record, scope, day, problem['kind'])
        if retry != record:
            changes['investigation'] = retry
    if (found[1].get('google_revalidation') or {}).get('problem') != problem:
        changes['google_revalidation'] = {'at': observation_time(), 'problem': problem}
    if changes:
        if context(workflow, found[0]['number']) != found:
            return 'superseded'
        update(workflow, found, checkpoint='google_revalidation' not in changes, **changes)
    return 'evidence-check-unavailable' if problem['kind'] == 'technical' else 'google-primary-' + problem['kind']


def revalidate_visitor_question(workflow, found, evidence, proposal, *, day=None):
    issue, _, _, row, location, entry = found
    expected = proposal.get('choices') or {proposal['cid']: proposal['named_place']}
    for cid, signature in expected.items():
        try:
            place, _ = checked_panel(evidence, row, location, entry, workflow.registry, cid, full=True)
        except (EvidenceHold, MapsHold) as error:
            return held_revalidation(workflow, found, error, day=day)
        if signature != digest(visitor_approval(place)):
            if proposal.get('explicit_pin_cid'):
                return held_revalidation(workflow, found, MapsHold('google-primary-ambiguous-repaired-pin-panel-changed'),
                                         day=day)
            if context(workflow, issue['number']) != found:
                return 'superseded'
            update(workflow, found, status='publisher_review', question=None)
            return 'superseded'
        if proposal.get('pin_review') and proposal['action'] == 'maps-point':
            try:
                workflow.visitor(row, location, visitor_approval(place), LIVE_URL + '/')
            except MapsHold as error:
                return held_revalidation(workflow, found, error, day=day)
    return None


def closed_reassessment_token(issue, comments):
    case = [issue.get(key) for key in ('number', 'id', 'title', 'body', 'created_at', 'closed_at')]
    thread = [[comment.get(key) for key in ('id', 'body', 'created_at', 'updated_at')]
              for comment in sorted(comments, key=comment_order)]
    return digest([case, thread])


def reassessment_context(workflow, number):
    expected = CLOSED_REASSESSMENT[number]
    venue = candidates(workflow.api, include_closed=True).get(number)
    try:
        found = bound_context(workflow, number, venue, allow_closed=True)
        if not found:
            return None
        issue, state, comments, row, location, entry = found
        if (issue.get('locked') or state['binding'] != signatures(row, location)['binding_signature']
                or len(comments) < 5):
            return None
        comments = sorted(comments, key=comment_order)
        baseline, additions = comments[:5], comments[5:]
        if any(not bot(item.get('user')) or not item.get('created_at') or
               item['created_at'] != item.get('updated_at') for item in baseline):
            return None
        original_state = read_journal(issue, baseline, venue)
        checks = check_history(original_state)
        if (original_state['status'] != 'complete' or original_state['attempts'] != MAX_RECHECKS
                or original_state['visits'] != MAX_RECHECKS or len(checks) != MAX_RECHECKS
                or checks[0] == checks[1] or any(not actual_check(check) for check in checks)
                or not original_state.get('evidence_retention')
                or original_state['evidence_retention'].get('owner_seen')
                or any(original_state.get(key) for key in ('question', 'last_owner_disposition', 'reconciled_notice',
                                                            'retained_readback', 'directions_policy_readback'))):
            return None
        original_closure = issue['state'] == 'closed' and closed_reassessment_token(issue, baseline) == expected
        if issue['state'] == 'closed' and (issue.get('state_reason') != 'completed' or not bot(issue.get('closed_by'))):
            return None
        if original_closure:
            if (state['binding'] != original_state['binding']
                    or any(not bot(item.get('user')) or item['created_at'] != item.get('updated_at') for item in additions)):
                return None
            if additions:
                records = journal_states(issue, comments, venue)[original_state['revision']:]
                binding = {'original': expected, 'release': digest([row, location, entry]), 'closed_at': issue['closed_at']}
                if (len(records) != len(additions)
                        or any(record.get('google_reassessment') != binding for record in records)):
                    return None
            else:
                _, basis, _, _ = field_decisions([venue, state['binding'], None, 0, []], row, location, entry)
                if (original_state['basis'] != basis or entry.get('maps_link_approvals') or entry.get('maps_point_approvals')
                        or (entry.get('reviewed_postal_address') or {}).get('scope') == 'maps-directions'):
                    return None
            return found
        records = journal_states(issue, comments, venue)[original_state['revision']:]
        first = next((record for record in records if record.get('google_reassessment')), None)
        if not first or first['google_reassessment'].get('original') != expected:
            return None
        # The rendered inbox keeps the original title and body for this same fingerprint.
        from venue_inbox_maps import original_issue

        original_case = dict(original_issue(issue), closed_at=first['google_reassessment'].get('closed_at'))
        if closed_reassessment_token(original_case, baseline) != expected:
            return None
        if not any(record.get('google_reassessment') == first['google_reassessment']
                   and (record.get('question') or (record.get('google_primary') or {}).get('outcome') == 'google_primary_conflict')
                   for record in records):
            return None
        for comment in additions:
            if bot(comment.get('user')) and comment['created_at'] != comment.get('updated_at'):
                # Protected promotion can update a staged receipt. Journal history is immutable.
                if JOURNAL.search(comment.get('body') or ''):
                    return None
        if issue['state'] == 'closed':
            if state['status'] != 'complete' or state.get('question') or any(value not in SETTLED for value in state['fields'].values()):
                return None
            owner = latest_owner(issue, comments)
            if owner and (not original(owner) or receipt_key(issue, owner) not in (
                    (state.get('last_owner_disposition') or {}).get('owner'),
                    (state.get('evidence_retention') or {}).get('owner_seen'))):
                return None
        return found
    except (ValueError, KeyError, TypeError, IndexError):
        return None


def resume_reassessment(workflow, number, refresh, state, *, allow_mail):
    found = refresh()
    if not found or found[0]['state'] != 'closed' or found[1] != state:
        return 'superseded'
    if not workflow.public():
        return 'awaiting-readback'
    workflow.assert_main()
    response = workflow.api.request('PATCH', f'/{number}', {'state': 'open'})
    if issue_number(response) != number or response['id'] != found[0]['id'] or response['state'] != 'open':
        raise RuntimeError('Maps reassessment reopen receipt did not match')
    if question := state.get('question'):
        if allow_mail:
            return f'notice-{mail(workflow, number, question)}'
        return 'awaiting-original-owner-reply'
    return 'google-primary-conflict'


def reassess_closed(workflow, found, evidence, *, allow_mail):
    issue, state, _, row, location, entry = found
    number = issue['number']

    def refresh():
        return reassessment_context(workflow, number)

    if state['status'] == 'complete' and (state.get('google_reassessment') or len(found[2]) > 5):
        return 'already-reassessed'
    if not workflow.public():
        return 'awaiting-readback'
    if state.get('google_reassessment'):
        if question := state.get('question'):
            proposal = question['proposal']
            expected = proposal.get('choices') or {proposal['cid']: proposal['named_place']}
            try:
                still_current = all(digest(visitor_approval(checked_panel(evidence, row, location, entry,
                    workflow.registry, cid, full=True)[0])) == signature for cid, signature in expected.items())
            except (EvidenceHold, MapsHold) as error:
                problem = evidence_problem(None, error)
                if (state.get('google_revalidation') or {}).get('problem') != problem:
                    if refresh() != found:
                        return 'superseded'
                    update(workflow, found, google_revalidation={'at': observation_time(), 'problem': problem})
                return 'google-primary-' + problem['kind']
            if still_current:
                if state.get('google_revalidation'):
                    if refresh() != found:
                        return 'superseded'
                    report = dict(state['google_primary'], at=observation_time(),
                                  reasons=[*state['google_primary']['reasons'],
                                           'The original proposal matched the fresh panel before reopening.'])
                    state = update(workflow, found, google_primary=report, google_revalidation=None)
                return resume_reassessment(workflow, number, refresh, state, allow_mail=allow_mail)
        elif (state.get('google_primary') or {}).get('outcome') == 'google_primary_conflict':
            return resume_reassessment(workflow, number, refresh, state, allow_mail=allow_mail)
    binding = {'original': CLOSED_REASSESSMENT[number], 'release': digest([row, location, entry]),
               'closed_at': issue['closed_at']}
    return assess(workflow, found, evidence, allow_mail=allow_mail, notice_only=True, refresh=refresh,
                  reassessment=binding)


def primary_panels(workflow, found, evidence):
    _, state, _, row, location, entry = found
    saved = accepted_cid(location)
    ids = sorted(observed_cids(state) - {saved}, key=int)
    checked, problems = {}, []
    for cid in [None, *ids[:3]]:
        if cid in checked:
            continue
        try:
            saved_building = bool(saved and cid is None and location.get('premises_precision') == 'building')
            place, panel = checked_panel(evidence, row, location, entry, workflow.registry, cid,
                                         allow_country_suffix=saved_building)
            if (saved_building and place.address.endswith(', United Kingdom')
                    and not saved_pub_title_variant(place, row, location)
                    and not (place.cid == saved and reviewed_building_pin(location, entry)
                             and panel['postcode'] == row['postcode'] and not different_directions(row, location, panel))):
                panel = panel_details(place)
        except (EvidenceHold, MapsHold) as error:
            problems.append(evidence_problem(cid, error))
        else:
            checked[place.cid] = (place, panel)
    if len(ids) > 3:
        problems.append(dict(cid=None, kind='ambiguous', reason='google-primary-ambiguous-candidate-limit'))
    return checked, problems


def secondary_disagreements(row, location, entry):
    effective = published_postcode(row, location)
    street = (location.get('directions_address') or {}).get('street')
    recorded = [(provider, name, address, code) for (provider, _), name, address, code, _ in references(entry, row)]
    operator = ((entry.get('reviewed_postal_address') or {}).get('sources') or {}).get('operator') or {}
    if (origin := source(operator.get('url'))) and origin[0] == 'Pub operator':
        recorded.append((origin[0], '', operator.get('street') or '', operator.get('postcode')))
    differences = {}
    for provider, name, address, code in recorded:
        reference_code = pc_in(code or '')
        reference_street = address_street(address, name)
        if reference_code and reference_code != effective:
            differences.setdefault(('postcode', reference_code), {})[provider] = (
                f'{provider} records {reference_code} while the published directions use {effective}.')
        elif (street and reference_street and (provider in ('CAMRA', 'Pub operator') or re.match(r'^\d', reference_street))
              and not same_street(street, reference_street)):
            differences.setdefault(('street', words(reference_street)), {})[provider] = (
                f'{provider} records {reference_street} while the published directions use {street}.')
    return [reason for providers in differences.values()
            if len(providers) > 1 or {'CAMRA', 'Pub operator'} & providers.keys()
            for reason in providers.values()]


def prior_material_hold(state):
    return (state.get('google_material_hold')
            or (state.get('google_primary') or {}).get('outcome') == 'google_primary_conflict')


def ambiguous_assessment(found, problems, fields, reasons, *, previously_closed=False):
    _, state, _, row, location, entry = found
    if not any(item['kind'] == 'ambiguous' for item in problems):
        reasons.append('The exact business panel was unavailable. The comparison can be retried.')
        return 'google_primary_unavailable', None
    secondary = secondary_disagreements(row, location, entry)
    reasons.extend(secondary)
    checks = check_history(state)
    if (prior_material_hold(state) or state['material']
            or any(category in ('identity_conflict', 'pin_conflict') for check in checks
                   for category, _ in check['observations'])
            or any(item['reason'] == 'google-primary-ambiguous-candidate-limit' for item in problems)):
        reasons.append('The ambiguous result leaves a recorded material lead unresolved.')
        return 'google_primary_ambiguous', None
    if secondary:
        return 'google_primary_conflict', None
    if (previously_closed and state['visits'] >= MAX_RECHECKS and len(checks) == MAX_RECHECKS
            and all(actual_check(check) for check in checks)):
        for field, value in fields.items():
            if value not in SETTLED:
                fields[field] = 'evidence_retained'
        reasons.append('The retrospective check leaves the already closed issue without a supported correction.')
        return 'google_primary_inconclusive', None
    reasons.append('The evidence does not yet establish an exact business panel for comparison.')
    return 'google_primary_ambiguous', None


def panels_disagree(left, right):
    a, b = left['postcode'], right['postcode']
    postcode_differs = a != b if a and b else (
        (a.split()[0] if a else left['outward_postcode']) != (b.split()[0] if b else right['outward_postcode']))
    return (postcode_differs or (left['street'] and right['street'] and not same_street(left['street'], right['street']))
            or distance_metres(left['marker'], right['marker']) > 50)


def place_from_panel(panel):
    marker = panel['marker']
    return NamedPlace(panel['cid'], panel['name'], panel['address'], marker['lat'], marker['lng'], panel.get('place_id', ''))


COMPARISON_RECHECK_HELD = 'The targeted comparison could not confirm the recorded premises evidence.'


def title_leads_agree(found, place):
    issue, state, comments, row, location, entry = found
    if (not saved_pub_title_variant(place, row, location) or observed_cids(state) - {place.cid}
            or secondary_disagreements(row, location, entry)
            or any(value.startswith(('checked_', 'independent_postal_')) for value in state['fields'].values())):
        return False
    code = published_postcode(row, location).replace(' ', '').upper()
    for prior in journal_states(issue, comments, state['venue']):
        if any((cid != place.cid or (name and name not in {norm(place.title), norm(row['pub_name'])})
                or (lat is not None or lng is not None) and (
                    not point_valid(point := {'lat': lat, 'lng': lng})
                    or distance_metres(point, location) > PIN_REVIEW_METRES)
                or set(filter(None, codes.split(','))) - {code})
               for _, cid, name, lat, lng, codes in prior['material']):
            return False
        if any(category == 'trading_conflict' or
               category in ('identity_conflict', 'pin_conflict') and (
                   feature(url) != place.cid or category == 'pin_conflict' and (
                       not (marker := named_marker(url)) or distance_metres(marker, location) > PIN_REVIEW_METRES))
               for check in check_history(prior) for category, url in check['observations']):
            return False
        report = prior.get('google_primary') or {}
        if (prior.get('question') or report.get('outcome') == 'google_primary_conflict'
                or any(place_from_panel(panel) != place for panel in report.get('panels', []))):
            return False
        for problem in report.get('problems', []):
            if problem['kind'] == 'technical':
                continue
            observed = problem.get('observation') or {}
            if (problem['reason'] != 'google-primary-ambiguous-venue-name-or-premises-unmatched'
                    or observed.get('kind') != 'business' or not point_valid(observed.get('marker'))):
                return False
            other = place_from_panel(observed)
            if not saved_pub_title_variant(other, row, location) or norm(other.title) != norm(place.title):
                return False
    return True


def comparison_recovery(found):
    """Admit a targeted read of an existing exact lead through the owner-only route."""
    _, state, _, row, location, entry = found
    report = state.get('google_primary') or {}
    if (state['status'] != 'publisher_review' or state.get('last_owner_disposition')
            or report.get('current') != published_details(row, location)
            or COMPARISON_RECHECK_HELD in report.get('reasons', [])):
        return None
    panels, problems = report.get('panels', []), report.get('problems', [])
    if (state.get('pin_review') and state['fields']['maps_point'] == 'approved_saved_point'
            and report.get('outcome') == 'google_primary_conflict' and len(panels) == 1 and not problems
            and state['pin_review'].get('link') == accepted_cid(location)
            and not observed_cids(state) - {panels[0]['cid']}
            and reviewed_building_gap(row, location, entry, panels[0])):
        return 'pin'
    if state['material'] and not panels and len(problems) == 1 and report.get('outcome') == 'google_primary_ambiguous':
        observed = problems[0].get('observation') or {}
        if (observed.get('kind') == 'business' and point_valid(observed.get('marker'))
                and all(observed.get(key) for key in ('cid', 'name', 'address'))
                and title_leads_agree(found, place_from_panel(observed))):
            return 'title'
    return None


def verified_title_closure(found):
    _, state, _, row, location, _ = found
    report = state.get('google_primary') or {}
    panels = report.get('panels', [])
    return (state['status'] == report.get('outcome') == 'complete' and state.get('evidence_retention')
            and state['fields']['maps_link'] == 'exact_visitor_readback'
            and all(value in SETTLED for value in state['fields'].values())
            and report.get('current') == published_details(row, location)
            and len(panels) == 1 and saved_pub_title_variant(place_from_panel(panels[0]), row, location))


def panel_question(found, panel, at, fields):
    """Compare an exact business panel, independently of lookup and retry status."""
    _, state, _, row, location, entry = found
    if not panel.get('postcode'):
        return None
    marker = panel['marker']
    place = place_from_panel(panel)
    approval = visitor_approval(place, allow_country_suffix=True)
    observation = dict(panel=panel, at=at)
    directions = location.get('directions_address') or {}
    point = {key: location[key] for key in ('lat', 'lng')}
    postal = different_directions(row, location, panel) and not (
        directions.get('policy_verified') or fields['postal_directions'] in
        {'owner_retained', 'directions_readback', 'reviewed_directions'} or
        (directions.get('owner_reviewed') and (entry.get('reviewed_postal_address') or {}).get('review_url')))
    gap = distance_metres(location, marker) > PIN_REVIEW_METRES and not (
        fields['maps_point'] in {'owner_retained', 'approved_saved_point', 'retained_reviewed_point', 'exact_visitor_readback'} or
        reviewed_building_pin(location, entry) or
        any(item.get('google_point') == point for item in entry.get('maps_point_approvals', [])))
    if gap:
        fields['maps_point'] = 'checked_marker_disagreement'
    elif fields['maps_point'] not in SETTLED and not state['material']:
        fields['maps_point'] = 'primary_agrees'
    if not state['material'] and not fields['maps_name'].startswith('checked_') and fields['maps_name'] != 'owner_retained':
        fields['maps_name'] = 'primary_agrees'  # The panel reader bound the business.
    if postal:
        fields['postal_directions'] = 'checked_directions_change'
        address = (dict(address_from_panel(panel), named_place=digest(approval)) if panel['street'] else None)
        if fields['maps_link'] == 'no_verified_public_link' and not location.get('google_listing'):
            fields['maps_link'] = 'evidence_retained'
        return make_question(found, 'postal_directions', address=address, observation=observation)
    if not gap or not panel['street']:
        return None
    if fields['postal_directions'] not in SETTLED:
        fields['postal_directions'] = 'primary_agrees'
    listing = location.get('google_listing') or {}
    if fields['maps_link'] in ('no_verified_public_link', 'check_saved_link') and (
            not listing or listing == approval['google_link']):
        fields['maps_link'] = 'evidence_retained'
    return make_question(found, 'maps_point', observation=observation)


def recorded_panel(found):
    _, state, _, row, location, _ = found
    report = state.get('google_primary') or {}
    panels = report.get('panels', [])
    current = published_details(row, location)
    observed = report.get('current') or {}
    if (len(panels) != 1 or not panels[0].get('postcode') or
            report.get('outcome') in ('google_primary_technical', 'google_primary_unavailable',
                                      'google_primary_ambiguous', 'google_primary_inconclusive') or
            observed_cids(state) - {panels[0]['cid']}):
        return None
    if current != observed:
        if ((state.get('last_owner_disposition') or {}).get('field') != 'postal_directions'
                or any(current[key] != observed.get(key) for key in current if key not in ('street', 'postcode'))):
            return None
    return panels[0], report['at']


def recorded_work(found, duplicates):
    issue, state, comments, row, location, _ = found
    fields = dict(state['fields'])
    if panel := recorded_panel(found):
        history = journal_states(issue, comments, state['venue'])
        question = panel_question(found, *panel, fields)
        if question and not (row['venue_id'] in duplicates and question['field'] != 'postal_directions'):
            if not prior_proposal(history, state['binding'], question):
                return fields, question
        details = panel[0]
        if (not question and row['venue_id'] not in duplicates and state.get('pin_review')
                and not state['material'] and not different_directions(row, location, details)
                and same_published_name(row, location, details)
                and not any(report.get('panels') and report.get('outcome') == 'google_primary_conflict'
                            for prior in history[:-1] if (report := prior.get('google_primary')))
                and not any(value.startswith('checked_') for field, value in fields.items() if field != 'maps_point')
                and not location.get('google_listing') and distance_metres(location, details['marker']) <= PIN_REVIEW_METRES):
            return {field: value if value in SETTLED else 'evidence_retained' for field, value in fields.items()}, None
    return None


def resolve_recorded(workflow, found, work, *, allow_mail, notice_only):
    issue, state, *_ = found
    number = issue['number']
    if not workflow.public():
        return 'awaiting-readback'
    if context(workflow, number) != found:
        return 'superseded'
    fields, question = work
    if not question:
        reasons = ['The checked business and marker agree with the published visitor settings.']
        report = dict(state['google_primary'], outcome='complete', reasons=reasons)
        updated = update(workflow, found, status='complete', fields=fields, due=None, google_primary=report,
                         google_material_hold=False, investigation=None, evidence_retention=retention(found, reasons))
        return close(workflow, number, updated)
    update(workflow, found, status='owner_question', fields=fields, question=question, due=None,
           google_material_hold=True, google_revalidation=None, investigation=None)
    if allow_mail:
        result = mail(workflow, number, question)
        if notice_only:
            return f'notice-{result}'
    return 'awaiting-original-owner-reply'


def primary_decision(workflow, found, checked, problems, fields, reasons, *, previously_closed=False):
    _, state, _, row, location, entry = found
    if any(item['kind'] == 'technical' for item in problems):
        reasons.append('A technical failure prevented a complete Google comparison. The assessment can be retried.')
        return 'google_primary_technical', None
    if not checked or any(item['reason'] == 'google-primary-ambiguous-candidate-limit' for item in problems):
        return ambiguous_assessment(found, problems, fields, reasons, previously_closed=previously_closed)
    saved = accepted_cid(location)
    saved_id = (location.get('google_listing') or {}).get('place_id')
    current = next((item for cid, item in checked.items()
                    if cid == saved or (saved_id and item[0].place_id == saved_id)), None)
    place, panel = current or next(iter(checked.values()))
    if any(panels_disagree(panel, other) for _, other in checked.values()):
        reasons.append('Multiple exact Google panels disagree materially on the premises address or marker.')
        return 'google_primary_conflict', None
    if saved_pub_title_variant(place, row, location) and (
            len(checked) != 1 or problems or not title_leads_agree(found, place)):
        reasons.append('The title variation leaves separate premises evidence unresolved.')
        return 'google_primary_conflict', None

    if not panel['postcode']:
        if len(checked) > 1:
            reasons.append('The partial panel leaves distinct Maps listings unresolved.')
            return 'google_primary_conflict', None
        reasons.append('The saved CID, numbered street and nearby building marker agree. '
                       f'Google displays outward postcode {panel["outward_postcode"]} only.')
        if prior_material_hold(state):
            reasons.append('The partial address leaves the earlier material discrepancy unresolved.')
            return 'google_primary_ambiguous', None
        for field in ('postal_directions', 'maps_name', 'maps_link', 'maps_point'):
            if fields[field] not in SETTLED or fields[field] in {'no_discrepancy', 'evidence_retained'}:
                fields[field] = 'primary_partial_agrees'
        reasons.append('The full postcode and full visitor readback remain unverified.')
        return 'google_primary_partial_agreement', None

    protected = {'owner_retained', 'directions_readback', 'reviewed_directions'}
    directions = location.get('directions_address') or {}
    owner_directions = (directions.get('policy_verified') or fields['postal_directions'] in protected - {'reviewed_directions'}
                        or (directions.get('owner_reviewed') and (entry.get('reviewed_postal_address') or {}).get('review_url')))
    owner_link = (fields['maps_link'] == 'owner_retained'
                  or any(approval.get('google_link') == location.get('google_listing')
                         for approval in entry.get('maps_link_approvals', [])))
    building = reviewed_building_pin(location, entry)
    owner_pin = (fields['maps_point'] in {'owner_retained', 'retained_reviewed_point', 'exact_visitor_readback'}
                 or any(item.get('google_point') == {axis: location[axis] for axis in ('lat', 'lng')}
                        for item in entry.get('maps_point_approvals', [])))
    approval = visitor_approval(place, allow_country_suffix=bool(current and saved))
    address = dict(address_from_panel(panel), named_place=digest(approval))
    if fields['maps_name'] != 'owner_retained':
        fields['maps_name'] = 'primary_agrees'
    if owner_directions:
        if fields['postal_directions'] not in protected:
            fields['postal_directions'] = 'reviewed_directions'
        reasons.append('The owner-reviewed directions remain in place.')
    elif different_directions(row, location, panel):
        if (not (owner_pin or building or fields['maps_point'] == 'approved_saved_point')
                and distance_metres(location, panel['marker']) > PIN_REVIEW_METRES):
            fields['maps_point'] = 'checked_marker_disagreement'
        if not address['street']:
            reasons.append('The postcode evidence conflicts and the panel lacks a usable street.')
            fields['postal_directions'] = 'checked_directions_change'
            return 'owner_question', make_question(found, 'postal_directions',
                                                    observation=dict(panel=panel, at=observation_time()))
        reasons.append('The checked panel has a materially different postcode or street for visitor directions.')
        fields['postal_directions'] = 'checked_directions_change'
        return 'owner_question', make_question(found, 'postal_directions', address=address)
    else:
        fields['postal_directions'] = 'primary_agrees' if panel['street'] else 'evidence_retained'
        reasons.append('The panel agrees with the effective directions postcode and shows no material street change.'
                       if panel['street'] else
                       'The panel confirms the postcode and supplies no usable street. The published street is retained.')
    if not current and (saved or saved_id) and not owner_link:
        reasons.append('The panel establishes a checked visitor destination distinct from the published link.')
        fields['maps_link'] = 'checked_destination_change'
        return 'owner_question', make_question(found, 'maps_link', address=address,
                                                 checked={cid: item[0] for cid, item in checked.items()})
    if current and saved:
        try:
            workflow.visitor(row, location, approval, LIVE_URL + '/')
        except MapsHold as error:
            problems.append(evidence_problem(saved, error))
            reasons.append('The published visitor flow did not verify against the checked Google panel.')
            return ('google_primary_technical' if technical_evidence_error(error) else 'google_primary_conflict'), None
        fields['maps_link'] = 'exact_visitor_readback'
        reasons.append('The rendered visitor link resolved to the checked Google business.')
    elif current:
        fields['maps_link'] = 'primary_agrees'
        reasons.append('The published Place ID matches the checked Google business.')
    else:
        if fields['maps_link'] not in SETTLED:
            fields['maps_link'] = 'evidence_retained'

    delta = distance_metres(location, panel['marker'])
    reasons.append(f'The checked marker is {delta:.0f} metres from the saved point.')
    if len(checked) > 1 and not owner_link:
        fields['maps_name'] = 'checked_identity_disagreement'
        reasons.append('The checked panels still identify different Maps listings.')
        return 'google_primary_conflict', None
    if owner_pin or building or fields['maps_point'] == 'approved_saved_point':
        if (not previously_closed and not owner_pin and delta > PIN_REVIEW_METRES
                and location.get('premises_precision') == 'building'):
            review = reviewed_building_gap(row, location, entry, panel)
            if review and current and saved and len(checked) == 1 and not problems:
                fields['maps_point'] = 'checked_marker_disagreement'
                return 'owner_question', make_question(found, 'maps_point', reviewed_pin=review,
                                                        observation=dict(panel=panel, at=observation_time()))
            reasons.append('The reviewed building pin and Google marker differ. The evidence does not support a scoped comparison.')
            return 'google_primary_conflict', None
        if fields['maps_point'] not in SETTLED:
            fields['maps_point'] = 'approved_saved_point'
        reasons.append('The reviewed or owner-retained point remains in place.')
    elif delta > PIN_REVIEW_METRES:
        fields['maps_point'] = 'checked_marker_disagreement'
        if not panel['street']:
            reasons.append('Google did not supply the business street needed to compare the two points.')
            return 'google_primary_conflict', None
        if delta > 50 and current and saved and publishable_maps_point(workflow.root, row, panel['marker']):
            return 'owner_question', make_question(found, 'maps_point', address=address, point=approval)
        reasons.append('The checked marker differs from the saved point.')
        return 'owner_question', make_question(found, 'maps_point',
                                                observation=dict(panel=panel, at=observation_time()))
    else:
        fields['maps_point'] = 'primary_agrees'
    return 'complete', None


def primary_report(found, panels, problems, status, reasons):
    _, _, _, row, location, entry = found
    supplemental = retention(found, [])
    policy = (entry.get('reviewed_postal_address') or {}).get('sources') or {}
    metadata = (entry.get('verified_pin') or {}).get('metadata_issue') or {}
    support = [url for url in [*supplemental['urls'], (policy.get('operator') or {}).get('url'),
                              *(metadata.get('supporting_address_urls') or [])]
               if (record := source(url)) and record[0] in
                  {'Pub operator', 'Pub menu', 'CAMRA', 'Food Standards Agency', 'Wigan Council'}]
    return dict(at=observation_time(), current=published_details(row, location), panels=panels, problems=problems,
                outcome=status, reasons=reasons, supplementary=supplemental['reasons'][1:5],
                supplementary_urls=list(dict.fromkeys(support))[:6])


def assess(workflow, found, evidence, *, allow_mail, notice_only, refresh=None, reassessment=None, day=None, recovery=None):
    issue, state, *_ = found
    number = issue['number']
    if refresh is None:
        refresh = lambda: context(workflow, number)
    fields = dict(state['fields'])
    checked, problems = primary_panels(workflow, found, evidence)
    reasons = []
    previously_closed = bool(reassessment and issue['state'] == 'closed')
    candidate = next(iter(checked.values()), None)
    if recovery and (len(checked) != 1 or problems or (
            recovery == 'title' and not saved_pub_title_variant(candidate[0], found[3], found[4])) or (
            recovery == 'pin' and not reviewed_building_gap(*found[3:], candidate[1]))):
        status = ('google_primary_technical' if any(problem['kind'] == 'technical' for problem in problems)
                  else 'google_primary_conflict')
        question = None
    else:
        status, question = primary_decision(workflow, found, checked, problems, fields, reasons,
                                            previously_closed=previously_closed)
    if recovery and status not in ('complete', 'owner_question'):
        reasons.append(COMPARISON_RECHECK_HELD)
    if question and prior_proposal(journal_states(issue, found[2], state['venue']), state['binding'], question,
                                   generation=state['generation']):
        status, question = 'google_primary_conflict', None
        reasons.append('The same field proposal is already in this issue history. Fresh evidence is needed.')
    if refresh() != found:
        return 'superseded'
    panel_data = [panel for _, panel in checked.values()]
    report = primary_report(found, panel_data, problems, status, reasons)
    # The installed Windows V4 receipt verifier recognises publisher_review.
    # The exact held outcome and panel evidence live only on the GitHub case.
    complete = status == 'complete' or (previously_closed and status in (
        'google_primary_inconclusive', 'google_primary_partial_agreement'))
    held = not complete and status != 'owner_question'
    changes = dict(status='complete' if complete else 'publisher_review' if held else status, fields=fields,
                   question=question, due=None,
                   google_primary=report,
                   google_material_hold=bool(status in ('google_primary_conflict', 'owner_question') or
                                             (held and prior_material_hold(state))),
                   evidence_failure=None, evidence_retention=None, exact_visitor=None, reopen=False,
                   google_revalidation=None)
    if reassessment:
        changes['google_reassessment'] = reassessment
    if complete:
        changes['evidence_retention'] = retention(found, reasons, extra_urls=[panel['link'] for panel in panel_data])
    prior = state.get('google_primary') or {}
    if day is not None:
        scope, record = investigation(found)
        outcome = 'partial' if status == 'google_primary_partial_agreement' else status.removeprefix('google_primary_')
        changes['investigation'] = advance(record, scope, day, outcome) if held else None
    if (held and state['status'] == 'publisher_review'
            and {key: value for key, value in prior.items() if key != 'at'} ==
                {key: value for key, value in report.items() if key != 'at'}):
        if changes.get('investigation') != state.get('investigation') and day is not None:
            update(workflow, found, checkpoint=True, investigation=changes['investigation'])
        return status.replace('_', '-')
    updated = update(workflow, found, **changes)
    if reassessment and issue['state'] == 'closed':
        if complete:
            return 'closed-reassessed'
        if status in ('owner_question', 'google_primary_conflict'):
            return resume_reassessment(workflow, number, refresh, updated, allow_mail=allow_mail)
    elif complete:
        return close(workflow, number, updated)
    if question:
        if allow_mail:
            result = mail(workflow, number, question)
            if notice_only:
                return f'notice-{result}'
        return 'awaiting-original-owner-reply'
    return status.replace('_', '-')
