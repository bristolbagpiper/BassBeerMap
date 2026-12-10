"""Maps cases in the existing authenticated owner publisher."""

from datetime import datetime, timedelta
from pathlib import Path
import re
import tempfile

from bass_maps_case_evidence import literal
from bass_maps_case_intake import RECORD, case_identity, issue_comment, issue_number
from bass_maps_cases import feature, signatures
from bass_maps_followthrough import (JOURNAL, SETTLED, accepted_cid, field_decisions, initial_state, journal_comment,
                                   read_journal)
from directory_release import distance_metres, venue_key
import directions_policy as directions
from request_pages_release import LIVE_URL
from venue_owner_evidence import EvidenceHold, pc_in
from venue_owner_intent import (GOOGLE_CID, body_hash, bot, digest, google_cid, latest_owner, original,
                               receipt_key, receipts, words)
from venue_owner_maps import MapsHold


ELIGIBLE = {'exhausted', 'postal_evidence_held', 'owner_reply_preserved', 'publisher_review', 'owner_question',
            'retained_readback'}
MAX_CASES = 12
ADDRESS = r"[\w ,.\x26’'\-]{5,260}"


def candidates(api):
    issues, threads = {}, {}
    for issue in api.pages(query='state=open&'):
        if (number := issue_number(issue)) and bot(issue.get('user')):
            issues[number] = issue
    for comment in api.pages('/comments'):
        if bot(comment.get('user')) and RECORD.search(comment.get('body') or ''):
            number = issue_comment(comment)
            if number in issues:
                threads.setdefault(number, []).append(comment)
    found, conflicted = {}, set()
    for number, comments in threads.items():
        issue = issues[number]
        keys, valid, anchored, _ = case_identity(issue, comments)
        if not valid or not anchored:
            conflicted.update(venue for venue, kind in keys if kind == 'named-listing')
        if valid and anchored and len(keys) == 1 and (key := next(iter(keys)))[1] == 'named-listing':
            found.setdefault(key[0], []).append(number)
    return {numbers[0]: venue for venue, numbers in found.items() if len(numbers) == 1 and venue not in conflicted}


def context(workflow, number):
    venue = candidates(workflow.api).get(number)
    if venue not in workflow.bundle['locations']:
        return None
    issue = workflow.api.request('GET', f'/{number}')
    comments = list(workflow.api.pages(f'/{number}/comments'))
    if (issue_number(issue) != number or issue['state'] != 'open' or not bot(issue.get('user'))
            or any(issue_comment(comment) != number for comment in comments)):
        return None
    keys, valid, anchored, _ = case_identity(issue, comments)
    if not valid or not anchored or keys != {(venue, 'named-listing')}:
        return None
    state = read_journal(issue, comments, venue)
    if not state or state['status'] not in ELIGIBLE | {'complete'}:
        return None
    entry = workflow.registry['venues'][venue]
    row = dict(entry['listing'], venue_id=venue)
    location = workflow.bundle['locations'][venue]
    if signatures(row, location)['binding_signature'] != state['binding'] and not state.get('question'):
        return None
    return issue, state, comments, row, location, entry


def question_scope(state, location, field):
    return digest([state['generation'], field, {key: location.get(key) for key in
                                               ('directions_address', 'google_listing', 'lat', 'lng', 'precision')}])


def authenticated_reply(workflow, found):
    issue, state, comments, *_ = found
    question = state.get('question')
    if not question:
        return None
    introduced = [(comment['created_at'], comment['id']) for comment in comments
                  if bot(comment.get('user')) and JOURNAL.search(comment.get('body') or '')
                  and f'<!-- bass-maps-owner-question:{question["id"]} -->' in comment['body']]
    if not introduced:
        return None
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


def reply_scope(body, question):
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


def changes_field(scope, location):
    if scope['action'] == 'maps-link':
        return scope['cid'] != accepted_cid(location)
    if scope['action'] == 'maps-directions':
        current = location.get('directions_address') or {}
        return (pc_in(scope['address']) != current.get('postcode')
                or words(scope['address'].split(',')[0]) != words(current.get('street') or ''))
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


def make_question(found, field, *, address=None, cids=()):
    issue, state, _, _, location, _ = found
    cids = sorted(set(cids), key=int)
    if field == 'postal_directions':
        shown = location.get('directions_address')
        keep = 'Keep the published directions' if shown else 'Leave the directions address blank'
        if address:
            text = (f"Food Standards Agency registration identifies **{literal(address['address'])}**. "
                    'Use that address for directions while retaining the directory source postcode.')
            example = address['address'] if re.fullmatch(ADDRESS, address['address']) else '<full address>'
            alternative = f'`Use directions address: {example}`'
        else:
            text = 'Keep the current directions setting until a current food-registration address can be verified.'
            alternative = '`Use directions address: <full address>` followed by `FSA establishment <number>`'
    elif field == 'maps_link':
        keep = 'Keep the published Maps link' if location.get('google_listing') else 'Leave the Maps link unpublished'
        text = ('Retain the current Maps link setting until an exact named premises and visitor destination can be confirmed.'
                if len(cids) != 1 else
                f'Use Maps CID {cids[0]} if it is the intended visitor destination. The saved BassBeerMap pin will stay in place.')
        alternative = (' or '.join(f'`Use Maps CID {cid}`' for cid in cids)
                       or '`Use Maps CID <number>` followed by `FSA establishment <number>`')
    else:
        keep = 'Keep the published pin'
        text = 'Keep the published pin unless you intend to replace it with the exact named marker.'
        alternative = f'`Replace the saved pin with the exact marker for Maps CID {cids[0]}`' if cids else ''
    scope = question_scope(state, location, field)
    identifier = digest([issue['id'], field, scope, cids, address])
    reply = f'Reply on this issue with `{keep}`' + (f' or {alternative}.' if alternative else '.')
    return dict(id=identifier, scope=scope, field=field, cids=cids, retain=keep,
                text=f'**{text}**\n\n{reply}')


def mail(workflow, number, question):
    found = context(workflow, number)
    if (not found or found[1].get('question') != question
            or authenticated_reply(workflow, found) is not None
            or question_scope(found[1], found[4], question['field']) != question['scope']):
        return
    # A single question per field and exact recommendation. Recovery retries
    # only a confirmed pre-send failure, never an ambiguous reservation.
    key = digest([found[0]['id'], question['field']])
    stages = receipts(found[2])
    for ordinal in range(3):
        delivery = digest([key, ordinal])
        outcome = stages.get(('mail', delivery))
        if outcome in ('accepted', 'uncertain') or ('reserved', delivery) in stages and not outcome:
            return
        if not outcome:
            break
    else:
        return
    workflow.record(number, 'reserved', delivery, 'One owner question email reserved.')
    current = context(workflow, number)
    if (not current or current[1].get('question') != question or authenticated_reply(workflow, current) is not None
            or question_scope(current[1], current[4], question['field']) != question['scope']):
        return
    workflow.assert_main()
    try:
        message = question['text'].replace('**', '').replace(chr(96), '')
        result = workflow.send({'subject': f'BassBeerMap case #{number} needs a decision',
                                'body': f'{message}\n\n{workflow.api.url(number)}\n',
                                'messageId': f'<bass-maps-owner-{key}@bassbeermap.com>'})
    except (OSError, ValueError):
        result = 'uncertain'
    if result not in ('accepted', 'failed_pre_send'):
        result = 'uncertain'
    workflow.record(number, 'mail', delivery, f'Owner question delivery {result.replace("_", " ")}.', result)


def visitor_approval(place, address):
    return dict(google_link={'maps_url': place.link}, google_title=place.title, google_address=place.address,
                google_postcode=address['postcode'], google_place_id=place.place_id, google_point=place.point)


def mark_point_disagreement(fields, location, approval):
    if (fields['maps_point'] not in ('owner_retained', 'retained_reviewed_point')
            and distance_metres(location, approval['google_point']) > 50):
        fields['maps_point'] = 'check_marker_disagreement'


def inspect_maps(workflow, found, evidence, address):
    _, state, _, row, location, entry = found
    saved = accepted_cid(location)
    link = location.get('google_listing') or {}
    ids = {item[1] for item in state['material'] if len(item) > 1 and google_cid(item[1])}
    ids.update(cid for _, url in (state.get('result') or {}).get('observations', []) if (cid := feature(url)))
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


def dispose(workflow, found, fields, *, evidence=None, decision=None):
    _, state, _, row, location, entry = found
    binding = signatures(row, location)['binding_signature']
    _, basis, _, postcodes = field_decisions([row['venue_id'], binding, None, 0, []], row, location, entry)
    updates = {'fields': fields, 'status': 'complete' if all(value in SETTLED for value in fields.values())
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


def authorize(workflow, payload):
    workflow.assert_main()
    found = context(workflow, payload['issue'])
    if not found or payload['head'] != workflow.head:
        return None
    issue, state, _, row, location, _ = found
    question = state.get('question')
    reply = authenticated_reply(workflow, found)
    if (not question or not reply or payload['evidence'] != question['id']
            or question_scope(state, location, question['field']) != question['scope']
            or reply['id'] != payload['comment'] or body_hash(reply['body']) != payload['hash']):
        return None
    scope = reply_scope(reply['body'], question)
    if not scope or scope['action'] == 'retain' or payload['intent'] != {'action': scope['action']}:
        return None
    if not changes_field(scope, location):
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


def directions_authority(found):
    if not found:
        return None
    issue, state, comments, row, location, entry = found
    building = directions.building_confirmation(row, entry, location)
    if not building or location.get('directions_address') or entry.get('reviewed_postal_address'):
        return None
    if state and (state['fields']['postal_directions'] in SETTLED or state.get('retained_readback')
                  or (state.get('question') or {}).get('field') not in (None, 'postal_directions')):
        return None
    owner = latest_owner(issue, comments)
    question = (state or {}).get('question')
    if owner and question and any(bot(comment.get('user')) and JOURNAL.search(comment.get('body') or '')
            and f'<!-- bass-maps-owner-question:{question["id"]} -->' in comment['body']
            and (owner['created_at'], owner['id']) > (comment['created_at'], comment['id']) for comment in comments):
        return None
    current = accepted_cid(location)
    state = state or {}
    candidates = {item[1] for item in state.get('material', []) if len(item) > 1 and google_cid(item[1])}
    candidates.update(cid for _, url in (state.get('result') or {}).get('observations', []) if (cid := feature(url)))
    candidates.discard(current)
    cids = ([current] if current else []) + sorted(candidates, key=int)
    if len(cids) > 3:
        raise EvidenceHold('too-many-distinct-google-panels-for-directions')
    owner_binding = [owner['id'], owner['updated_at'], body_hash(owner['body'])] if owner else None
    binding = digest([directions.RULE, issue['id'], body_hash(issue['body']), state, owner_binding, row, location, building])
    return binding, {'action': 'automatic-directions', 'cids': cids}


def authorize_directions(workflow, payload):
    workflow.assert_main()
    if (payload['head'] != workflow.head or payload['issue'] != directions.ISSUE
            or payload['policy'] != directions.RULE):
        return None
    found = directions_context(workflow)
    authority = directions_authority(found)
    if authority and authority[0] == payload['evidence']:
        return found, found[3], authority[1]
    return None


def directions_key():
    return digest([directions.RULE, directions.ISSUE_ID, directions.VENUE])


def recover_directions(workflow, found, day):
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
        published = datetime.fromisoformat(workflow.binding_time(candidate)).date()
        if not (workflow.pages_retry and 0 <= (day - published).days <= 3 and workflow.pages_retry(workflow.head)):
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


def review_directions(workflow, evidence, publish, day):
    found = directions_context(workflow)
    if not found:
        return 'original-named-listing-case-not-bound'
    _, _, _, row, _, entry = found
    if (entry.get('reviewed_postal_address') or {}).get('policy') == directions.RULE:
        return recover_directions(workflow, found, day)
    if not workflow.public():
        return 'awaiting-exact-release-assets'
    from venue_owner_candidate import stage

    try:
        if not (authority := directions_authority(found)):
            return 'automatic-directions-scope-held'
        binding, scope = authority
        payload = {'issue': directions.ISSUE, 'head': workflow.head, 'policy': directions.RULE, 'evidence': binding}
        if not authorize_directions(workflow, payload):
            return 'directions-superseded'
        tag = ('maps-audit', row['venue_id'], None)
        with tempfile.TemporaryDirectory(prefix='bass-directions-') as temporary:
            target = Path(temporary)
            effect = stage(workflow.root, target, tag, None, row, scope, evidence, None, None, day)
            return publish(target, directions_key(), directions.ISSUE, payload, tag, None, row, scope, None, evidence, effect)
    except EvidenceHold as error:
        return f'directions-evidence-held: {error}'


def pending_readback(workflow, found, key, field, today, reason, *, allow_disposition=False):
    state = found[1]
    previous = state.get('readback_failure') or {}
    attempts = (previous['attempts'] if previous.get('owner') == key else 0) + 1
    failure = {'owner': key, 'field': field, 'attempts': attempts, 'reason': reason,
               'retry_on': (today + timedelta(days=1)).isoformat()}
    reply = authenticated_reply(workflow, found)
    if not reply or receipt_key(found[0], reply) != key:
        return 'superseded'
    failure['publication_reply_url'] = reply['html_url']
    changes = {'readback_failure': failure}
    if allow_disposition:
        fields = dict(state['fields'], **{field: 'readback_needs_confirmation'})
        if field == 'maps_link':
            fields['maps_name'] = 'readback_needs_confirmation'
        changes.update(fields=fields)
        if attempts >= 3:
            changes.update(status='publisher_review', question=None, exact_visitor=None)
    update(workflow, found, **changes)
    return 'publisher-review-after-readback' if allow_disposition and attempts >= 3 else 'awaiting-readback'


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
            return pending_readback(workflow, found, key, field, today, 'rendered-directions', allow_disposition=True)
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
            return pending_readback(workflow, found, key, field, today, 'rendered-maps', allow_disposition=True)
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


def handle_reply(workflow, found, reply, evidence, publish, today):
    issue, state, _, row, location, _ = found
    number, question = issue['number'], state['question']
    key = receipt_key(issue, reply)
    if question_scope(state, location, question['field']) != question['scope']:
        update(workflow, found, status='publisher_review', question=None)
        return 'superseded'
    scope = reply_scope(reply['body'], question)
    if not scope or not changes_field(scope, location):
        workflow.record(number, 'ack', key, 'The original reply did not authorize a supported action for this field. '
                        'The question and reply choices above remain open.', question['id'])
        return 'unrecognised-reply'
    if not workflow.public():
        return 'awaiting-readback'
    if scope['action'] == 'retain':
        current = context(workflow, number)
        original_reply = authenticated_reply(workflow, current) if current else None
        if not original_reply or receipt_key(current[0], original_reply) != key or current[1] != state:
            return 'superseded'
        decision = {'owner': key, 'field': scope['field'], 'action': 'retained', 'url': reply['html_url']}
        failed_readback = state.get('readback_failure') or {}
        if failed_readback.get('field') == scope['field'] and failed_readback.get('publication_reply_url'):
            binding = signatures(row, location)['binding_signature']
            update(workflow, current, question=None, status='retained_readback', binding=binding,
                   last_owner_disposition=decision, retained_readback={
                       'field': scope['field'], 'scope': question['scope'],
                       'publication_reply_url': failed_readback['publication_reply_url'],
                       'retry_on': (today + timedelta(days=1)).isoformat()})
            return 'retained-awaiting-readback'
        fields = dict(state['fields'], **{scope['field']: 'owner_retained'})
        if scope['field'] == 'maps_link' and fields['maps_name'] not in SETTLED:
            fields['maps_name'] = 'owner_retained'
        return dispose(workflow, current, fields, decision=decision)
    previous = state.get('evidence_failure') or {}
    if previous.get('owner') == key and (previous['attempts'] >= 3 or today.isoformat() < previous['retry_on']):
        return 'awaiting-new-evidence' if previous['attempts'] >= 3 else 'evidence-retry-due'
    payload = dict(v=1, issue=number, head=workflow.head, evidence=question['id'], comment=reply['id'],
                   hash=body_hash(reply['body']), intent={'action': scope['action']})
    if not authorize(workflow, payload):
        return 'superseded'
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


def review(workflow, number, evidence, publish, today, *, event=None, allow_mail=False):
    if number == directions.ISSUE:
        found = directions_context(workflow)
        if found and (found[5].get('reviewed_postal_address') or {}).get('policy') == directions.RULE:
            result = recover_directions(workflow, found, today)
            if result != 'directions-already-verified':
                return result
    found = context(workflow, number)
    if not found:
        return 'ignored'
    issue, state, _, row, location, entry = found
    reply = authenticated_reply(workflow, found)
    if event and (not reply or event['issue'].get('id') != issue['id']
                  or any(event['comment'].get(key) != reply.get(key) for key in ('id', 'body', 'created_at', 'updated_at'))):
        return 'ignored'
    if reply is False:
        return 'edited-reply-held'
    if state['status'] == 'complete':
        if any(value not in SETTLED for value in state['fields'].values()):
            update(workflow, found, status='publisher_review')
            return 'publisher_review'
        return close(workflow, number, state)
    if state['status'] == 'retained_readback':
        return retained_readback(workflow, found, today)
    if reply:
        return recover(workflow, number, today=today) or handle_reply(workflow, found, reply, evidence, publish, today)
    if state.get('question'):
        question = state['question']
        if question_scope(state, location, question['field']) != question['scope']:
            update(workflow, found, status='publisher_review', question=None)
            return 'superseded'
        if allow_mail:
            mail(workflow, number, question)
        return 'awaiting-original-owner-reply'
    if not workflow.public():
        return 'awaiting-readback'
    fields = dict(state['fields'])
    question = None
    # These earlier categories described the browser audit, not visitor proof.
    for field in ('maps_name', 'maps_link', 'maps_point'):
        if fields[field] in ('reviewed_comparison', 'verified_saved_link', 'verified_within_audit_tolerance'):
            fields[field] = 'needs_exact_readback'
    try:
        address = evidence.maps_address(row, entry)
    except EvidenceHold:
        address = None
    if fields['postal_directions'] not in SETTLED:
        current = location.get('directions_address') or {}
        if address and current.get('postcode') == address['postcode'] and words(current.get('street') or '') == words(address['street']):
            if fields['postal_directions'] == 'readback_needs_confirmation':
                try:
                    workflow.directions_visitor(row, location, current, LIVE_URL + '/')
                except MapsHold:
                    pass
                else:
                    fields['postal_directions'] = 'directions_readback'
            else:
                fields['postal_directions'] = 'directions_readback'
        if fields['postal_directions'] not in SETTLED:
            question = make_question(found, 'postal_directions',
                                     address=address if fields['postal_directions'] != 'readback_needs_confirmation' else None)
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
                question = make_question(found, 'maps_link',
                                         cids=(cid for cid in checked if cid != accepted_cid(location)))
        if fields['maps_link'] in SETTLED and fields['maps_name'] in SETTLED and fields['maps_point'] not in SETTLED:
            observed = approval or state.get('exact_visitor')
            if observed and observed['google_point'] == {axis: location[axis] for axis in ('lat', 'lng')}:
                fields['maps_point'] = 'exact_visitor_readback'
            else:
                cid = accepted_cid(location)
                eligible = [cid] if observed and cid and observed['google_link'] == location.get('google_listing') else []
                question = make_question(found, 'maps_point', cids=eligible)
    if all(value in SETTLED for value in fields.values()):
        return dispose(workflow, found, fields, evidence=approval)
    if question is None:
        return dispose(workflow, found, fields, evidence=approval)
    changes = dict(status='owner_question', fields=fields, question=question, due=None)
    if approval:
        changes['exact_visitor'] = approval
    update(workflow, found, **changes)
    if allow_mail:
        mail(workflow, number, question)
    return 'awaiting-original-owner-reply'
