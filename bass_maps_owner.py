"""Maps cases in the existing authenticated owner publisher."""

from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
import re
import tempfile

from bass_maps_case_evidence import link, linked_sources, literal, references
from bass_maps_case_intake import EVIDENCE, RECORD, case_identity, issue_comment, issue_number
from bass_maps_cases import feature, signatures
from bass_maps_followthrough import (JOURNAL, SETTLED, accepted_cid, field_decisions, initial_state, journal_comment,
                                   journal_states, read_journal)
from directory_release import distance_metres, venue_key
import directions_policy as directions
from request_pages_release import LIVE_URL
from venue_owner_evidence import Evidence, EvidenceHold, pc_in
from venue_owner_intent import (GOOGLE_CID, POSTCODE, body_hash, bot, digest, google_cid, latest_owner, original,
                               postcode, receipt_key, receipts, words)
from venue_owner_maps import MapsHold, cid_url, listing_cid


ELIGIBLE = {'assessment', 'scheduled', 'exhausted', 'postal_evidence_held', 'owner_reply_preserved',
            'publisher_review', 'owner_question', 'retained_readback'}
MAX_CASES = 4
ADDRESS = r"[\w ,.\x26’'\-]{5,260}"
APPROVAL = re.compile(r'(?:yes[, ]+)?(?:i )?(?:approv(?:e|ed)(?: (?:it|this|the recommendation))?|'
                      r'agreed|yes(?:,? please)?|go ahead)', re.I)
KEEP_POSTCODE = r'(?:please )?keep (?:the )?(?:existing|current|published) (?:directions )?postcode'
OMIT_NUMBER = re.compile(rf'{KEEP_POSTCODE}(?:[.,;]\s*|\s+and\s+|\n\s*)'
                         r'(?:please )?(?:omit|leave out) (?:the )?(?:(?:house|street) )?number[.!]?', re.I)
RAMS_HEAD = (56, 6906821267, 'v-24865350-c8b8-5220-878f-27452e3d1a13')
RAMS_HEAD_REPLY = 7595014844
RAMS_HEAD_CLARIFICATION = 7595029083


def candidates(api):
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
        if valid and anchored and len(keys) == 1 and (key := next(iter(keys)))[1] == 'named-listing':
            found.setdefault(key[0], []).append(number)
    return {numbers[0]: venue for venue, numbers in found.items() if len(numbers) == 1 and venue not in conflicted
            and issues[numbers[0]]['state'] == 'open'}


def context(workflow, number):
    venue = candidates(workflow.api).get(number)
    return bound_context(workflow, number, venue)


def bound_context(workflow, number, venue, *, expected_issue_id=None):
    if venue not in workflow.bundle['locations']:
        return None
    issue = workflow.api.request('GET', f'/{number}')
    comments = list(workflow.api.pages(f'/{number}/comments'))
    if (issue_number(issue) != number or (expected_issue_id is not None and issue['id'] != expected_issue_id)
            or issue['state'] != 'open' or not bot(issue.get('user'))
            or any(issue_comment(comment) != number for comment in comments)):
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
    _, state, _, row, location, _ = found
    return (state['binding'] == signatures(row, location)['binding_signature']
            and question_scope(state, location, question['field']) == question['scope'])


def authenticated_reply(workflow, found):
    issue, state, comments, *_ = found
    question = state.get('question')
    if not question:
        return None
    marker = f'<!-- bass-maps-owner-question:{question["id"]} -->'
    introduced = [(comment['created_at'], comment['id']) for comment in comments
                  if bot(comment.get('user')) and JOURNAL.search(comment.get('body') or '')
                  and comment['body'].endswith(f'\n\n{question["text"]}\n\n{marker}')]
    if len(introduced) != 1:
        return False
    reply = latest_owner(issue, comments)
    if not reply or (reply['created_at'], reply['id']) <= min(introduced):
        return None
    return verified_original(workflow, issue, reply)


def verified_original(workflow, issue, reply):
    if not original(reply):
        return False
    direct = workflow.api.request('GET', f'/comments/{reply["id"]}')
    fields = ('id', 'node_id', 'created_at', 'updated_at', 'body', 'html_url', 'user', 'performed_via_github_app')
    return reply if (all(direct.get(key) == reply.get(key) for key in fields)
                     and issue_comment(direct) == issue['number'] and workflow.api.unedited(direct)) else False


def keeps_postcode_without_number(body):
    return bool(OMIT_NUMBER.fullmatch(body.strip()))


def reply_scope(body, question, *, location=None):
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
        return dict(action='maps-directions', address=address[1], fsa_id=fsa_id) if address else None
    verb = 'Use Maps CID' if field == 'maps_link' else 'Replace the saved pin with the exact marker for Maps CID'
    match = re.fullmatch(rf'{verb} ({GOOGLE_CID})', first, re.I)
    if match and google_cid(match[1]) and (match[1] in question['cids']
                                         or field == 'maps_link' and fsa_id):
        return dict(action='maps-link' if field == 'maps_link' else 'maps-point', cid=match[1], fsa_id=fsa_id)
    return None


def scoped_reply(body, question):
    reply = body.strip().rstrip('.!').strip()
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
        return dict(question['proposal'])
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
        if len(codes) != 1 or codes[0].end() != len(address) or re.search(
                r'\b(?:and (?:also |please )?(?:move|change|update|replace|set|use|keep|rename)|'
                r'pdf|\bmaps (?:link|pin)|directory postcode|instead of|not|or)\b', address, re.I):
            return None
        street = address[:codes[0].start()].strip(' ,').split(',')[0]
        if not street:
            street = question.get('street') or ''
        if len(street) < 5 or len(words(street).split()) < 2:
            return None
        return dict(action='maps-directions', street=street, postcode=postcode(codes[0][0]))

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
    return dict(action='maps-link' if field == 'maps_link' else 'maps-point', cid=cid)


def changes_field(scope, location):
    if scope['action'] == 'maps-link':
        return scope['cid'] != accepted_cid(location)
    if scope['action'] == 'maps-directions':
        current = location.get('directions_address') or {}
        code = scope['postcode'] if 'postcode' in scope else pc_in(scope['address'])
        street = scope['street'] if 'street' in scope else scope['address'].split(',')[0]
        return code != current.get('postcode') or words(street) != words(current.get('street') or '')
    return True


def update(workflow, found, **changes):
    issue, state, *_ = found
    workflow.assert_main()
    updated = dict(state, **changes, revision=state['revision'] + 1)
    text = journal_comment(updated)
    if question := changes.get('question'):
        text += f'\n\n{question["text"]}\n\n<!-- bass-maps-owner-question:{question["id"]} -->'
    response = workflow.api.request('POST', f'/{issue["number"]}/comments', {'body': text})
    if issue_comment(response) != issue['number'] or not bot(response.get('user')) or response['body'] != text:
        raise RuntimeError('Maps owner journal receipt did not match')
    return updated


def checked_address(found, evidence):
    _, _, _, row, _, entry = found
    try:
        return evidence.maps_address(row, entry)
    except EvidenceHold:
        return None


def make_question(found, field, *, address=None, checked=None):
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
    proposal = {'action': 'retain', 'field': field}
    sources = []
    street = published.get('street') or (address or {}).get('street')
    if field == 'postal_directions':
        keep = 'Keep the published directions' if published else 'Leave the directions address blank'
        if address and changes_field(dict(action='maps-directions', street=address['street'], postcode=address['postcode']), location):
            sources = [*address.get('urls', []), address.get('source_url'), address.get('corroborating_source_url')]
            proposal = dict(action='maps-directions', street=address['street'], postcode=address['postcode'])
            text = (f"Show **{literal(address['street'])}, {address['postcode']}** as the directions address. "
                    'This changes only directions. The directory postcode, pin and Maps link stay as published.')
        else:
            codes = ', '.join(f'{code[:-3]} {code[-3:]}' for code in state['postcodes']['references'])
            text = (f'Keep the current directions setting. Recorded reference postcodes: {codes or "none"}. '
                    'The sources do not support a single different address for this venue.')
            sources = [origin[1] for origin, *_ in references(entry, row)]
        alternative = 'supply a corrected directions address'
        if street:
            alternative += f' (a postcode alone uses {literal(street)})'
        else:
            alternative += ' (include the street if known)'
        label = 'Directions address'
    elif field == 'maps_link':
        keep = 'Keep the published Maps link' if listing else 'Leave the Maps link unpublished'
        checked = checked or {}
        alternatives = {cid: place for cid, place in checked.items() if cid != current_cid}
        observed = observed_cids(state) - {current_cid}
        if len(alternatives) == 1 and observed <= alternatives.keys():
            cid, place = next(iter(alternatives.items()))
            proposal = dict(action='maps-link', cid=cid, named_place=digest(visitor_approval(place, address)))
            text = (f'Use {link(literal(place.title), place.link)} at {literal(place.address)} as the Maps link. '
                    'The saved BassBeerMap pin stays in place.')
        else:
            text = ('Keep the current Maps link setting. The audit has not established a unique replacement '
                    'for this business.')
            if observed:
                text += ' Audit leads: ' + ', '.join(link(f'Maps listing {cid}', cid_url(cid))
                                                     for cid in sorted(observed, key=int)[:3]) + '.'
        alternative = 'give the correct full Google Maps link or listing CID'
        label = 'Maps visitor link'
    else:
        keep = 'Keep the published pin'
        text = 'Keep the saved BassBeerMap pin.'
        if current_cid:
            text += f' Compare it with the marker for {link("the published Maps listing", cid_url(current_cid))}.'
        alternative = (f'ask to move the pin to the marker for Maps CID {current_cid}' if current_cid
                       else 'describe the point you want reviewed')
        label = 'Saved BassBeerMap pin'
    scope = question_scope(state, location, field)
    source_links = linked_sources(sources)
    if source_links:
        text += f' Sources: {source_links}.'
    text = (f'### Owner decision — {label}\n\n{facts}\n\n**Recommendation.** {text}\n\n'
            f'**Should I follow this recommendation for the {label.lower()}?** '
            f'Reply **approve**, **keep existing**, or {alternative}.')
    identifier = digest([issue['id'], state['revision'] + 1, field, scope, proposal, text])
    return dict(id=identifier, scope=scope, field=field, retain=keep, proposal=proposal,
                street=street, current_cid=current_cid, text=text)


def mail(workflow, number, question):
    found = context(workflow, number)
    if (not found or found[1].get('question') != question
            or authenticated_reply(workflow, found) is not None
            or not question_current(found, question)):
        return 'superseded'
    if not workflow.public():
        return 'awaiting-public-readback'
    # A single email per original issue field, including superseded proposals. Recovery retries
    # only a confirmed pre-send failure, never an ambiguous reservation.
    key = digest([found[0]['id'], question['field']])
    stages = receipts(found[2])
    for ordinal in range(3):
        delivery = digest([key, ordinal])
        outcome = stages.get(('mail', delivery))
        if outcome in ('accepted', 'uncertain'):
            return 'already-accepted' if outcome == 'accepted' else 'uncertain'
        if ('reserved', delivery) in stages and not outcome:
            return 'uncertain'
        if not outcome:
            break
    else:
        return 'failed-pre-send'
    workflow.record(number, 'reserved', delivery, 'One owner question email reserved.')
    current = context(workflow, number)
    if (not current or current[1].get('question') != question or authenticated_reply(workflow, current) is not None
            or not question_current(current, question)):
        return 'superseded'
    workflow.assert_main()
    try:
        message = re.sub(r'\[([^]]+)\]\(<([^>]+)>\)', r'\1 (\2)', question['text'])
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


def visitor_approval(place, address):
    return dict(google_link={'maps_url': place.link}, google_title=place.title, google_address=place.address,
                google_postcode=address['postcode'], google_place_id=place.place_id, google_point=place.point)


def mark_point_disagreement(fields, location, approval):
    if (fields['maps_point'] not in SETTLED
            and distance_metres(location, approval['google_point']) > 50):
        fields['maps_point'] = 'check_marker_disagreement'


def observed_cids(state):
    ids = {item[1] for item in state['material'] if len(item) > 1 and google_cid(item[1])}
    ids.update(cid for _, url in (state.get('result') or {}).get('observations', []) if (cid := feature(url)))
    return ids


def inspect_maps(workflow, found, evidence, address):
    _, state, _, row, location, entry = found
    saved = accepted_cid(location)
    link = location.get('google_listing') or {}
    ids = observed_cids(state)
    ids.discard(saved)
    if len(ids) > 2:
        raise EvidenceHold('too-many-distinct-maps-candidates')
    checked = {}
    for cid in ([saved] if saved else []) + sorted(ids, key=int) or [None]:
        try:
            place = evidence.maps_place(row, entry, address, link, workflow.registry, cid)
        except EvidenceHold:
            continue
        checked[place.cid] = place
    # A changed candidate warrants a decision even when the old destination
    # still renders. Verify the visitor flow only for the unchanged CID.
    if saved not in checked or any(cid != saved for cid in ids) or len(checked) != 1:
        return checked, None
    approval = visitor_approval(checked[saved], address)
    try:
        workflow.visitor(row, location, approval, LIVE_URL + '/')
    except MapsHold:
        return checked, None
    return checked, approval


def dispose(workflow, found, fields, *, evidence=None, decision=None, close_case=True):
    _, state, _, row, location, entry = found
    binding = signatures(row, location)['binding_signature']
    _, basis, _, postcodes = field_decisions([row['venue_id'], binding, None, 0, []], row, location, entry)
    updates = {'fields': fields, 'status': 'complete' if close_case and all(value in SETTLED for value in fields.values())
               else 'publisher_review', 'question': None, 'due': None, 'reopen': False,
               'evidence_failure': None, 'readback_failure': None, 'retained_readback': None,
               'binding': binding, 'basis': basis,
               'postcodes': postcodes}
    if evidence:
        updates['exact_visitor'] = evidence
    if decision:
        updates['last_owner_disposition'] = decision
    if updates['status'] == 'complete' or fields != state['fields'] or state.get('question'):
        updated = update(workflow, found, **updates)
        if updates['status'] == 'complete':
            return close(workflow, found[0]['number'], updated)
    return updates['status']


def close(workflow, number, state):
    current = context(workflow, number)
    if not current or current[1] != state:
        return 'superseded'
    if not workflow.public():
        return 'awaiting-readback'
    owner = latest_owner(current[0], current[2])
    decision = state.get('last_owner_disposition') or {}
    if owner and decision.get('owner') != receipt_key(current[0], owner):
        # An older, unbound reply stays in the record. A reply which arrived
        # after this verified disposition must be read before closing.
        last_revision = max((comment['created_at'], comment['id']) for comment in current[2]
                            if bot(comment.get('user')) and JOURNAL.search(comment.get('body') or ''))
        if (owner['created_at'], owner['id']) >= last_revision:
            return 'superseded'
    workflow.assert_main()
    response = workflow.api.request('PATCH', f'/{number}', {'state': 'closed', 'state_reason': 'completed'})
    if (issue_number(response) != number or response['id'] != current[0]['id']
            or (response['state'], response['state_reason']) != ('closed', 'completed')):
        raise RuntimeError('Maps owner closure receipt did not match')
    return 'closed'


def relies_on_postal_proposal(body, question, location, scope):
    return ((question.get('proposal') or {}).get('action') == 'maps-directions'
            and scope and scope['action'] == 'maps-directions'
            and (APPROVAL.fullmatch(body.strip().rstrip('.!').strip())
                 or (not (location.get('directions_address') or {}).get('street')
                     and not reply_scope(body, dict(question, street=None), location=location))))


def supported_proposal(question, address):
    proposal = question['proposal']
    return (address and address['postcode'] == proposal['postcode']
            and words(address['street']) == words(proposal['street']))


def replace_postal_question(workflow, found, address):
    if context(workflow, found[0]['number']) != found:
        return 'superseded'
    question = make_question(found, 'postal_directions', address=address)
    update(workflow, found, status='owner_question', question=question, due=None, evidence_failure=None)
    return 'superseded'


def authorize(workflow, payload, evidence=None):
    workflow.assert_main()
    found = context(workflow, payload['issue'])
    if not found or payload['head'] != workflow.head:
        return None
    issue, state, _, row, location, _ = found
    question = state.get('question')
    reply = authenticated_reply(workflow, found)
    if (not question or not reply or payload['evidence'] != question['id']
            or not question_current(found, question)
            or reply['id'] != payload['comment'] or body_hash(reply['body']) != payload['hash']):
        return None
    scope = reply_scope(reply['body'], question, location=location)
    if not scope or scope['action'] == 'retain' or payload['intent'] != {'action': scope['action']}:
        return None
    if scope['action'] == 'maps-directions' and (location.get('directions_address') or {}).get('policy_verified'):
        return None
    if not changes_field(scope, location):
        return None
    if relies_on_postal_proposal(reply['body'], question, location, scope) and not supported_proposal(
            question, checked_address(found, evidence if evidence is not None else Evidence())):
        return None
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
    reply = authenticated_reply(workflow, found)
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


def recover(workflow, number, *, today):
    """Recover only the exact previously staged effect for the current original."""
    found = context(workflow, number)
    if not found:
        return None
    issue, state, comments, row, location, entry = found
    reply = authenticated_reply(workflow, found)
    if not reply:
        return None
    key = receipt_key(issue, reply)
    staged = receipts(comments).get(('staged', key))
    question = state['question']
    field = question['field']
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
        approval = next((item for item in entry.get(registry_field, []) if item['review_url'] == reply['html_url']), None)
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
    confirmed = authenticated_reply(workflow, latest) if latest else None
    if not confirmed or receipt_key(latest[0], confirmed) != key or latest[1] != state:
        return 'superseded'
    workflow.assert_main()
    workflow.record(number, 'public', key, f'The scoped Maps change was read back from the public release at `{workflow.head}`.',
                    workflow.head)
    return dispose(workflow, latest, fields, evidence=approval, decision={'owner': key, 'field': field, 'action': 'published',
                                                                        'url': reply['html_url']})


def retain_field(workflow, found, reply, field, *, close_case=True):
    state = found[1]
    decision = {'owner': receipt_key(found[0], reply), 'field': field, 'action': 'retained', 'url': reply['html_url']}
    fields = dict(state['fields'], **{field: 'owner_retained'})
    if field == 'maps_link' and fields['maps_name'] not in SETTLED:
        fields['maps_name'] = 'owner_retained'
    return dispose(workflow, found, fields, decision=decision, close_case=close_case)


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


def handle_reply(workflow, found, reply, evidence, publish, today):
    issue, state, _, row, location, _ = found
    number, question = issue['number'], state['question']
    key = receipt_key(issue, reply)
    if not question_current(found, question):
        update(workflow, found, status='publisher_review', question=None)
        return 'superseded'
    scope = reply_scope(reply['body'], question, location=location)
    if not scope:
        label = {'postal_directions': 'directions street and postcode', 'maps_link': 'Maps visitor link',
                 'maps_point': 'saved pin'}[question['field']]
        workflow.record(number, 'ack', key, f'Which change do you want for the {label}? '
                        'Please approve the recommendation above, keep the current setting, '
                        'or give one correction for that field.', question['id'])
        return 'unrecognised-reply'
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
    previous = state.get('evidence_failure') or {}
    payload = dict(v=1, issue=number, head=workflow.head, evidence=question['id'], comment=reply['id'],
                   hash=body_hash(reply['body']), intent={'action': scope['action']})
    if not authorize(workflow, payload, evidence):
        if relies_on_postal_proposal(reply['body'], question, location, scope):
            address = checked_address(found, evidence)
            if not supported_proposal(question, address):
                return replace_postal_question(workflow, found, address)
        return 'superseded'
    if previous.get('owner') == key and (previous['attempts'] >= 3 or today.isoformat() < previous['retry_on']):
        return 'awaiting-new-evidence' if previous['attempts'] >= 3 else 'evidence-retry-due'
    from venue_owner_candidate import stage

    tag = ('maps-audit', row['venue_id'], None)
    try:
        with tempfile.TemporaryDirectory(prefix='bass-maps-owner-') as temporary:
            target = Path(temporary)
            effect = stage(workflow.root, target, tag, None, row, scope, evidence, reply, workflow.api.owner, today)
            return publish(target, key, number, payload, tag, None, row, scope, reply, evidence, effect)
    except EvidenceHold as error:
        current = context(workflow, number)
        latest = authenticated_reply(workflow, current) if current else None
        if not latest or receipt_key(current[0], latest) != key:
            return 'superseded'
        attempts = (previous['attempts'] if previous.get('owner') == key else 0) + 1
        update(workflow, current, evidence_failure={'owner': key, 'attempts': attempts,
            'retry_on': (today + timedelta(days=1)).isoformat(), 'reason': str(error)})
        return 'awaiting-new-evidence' if attempts >= 3 else 'evidence-retry-due'


def review(workflow, number, evidence, publish, today, *, event=None, allow_mail=False, notice_only=False):
    if number == directions.ISSUE and not notice_only:
        found = directions_context(workflow)
        if found and (found[5].get('reviewed_postal_address') or {}).get('policy') == directions.RULE:
            result = recover_directions(workflow, found)
            if result != 'directions-already-verified':
                return result
    found = context(workflow, number)
    if not found:
        return 'ignored'
    issue, state, _, row, location, entry = found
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
    if notice_only and (reply or state['status'] in ('complete', 'retained_readback')):
        return 'existing-disposition-or-reply-held'
    if state['status'] == 'complete':
        if any(value not in SETTLED for value in state['fields'].values()):
            update(workflow, found, status='publisher_review')
            return 'publisher_review'
        return close(workflow, number, state)
    if state['status'] == 'retained_readback':
        return retained_readback(workflow, found, today)
    legacy_uninterpreted = (reply and state['question'].get('proposal') is None
                            and not reply_scope(reply['body'], state['question'], location=location))
    if reply and not legacy_uninterpreted:
        return recover(workflow, number, today=today) or handle_reply(workflow, found, reply, evidence, publish, today)
    if state.get('question'):
        question = state['question']
        if not question_current(found, question):
            update(workflow, found, status='publisher_review', question=None)
            return 'superseded'
        if question.get('proposal') is not None:
            if question['field'] == 'postal_directions':
                address = (checked_address(found, evidence)
                           if state['fields']['postal_directions'] != 'readback_needs_confirmation' else None)
                replacement = make_question(found, 'postal_directions', address=address)
                if question['proposal'] != replacement['proposal']:
                    if not workflow.public():
                        return 'awaiting-readback'
                    return replace_postal_question(workflow, found, address)
            if allow_mail:
                result = mail(workflow, number, question)
                if notice_only:
                    return f'notice-{result}'
            return 'awaiting-original-owner-reply'
    if not workflow.public():
        return 'awaiting-readback'
    fields = dict(state['fields'])
    question = None
    # These earlier categories described the browser audit, not visitor proof.
    for field in ('maps_name', 'maps_link', 'maps_point'):
        if fields[field] in ('reviewed_comparison', 'verified_saved_link', 'verified_within_audit_tolerance'):
            fields[field] = 'needs_exact_readback'
    address = checked_address(found, evidence)
    if (location.get('directions_address') or {}).get('policy_verified'):
        # The original Waveney policy effect is already recorded in the release.
        fields['postal_directions'] = 'reviewed_directions' if fields['postal_directions'] not in SETTLED else fields['postal_directions']
    if fields['postal_directions'] not in SETTLED:
        current = location.get('directions_address') or {}
        if address and current.get('postcode') == address['postcode'] and words(current.get('street') or '') == words(address['street']):
            try:
                workflow.directions_visitor(row, location, current, LIVE_URL + '/')
            except MapsHold:
                pass
            else:
                fields['postal_directions'] = 'directions_readback'
        if fields['postal_directions'] not in SETTLED:
            question = make_question(found, 'postal_directions', address=address
                                     if fields['postal_directions'] != 'readback_needs_confirmation' else None)
    approval = None
    if fields['postal_directions'] in SETTLED:
        checked = {}
        if fields['maps_link'] not in SETTLED or fields['maps_name'] not in SETTLED:
            if address:
                try:
                    checked, approval = inspect_maps(workflow, found, evidence, address)
                except EvidenceHold:
                    pass
            if approval:
                fields.update(maps_name='exact_visitor_readback', maps_link='exact_visitor_readback')
                mark_point_disagreement(fields, location, approval)
            else:
                question = make_question(found, 'maps_link', address=address, checked=checked)
        if fields['maps_link'] in SETTLED and fields['maps_name'] in SETTLED and fields['maps_point'] not in SETTLED:
            observed = approval or state.get('exact_visitor')
            if observed and observed['google_point'] == {axis: location[axis] for axis in ('lat', 'lng')}:
                fields['maps_point'] = 'exact_visitor_readback'
            else:
                question = make_question(found, 'maps_point')
    if notice_only and question is None:
        return 'no-owner-decision-needed'
    if all(value in SETTLED for value in fields.values()):
        return dispose(workflow, found, fields, evidence=approval)
    if question is None:
        return dispose(workflow, found, fields, evidence=approval)
    changes = dict(status='owner_question', fields=fields, question=question, due=None)
    if approval:
        changes['exact_visitor'] = approval
    update(workflow, found, **changes)
    if allow_mail:
        result = mail(workflow, number, question)
        if notice_only:
            return f'notice-{result}'
    return 'awaiting-original-owner-reply'
