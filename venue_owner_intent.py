"""Shared, deterministic authority boundary for the BassBeerMap reply adapter."""
import base64
import hashlib
import json
import re
from datetime import date, datetime

from venue_review_cases import (BINDING, BOT, DIGEST, MANAGED_END, MARKER, SHA, VENUE_ID, WRITABLE_VENUE_KINDS,
                                digest, owner_user, trusted_issue)


REPOSITORY = 'bristolbagpiper/BassBeerMap'
OWNER_ID = 85064083
POSTCODE = r'[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}'
PIN_COORDINATE = r'-?\d{1,3}\.\d{5,9}'
GOOGLE_CID = r'[1-9][0-9]{0,19}'
CLOSED = r'temporarily closed|permanently closed'
NOTICE_CLOSURE = re.compile(
    rf'(?:The (?:pub|venue) is|(?:Google Maps|CAMRA) (?:lists|reports) the premises as) ({CLOSED})'
    r'(?: \(since \d{4}-\d{2}-\d{2}\))?\. Check before travelling\.', re.I)
TRADING = re.compile(r'\n\n<!-- bassbeermap-trading-review:v1:([A-Za-z0-9_-]+) -->\Z')
RECEIPT = re.compile(r'^<!-- bass-owner-decision:v1:(ack|staged|pages|public|question|reserved|mail):([a-f0-9]{64})(?::([a-f0-9]{40,64}|accepted|failed_pre_send|uncertain))? -->$', re.M)
QUESTIONS = {
    'scope': 'Can you confirm the exact change you want published, including whether the pin should move?',
    # Recognize these question receipts from earlier publisher versions.
    'address': 'Can you supply a current source that identifies the premises by name, street and full postcode?',
    'marker': 'Can you confirm the exact named Google Maps listing and full address for these premises?',
    'postcode-pin': 'The new postcode would change the fallback map point. Can you confirm the existing point that must be retained?',
    'trading': 'Can you confirm the intended notice change, the current trading evidence and any next review date?',
}


def body_hash(body):
    return hashlib.sha256(body.encode('utf-8')).hexdigest()


def short_command(body):
    if not isinstance(body, str):
        return None
    word = body.strip(' \t\n\r\v\f')
    if word.isascii() and (word := word.lower()) in ('keep', 'withdraw'):
        return word
    return None


def editorial_command(body, notice):
    text = notice.get('text')
    if isinstance(text, str) and not NOTICE_CLOSURE.fullmatch(text):
        return short_command(body)
    return None


def bot(user):
    return all((user or {}).get(key) == value for key, value in BOT.items())


def identity(issue):
    if (issue.get('state') != 'open' or not trusted_issue(issue, REPOSITORY.split('/')[0], OWNER_ID)
            or not isinstance(issue.get('body'), str)):
        return None
    body = issue['body']
    venues = MARKER.findall(body)
    trading = TRADING.search(body)
    if (len(venues) == 1 and venues[0][0] in WRITABLE_VENUE_KINDS
            and not trading and '<!-- bassbeermap-notification-state:' not in body):
        return (*venues[0], None)
    if trading and not venues and bot(issue.get('user')):
        try:
            raw = trading[1]
            state = json.loads(base64.urlsafe_b64decode(raw + '=' * (-len(raw) % 4)))
            venue = state['notice']['venue_id']
            notice_key = body_hash(json.dumps(state['notice'], sort_keys=True, separators=(',', ':'), ensure_ascii=False))[:24]
            if re.fullmatch(VENUE_ID, venue) and state['venue']['venue_id'] == venue and state['key'] == notice_key:
                return 'trading', venue, state
        except (KeyError, ValueError, TypeError):
            pass
    return None


def automation(comment):
    body = comment['body']
    return bool(comment.get('performed_via_github_app') or re.search(
        r'(?im)^\s*\**(?:<!-- bass(?:beermap)?-[a-z-]+:|owner (?:decision|reply) (?:received|recorded)\b|'
        r'(?:automation|publication|workflow|bot) (?:receipt|result)\b|(?:verified|published) (?:release|readback)\b|'
        r'using \[the original reply\]|no further reply is needed\b)', body))


def latest_owner(issue, comments, *, editorial=False):
    url = f"https://github.com/{REPOSITORY}/issues/{issue['number']}"
    def belongs(c):
        return (owner_user(c.get('user') or {}, REPOSITORY.split('/')[0], OWNER_ID)
                and type(c.get('id')) is int and c['id'] > 0 and isinstance(c.get('body'), str)
                and c.get('html_url') == f"{url}#issuecomment-{c['id']}" and isinstance(c.get('created_at'), str))
    if editorial:
        return max((c for c in comments if belongs(c) and c['id'] < 2**53 and not c.get('performed_via_github_app')),
                   key=lambda c: c['id'], default=None)
    return max((c for c in comments if belongs(c) and not automation(c)),
               key=lambda c: (c['created_at'], c['id']), default=None)


def original(comment):
    if not comment or comment['created_at'] != comment.get('updated_at'):
        return False
    try:
        datetime.strptime(comment['created_at'], '%Y-%m-%dT%H:%M:%SZ')
    except ValueError:
        return False
    return 0 < len(comment['body']) <= 2000 and not comment['body'].lstrip().startswith('/')


def receipt_key(issue, comment):
    return digest([issue['number'], comment['id'], body_hash(comment['body'])])


def receipts(comments):
    return {(stage, key): extra for comment in comments if bot(comment.get('user'))
            for stage, key, extra in RECEIPT.findall(comment.get('body') or '')}


def editorial_binding(issue, notice, reply, comments):
    key = receipt_key(issue, reply)
    bindings = [binding for comment in comments if bot(comment.get('user'))
                for stage, receipt, binding in RECEIPT.findall(comment.get('body') or '')
                if stage == 'ack' and receipt == key]
    return not bindings or bindings == [digest(notice)]


def bound_case(issue, tag, cases, bundle):
    kind, venue, state = tag
    if kind == 'trading':
        if state.get('decision') or state.get('attempt') or state.get('verified') or bundle['trading_notices'].get(venue) != state['notice']:
            return None
        return digest(state['notice'])
    if kind not in WRITABLE_VENUE_KINDS:
        return None
    case = cases.get((kind, venue))
    bindings = BINDING.findall(issue['body'])
    if case and len(bindings) == 1 and bindings[0][1] == case['digest'] and MANAGED_END in issue['body']:
        return bindings[0][1]
    return None


def google_approval(entry, reply):
    return next((item for item in entry.get('location_approvals', [])
                 if item.get('review_url') == reply['html_url'] and 'google_link' in item), None)


def provenance(root_registry, bundle, tag, comment):
    """Recognize a prior exact decision from production data independently of receipt text."""
    kind, venue, state = tag
    entry = root_registry['venues'].get(venue, {})
    place = bundle['locations'].get(venue, {})
    if not place:
        return False
    url = comment['html_url']
    if kind == 'trading':
        decision = state.get('decision') or {}
        if decision.get('kind') == 'owner-editorial' and not editorial_command(comment['body'], state['notice']):
            return False
        return (decision.get('commentUrl') == url and 'expected' in decision
                and bundle.get('trading_notices', {}).get(venue) == decision['expected'])
    postcode = entry.get('listing', {}).get('postcode')
    if approval := google_approval(entry, comment):
        return (place.get('precision') == 'venue' and place.get('google_listing') == approval['google_link']
                and {key: place.get(key) for key in ('lat', 'lng')} == approval.get('approved_point'))
    applied_pin = any(item.get('review_url') == url and place.get('precision') == 'venue' and
                      {key: place.get(key) for key in ('lat', 'lng')} == item.get('approved_point')
                      for item in entry.get('location_approvals', []))
    scope = owner_scope(comment.get('body', ''), kind, postcode)
    if scope and scope['action'] == 'pin':
        return (scope['postcode'] == postcode and applied_pin and
                ('point' not in scope or scope['point'] == {key: place.get(key) for key in ('lat', 'lng')}))
    address = entry.get('reviewed_postal_address') or {}
    if address.get('review_url') == url and place.get('directions_address', {}).get('street') == address.get('street'):
        return True
    comparisons = [*entry.get('identity_reviews', []), *root_registry.get('pdf_postcode_corrections', {}).values()]
    for record in comparisons:
        if record.get('review_url') == url and (record.get('reference_postcode') or record.get('postcode')) == postcode:
            return True
    return applied_pin


def postcode(value):
    compact = re.sub(r'\s+', '', value).upper()
    return compact[:-3] + ' ' + compact[-3:]


def words(value):
    aliases = {'st': 'street', 'rd': 'road', 'ln': 'lane', 'ave': 'avenue', 'uk': '', 'united': '', 'kingdom': ''}
    return ' '.join(token for value in re.findall(r'[a-z0-9]+', value.casefold()) if (token := aliases.get(value, value)))


def google_cid(value):
    return isinstance(value, str) and bool(re.fullmatch(GOOGLE_CID, value)) and int(value) < 2**64


def owner_scope(body, kind, listing_postcode):
    """Independently recognize affirmative, single-purpose prose and quote its actual address."""
    lines = [line.strip().rstrip('.') for line in body.strip().splitlines() if line.strip()]
    if not lines or len(lines) > 4 or any(re.search(r'https?://|[`<>?]|\b(?:maybe|unless|instead|possibly|not|except|if|but)\b', line, re.I) for line in lines):
        return None
    if kind == 'trading':
        body = '\n'.join(lines)
        retained = re.fullmatch(r'(?:Keep the notice|The notice is still accurate)[.!]?\s+Review (?:again )?(?:on|by) (\d{4}-\d{2}-\d{2})', body, re.I)
        if retained:
            return {'action': 'trading-keep', 'review_by': retained[1]}
        if re.fullmatch(r'(?:Withdraw|Remove) the (?:trading )?notice[.!]?\s+(?:The (?:pub|venue) (?:has reopened|is open again)|It has reopened)', body, re.I):
            return {'action': 'trading-withdraw'}
        amended = re.fullmatch(r'(?:Amend|Update) the (?:trading )?notice(?: to say|:) (?:the (?:pub|venue) is )?(temporarily closed|permanently closed)[.!]?\s+Review (?:again )?(?:on|by) (\d{4}-\d{2}-\d{2})', body, re.I)
        if amended:
            return {'action': 'trading-amend', 'status': amended[1].casefold(), 'review_by': amended[2]}
        return None
    pin, address, affirmed, explicit_address = None, None, False, False
    for line in lines:
        line = re.sub(r'^please\s+', '', line, flags=re.I)
        if replacement := re.fullmatch(rf'use the google maps pin and link for cid ({GOOGLE_CID})', line, re.I):
            if pin or kind != 'coordinate' or not google_cid(replacement[1]):
                return None
            pin = {'pin_source': 'google', 'google_cid': replacement[1]}
        elif re.fullmatch(r'(?:use|set) (?:the )?(?:(?:named|currently linked|existing) )?google maps (?:pin|marker)(?: (?:as (?:the )?correct (?:pin )?location|(?:which|that) is already linked correctly))?(?:\s*[-–—]\s*it[’\']s already linked correctly)?', line, re.I):
            if pin or kind == 'pdf-postcode':
                return None
            pin = {'pin_source': 'google', 'google_linked': bool(re.search(r'linked|existing', line, re.I))}
        elif point := re.fullmatch(rf'(?:(?:use|set) (?:the )?(?:map )?(?:pin|marker) (?:at|to)|move the pin to)'
                                   rf' ({PIN_COORDINATE})\s*,\s*({PIN_COORDINATE})', line, re.I):
            if pin or kind != 'coordinate':
                return None
            lat, lng = map(float, point.groups())
            if not (49 <= lat <= 61 and -9 <= lng <= 3):
                return None
            pin = {'pin_source': 'premises', 'point': {'lat': lat, 'lng': lng}}
        elif re.fullmatch(rf'{POSTCODE} is correct', line, re.I):
            affirmed = True
        else:
            found = re.fullmatch(rf'(?:((?:correct|change|update|use|publish) (?:the )?(?:address|postcode)(?: to)?[: ]+)?)'
                                rf'([\w .,&’\'–-]{{5,200}}\s+{POSTCODE})(?: is correct)?', line, re.I)
            if not found or address is not None:
                return None
            address = found[2]
            explicit_address = bool(found[1] and re.search(r'\baddress\b', found[1], re.I))
            affirmed = affirmed or bool(found[1]) or line.casefold().endswith(' is correct')
    codes = {postcode(value) for value in re.findall(rf'\b{POSTCODE}\b', body, re.I)}
    if not address or len(codes) != 1 or not (pin or affirmed):
        return None
    target = codes.pop()
    if pin:
        action = 'pin'
    elif target != listing_postcode:
        action = 'postcode'
    elif explicit_address and kind == 'coordinate':
        action = 'address'
    else:
        return None
    return {'action': action, 'postcode': target, 'address': address, **(pin or {})}


def typed_intent(scope):
    # Only classification crosses the adapter boundary. GitHub reads all
    # provider identifiers and authority flags from the authenticated original.
    return {key: scope[key] for key in ('action', 'postcode', 'review_by', 'status') if key in scope} if scope else {'action': 'clarify'}


def check_payload(payload):
    if not isinstance(payload, dict) or set(payload) != {'v', 'issue', 'comment', 'hash', 'head', 'evidence', 'intent'}:
        raise ValueError('Unexpected decision payload shape')
    if type(payload['v']) is not int or payload['v'] != 1 or any(type(payload[k]) is not int or not 0 < payload[k] < 2**53 for k in ('issue', 'comment')):
        raise ValueError('Invalid decision identifiers')
    if not all(isinstance(payload[k], str) and re.fullmatch(pattern, payload[k]) for k, pattern in
               [('hash', DIGEST), ('head', SHA), ('evidence', DIGEST)]):
        raise ValueError('Invalid decision bindings')
    intent = payload['intent']
    if isinstance(intent, dict) and str(intent.get('action', '')).startswith('maps-ai-'):
        from hermes_owner_interpreter import check_maps_intent

        canonical = {key: payload[key] for key in ('v', 'issue', 'comment', 'hash', 'head', 'evidence')}
        canonical['intent'] = dict(sorted(check_maps_intent(intent).items()))
        if len(json.dumps(canonical, separators=(',', ':'))) > 1000:
            raise ValueError('Oversize Maps interpretation')
        return canonical
    actions = {'clarify': set(), 'pin': {'postcode'}, 'postcode': {'postcode'}, 'address': {'postcode'}, 'trading-withdraw': set(),
               'trading-keep': {'review_by'}, 'trading-amend': {'review_by', 'status'}}
    if not isinstance(intent, dict) or not isinstance(intent.get('action'), str) or intent['action'] not in actions:
        raise ValueError('Invalid decision action')
    if set(intent) != actions[intent['action']] | {'action'} or any(not isinstance(value, str) for value in intent.values()):
        raise ValueError('Invalid decision fields')
    if 'postcode' in intent and (not re.fullmatch(POSTCODE, intent['postcode']) or postcode(intent['postcode']) != intent['postcode']):
        raise ValueError('Invalid postcode')
    if 'review_by' in intent and date.fromisoformat(intent['review_by']).isoformat() != intent['review_by']:
        raise ValueError('Invalid review date')
    if 'status' in intent and intent['status'] not in ('temporarily closed', 'permanently closed'):
        raise ValueError('Invalid trading status')
    return payload


def load_strict(raw):
    def object_pairs(pairs):
        result = dict(pairs)
        if len(pairs) != len(result):
            raise ValueError('Duplicate decision field')
        return result
    return json.loads(raw, object_pairs_hook=object_pairs)
