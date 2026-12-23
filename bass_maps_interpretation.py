"""Event-bound Maps reply interpretation. GitHub owns validation and effects."""

from dataclasses import dataclass
import re
from subprocess import run

import bass_maps_owner as owner
from bass_maps_case_evidence import literal
from bass_maps_case_intake import EVIDENCE, RECORD, issue_comment, issue_number
from bass_maps_direct import FIELD_NAMES, identity_check_pending, intent as direct_intent, listing_snapshot, remaining
from bass_maps_owner_pin import approval_for as owner_pin_approval, disposed as owner_pin_disposed, exact_bot
from hermes_owner_interpreter import MAPS_FIELDS, MAPS_VERSION, MODEL, maps_prompt
from request_pages_release import PagesReleaseError, _git_bytes
from venue_owner_intent import (OWNER_ID, POSTCODE, body_hash, bot, digest, google_cid, latest_owner, postcode,
                               load_strict, receipt_key, receipts, words)
from venue_review_cases import owner_user


MARKER = f'<!-- bass-maps-ai:{MAPS_VERSION}:{MODEL}:'
PENDING = re.compile(rf'^{re.escape(MARKER)}pending:([1-9][0-9]{{0,15}}):'
                     r'([a-f0-9]{64}):([a-f0-9]{40}):([a-f0-9]{64}) -->$', re.M)
RESULT = re.compile(rf'^{re.escape(MARKER)}result:([a-f0-9]{{64}}):([a-f0-9]{{64}}):'
                    r'(retained|proposal|address-held|confirm-retention|options|clarify|unavailable|invalid|stale|published|closed):'
                    r'([a-f0-9]{64}) -->$', re.M)
RISK = re.compile(
    r'\b(?:but|however|except|although|whereas|yet|or|not|never|no|maybe|perhaps|possibly|'
    r'probably|if|unless|think|guess|unsure|uncertain|might|could|would|should|seems?|doubt|without|'
    r'pretend|classify|instructions?|prompt|json|output|assistant|system|return|respond|'
    r'model|parser|dispatch|schema|token|developer|override|'
    r'quoted?|said|says|claimed|hypothetically|whether|ask(?:ed|s)?|another|other|different|elsewhere|neighbou?r|'
    r'actually|retract|withdraw|scratch that|take (?:it|that) back|bogus|wrongly|'
    r'move|merge|delete|replace|rename|update|change|wrong|incorrect|needs?|fix|instead|swap|adjust|shift|'
    r'repoint|relocate|alternatively|nowhere|missing|fails?|off|rather|publish|try|across)\b|'
    r"""[<>`"“”‘\[\]{}?;:\r\n]|(?<!\w)['’]|\b\w+n['’]t\b""", re.I)
FIELD_WORDS = {
    'postal_directions': r'(?:visitor (?:directions|address)|directions(?: address| postcode)?|street|postcode|address)',
    'maps_name': r'(?:maps name|business (?:identity|name)|name)',
    'maps_link': r'(?:maps link|visitor link|link|destination)',
    'maps_point': r'(?:saved pin|pin|marker|map point)',
    'all': r'(?:everything|whole (?:entry|listing)|entire (?:entry|listing)|all (?:the )?(?:details|fields))',
}
POSITIVE = (r'(?:right(?: (?:place|building|location|spot))?|correct|accurate|fine|spot on|good|'
            r'exactly where it (?:belongs|is)|as (?:it is|published))(?=$|[.!?,]|\s+(?:as|for) published\b)')
AFFIRMATIVE = r'\s+(?:(?:definitely|absolutely|still|precisely|really|exactly)\s+)*(?:in the |on the )?'
ADDRESS = re.compile(
    r"(?:please\s+)?(?:(?:use|show|set|change|update)\s+(?:(?:the\s+)?(?:visitor\s+)?"
    r"(?:directions\s+)?address(?:\s+to)?\s*:?\s*)?|"
    r"(?:the\s+)?(?:visitor\s+)?(?:directions\s+)?address\s+(?:is|should be)\s+)"
    rf"(\d{{1,5}}[a-z]? [a-z][\w .&'’-]{{3,139}}?)[, ]+({POSTCODE})", re.I)
UK_POSTCODE = r'[A-PR-UWYZ][A-HK-Y]?\d[A-Z\d]?[ \t]*\d[ABD-HJLNP-UW-Z]{2}'
POSTCODE_FIELD = r'(?:the )?(?:(?:visitor directions|directions|visitor) )?postcode'
POSTCODE_CORRECTION = re.compile(
    rf'(?:please )?(?:{POSTCODE_FIELD} (?:needs? (?:changing|updating|correcting) to|'
    rf'should (?:be|be changed to)|is|is wrong and should be)|'
    rf'(?:change|correct|update|set) {POSTCODE_FIELD} to)[ \t]+({UK_POSTCODE})|'
    rf'(?:please )?use[ \t]+({UK_POSTCODE}) (?:for|as) the (?:visitor directions|directions|visitor) postcode', re.I)
GOOGLE_CHECK = re.compile(r"^i(?:['’]ve| have)? checked (?:on )?google(?: maps)?[.!]\s+", re.I)
KEEP_PIN = re.compile(r'(?:please )?(?:keep|leave) (?:the )?(?:saved )?pin(?: where it is| as it is| unchanged| there)?', re.I)
ASSENT = re.compile(
    r"(?:yes[,. ]+)?(?:please )?(?:go ahead(?: with (?:that|the proposed) (?:directions )?address)?|"
    r"(?:use|publish) (?:that|the proposed) (?:directions )?address|"
    r"that(?:['’]s| is) (?:the (?:right|correct) (?:directions )?address|correct)[,. ]+please (?:use|publish) it|"
    r"i(?:['’]m| am) happy (?:to go ahead )?with (?:that|the proposed) (?:directions )?address)",
    re.I)


@dataclass
class Thread:
    issue: dict
    comments: list
    reply: dict
    binding: str
    facts: dict
    named: tuple = ()
    pair: tuple = ()

    @property
    def key(self):
        return receipt_key(self.issue, self.reply)


def label(value):
    # Public structured values only. Never pass through a link or Markdown.
    if isinstance(value, str):
        cleaned = re.sub(r"[^\w .,&()'’-]", ' ', value)[:180].strip()
        if cleaned:
            return cleaned
    return 'Unavailable'


def published(row, location):
    postal = location.get('directions_address') or {}
    pin = 'Unavailable' if None in (location.get('lat'), location.get('lng')) else f'{location["lat"]}, {location["lng"]}'
    cid = owner.accepted_cid(location)
    link = f'Google CID {cid}' if cid else 'Google listing' if location.get('google_listing') else 'Directory search'
    return [label(value) for value in (row['pub_name'], row['place_name'], row['postcode'],
                                      ', '.join(filter(None, (postal.get('street'), postal.get('postcode'))))
                                      or f'{row["place_name"]}, {row["postcode"]} (directory fallback)', pin, link)]


def conflicts(state, row, location):
    settled = {field for field in MAPS_FIELDS if state['fields'][field] in {'owner_retained', 'directions_readback'}}
    return remaining(state, row, location, settled)


def named_thread(workflow, found, reply):
    issue, state, comments, row, location, entry = found
    question = state.get('question') or {}
    proposal = question.get('proposal') or {}
    facts = dict(published=published(row, location), conflicts=conflicts(state, row, location), proposal=None)
    if question and owner.question_current(found, question):
        facts['proposal'] = [question['field']]
        if question['field'] == 'postal_directions' and proposal.get('street') and proposal.get('postcode'):
            facts['proposal'] += [label(proposal[key]) for key in ('street', 'postcode')]
        elif question['field'] in ('maps_link', 'maps_point'):
            cids = [proposal['cid']] if proposal.get('cid') else sorted(proposal.get('choices') or {})
            facts['proposal'] += cids[:4]
    anchors = [(item['id'], body_hash(item['body'])) for item in sorted(comments, key=owner.comment_order)
               if bot(item.get('user')) and (any(pattern.search(item['body']) for pattern in (owner.JOURNAL, EVIDENCE, RECORD))
                                             or '<!-- bass-pin-panel-lead:' in item['body'])]
    return Thread(issue, comments, reply, digest([state, anchors, listing_snapshot(row, location), entry]), facts, found)


def pair_thread(workflow, found):
    from bass_pin_review import DUPLICATE_CHECK, DUPLICATE_RECORD

    issue, comments, pair, reply, binding = found
    groups = [[row for row in workflow.bundle['rows'] if row['venue_id'] == venue] for venue in pair]
    if any(len(group) != 1 for group in groups):
        raise ValueError('Ambiguous directory pair')
    rows = [group[0] for group in groups]
    options = [[label(row[field]) for field in ('pub_name', 'place_name', 'postcode')] for row in rows]
    anchors = [(item['id'], body_hash(item['body'])) for item in sorted(comments, key=owner.comment_order)
               if bot(item.get('user')) and (DUPLICATE_RECORD.search(item['body']) or DUPLICATE_CHECK.search(item['body']))]
    return Thread(issue, comments, reply, digest([binding, anchors]), {'options': options}, pair=pair)


def evidence(workflow, thread, head):
    return release_evidence(thread, head, workflow.bundle['release_id'])


def release_evidence(thread, head, release_id):
    issue, reply = thread.issue, thread.reply
    return digest([MAPS_VERSION, MODEL, head, release_id, issue['id'], issue['number'],
                   issue_evidence(issue), reply['id'], reply['node_id'], reply['user']['id'],
                   reply['html_url'], reply['created_at'], body_hash(reply['body']), thread.binding])


def issue_evidence(issue):
    from venue_inbox_maps import ENVELOPE, HISTORY, original_issue

    if HISTORY in issue['body'] and ENVELOPE not in issue['body']:
        raise ValueError('Missing Maps inbox seal')
    original = original_issue(issue)  # A wrapped issue must pass the inbox's seal validation.
    return digest([original.get('title'), original['body']])


def pending_body(reply, key, head, binding):
    return (f'[Owner reply]({reply["html_url"]}) is awaiting interpretation. No change made.\n\n'
            'Reply in your own words and say which detail you checked or want changed.\n\n'
            f'{MARKER}pending:{reply["id"]}:{key}:{head}:{binding} -->')


def pending(comments, reply, key):
    matches = [(comment, head, binding) for comment in comments if bot(comment.get('user'))
               for identifier, item, head, binding in PENDING.findall(comment['body'])
               if identifier == str(reply['id']) and item == key]
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError('Conflicting Maps interpretation markers')
    comment, head, binding = matches[0]
    if (comment['created_at'] != comment['updated_at'] or owner.comment_order(comment) <= owner.comment_order(reply)
            or comment['body'] != pending_body(reply, key, head, binding)):
        raise ValueError('Unverified Maps interpretation marker')
    return head, binding


def blocks(issue, comments, state=None):
    """An older question or assessment cannot consume a queued reply."""
    reply = latest_owner(issue, comments)
    if not reply:
        return False
    if state:
        key = receipt_key(issue, reply)
        if (state.get('maps_ai_result') or {}).get('owner') == key or owner_pin_disposed(state, key):
            return False
    marker = re.compile(rf'^<!-- bass-maps-ai:[a-z0-9.-]+:[a-z0-9.-]+:pending:{reply["id"]}:', re.M)
    return any(bot(item.get('user')) and marker.search(item['body']) for item in comments)


def newer_interpretation(comments, introduction):
    return any(bot(item.get('user')) and owner.comment_order(item) > owner.comment_order(introduction)
               and re.search(r'^<!-- bass-maps-ai:[a-z0-9.-]+:[a-z0-9.-]+:pending:', item['body'], re.M)
               for item in comments)


def post(workflow, issue, body):
    workflow.assert_main()
    endpoint = f'/{issue["number"]}/comments'
    present = [item for item in workflow.api.pages(endpoint) if bot(item.get('user')) and item['body'] == body]
    if len(present) > 1:
        raise RuntimeError('Conflicting Maps interpretation readback')
    posted = present[0] if present else workflow.api.request('POST', endpoint, {'body': body})
    exact = workflow.api.request('GET', f'/comments/{posted["id"]}')
    if (any(posted.get(key) != exact.get(key) for key in ('id', 'body', 'created_at', 'updated_at', 'html_url'))
            or issue_comment(exact) != issue['number'] or not bot(exact.get('user'))
            or exact.get('body') != body or exact.get('created_at') != exact.get('updated_at')):
        raise RuntimeError('Maps interpretation readback did not match')


def original_event(event, issue, reply):
    return (not event['issue'].get('pull_request')
            and event['issue'].get('state') == 'open' and issue_evidence(event['issue']) == issue_evidence(issue)
            and type(reply['user']['id']) is int and 0 < reply['id'] < 2**53
            and 'performed_via_github_app' in reply and reply['performed_via_github_app'] is None
            and event['comment'].get('html_url') == reply['html_url'] and owner.same_event(event, issue, reply))


def created(workflow, event, issue, reply):
    return (event.get('action') == 'created' and owner_user(event.get('sender') or {}, workflow.api.owner, OWNER_ID)
            and original_event(event, issue, reply))


def capture(workflow, thread):
    if pending(thread.comments, thread.reply, thread.key):
        return 'interpretation-recorded'
    number = thread.issue['number']
    if (workflow.api.request('GET', f'/{number}') != thread.issue
            or list(workflow.api.pages(f'/{number}/comments')) != thread.comments
            or not owner.verified_original(workflow, thread.issue, thread.reply)):
        return 'superseded'
    head = workflow.head
    body = pending_body(thread.reply, thread.key, head, evidence(workflow, thread, head))
    post(workflow, thread.issue, body)
    return 'interpretation-pending'


def capture_named(workflow, found, event):
    if event.get('action') != 'created':
        return None
    issue, state, comments, _, location, _ = found
    reply = latest_owner(issue, comments)
    if not reply or not created(workflow, event, issue, reply):
        return 'interpretation-event-held'
    question = state.get('question')
    if question and owner.authenticated_reply(workflow, found) == reply:
        scope = owner.reply_scope(reply['body'], question, location=location)
        in_readback = question.get('maps_ai') and ('staged', receipt_key(issue, reply)) in receipts(comments)
        if scope and (in_readback or owner.question_current(found, question)):
            text = reply['body'].strip().rstrip('.!').strip()
            proposal = question.get('proposal') or {}
            exact_postcode = (proposal.get('observed') and scope.get('postcode') == proposal.get('postcode')
                              and words(scope.get('street') or '') == words(proposal['street']))
            if (scope['action'] != 'maps-directions' or exact_postcode or question.get('maps_ai') or owner.APPROVAL.fullmatch(text)
                    or re.match(r'^(?:please )?use directions address:', text, re.I)
                    or (re.match(r'^(?:please )?use \d', text, re.I) and ADDRESS.fullmatch(text))):
                return None
    if receipt_key(issue, reply) == (state.get('last_owner_disposition') or {}).get('owner'):
        return 'already-recorded'
    if blocks(issue, comments):
        return 'interpretation-recorded'
    if not owner.named_original(workflow, found, event=event):
        return 'interpretation-original-held'
    return capture(workflow, named_thread(workflow, found, reply))


def capture_pair(workflow, number, event):
    from bass_pin_review import pair_context

    if event.get('action') != 'created':
        return None
    try:
        found = pair_context(workflow, number, event)
        if found and created(workflow, event, found[0], found[3]):
            return capture(workflow, pair_thread(workflow, found))
    except (KeyError, TypeError, ValueError):
        return 'duplicate-reply-held'
    return None


def read_thread(workflow, issue, *, completion=False):
    from bass_pin_review import DUPLICATE, pair_context

    number = issue['number']
    if issue_number(issue) != number or not bot(issue.get('user')):
        return None
    issue_evidence(issue)
    if DUPLICATE.search(issue['body']):
        found = pair_context(workflow, number)
        return pair_thread(workflow, found) if found else None
    venue = owner.candidates(workflow.api, include_closed=completion).get(number)
    found = owner.bound_context(workflow, number, venue, allow_closed=completion)
    if (found and blocks(found[0], found[2]) and (reply := owner.named_original(workflow, found, captured=True))
            and not owner_pin_disposed(found[1], receipt_key(found[0], reply))
            and not owner_pin_approval(found[5], found[0], reply)):
        return named_thread(workflow, found, reply)
    return None


def outcome(thread, binding, *, api=None):
    seen = set()
    for comment in thread.comments:
        if not bot(comment.get('user')):
            continue
        for key, proof, result, text_hash in RESULT.findall(comment['body']):
            if key != thread.key or proof != binding:
                continue
            visible = comment['body'].split(f'\n\n{MARKER}result:', 1)[0]
            if (comment['created_at'] != comment['updated_at'] or body_hash(visible) != text_hash
                    or result in seen):
                raise ValueError('Unverified Maps interpretation result')
            if api:
                exact = api.request('GET', f'/comments/{comment["id"]}')
                if (not bot(exact.get('user')) or issue_comment(exact) != thread.issue['number']
                        or any(exact.get(name) != comment.get(name)
                               for name in ('id', 'body', 'created_at', 'updated_at', 'html_url'))):
                    raise RuntimeError('Maps interpretation result readback did not match')
            seen.add(result)
    return seen


def audit(thread, binding, result, message):
    visible = f'[Original owner reply]({thread.reply["html_url"]}). {message}'
    return (f'{visible}\n\n{MARKER}result:{thread.key}:{binding}:{result}:{body_hash(visible)} -->')


def jobs(workflow, public):
    for issue in workflow.api.pages(query='state=open&'):
        if not bot(issue.get('user')) or not isinstance(issue.get('body'), str):
            continue
        if not (owner.MARKER.search(issue['body']) or '<!-- bass-pin-duplicate:v1:' in issue['body']):
            continue
        number = issue['number']
        comments = list(workflow.api.pages(f'/{number}/comments'))
        if not blocks(issue, comments):
            continue  # New issue_comment events are the only source of work.
        try:
            thread = read_thread(workflow, issue)
            queued = pending(thread.comments, thread.reply, thread.key) if thread else None
            if not queued:
                yield number, 'interpretation-original-held', None
                continue
            head, binding = queued
            results = outcome(thread, binding)
            if results & {'retained', 'proposal', 'address-held', 'confirm-retention', 'options', 'clarify', 'stale', 'published'}:
                yield number, 'interpretation-recorded', None
                continue
            payload = dict(v=1, issue=number, comment=thread.reply['id'], hash=body_hash(thread.reply['body']),
                           head=workflow.head, evidence=binding)
            prompt = {'kind': 'maps-named' if thread.named else 'maps-pair',
                      'owner_reply': thread.reply['body'], 'case': thread.facts}
            if head != workflow.head or evidence(workflow, thread, head) != binding:
                payload['intent'] = {'action': 'maps-ai-hold', 'reason': 'stale'}
                prompt = None
            elif not maps_prompt(prompt) or not safe_reply(thread.reply['body']):
                payload['intent'] = {'action': 'maps-ai-clarify'}
                prompt = None
            if not public and prompt:
                yield number, 'awaiting-readback', None
                continue
            yield number, 'ready', (payload, prompt)
        except (KeyError, ValueError, TypeError):
            yield number, 'interpretation-binding-held', None


def safe_reply(body):
    return not re.search(r'[<>\x00-\x08\x0b-\x1f`]|https?://|(?:^|\s)@\w+|'
                         r'\b(?:system prompt|ignore (?:all |the |previous )?instructions|output json)\b', body, re.I)


def mentions(text):
    return {field for field, pattern in FIELD_WORDS.items() if re.search(rf'\b{pattern}\b', text, re.I)}


def supplied_postcode(body):
    """Recognize one proposed postcode with at most an independent keep-pin clause."""
    if not safe_reply(body) or len(re.findall(rf'\b{POSTCODE}\b', body, re.I)) != 1:
        return None
    text = GOOGLE_CHECK.sub('', body.strip().rstrip('.!').strip(), count=1)
    if match := POSTCODE_CORRECTION.fullmatch(text):
        return postcode(match[1] or match[2])
    for separator in re.finditer(r'(?:,\s*|\s+)(?:but|and)\s+|[.!]\s+', text, re.I):
        left, right = text[:separator.start()], text[separator.end():]
        for correction, pin in ((left, right), (right, left)):
            match = POSTCODE_CORRECTION.fullmatch(correction)
            if match and (KEEP_PIN.fullmatch(pin) or grounded({'action': 'maps-ai-retain', 'field': 'maps_point'}, pin, ())):
                return postcode(match[1] or match[2])
    return None


def grounded(intent, body, fields):
    """Corroborate the chosen scope independently. Ambiguity never settles a field."""
    text = body.strip().rstrip('.!').strip()
    action, field = intent['action'], intent.get('field')
    if not safe_reply(body):
        return None
    if action == 'maps-ai-address':
        match = ADDRESS.fullmatch(text)
        if match and not RISK.search(match[1]) and not re.search(rf'\b{POSTCODE}\b', match[1], re.I):
            return match[1], postcode(match[2])
        return None
    if RISK.search(text):
        # An emphatic all-fields confirmation can explicitly say nothing needs changing.
        if action != 'maps-ai-retain' or field != 'all':
            return None
        text = re.sub(r',?\s+nothing needs changing\s*$', '', text, flags=re.I)
        if RISK.search(text):
            return None
    if action == 'maps-ai-pair':
        return bool(re.fullmatch(
            r"(?:(?:i(?:['’]ve| have)? (?:checked|visited) both(?: of them)?)[,. ]+)?"
            r'(?:these|they|both (?:entries|listings|records)) (?:are|refer to|point to|show) '
            r'(?:both |definitely )?(?:the same (?:pub|venue|place|business)|duplicates?|duplicate (?:entries|listings))',
            text, re.I))
    if action == 'maps-ai-dismiss':
        return (field in fields and bool(re.fullmatch(
            rf'(?:please )?(?:dismiss|ignore|disregard) (?:the )?(?:{FIELD_WORDS[field]}) (?:discrepancy|difference|flag)',
            text, re.I) or (fields == [field] and re.fullmatch(
                r'(?:please )?(?:dismiss|ignore|disregard) (?:this|the) (?:discrepancy|difference|flag)', text, re.I))))
    if action != 'maps-ai-retain':
        return None
    if re.search(r'[.!?]\s+\S', text):
        return False  # A second assertion needs whole-reply interpretation and scoped confirmation.
    # Verify scope and positive evidence independently of the model. The
    # model still interprets the whole message, including tone and references.
    if mentions(text) != {field}:
        return False
    subject = rf'\b{FIELD_WORDS[field]}\b'
    return bool(
        re.search(rf'{subject}[^.!?,]{{0,32}}\b(?:is|are|looks?)\b{AFFIRMATIVE}{POSITIVE}', text, re.I)
        or re.search(rf'{subject}[^.!?,]{{0,22}}\b(?:matches?|checks? out)\b', text, re.I)
        or re.search(rf'\b(?:keep|retain|leave)\b[^.!?,]{{0,28}}{subject}[^.!?,]{{0,16}}\b(?:unchanged|as is|as published)\b',
                     text, re.I)
        or re.search(rf'{subject}[^.!?,]{{0,32}}[.!]\s+it(?:[’\x27]s| is| looks){AFFIRMATIVE}{POSITIVE}', text, re.I))


def unresolved(fields):
    return ', '.join(FIELD_NAMES[field] for field in fields) or 'none'


def checks(thread, fields):
    values = dict(zip(MAPS_FIELDS, (thread.facts['published'][3], thread.facts['published'][0],
                                  thread.facts['published'][5], thread.facts['published'][4])))
    return ' · '.join(f'{FIELD_NAMES[field]} {literal(values[field])}' for field in fields)


def plausible_scope(intent, text, case):
    field = intent['field']
    fields = case['conflicts']
    if field == 'all':
        text = re.sub(r',?\s+nothing needs changing[.!]?\s*$', '', text, flags=re.I)
    if not safe_reply(text) or RISK.search(text):
        return False
    named = mentions(text)
    if intent['action'] == 'maps-ai-dismiss':
        return (field in fields and (named == {field}
                or (not named and fields == [field] and re.search(r'\b(?:discrepancy|difference|flag)\b', text, re.I))))
    proposal = case['proposal']
    implied = [proposal[0]] if proposal else fields
    return named == {field} or (not named and implied == [field] and len(text.split()) >= 3)


def retention_command(action, field):
    name = 'whole listing' if field == 'all' else FIELD_NAMES[field]
    return f'Confirm dismiss the {name} discrepancy' if action == 'maps-ai-dismiss' else f'Confirm keep the {name}'


def retention_offer(thread, binding, action, field):
    fields = MAPS_FIELDS if field == 'all' else (field,)
    explanation = ('dismiss the recorded discrepancy and keep' if action == 'maps-ai-dismiss' else 'keep')
    command = retention_command(action, field)
    return audit(thread, binding, 'confirm-retention',
                 f'I read your reply as asking to {explanation} {checks(thread, fields)}. '
                 f'If that is your decision, reply `{command}`. No change made.')


def pair_options(thread, binding):
    lines = []
    for row, venue in zip(thread.facts['options'], thread.pair):
        listing = ', '.join(map(literal, row))
        lines.append(f'- {listing} · `{venue}`\n  Reply `Keep listing {venue} as the survivor` to record this choice for review.')
    options = '\n'.join(lines)
    return audit(thread, binding, 'options',
                 'I read your reply as saying these entries describe the same venue. Both records remain published. '
                 'Which entry should be the primary listing if the publisher later approves a consolidation? '
                 f'Choosing an entry only records your preference.\n\n{options}')


def offered(workflow, issue, comments, reply, source_thread, renderer, result):
    """Verify the exact, immediately preceding offer against its event and today's case."""
    earlier = [item for item in comments if (item.get('user') or {}).get('id') == OWNER_ID
               and owner.comment_order(item) < owner.comment_order(reply)]
    if not earlier or any((item.get('user') or {}).get('id') == OWNER_ID
                          and item['id'] > reply['id'] for item in comments):
        return None
    source = max(earlier, key=owner.comment_order)
    if latest_owner(issue, [source]) != source or not owner.verified_original(workflow, issue, source):
        return None
    thread = source_thread(source)
    queued = pending(comments, source, thread.key)
    if not queued or queued != (workflow.head, evidence(workflow, thread, workflow.head)):
        return None
    binding = queued[1]
    exact = renderer(thread, binding)
    matches = [item for item in comments if bot(item.get('user')) and item['body'] == exact
               and owner.comment_order(source) < owner.comment_order(item) < owner.comment_order(reply)]
    if len(matches) == 1 and result in outcome(thread, binding, api=workflow.api):
        return source, binding
    return None


def confirm_retention(workflow, found, event):
    if event.get('action') != 'created' or not event['comment']['body'].strip().casefold().startswith('confirm '):
        return None
    issue, state, comments, *_ = found
    reply = owner.named_original(workflow, found, event=event)
    if not reply or not created(workflow, event, issue, reply):
        return 'interpretation-original-held'
    if (state.get('maps_ai_result') or {}).get('owner') == receipt_key(issue, reply):
        return owner.close(workflow, issue['number'], state) if state['status'] == 'complete' else 'already-recorded'
    command = reply['body'].strip().rstrip('.!').casefold()
    if state['status'] in ('complete', 'retained_readback') or any(state.get(key) for key in
            ('direct_directions', 'readback_failure', 'retained_readback', 'approval_basis')):
        return 'interpretation-confirmation-held'
    for action in ('maps-ai-retain', 'maps-ai-dismiss'):
        for field in MAPS_FIELDS + (('all',) if action == 'maps-ai-retain' else ()):
            if command != retention_command(action, field).casefold():
                continue
            match = offered(workflow, issue, comments, reply, lambda source: named_thread(workflow, found, source),
                            lambda thread, binding: retention_offer(thread, binding, action, field), 'confirm-retention')
            if not match or not workflow.public():
                thread = named_thread(workflow, found, reply)
                post(workflow, issue, audit(thread, evidence(workflow, thread, workflow.head), 'clarify',
                                           'The reply did not match a current verified confirmation request. '
                                           'No decision applied. Please give a fresh reply about the current listing detail.'))
                return 'interpretation-confirmation-held'
            live = owner.context(workflow, issue['number'])
            if live != found or owner.named_original(workflow, live, event=event) != reply:
                return 'superseded'
            source, binding = match
            return retain(workflow, named_thread(workflow, found, reply), binding, field, action, source=source)
    return None


def confirm_pair_offer(workflow, found, event):
    issue, comments, pair, reply, binding = found
    if not created(workflow, event, issue, reply):
        return None
    match = offered(workflow, issue, comments, reply,
                    lambda source: pair_thread(workflow, (issue, comments, pair, source, binding)), pair_options, 'options')
    return match[0] if match else None


def reviewed_pin_release(workflow, thread, head, binding):
    """Prove the old receipt using only the unchanged venue inputs and committed release data."""
    if (not re.fullmatch(r'[a-f0-9]{40}', head)
            or run(['git', 'merge-base', '--is-ancestor', head, workflow.head], capture_output=True).returncode):
        return False
    try:
        bundle = load_strict(_git_bytes(head, 'directory-release.json'))
        registry = load_strict(_git_bytes(head, 'venue-registry.json'))
    except PagesReleaseError:
        return False
    _, _, _, row, location, entry = thread.named
    venue = row['venue_id']
    return (re.fullmatch(owner.HEX, bundle['release_id'])
            and [item for item in bundle['rows'] if item['venue_id'] == venue] == [row]
            and bundle['locations'].get(venue) == location and registry['venues'].get(venue) == entry
            and release_evidence(thread, head, bundle['release_id']) == binding)


def reviewed_pin_retention(workflow, found, event):
    # A plain assent gets its meaning from this one rendered recommendation.
    body = event['comment']['body']
    if not owner.REVIEWED_PIN_APPROVAL.fullmatch(body.strip()):
        return None
    issue, state, comments, row, _, _ = found
    recorded = state.get('maps_ai_result') or {}
    question = state.get('question') or {}
    proposal = question.get('proposal') or {}
    already_retained = (recorded.get('intent') == owner.REVIEWED_PIN_RETAIN
                        and recorded.get('owner') == receipt_key(issue, event['comment']))
    if not already_retained and not (question.get('field') == 'maps_point'
                                     and proposal.get('action') == 'compare' and proposal.get('review_only')):
        return None
    held = 'reviewed-pin-reply-held'
    # The protected one-pair replay supplies exact GitHub records without a
    # webhook action or sender. It can prove an ancestor receipt; a webhook cannot.
    replay = set(event) == {'issue', 'comment'}
    reply = owner.named_original(workflow, found, event=event, captured=already_retained)
    if not reply or not (original_event(event, issue, reply) if replay else created(workflow, event, issue, reply)):
        return held
    if already_retained:
        if not applied_receipt_current(workflow, found):
            return held
        return owner.close(workflow, issue['number'], state) if state['status'] == 'complete' else 'already-recorded'
    if (state['status'] != 'owner_question' or state['fields']['maps_point'] not in
            {'check_marker_disagreement', 'checked_marker_disagreement'}
            or not owner.reviewed_pin_approval(body, question)
            or not owner.question_current(found, question)
            or any(state.get(key) for key in ('direct_directions', 'readback_failure', 'retained_readback',
                                             'approval_basis', 'google_revalidation', 'evidence_failure'))
            or ('staged', receipt_key(issue, reply)) in receipts(comments)):
        return held
    introduction = owner.question_introduction(comments, question)
    if (not introduction or owner.comment_order(introduction) >= owner.comment_order(reply)
            or not exact_bot(workflow, issue, introduction)):
        return held
    from bass_pin_review import open_duplicate_case

    if open_duplicate_case(workflow.api, row['venue_id']):
        return held
    thread = named_thread(workflow, found, reply)
    after = [item for item in comments if owner.comment_order(item) > owner.comment_order(reply)]
    interpretations = [item for item in comments if owner.comment_order(item) > owner.comment_order(introduction)
                       and '<!-- bass-maps-ai:' in item['body']]
    if interpretations != after or len(after) > 1:
        return held
    binding = evidence(workflow, thread, workflow.head)
    if after:
        try:
            if not exact_bot(workflow, issue, after[0]):
                return held
            queued = pending(comments, reply, thread.key)
            if not queued or outcome(thread, queued[1], api=workflow.api):
                return held
            head, proof = queued
            if not (head == workflow.head and proof == binding
                    or replay and head != workflow.head and reviewed_pin_release(workflow, thread, head, proof)):
                return held
            binding = proof
        except (KeyError, TypeError, ValueError):
            return held
    if not workflow.public(refresh=True):
        return 'awaiting-readback'
    if owner.context(workflow, issue['number']) != found or not owner.verified_original(workflow, issue, reply):
        return 'superseded'
    return retain(workflow, thread, binding, 'maps_point', owner.REVIEWED_PIN_RETAIN)


def retain(workflow, thread, binding, field, action, *, source=None):
    issue, state, _, row, location, _ = thread.named
    selected = MAPS_FIELDS if field == 'all' else (field,)
    fields = dict(state['fields'], **dict.fromkeys(selected, 'owner_retained'))
    outstanding = [item for item in thread.facts['conflicts'] if item not in selected]
    identity_check = identity_check_pending(state, selected)
    if identity_check and 'maps_name' not in outstanding:
        outstanding.append('maps_name')
    material_hold = field != 'all' and bool(state.get('google_material_hold')) and not thread.facts['conflicts']
    if action == owner.REVIEWED_PIN_RETAIN:
        outstanding = [item for item, status in fields.items()
                       if item in outstanding or status not in owner.SETTLED]
    question = state.get('question')
    if question and question['field'] not in outstanding:
        question = None
    status = ('owner_question' if question else 'publisher_review') if outstanding or material_hold else 'complete'
    decision = dict(owner=thread.key, field='listing' if field == 'all' else field,
                    action='retained', url=thread.reply['html_url'])
    verb = 'Discrepancy dismissed for' if action == 'maps-ai-dismiss' else 'Retained'
    closing = (' Eligible to close because the scoped reply leaves no recorded conflict.'
               if status == 'complete' else ' The issue stays open.')
    if material_hold:
        closing += ' The recorded discrepancy still needs a field-specific review.'
    if identity_check:
        closing += ' A technical failure left the separate Maps business identity check incomplete.'
    origin = f' The interpretation came from [this reply]({source["html_url"]}).' if source else ''
    if action == owner.REVIEWED_PIN_RETAIN:
        origin = ' The owner approved the recommendation to keep the reviewed building pin.'
    remaining_fields = 'field still to be established' if material_hold else unresolved(outstanding)
    audit_text = audit(thread, binding, 'retained',
                       f'{verb} {checks(thread, selected)}. Before and after are identical. '
                       'The original reply, case binding and public release were checked. '
                       f'Unresolved fields {remaining_fields}.{closing}{origin}')
    return owner.dispose(workflow, thread.named, fields, decision=decision, audit=audit_text,
                         maps_ai_result={'owner': thread.key, 'binding': binding, 'intent': action, 'field': field},
                         direct_decision={'action': 'keep-listing' if field == 'all' else 'keep-field',
                                          'field': field, 'listing': listing_snapshot(row, location),
                                          'remaining': outstanding, 'material_hold': material_hold,
                                          'identity_check': identity_check},
                         status=status, question=question,
                         investigation=state.get('investigation') if identity_check else None)


def propose_address(workflow, thread, binding, exact, provider, *, postcode_only=False):
    issue, state, _, row, location, _ = thread.named
    published_address = location.get('directions_address') or {}
    if (published_address.get('policy_verified')
            or (state.get('question') or {}).get('field') not in (None, 'postal_directions')):
        if postcode_only:
            return f'The supplied postcode {exact[1]} is held because a separate directions policy or Maps decision is active.'
        return 'The address needs separate review. Which exact visitor street and full postcode should be checked?'
    if postcode_only:
        code = exact[1]
        street = published_address.get('street')
        if not street:
            return f'You supplied {code}. There is no published directions street to keep. What is the visitor street address?'
        exact = (street, code)
    address, error = owner.assess_address(workflow, thread.named, provider)
    if error or not address:
        if postcode_only:
            return f'The supplied postcode {code} is held because a verified premises address was unavailable.'
    elif postcode_only and (not google_cid(address.get('cid')) or not re.fullmatch(r'[a-f0-9]{64}', address.get('named_place') or '')):
        return f'The supplied postcode {code} is held because the business panel could not be verified.'
    if error or not address or exact != (address.get('street'), address.get('postcode')):
        if postcode_only:
            return (f'The supplied postcode {code} is held because the checked business address did not match '
                    f'both {literal(street)} and {code}.')
        return ('The supplied visitor address could not be matched exactly to the checked business. '
                'Can you confirm the numbered street and full UK postcode?')
    question = owner.make_question(thread.named, 'postal_directions', address=address)
    if not question:
        return 'The checked address matches current directions. Is there a particular detail you want changed?'
    before = published(row, location)[3]
    after = ', '.join(exact)
    # The existing publisher derives authority from a separate owner reply to
    # this exact question, with the same panel and unchanged listing.
    text = (f'Visitor directions currently show {literal(before)}. Proposed address {literal(after)}. '
            'Should the directory use that address for visitor directions? The saved pin and directory postcode stay as published.')
    question['id'] = digest([issue['id'], state['revision'] + 1, question['field'], question['scope'],
                             question['proposal'], text])
    question['text'] = text
    question['maps_ai'] = dict(source=thread.reply['id'], owner=thread.key, binding=binding,
                               head=workflow.head, issue=issue_evidence(issue), before=before,
                               listing=listing_snapshot(row, location), anchor=owner.evidence_anchor(thread.comments))
    if postcode_only:
        question['maps_ai']['postcode_only'] = True
    live = owner.context(workflow, issue['number'])
    if live != thread.named or owner.named_original(workflow, live) != thread.reply or not workflow.public():
        return 'superseded'
    provenance = ('The requested visitor postcode and existing directions street match the checked business. '
                  if postcode_only else 'The original street and postcode match the checked business. ')
    message = ('Interpreted as a proposed visitor address. ' + provenance +
               'Awaiting a separate confirmation. No directory change made. '
               f'Unresolved fields {unresolved(set_in_order(thread.facts["conflicts"], "postal_directions"))}.')
    owner.update(workflow, thread.named, question=question, status='owner_question', due=None,
                 audit=audit(thread, binding, 'proposal', message))
    return 'owner-question'


def set_in_order(fields, extra):
    return [field for field in MAPS_FIELDS if field in fields or field == extra]


def confirmation(body, question):
    text = body.strip().rstrip('.!').strip()
    if safe_reply(body) and (owner.APPROVAL.fullmatch(text) or ASSENT.fullmatch(text)):
        return dict(question['proposal'])
    return None


def proposal_current(workflow, found, reply, *, published=False):
    issue, state, comments, row, location, _ = found
    question = state['question']
    proposal, meta = question['proposal'], question['maps_ai']
    intro = owner.question_introduction(comments, question)
    source = next((item for item in comments if item['id'] == meta['source']), None)
    if (not intro or not source or issue_evidence(issue) != meta['issue']
            or not owner.comment_order(source) < owner.comment_order(intro) < owner.comment_order(reply)
            or latest_owner(issue, [source]) != source or not owner.verified_original(workflow, issue, source)
            or owner.evidence_anchor(comments) != meta['anchor']
            or any((item.get('user') or {}).get('id') == OWNER_ID and item != reply
                   and owner.comment_order(item) > owner.comment_order(intro) for item in comments)
            or not confirmation(reply['body'], question)):
        return False
    original = Thread(issue, [intro], source, '', {})
    previous = meta['listing']
    original_address = ((previous[3][0], supplied_postcode(source['body'])) if meta.get('postcode_only')
                        else grounded({'action': 'maps-ai-address'}, source['body'], ()))
    if (original.key != meta['owner'] or outcome(original, meta['binding'], api=workflow.api) != {'proposal'}
            or not pending(comments, source, original.key) == (meta['head'], meta['binding'])
            or original_address != (proposal['street'], proposal['postcode'])):
        return False
    current = listing_snapshot(row, location)
    if published:
        return current[:3] + current[4:] == previous[:3] + previous[4:]
    return current == previous and workflow.head == meta['head']


def published_review(workflow, found, reply, fields):
    issue, state, comments, row, location, _ = found
    if not proposal_current(workflow, found, reply, published=True):
        return 'interpretation-publication-held'
    question = state['question']
    meta = question['maps_ai']
    thread = named_thread(workflow, found, reply)
    settled = {'postal_directions'} | {field for field, value in fields.items() if value == 'owner_retained'}
    outstanding = remaining(state, row, location, settled)
    identity_check = identity_check_pending(state, settled)
    if identity_check and 'maps_name' not in outstanding:
        outstanding.append('maps_name')
    message = (f'Visitor directions verified from {literal(meta["before"])} to '
               f'{literal(thread.facts["published"][3])}. The earlier [address request]'
               f'({workflow.api.url(issue["number"])}#issuecomment-{meta["source"]}) is linked to this confirmation. '
               'The protected candidate, exact public release and rendered directions were verified. '
               'The saved pin and directory postcode stayed as published. '
               f'Unresolved fields {unresolved(outstanding)}.'
               + (' The issue stays open.' if outstanding else ' Eligible to close after verified directions readback.'))
    if identity_check:
        message += ' A technical failure left the separate Maps business identity check incomplete.'
    decision = dict(owner=thread.key, field='postal_directions', action='published', url=reply['html_url'])
    return owner.dispose(workflow, found, fields, decision=decision,
                         audit=audit(thread, meta['binding'], 'published', message),
                         maps_ai_result={'owner': thread.key, 'binding': meta['binding'], 'intent': 'confirmed-address',
                                         'field': 'postal_directions'},
                         direct_decision={'action': 'maps-directions', 'listing': listing_snapshot(row, location),
                                          'remaining': outstanding, 'identity_check': identity_check},
                         status='publisher_review' if outstanding else 'complete')


def closure_receipt(workflow, found):
    issue, state, comments, *_ = found
    result = state.get('maps_ai_result') or {}
    reply = latest_owner(issue, comments)
    if not reply or result.get('owner') != receipt_key(issue, reply):
        return
    thread = Thread(issue, comments, reply, '', {})
    proof = result['binding']
    if 'closed' not in outcome(thread, proof):
        post(workflow, issue, audit(thread, proof, 'closed',
                                   'GitHub readback verified closure as completed. The scoped disposition '
                                   'resolved the recorded question.'))


def applied_receipt_current(workflow, found):
    issue, state, comments, *_ = found
    reply = latest_owner(issue, comments)
    interpreted = state['maps_ai_result']
    if not reply or receipt_key(issue, reply) != interpreted['owner']:
        return False
    thread = Thread(issue, comments, reply, '', {})
    return bool(outcome(thread, interpreted['binding'], api=workflow.api) & {'retained', 'published'})


def recover_closed(workflow, number, event):
    venue = owner.candidates(workflow.api, include_closed=True).get(number)
    found = owner.bound_context(workflow, number, venue, allow_closed=True)
    if not found:
        return None
    issue, state, *_ = found
    if (issue['state'] != 'closed' or issue.get('state_reason') != 'completed' or not bot(issue.get('closed_by'))
            or not state.get('maps_ai_result')):
        return None
    reply = owner.named_original(workflow, found, event=event, captured=True)
    if reply and created(workflow, event, issue, reply) and applied_receipt_current(workflow, found):
        closure_receipt(workflow, found)
        return 'already-recorded'
    return None


def consume(workflow, payload, provider):
    workflow.assert_main()
    if payload['head'] != workflow.head:
        return 'interpretation-stale'
    number, binding, intent = (payload[key] for key in ('issue', 'evidence', 'intent'))
    try:
        issue = workflow.api.request('GET', f'/{number}')
        thread = read_thread(workflow, issue, completion=True)
        if not thread or thread.reply['id'] != payload['comment'] or body_hash(thread.reply['body']) != payload['hash']:
            return 'interpretation-original-held'
        queued = pending(thread.comments, thread.reply, thread.key)
        if not queued or queued[1] != binding:
            return 'interpretation-binding-held'
        results = outcome(thread, binding, api=workflow.api)
    except (KeyError, ValueError, TypeError):
        return 'interpretation-binding-held'
    if 'retained' in results:
        state = thread.named[1] if thread.named else {}
        result = state.get('maps_ai_result') or {}
        if (result.get('owner'), result.get('binding')) != (thread.key, binding):
            return 'interpretation-binding-held'
        if issue['state'] == 'open' and state['status'] == 'complete':
            return owner.close(workflow, number, state)
        if issue['state'] == 'closed' and issue.get('state_reason') == 'completed' and bot(issue.get('closed_by')):
            closure_receipt(workflow, thread.named)
        return 'interpretation-recorded'
    if issue['state'] != 'open' or results & {'proposal', 'address-held', 'confirm-retention', 'options', 'clarify', 'stale', 'published'}:
        return 'interpretation-recorded'
    stale = queued[0] != workflow.head or evidence(workflow, thread, queued[0]) != binding
    action = intent['action']
    if stale != (action == 'maps-ai-hold' and intent['reason'] == 'stale'):
        return 'interpretation-stale'
    if action == 'maps-ai-hold':
        reason = intent['reason']
        if reason not in results:
            messages = {
                'unavailable': 'Interpretation is temporarily unavailable. The reply remains queued. No change made.',
                'invalid': 'Interpretation could not be validated. The reply remains queued. No change made.',
                'stale': 'The case changed before interpretation could be applied. No change made. '
                         'Please confirm what you want for the current listing.',
            }
            post(workflow, issue, audit(thread, binding, reason, messages[reason]))
        return f'interpretation-{reason}'
    if not workflow.public():
        return 'awaiting-readback'
    live = read_thread(workflow, workflow.api.request('GET', f'/{number}'))
    if live != thread:
        return 'superseded'
    fields = thread.facts.get('conflicts', [])
    proof = grounded(intent, thread.reply['body'], fields)
    if thread.named:
        state = thread.named[1]
        if state['status'] in ('complete', 'retained_readback') or any(state.get(key) for key in
                ('direct_directions', 'readback_failure', 'retained_readback', 'approval_basis')):
            post(workflow, issue, audit(thread, binding, 'clarify',
                                       'The reply is held while the earlier publication or disposition is checked. '
                                       'No additional change made. Please confirm any outstanding change once that check is complete.'))
            return 'interpretation-publication-held'
        if proof and action in ('maps-ai-retain', 'maps-ai-dismiss'):
            return retain(workflow, thread, binding, intent['field'], action)
        if action in ('maps-ai-retain', 'maps-ai-dismiss') and plausible_scope(intent, thread.reply['body'], thread.facts):
            post(workflow, issue, retention_offer(thread, binding, action, intent['field']))
            return 'interpretation-confirmation-requested'
        if action == 'maps-ai-postcode' and (code := supplied_postcode(thread.reply['body'])):
            message = propose_address(workflow, thread, binding, (None, code), provider, postcode_only=True)
            if message in ('owner-question', 'superseded'):
                return message
            post(workflow, issue, audit(thread, binding, 'address-held', f'{message} No change made.'))
            return 'interpretation-address-held'
        if proof and action == 'maps-ai-address':
            message = propose_address(workflow, thread, binding, proof, provider)
            if message in ('owner-question', 'superseded'):
                return message
        elif action == 'maps-ai-address':
            message = 'Please give the exact numbered street and full UK postcode for visitor directions.'
        else:
            mentioned = mentions(thread.reply['body'])
            scoped = [field for field in MAPS_FIELDS if field in mentioned] or fields
            if action == 'maps-ai-postcode' or ({'postal_directions', 'maps_point'} <= mentioned
                                               and RISK.search(thread.reply['body'])):
                location = thread.named[4]
                if re.search(r'\b(?:pdf|(?:directory|source) postcode)\b', thread.reply['body'], re.I):
                    message = 'Is your postcode correction for visitor directions or for the directory source?'
                elif (location.get('directions_address') or {}).get('street'):
                    message = 'What is the single full UK postcode to use for visitor directions?'
                else:
                    message = 'What is the correct numbered street and full UK postcode for visitor directions?'
                if 'maps_point' in mentioned:
                    message += ' The saved pin stays where it is while the address is checked.'
            else:
                message = (f'What should stay or change for {unresolved(scoped)}? Please specify the intended setting.'
                           if scoped else 'Which listing detail should stay or change? Please name the field and intended setting.')
    elif (action == 'maps-ai-pair' and safe_reply(thread.reply['body']) and not RISK.search(thread.reply['body'])
          and (proof or re.search(r'\b(?:both|duplicates?|same|two (?:entries|listings|records))\b',
                                  thread.reply['body'], re.I))):
        post(workflow, issue, pair_options(thread, binding))
        return 'duplicate-options'
    else:
        message = 'Do both directory entries describe the same venue, or should they be considered separately?'
    post(workflow, issue, audit(thread, binding, 'clarify', f'Awaiting clarification. No change made. {message}'))
    return 'clarification-recorded'
