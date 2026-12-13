"""Read-only presentation for the trading notice review inbox."""

import base64
import re
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit

from bass_maps_case_evidence import literal, plain
from owner_location_review import listing_snapshot
from venue_owner_intent import (NOTICE_CLOSURE, REPOSITORY, TRADING, bot, editorial_binding, editorial_command,
                                identity, latest_owner, load_strict, original, owner_scope, receipt_key, receipts)


TITLE = 'Trading notice review: '
COMMAND = '/review-trading-notice'
EDITORIAL = 'owner-editorial'
EDITORIAL_INSTRUCTIONS = (
    'Reply with exactly `keep` to keep the existing notice and set its next review 14 days after your reply (UTC), '
    'or exactly `withdraw` to remove only the notice. These editorial replies leave the venue and pin in place.'
)
ARCHIVE = '\n\n<details>\n<summary>Original review and technical history</summary>\n\n'
DELIVERY = {
    'new': 'Pending',
    'reserved': 'Reserved. Automatic resend is held. Check the original mail outcome before using the workflow’s delivery resolution.',
    'uncertain': 'SMTP outcome uncertain. Automatic resend is held. Check the original mail outcome before using the workflow’s delivery resolution.',
    'failed_pre_send': 'Could not start sending. The next scan can retry.',
    'accepted': 'SMTP accepted the reminder. Inbox delivery is unconfirmed.',
    'confirmed': 'Operator confirmed the reminder was sent.',
}
NEXT = {
    'answer': ('Action required', 'Keep, amend or withdraw?', 'Keep, amend or withdraw this notice?'),
    'evidence': ('Action required', 'Supply current trading evidence',
                 'Owner, supply a current source and what it establishes about this venue. Use the reply options when you can confirm a decision. If you have already reported that you cannot verify the notice, leave it open until new evidence is available.'),
    'fresh': ('Action required', 'Post a fresh reply',
              'Owner, post one new comment using the reply options. The latest reply needs a fresh, usable response before it can be checked.'),
    'reply': ('Investigating', 'Automation: check the trading reply',
              'Automation is checking the latest owner reply and its evidence. Wait for the result or a request for more information.'),
    'publish': ('Approved', 'Automation: publish the checked notice decision',
                'Automation is taking the recorded owner decision through protected publication. Wait for public readback.'),
    'readback': ('Approved', 'Automation: verify the public notice change',
                 'Automation is checking that the recorded change is visible on the public site.'),
    'failure': ('Blocked', 'Maintainer: check the trading release failure',
                'Maintainer, check the protected release or Pages run in the history below. The recorded decision is waiting for the failure or conflict to be resolved.'),
    'delivery': ('Blocked', 'Maintainer: check reminder delivery',
                 'Maintainer, check the reminder delivery outcome below. The owner can still review the evidence and reply here.'),
}
PROGRESS = {
    'pending': {
        'Owner decision verified. Awaiting the protected candidate check.',
        'Building the protected notice candidate.',
    },
    'staged': {
        'Candidate staged. Protected validation and Pages readback are pending.',
        'The exact change is on main. Awaiting verified Pages readback.',
        'The exact change is on main. Checking Pages deployment and public readback.',
        'The exact change is on main. Pages verification failed. See the Actions run.',
        'The exact change is on main and Pages readback is outstanding. Check the Pages build and run a main-branch scan.',
    },
    'blocked': {
        'Awaiting a fresh structured owner decision or current evidence.',
        'The original, latest owner decision could not be verified. Post a fresh command and evidence.',
        'Awaiting current evidence for the notice.',
        'The current source no longer matches this decision. Review the current notice and obtain fresh evidence.',
        'The requested review date has arrived. Obtain current evidence and a fresh owner decision.',
        'Protected promotion has reached its retry limit or deadline. Check the linked run and request a fresh owner decision.',
        'Protected promotion was not confirmed. See the Actions run. The next scan checks main before any retry.',
    },
}
HEX_SHA = re.compile(r'[a-f0-9]{40}')
INVALID_HOST = re.compile(r'\.(?:example|invalid|localhost|test|local)$|^(?:[^.]+\.)*example\.(?:com|net|org)$', re.I)


def _day(value):
    return isinstance(value, str) and date.fromisoformat(value).isoformat() == value


def _comment_reference(issue, comment_id):
    return f"{issue['html_url']}#issuecomment-{comment_id}"


def _commands(key):
    prefix = f'{COMMAND} {key}'
    return (f'{prefix} still-accurate YYYY-MM-DD https://evidence-url',
            f'{prefix} amend YYYY-MM-DD https://evidence-url',
            f'{prefix} withdraw https://evidence-url',
            f'{prefix} cannot-verify')


def _options(state):
    accurate, amend, withdraw, unknown = _commands(state['key'])
    lines = [
        '<details>\n<summary>Reply options</summary>',
        'Post one new comment from the repository owner account. Replace the placeholders. For keep and amend, choose a future review date (UTC).',
        'For keep, amend or withdraw, link to a current HTTPS source for the same venue, such as a dated operator update or independent listing. In the `Evidence:` line, say what it confirms.',
        f'**Keep**\n```text\n{accurate}\nEvidence: <specific current finding>\n```',
        f'**Amend**\n```text\n{amend}\nEvidence: <specific current finding>\nNotice: <replacement public wording>\n```',
        f'**Withdraw**\n```text\n{withdraw}\nEvidence: <specific current finding>\n```',
        f'**Cannot verify**\n```text\n{unknown}\n```',
    ]
    if NOTICE_CLOSURE.fullmatch(state['notice']['text']):
        lines.append('For a simple closure notice, the evidence checker can also handle an ordinary reply such as “Withdraw the trading notice. The pub has reopened.” It still needs current independent evidence for the same premises.')
    lines.append('</details>')
    return '\n\n'.join(lines)


def _head(state, status, *, short=None):
    notice = state['notice']
    label, _, summary = NEXT[status]
    text = notice['text']
    lines = [
        f'**{summary}**' if status == 'answer' else f'**{label}** · {summary}',
        f'**Current notice:** {literal(text, len(text))}',
        f"**Review due:** {notice['review_by']} (UTC)",
    ]
    if status == 'answer':
        if short is None:
            short = not NOTICE_CLOSURE.fullmatch(text)
        if short:
            lines.extend((
                '**`keep`** keeps the notice as written and schedules the next review 14 days after your comment (UTC).',
                '**`withdraw`** removes the notice only. The venue stays on the map.',
            ))
        else:
            lines.append('**Reply:** Open “Reply options” below and copy one template. If unsure, choose **Cannot verify**.')
    return '\n\n'.join((*lines, _options(state)))


def _title(state, status):
    venue = state['venue']
    name, town = (plain(venue[key], 76).translate(str.maketrans('<>@#', '＜＞＠＃'))
                  for key in ('pub_name', 'place_name'))
    return f'{TITLE}{name} — {town} | {NEXT[status][1]}'


def _archive(original_body):
    width = max((len(run) for run in re.findall(r'`+', original_body)), default=2) + 1
    fence = '`' * max(3, width)
    return f'{ARCHIVE}{fence}text\n{original_body}\n{fence}\n\n</details>'


def _legacy_body(issue, visible, state):
    """Unwrap our presentation and accept only the native trading review format."""
    if ARCHIVE in visible:
        head, archived = visible.split(ARCHIVE, 1)
        if not any(issue['title'] == _title(state, status) and
                   head in (_head(state, status, short=True), _head(state, status, short=False)) for status in NEXT):
            return None
        match = re.fullmatch(r'(`{3,})text\n(.*)\n\1\n\n</details>', archived, re.S)
        if not match or _archive(match[2]) != ARCHIVE + archived:
            return None
        visible = match[2]
    else:
        venue, notice = state['venue'], state['notice']
        title = f"{TITLE}{venue['pub_name']} — {venue['place_name']} ({notice['review_by']} UTC)"
        # The native JavaScript title limit is in UTF-16 code units.
        native_title = title.encode('utf-16-le')[:480].decode('utf-16-le', errors='ignore')
        # Native state writes replace the body only and leave our last title in place.
        if issue['title'] != native_title and not any(issue['title'] == _title(state, status) for status in NEXT):
            return None
    venue, notice = state['venue'], state['notice']
    source = notice.get('source') or 'Source'
    if notice.get('source_url'):
        source += f" — {notice['source_url']}"
    head = '\n\n'.join((
        f"{venue['pub_name']} | {venue['place_name']}",
        'Is the trading notice still accurate, or should it be amended or withdrawn?',
        f"Review by {notice['review_by']} (UTC).", f"Notice: {notice['text']}",
        f'Existing evidence: {source}', '### Owner response',
    ))
    commands = '\n\n'.join((
        'Post one command below as a new comment from the repository owner account. Replace the date and URL with your values.',
        *(f'`{command}`' for command in _commands(state['key'])),
    ))
    starts = (head + '\n\n' + commands + '\n\n',
              head + '\n\n' + EDITORIAL_INSTRUCTIONS + '\n\n' + commands + '\n\n')
    if (visible.startswith(starts) and '<!-- bass' not in visible
            and visible.endswith(f"\n\n### Reminder delivery\n\n{DELIVERY[state['delivery']]}")):
        return visible
    return None


def _short_decision(decision):
    if decision.keys() == {'kind', 'action', 'expected', 'id', 'commentUrl', 'submittedDay'}:
        return {'still-accurate': 'keep', 'withdraw': 'withdraw'}.get(decision['action'])
    return None


def _effect(decision, old):
    action = decision['action']
    if 'kind' in decision:
        command = _short_decision(decision) if decision['kind'] == EDITORIAL else None
        day = decision['submittedDay']
        if not command or NOTICE_CLOSURE.fullmatch(old['text']) or not _day(day) or day < old['review_by']:
            return False
        expected = None if command == 'withdraw' else dict(
            old, review_by=(date.fromisoformat(day) + timedelta(days=14)).isoformat())
        return decision['expected'] == expected
    if action == 'cannot-verify':
        return 'expected' not in decision and 'evidence' not in decision and 'url' not in decision
    if action not in ('withdraw', 'still-accurate', 'amend'):
        return False
    evidence, url = decision['evidence'], decision['url']
    parsed = urlsplit(url)
    if (not re.fullmatch(r'\S.{8,798}\S', evidence) or not any(char.isalpha() for char in evidence)
            or not re.fullmatch(r'https://[^<>`\s\\]{1,992}', url, re.I)
            or parsed.username is not None or parsed.port is not None or not parsed.hostname
            or not re.search(r'[a-z]\.[a-z]', parsed.hostname, re.I) or INVALID_HOST.search(parsed.hostname)):
        return False
    expected = decision['expected']
    if action == 'withdraw':
        return expected is None
    if not _day(expected['review_by']) or expected['review_by'] <= expected['published_at']:
        return False
    updated = dict(old, review_by=expected['review_by'])
    if action == 'amend':
        if (not re.fullmatch(r'\S.{0,1198}\S', expected['text']) or expected['text'] == old['text']
                or not _day(expected['published_at'])):
            return False
        updated.update(text=expected['text'], source='Owner-reviewed evidence', source_url=decision['url'],
                       published_at=decision.get('submittedDay', expected['published_at']))
    return expected == updated


def _decision_reply(decision, state, reply, issue, comments):
    if not reply or reply['id'] != decision['id'] or reply['html_url'] != decision['commentUrl']:
        return False
    if reply['created_at'] != reply.get('updated_at'):
        return False
    day = reply['created_at'][:10]
    if not _day(day) or decision.get('submittedDay', day) != day:
        return False
    if decision.get('kind') == EDITORIAL:
        return (original(reply) and editorial_command(reply['body'], state['notice']) == _short_decision(decision)
                and sum(item.get('id') == reply['id'] for item in comments) == 1
                and datetime.fromisoformat(reply['created_at']) >= datetime.fromisoformat(issue['created_at'])
                and editorial_binding(issue, state['notice'], reply, comments))
    action = decision['action']
    lines = [f"{COMMAND} {state['key']} {action}"]
    if action != 'cannot-verify':
        if action != 'withdraw':
            review_by = decision['expected']['review_by']
            if review_by <= day:
                return False
            lines[0] += f' {review_by}'
        lines[0] += f" {decision['url']}"
        lines.append(f"Evidence: {decision['evidence']}")
        if action == 'amend':
            lines.append(f"Notice: {decision['expected']['text']}")
    return reply['body'].replace('\r\n', '\n').removesuffix('\n') == '\n'.join(lines)


def _structured_status(state, reply, matches_release, exact_effect, reply_matches):
    decision = state.get('decision')
    if not matches_release and not exact_effect:
        return None
    manual = state.get('manual')
    phase = state.get('progress', {}).get('phase')
    progress = state.get('progress', {}).get('label', '')
    if phase and progress not in PROGRESS.get(phase, ()):
        return None
    if manual and (type(manual['id']) is not int or manual['id'] <= 0
                   or manual['kind'] not in ('manual-evidence', 'invalid') or not _day(manual['submittedDay'])):
        return None
    if manual and (not reply or reply['id'] <= manual['id']):
        return 'fresh' if manual['kind'] == 'invalid' or not reply else 'evidence'
    if not decision:
        return ('fresh' if reply['created_at'] != reply.get('updated_at') else 'reply') if reply else None
    if reply and reply['id'] > decision['id']:
        return 'fresh' if reply['created_at'] != reply.get('updated_at') else 'reply'
    if not reply_matches:
        return 'failure'
    if decision['action'] == 'cannot-verify':
        return 'evidence'
    if phase == 'blocked' or 'Pages verification failed' in progress or state.get('stale'):
        return 'failure'
    return 'readback' if exact_effect else 'publish'


def _ordinary_status(issue, comments, state, reply, matches_release, published_notice):
    if not reply:
        if state['delivery'] in ('reserved', 'uncertain', 'failed_pre_send'):
            return 'delivery' if matches_release else None
        return 'answer' if matches_release else None
    if reply['created_at'] != reply.get('updated_at'):
        return 'fresh' if matches_release else None
    if not original(reply):
        if not matches_release:
            return None
        return 'reply' if reply['body'].startswith(COMMAND + ' ') else 'fresh'
    if editorial_command(reply['body'], state['notice']):
        return 'reply' if matches_release else None
    key = receipt_key(issue, reply)
    seen = receipts(comments)
    if ('public', key) in seen:
        return None
    if ('question', key) in seen:
        return 'evidence' if matches_release else None
    scope = owner_scope(reply['body'], 'trading', '')
    if scope and scope['action'] in ('trading-keep', 'trading-withdraw') and not NOTICE_CLOSURE.fullmatch(state['notice']['text']):
        return 'fresh' if matches_release else None
    candidate = seen.get(('staged', key), '')
    if scope and HEX_SHA.fullmatch(candidate):
        changed = (published_notice is None if scope['action'] == 'trading-withdraw' else
                   bool(published_notice) and published_notice.get('review_by') == scope['review_by'])
        if not matches_release and not changed:
            return None
        return 'readback' if ('pages', key) in seen or not matches_release else 'publish'
    return 'reply' if matches_release else None


def _present(issue, comments, bundle, registry):
    if (not isinstance(issue.get('user'), dict) or not bot(issue['user']) or issue.get('locked')
            or issue.get('html_url') != f"https://github.com/{REPOSITORY}/issues/{issue.get('number')}"):
        return None
    if 'comments' in issue and (type(issue['comments']) is not int or issue['comments'] != len(comments)):
        return None
    tag = identity(issue)
    if not tag or tag[0] != 'trading':
        return None
    _, identifier, state = tag
    body = issue['body']
    marker = TRADING.search(body)
    raw = marker[1]
    decoded = base64.urlsafe_b64decode(raw + '=' * (-len(raw) % 4))
    if (base64.urlsafe_b64encode(decoded).decode().rstrip('=') != raw or load_strict(decoded) != state
            or not state.keys() <= {'key', 'venue', 'notice', 'delivery', 'decision', 'attempt', 'manual',
                                    'progress', 'stale', 'verified'}
            or 'verified' in state or state['delivery'] not in DELIVERY):
        return None
    notice, venue = state['notice'], state['venue']
    if not (_day(notice['review_by']) and _day(notice['published_at']) and notice['published_at'] <= notice['review_by']):
        return None
    listing = registry['venues'][identifier]['listing']
    rows = [row for row in bundle['rows'] if row['venue_id'] == identifier]
    if (len(rows) != 1 or identifier not in bundle['locations']
            or listing_snapshot(rows[0]) != listing_snapshot(dict(listing, venue_id=identifier))
            or not all(isinstance(venue[name], str) and plain(venue[name]) and venue[name] == listing[name]
                       for name in ('pub_name', 'place_name'))):
        return None
    archived = _legacy_body(issue, body[:marker.start()], state)
    if archived is None:
        return None
    published_notice = bundle['trading_notices'].get(identifier)
    matches_release = published_notice == notice
    decision = state.get('decision')
    if 'decision' in state and (not isinstance(decision, dict) or type(decision['id']) is not int
                                or not 0 < decision['id'] < 2**53
                                or decision['commentUrl'] != _comment_reference(issue, decision['id'])
                                or not _effect(decision, notice)):
        return None
    reply = latest_owner(issue, comments, editorial=bool(decision and decision.get('kind') == EDITORIAL))
    if decision or state.get('manual'):
        exact_effect = bool(decision and 'expected' in decision and decision['expected'] == published_notice)
        reply_matches = bool(decision and _decision_reply(decision, state, reply, issue, comments))
        status = _structured_status(state, reply, matches_release, exact_effect, reply_matches)
        if not matches_release and not reply_matches:
            return None
    else:
        if any(key in state for key in ('manual', 'progress', 'attempt', 'stale')):
            return None
        bound_comments = [item for item in comments if type(item.get('id')) is int and item['id'] > 0
                          and item.get('html_url') == _comment_reference(issue, item['id'])]
        status = _ordinary_status(issue, bound_comments, state, reply, matches_release, published_notice)
    if status is None:
        return None
    new_body = _head(state, status) + _archive(archived) + marker[0]
    if len(new_body) > 65536:
        return None
    return {'label': NEXT[status][0], 'title': _title(state, status), 'body': new_body}


def present(issue, comments, bundle, registry):
    """Return the presentation only when the issue and its venue can be bound safely."""
    try:
        return _present(issue, comments, bundle, registry)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None
