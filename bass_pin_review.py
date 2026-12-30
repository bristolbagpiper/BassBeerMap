"""Exact named-panel comparisons and issue-only review on trusted Actions."""

from collections import defaultdict
from datetime import date
from itertools import combinations
import re
from time import sleep

from bass_maps_assessment import (PIN_REVIEW_METRES, address_from_panel, checked_panel, different_directions,
                                  observation_time, panel_details, published_details, reviewed_building_gap,
                                  reviewed_building_pin, street_parts, visitor_approval)
from bass_maps_case_evidence import RELEASE_LINK, link, literal, plain
from bass_maps_case_intake import Intake, case_identity, issue_comment, issue_number
from bass_maps_cases import HEX, VENUE, digest, signatures
from bass_maps_direct import intent as direct_intent, listing_snapshot, new_point, panel_fact
from bass_maps_followthrough import SETTLED, accepted_cid, field_decisions, initial_state, journal_states
from bass_maps_lifecycle import MAX_ATTEMPTS, advance, due, evidence_scope, journal_retry, next_step, retry_record
from bass_maps_owner import (CLOSED_REASSESSMENT, authenticated_reply, close, comment_order, evidence_problem, mail, mail_current,
                             deliver_question, delivery_slot, mail_slot, make_question, observed_cids, panel_question,
                             prior_proposal, reassessment_context, secondary_disagreements, update,
                             same_event, verified_original)
from directory_release import active_evidence, distance_metres, point_valid, premises_review_valid
from google_listings import norm
from request_pages_release import LIVE_URL
from venue_owner_evidence import EvidenceHold
from venue_owner_intent import OWNER_ID, REPOSITORY, bot, latest_owner, receipt_key, words
from venue_owner_maps import MapsHold, cid_url, listing_cid, publishable_maps_point


TRAILER = f'<!-- bass-pin-panel-review:v1:({HEX}) -->'
AUDIT_END = 'The publisher will record the next step on this issue after checking the evidence.'
LEAD = re.compile(rf'^<!-- bass-pin-panel-lead:v1:({HEX}) -->$', re.M)
DUPLICATE = re.compile(rf'^<!-- bass-pin-duplicate:v1:({VENUE}):({VENUE}) -->$', re.M)
DUPLICATE_RECORD = re.compile(rf'^<!-- bass-pin-duplicate-record:v1:([1-9]\d*):({VENUE}):({VENUE}):({HEX}) -->$', re.M)
DUPLICATE_CHECK = re.compile(
    rf'^<!-- bass-pin-duplicate-check:v1:([1-9]\d*):({HEX}):(\d{{4}}-\d\d-\d\d):([1-3]):'
    r'(duplicate|technical|unavailable) -->$', re.M)
DUPLICATE_OWNER = re.compile(
    rf'^<!-- bass-pin-duplicate-owner:v1:([1-9]\d*):({HEX}):({HEX}):'
    rf'(proposed|confirmed|dismissed):({VENUE}|none) -->$', re.M)
DUPLICATE_LABEL = 'Investigating'
PAIR_QUESTION = re.compile(rf'^<!-- bass-pin-pair-question:v1:([1-9]\d*):({HEX}) -->$', re.M)
PAIR_CID = re.compile(r'The directory or a bound Google business panel associates CID ([1-9]\d{0,19}) with both IDs\.')
PAIR_FINDING = 'Same saved venue point and street, with matching business evidence.'
PAIR_LEGACY_TITLE = 'Check possible duplicate Bass directory listings'
PAIR_LEGACY_OPENING = ('**Next actor: directory publisher.** Compare the two PDF listings and their premises evidence. '
                       'No owner reply is requested. Keep both listings and their current links pending review.')
PAIR_PREVIOUS_OPENING = ('**Next actor: directory publisher.** Compare the two PDF listings and their premises evidence. '
                         'You can reply here if you recognise whether they are the same venue. '
                         'Both listings stay published during review.')
PAIR_OPENING = 'These listings may describe the same venue. See the latest review below. Both listings remain published.'
RETRYABLE = {'technical', 'unavailable', 'unreached'}
DELIVERY_RETRY = {'delivery-pending', 'delivery-readback-unconfirmed', 'failed-pre-send'}
VISITOR_HOLD = 'The current rendered visitor link could not be verified against this panel.'
DIRECTORY_ADDRESS_HOLD = 'The publisher needs a full business street address at the directory postcode.'


def compare(evidence, row, location, entry, registry):
    """Return a comparison or a diagnostic. A diagnostic cannot authorize a question."""
    try:
        saved_cid = accepted_cid(location)
        place, panel = checked_panel(evidence, row, location, entry, registry,
                                     allow_country_suffix=bool(saved_cid))
        if (place.address.endswith(', United Kingdom')
                and (place.cid != saved_cid or panel['postcode'] != row['postcode']
                     or different_directions(row, location, panel)
                     or not (reviewed_building_pin(location, entry)
                             or retained_premises_gap(row, location, entry, panel)))):
            panel = panel_details(place)
    except (EvidenceHold, MapsHold) as error:
        problem = evidence_problem(None, error)
        observation = problem.get('observation', {})
        marker = observation.get('marker', {})
        delta = distance_metres(location, marker) if point_valid(marker) else None
        return dict(status=problem['kind'], problem=problem, metres=delta, at=observation_time())
    delta = distance_metres(location, place.point)
    if accepted_cid(location) != place.cid and norm(place.title) != norm(row['pub_name']):
        problem = dict(cid=place.cid, kind='ambiguous', reason='discovered-panel-uses-a-variant-name',
                       observation=dict(kind='business', name=panel['name'], address=panel['address'],
                                        cid=place.cid, marker=place.point))
        return dict(status='ambiguous', problem=problem, metres=delta, at=observation_time())
    return dict(status=('partial' if not panel['postcode'] else
                        'gap' if delta > PIN_REVIEW_METRES else 'within'),
                panel=panel, metres=delta, at=observation_time(),
                directions_differ=bool(panel['postcode'] and different_directions(row, location, panel)))


def duplicate_name(name):
    return re.sub(r' (?:public house|inn|pub)$', '', words(name).removesuffix(' pmc')).removeprefix('the ')


def duplicate_leads(bundle, registry, results):
    """Exact shared CID, or a shared venue point/address plus corroborating identity."""
    points, cids, pairs = defaultdict(list), defaultdict(set), defaultdict(set)
    for row in bundle['rows']:
        venue = row['venue_id']
        location = bundle['locations'][venue]
        entry = registry['venues'][venue]
        stored = entry.get('google_listing') or {}
        public = accepted_cid(location)
        if all(stored.get(key) == row[key] for key in ('pub_name', 'place_name', 'postcode')):
            if cid := listing_cid(stored.get('maps_url')):
                cids[cid].add(venue)
        if public:
            cids[public].add(venue)
        outcome = results.get(venue, {})
        observation = (outcome.get('problem') or {}).get('observation', {})
        panel = outcome.get('panel') or {}
        # Only a bound panel or a panel rejected specifically for another binding
        # is strong enough for a CID lead.
        if cid := panel.get('cid') or (observation.get('cid') if
                                     (outcome.get('problem') or {}).get('reason') ==
                                     'google-primary-ambiguous-identity-already-bound-to-another-venue' else None):
            cids[cid].add(venue)
        address = location.get('directions_address') or {}
        street = re.sub(r'\b(rd|st)\b', lambda match: {'rd': 'road', 'st': 'street'}[match[0]],
                        words(address.get('street') or ''))
        if location.get('precision') == 'venue' and street and address.get('postcode'):
            sources = {item['url'] for item in active_evidence(entry.get('verified_pin') or {})
                       if item.get('url') and item.get('source') in ('camra', 'fsa', 'operator')}
            key = (location['lat'], location['lng'], street, address['postcode'])
            points[key].append((venue, duplicate_name(row['pub_name']), sources))
    for group in points.values():
        for left, right in combinations(group, 2):
            if left[1] == right[1] or left[2] & right[2]:
                pairs[tuple(sorted((left[0], right[0])))].add('Same saved venue point and street, with matching business evidence.')
    for cid, venues in cids.items():
        for pair in combinations(sorted(venues), 2):
            pairs[pair].add(f'The directory or a bound Google business panel associates CID {cid} with both IDs.')
    return pairs


def material(result):
    return bool(result['status'] in ('gap', 'within') and not result.get('problem')
                and (result.get('panel') or {}).get('postcode')
                and (result['metres'] > PIN_REVIEW_METRES or result.get('directions_differ')))


def open_duplicate_case(api, venue):
    return venue in duplicate_members(api)


def duplicate_members(api):
    issues = {issue['number']: issue for issue in api.pages(query='state=open&')
              if issue_number(issue) and bot(issue.get('user')) and issue['state'] == 'open'}
    members = {venue for issue in issues.values() for pair in DUPLICATE.findall(issue.get('body') or '')
               for venue in pair}
    for comment in api.pages('/comments'):
        if issue_comment(comment) in issues and bot(comment.get('user')):
            members.update(venue for item in DUPLICATE_RECORD.findall(comment.get('body') or '') for venue in item[1:3])
    return members


def pair_claims(issues, threads):
    claims = defaultdict(set)
    for number, issue in issues.items():
        if not bot(issue.get('user')):
            continue
        for pair in DUPLICATE.findall(issue.get('body') or ''):
            claims[tuple(sorted(pair))].add(number)
        for comment in threads.get(number, []):
            if bot(comment.get('user')):
                for item in DUPLICATE_RECORD.findall(comment.get('body') or ''):
                    claims[tuple(sorted(item[1:3]))].add(number)
    return claims


def pair_receipts(issue, comments):
    records = []
    for comment in comments:
        if not bot(comment.get('user')) or not DUPLICATE_OWNER.search(comment['body']):
            continue
        markers = DUPLICATE_OWNER.findall(comment['body'])
        if (len(markers) != 1 or markers[0][0] != str(issue['id'])
                or comment['created_at'] != comment['updated_at']):
            raise ValueError('duplicate_owner_receipt_held')
        records.append((comment, *markers[0][1:]))
    if len({item[2] for item in records}) != len(records):
        raise ValueError('duplicate_owner_receipt_conflict')
    return sorted(records, key=lambda item: comment_order(item[0]))


def pair_binding(bundle, pair, comments):
    rows = {row['venue_id']: row for row in bundle['rows'] if row['venue_id'] in pair}
    snapshots = [listing_snapshot(rows[venue], bundle['locations'][venue]) for venue in pair]
    anchors = sorted({tag[3] for item in comments if bot(item.get('user'))
                      for tag in DUPLICATE_RECORD.findall(item['body'])})
    return digest([pair, snapshots, anchors])


def checked_pair_anchor(issue_id, pair, comment):
    parts = comment['body'].split('\n\n')
    if (not bot(comment.get('user')) or comment['created_at'] != comment['updated_at'] or len(parts) != 3):
        raise ValueError('The original duplicate finding is malformed')
    heading, finding, marker = parts
    if (heading != '### Duplicate evidence recorded' or marker !=
            f'<!-- bass-pin-duplicate-record:v1:{issue_id}:{pair[0]}:{pair[1]}:{digest([pair, finding])} -->'):
        raise ValueError('The original duplicate finding changed')
    lines = finding.splitlines()
    if (not lines or lines != sorted(set(lines))
            or any(not line.startswith('- ') or (line[2:] != PAIR_FINDING and not PAIR_CID.fullmatch(line[2:]))
                   for line in lines)):
        raise ValueError('The original duplicate finding contains unknown evidence')
    return {line[2:] for line in lines}


def bound_pair(workflow, number, *, allow_closed=False):
    api = workflow.api

    issue = api.request('GET', f'/{number}')
    comments = list(api.pages(f'/{number}/comments'))
    tags = DUPLICATE.findall(issue.get('body') or '')
    if (issue_number(issue) != number or not bot(issue.get('user'))
            or (issue['state'] != 'open' and not (allow_closed and issue['state'] == 'closed'
                and bot(issue.get('closed_by')) and issue.get('state_reason') == 'completed'))
            or len(tags) != 1 or len(set(tags[0])) != 2 or tags[0] != tuple(sorted(tags[0]))
            or case_identity(issue, comments)[0]
            or any(tag in issue['body'] for tag in ('<!-- bass-venue-review:', '<!-- bassbeermap-trading-review:'))):
        return None
    pair, = tags
    PinCases.check_pair_thread(issue, comments, pair)
    PinCases.pair_retry(issue, comments, '')
    issues = {item['number']: item for item in api.pages(query='state=all&') if issue_number(item)}
    threads = defaultdict(list)
    for item in api.pages('/comments'):
        if issue_comment(item) in issues:
            threads[issue_comment(item)].append(item)
    if pair_claims(issues, threads).get(pair) != {number}:
        return None
    rows = [row['venue_id'] for row in workflow.bundle['rows'] if row['venue_id'] in pair]
    if sorted(rows) != list(pair) or not set(pair) <= workflow.bundle['locations'].keys():
        return None
    return issue, comments, pair, pair_binding(workflow.bundle, pair, comments)


def pair_context(workflow, number, event=None, *, allow_closed=False):
    found = bound_pair(workflow, number, allow_closed=allow_closed)
    if not found:
        return None
    issue, comments, pair, binding = found
    reply = latest_owner(issue, comments)
    if (not reply or (event and not same_event(event, issue, reply))
            or any((item.get('user') or {}).get('id') == reply['user']['id'] and item['id'] > reply['id']
                   for item in comments)
            or not verified_original(workflow, issue, reply)):
        return None
    anchor = max(comment_order(item) for item in comments if
                 bot(item.get('user')) and DUPLICATE_RECORD.search(item['body']))
    if comment_order(reply) <= anchor:
        return None
    return issue, comments, pair, reply, binding


def pair_question(workflow, found):
    issue, comments, pair, _ = found
    rows = {row['venue_id']: row for row in workflow.bundle['rows'] if row['venue_id'] in pair}
    locations = workflow.bundle['locations']
    leads = duplicate_leads(workflow.bundle, workflow.registry, {}).get(pair, set())
    # Older threads may have the exact CID in their original bot evidence.
    # Reuse it only alongside the still-matching live premises.
    for comment in comments:
        if not bot(comment.get('user')):
            continue
        finding, _, _ = comment['body'].partition('\n\n<!-- bass-pin-duplicate-record:')
        heading, _, finding = finding.partition('\n\n')
        if (heading == '### Duplicate evidence recorded'
                and (str(issue['id']), *pair, digest([pair, finding])) in DUPLICATE_RECORD.findall(comment['body'])
                and PAIR_FINDING in leads):
            leads = leads | {line[2:] for line in finding.splitlines() if line.startswith('- ') and
                             PAIR_CID.fullmatch(line[2:])}
    cids = [match[1] for fact in sorted(leads) if (match := PAIR_CID.fullmatch(fact))]
    if not cids and PAIR_FINDING not in leads:
        return None
    listings = []
    for venue in pair:
        row, location = rows[venue], locations[venue]
        address = location.get('directions_address') or {}
        street = f'{literal(address["street"])}, ' if address.get('street') else ''
        listings.append(f'- **{literal(row["pub_name"])}**, {street}{literal(row["place_name"])}, '
                        f'{literal(row["postcode"])}. Saved pin `{location["lat"]}, {location["lng"]}`.')
    reason = ('The directory records the same saved point and street for both listings. '
              if PAIR_FINDING in leads else '')
    if cids:
        reason += 'Both listings are associated with ' + ', '.join(link('the same Maps business', cid_url(cid))
                                                                   for cid in cids) + '.'
    return ('### Owner decision — possible duplicate\n\n' + '\n'.join(listings) + '\n\n' + reason.strip()
            + '\n\nDo these entries describe one venue or two separate venues? Reply in your own words, '
              'or use **these are duplicates** or **keep separate**. Both listings stay published.')


def pair_listing_text(rows, pair):
    pubs = ' and '.join(plain(rows[venue]['pub_name'], 55) for venue in pair)
    towns = ' / '.join(dict.fromkeys(plain(rows[venue]['place_name'], 40) for venue in pair))
    venues = '\n'.join(f'- {literal(rows[venue]["pub_name"], 75)}, {literal(rows[venue]["postcode"])} · `{venue}`'
                       for venue in pair)
    marker = f'<!-- bass-pin-duplicate:v1:{pair[0]}:{pair[1]} -->'
    return f'{pubs} ({towns}) — possible duplicate', venues, marker


def pair_openings(title, generated_title):
    if title == PAIR_LEGACY_TITLE:
        return (PAIR_LEGACY_OPENING, PAIR_PREVIOUS_OPENING)
    if title == generated_title:
        return (PAIR_PREVIOUS_OPENING, PAIR_OPENING)
    return ()


def pair_presentation(bundle, found, question):
    issue, comments, pair, _ = found
    opening, separator, suffix = issue['body'].partition('\n\n')
    if (opening not in (PAIR_LEGACY_OPENING, PAIR_PREVIOUS_OPENING) or not separator
            or any((item.get('user') or {}).get('id') == OWNER_ID for item in comments)):
        return None
    rows = {row['venue_id']: row for row in bundle['rows'] if row['venue_id'] in pair}
    title, venues, marker = pair_listing_text(rows, pair)
    if opening not in pair_openings(issue['title'], title):
        return None
    anchors = [item for item in comments if bot(item.get('user')) and DUPLICATE_RECORD.search(item['body'])]
    if len(anchors) != 1 or comment_order(question) <= comment_order(anchors[0]):
        return None
    venue_text, _, evidence = suffix.partition('\n\n')
    finding, _, tail = evidence.partition('\n\n')
    facts = finding.splitlines()
    if (venue_text != venues or tail != marker or not facts or facts != sorted(set(facts))
            or any(fact != f'- {PAIR_FINDING}' and not (fact.startswith('- ') and PAIR_CID.fullmatch(fact[2:]))
                   for fact in facts)):
        return None
    fingerprint = digest([pair, finding])
    anchor = f'<!-- bass-pin-duplicate-record:v1:{issue["id"]}:{pair[0]}:{pair[1]}:{fingerprint} -->'
    if (anchors[0]['body'] != f'### Duplicate evidence recorded\n\n{finding}\n\n{anchor}'
            or issue_comment(question) != issue['number']):
        return None
    url = f'https://github.com/{REPOSITORY}/issues/{issue["number"]}#issuecomment-{question["id"]}'
    return (f'These listings may describe the same venue. See the {link("owner question", url)} and the latest '
            f'decision below. Both listings remain published.\n\n{suffix}')


def pair_notice_work(workflow, number, *, allow_mail):
    found = bound_pair(workflow, number)
    if not found:
        return None
    issue, comments, _, binding = found
    settled = pair_receipts(issue, comments)
    reply = latest_owner(issue, comments)
    if ((settled and settled[-1][1] == binding) or
            (reply and (not settled or settled[-1][2] != receipt_key(issue, reply)
                        or settled[-1][3] == 'proposed' or not verified_original(workflow, issue, reply)))
            or not (question := pair_question(workflow, found))):
        return None
    marker = f'<!-- bass-pin-pair-question:v1:{issue["id"]}:{binding} -->'
    body = f'{question}\n\n{marker}'
    prior = [item for item in comments if bot(item.get('user')) and
             (str(issue['id']), binding) in PAIR_QUESTION.findall(item['body'])]
    if prior and (len(prior) != 1 or prior[0]['body'] != body or
                  prior[0]['created_at'] != prior[0]['updated_at']):
        return None
    slot = delivery_slot(comments, digest([issue['id'], 'duplicate', binding]))
    labels = {label['name'] for label in issue.get('labels', [])}
    presentation = None
    if (prior and not settled and issue.get('locked') is False and type(issue.get('comments')) is int
            and 'Action required' in labels and not labels & {'Investigating', 'Blocked', 'Approved'}
            and type(issue.get('labels')) is list and len(labels) == len(issue['labels'])
            and all(isinstance(name, str) and name for name in labels)):
        presentation = pair_presentation(workflow.bundle, found, prior[0])
    return found, question, body, prior, slot, labels, bool(allow_mail and slot[2]), presentation


def repair_pair_presentation(workflow, found, body):
    issue = found[0]
    number = issue['number']
    try:
        if bound_pair(workflow, number) != found:
            return False
        workflow.assert_main()
        if (list(workflow.api.pages(f'/{number}/comments')) != found[1]
                or workflow.api.request('GET', f'/{number}') != issue):
            return False
        try:
            workflow.api.request('PATCH', f'/{number}', {'body': body})
        except OSError:
            # A lost response may still have applied the edit.
            pass
        actual = bound_pair(workflow, number)
    except (OSError, ValueError, RuntimeError, LookupError, TypeError):
        return False
    if not actual or actual[1:] != found[1:] or actual[0]['body'] != body:
        return False
    unchanged = (issue.keys() | actual[0].keys()) - {'body', 'updated_at'}
    return all(issue.get(key) == actual[0].get(key) for key in unchanged)


def pair_notice(workflow, number, *, allow_mail, notice_only=False, allow_presentation=False):
    work = pair_notice_work(workflow, number, allow_mail=allow_mail)
    if not work:
        return 'no-owner-decision-needed'
    found, question, body, prior, slot, labels, _, presentation = work
    issue = found[0]
    if not workflow.public():
        return 'superseded'
    if (notice_only or allow_presentation) and presentation:
        if not repair_pair_presentation(workflow, found, presentation):
            return 'pair-presentation-readback-held'
        status = slot[0] if not slot[2] else 'awaiting-original-owner-reply'
        return f'notice-{status}' if notice_only and not slot[2] else status
    if bound_pair(workflow, number) != found:
        return 'superseded'
    if not prior:
        workflow.assert_main()
        posted = workflow.api.request('POST', f'/{number}/comments', {'body': body})
        if (issue_comment(posted) != number or not bot(posted.get('user')) or posted['body'] != body):
            raise RuntimeError('Pair question receipt did not match')
    current = pair_notice_work(workflow, number, allow_mail=allow_mail)
    if not current or current[0][0]['id'] != issue['id'] or current[2] != body or not current[3]:
        return 'superseded'
    expected = labels - {'Investigating', 'Blocked', 'Approved'} | {'Action required'}
    if current[5] != labels:
        return 'superseded'
    if labels != expected:
        workflow.assert_main()
        result = workflow.api.request('PATCH', f'/{number}', {'labels': sorted(expected)})
        if (issue_number(result) != number or result['id'] != issue['id'] or result['body'] != issue['body']
                or {label['name'] for label in result['labels']} != expected):
            raise RuntimeError('Pair decision labels did not match')
    if allow_mail:
        def read_current():
            checked = pair_notice_work(workflow, number, allow_mail=False)
            if checked and checked[2] == body and checked[3] and checked[5] == expected:
                return checked[0][1]
            return None

        result = deliver_question(workflow, number, question, slot, read_current)
        return f'notice-{result}' if notice_only else result
    return 'awaiting-original-owner-reply'


def pair_reply(workflow, number, event):
    api = workflow.api

    def fetch():
        return pair_context(workflow, number, event, allow_closed=True)

    try:
        found = fetch()
        if not found:
            return 'duplicate-reply-held'
        issue, comments, pair, reply, binding = found
        scope = direct_intent(reply['body'])
        if not scope and re.fullmatch(r'(?:please )?(?:keep (?:them |both listings )?separate|'
                                     r'(?:these|they) are (?:two )?(?:separate|different) (?:venues|pubs|businesses))',
                                     reply['body'].strip().rstrip('.!'), re.I):
            scope = {'action': 'dismiss'}
        if not scope or scope['action'] not in ('duplicates', 'duplicate-survivor', 'dismiss'):
            return 'duplicate-reply-held'
        key = receipt_key(issue, reply)
        prior = pair_receipts(issue, comments)
        current = prior[-1] if prior and prior[-1][1] == binding else None
        interpreted = None
        if issue['state'] == 'closed':
            return 'already-recorded' if current and current[2:4] == (key, 'dismissed') else 'duplicate-reply-held'
        if not workflow.public() or fetch() != found:
            return 'duplicate-reply-held'
        workflow.assert_main()
        if current and current[2] == key:
            if current[3] != 'dismissed':
                return 'already-recorded'
            outcome, selected, message = 'dismissed', 'none', None
        elif any(item[2] == key for item in prior):
            return 'duplicate-reply-held'
        elif scope['action'] == 'dismiss':
            outcome, selected = 'dismissed', 'none'
            message = ('The owner chose to keep both directory listings. '
                       'Both listings remain as published.')
        elif scope['action'] == 'duplicates':
            if current and current[3] in ('proposed', 'confirmed'):
                return 'already-recorded'
            rows = {row['venue_id']: row for row in workflow.bundle['rows'] if row['venue_id'] in pair}
            options = '\n'.join(f'- {literal(rows[venue]["pub_name"])}, {literal(rows[venue]["place_name"])}, '
                                f'{literal(rows[venue]["postcode"])} · `{venue}`\n'
                                f'  Reply `Keep listing {venue} as the survivor` to keep this ID and '
                                'propose the other ID as an alias.'
                                for venue in pair)
            outcome, selected = 'proposed', 'none'
            message = ('Choose which of these two directory records should survive the proposed consolidation. '
                       'Both listings stay published while the choice is recorded and reviewed.\n\n' + options)
        else:
            selected = scope['venue']
            if selected not in pair:
                return 'duplicate-survivor-held'
            from bass_maps_interpretation import confirm_pair_offer, newer_interpretation

            interpreted = confirm_pair_offer(workflow, found, event)
            if (not interpreted and current and current[3] == 'proposed'
                    and comment_order(reply) > comment_order(current[0]) and not newer_interpretation(comments, current[0])):
                first = next((item for item in comments if receipt_key(issue, item) == current[2]), None)
                valid = (first and latest_owner(issue, [first]) == first
                         and direct_intent(first['body']) == {'action': 'duplicates'}
                         and verified_original(workflow, issue, first))
            else:
                valid = interpreted
            if not valid:
                return 'duplicate-survivor-held'
            alias = next(venue for venue in pair if venue != selected)
            outcome = 'confirmed'
            message = (f'The owner chose survivor `{selected}` and proposed alias `{alias}`. '
                       'The choice is recorded for directory review. Both listings remain published.')
            if interpreted:
                message += f' The options came from [this owner reply]({interpreted["html_url"]}).'
        if message:
            if fetch() != found:
                return 'superseded'
            workflow.assert_main()
            body = (f'{message}\n\n{link("Original owner reply", reply["html_url"])}\n\n'
                    f'<!-- bass-pin-duplicate-owner:v1:{issue["id"]}:{binding}:{key}:{outcome}:{selected} -->')
            if outcome == 'confirmed' and interpreted:
                from bass_maps_interpretation import post

                post(workflow, issue, body)
            else:
                posted = api.request('POST', f'/{number}/comments', {'body': body})
                if issue_comment(posted) != number or not bot(posted.get('user')) or posted.get('body') != body:
                    raise RuntimeError('Duplicate decision receipt did not match')
        if outcome != 'dismissed':
            if outcome == 'confirmed' and any(label['name'] == 'Action required' for label in issue.get('labels', [])):
                pair_labels(workflow, fetch(), 'Blocked')
            return 'duplicate-' + outcome
        latest = fetch()
        if not latest or latest[-1] != binding or pair_receipts(latest[0], latest[1])[-1][1:] != (
                binding, key, outcome, selected):
            return 'superseded'
        workflow.assert_main()
        labels = pair_labels(workflow, latest, None, close=True)
        closed = api.request('PATCH', f'/{number}', {'state': 'closed', 'state_reason': 'completed', 'labels': labels})
        if (issue_number(closed) != number or closed['id'] != issue['id']
                or (closed['state'], closed['state_reason']) != ('closed', 'completed')
                or {label['name'] for label in closed['labels']} != set(labels)):
            raise RuntimeError('Duplicate closure receipt did not match')
        exact = api.request('GET', f'/{number}')
        if any(exact.get(field) != closed.get(field) for field in ('id', 'body', 'state', 'state_reason', 'labels')):
            raise RuntimeError('Duplicate closure readback did not match')
        return 'closed'
    except (KeyError, TypeError, ValueError):
        return 'duplicate-reply-held'


def pair_labels(workflow, found, label, *, close=False):
    if not found:
        raise ValueError('Duplicate decision thread changed')
    issue = found[0]
    old = {item['name'] for item in issue.get('labels', [])}
    labels = sorted(old - {'Action required', 'Investigating', 'Blocked', 'Approved'} |
                    ({label} if label else set()))
    if not close and set(labels) != old:
        workflow.assert_main()
        result = workflow.api.request('PATCH', f'/{issue["number"]}', {'labels': labels})
        if (issue_number(result) != issue['number'] or result['id'] != issue['id']
                or result['body'] != issue['body'] or {item['name'] for item in result['labels']} != set(labels)):
            raise RuntimeError('Duplicate label readback failed')
    return labels


def proposal_for(workflow, row, location, panel):
    # Only one field can be authorised on the original issue at a time.
    from venue_owner_maps import NamedPlace

    point = panel['marker']
    place = NamedPlace(panel['cid'], panel['name'], panel['address'], point['lat'], point['lng'], panel['place_id'])
    address = address_from_panel(panel)
    listing = location.get('google_listing') or {}
    if different_directions(row, location, panel) and panel['street']:
        return 'postal_directions', dict(address=dict(address, named_place=digest(visitor_approval(
            place, allow_country_suffix=place.cid == accepted_cid(location))))), None
    if panel['postcode'] != row['postcode'] or not panel['street']:
        return None, {}, DIRECTORY_ADDRESS_HOLD
    if review := reviewed_building_gap(row, location, workflow.registry['venues'][row['venue_id']], panel):
        try:
            verify_within(workflow, row, location, panel)
        except MapsHold:
            return None, {}, VISITOR_HOLD
        return 'maps_point', dict(reviewed_pin=review), None
    if (not publishable_maps_point(workflow.root, row, point)
            or location.get('premises_precision') in ('building', 'site') or 'visitor_hint' in location):
        return None, {}, 'The move needs a premises or override review before a pin-only correction can be offered.'
    if not listing:
        return 'maps_link', dict(address=address, checked={place.cid: place}), None
    approval = visitor_approval(place, allow_country_suffix=True)
    if approval['google_link'] != listing:
        return None, {}, 'The panel and public Maps link need a common verified CID.'
    try:
        workflow.visitor(row, location, approval, LIVE_URL + '/')
    except MapsHold:
        return None, {}, VISITOR_HOLD
    return 'maps_point', dict(address=address, point=approval), None


def retained_premises_gap(row, location, entry, panel):
    """A small gap at the saved business supports a decision to retain its reviewed pin."""
    from bass_maps_owner_pin import same_destination

    pin = entry.get('verified_pin') or {}
    review = pin.get('premises_review') or {}
    listing = entry.get('google_listing') or {}
    precision = location.get('premises_precision')
    point = {axis: location[axis] for axis in ('lat', 'lng')}
    if (location.get('precision') != 'venue' or precision not in ('building', 'site')
            or review.get('precision') != precision or review.get('point') != point
            or review.get('venue_key') != entry.get('current_key') or not premises_review_valid(row, pin)
            or entry.get('google_marker_review') or entry.get('google_conflict')
            or any(approval.get('google_point') == point for approval in entry.get('maps_point_approvals', []))
            or not same_destination(row, location, entry, panel)
            or (norm(panel['name']) != norm(row['pub_name']) and panel['name'] != listing.get('matched_name'))
            or panel['postcode'] != row['postcode'] or different_directions(row, location, panel)
            or secondary_disagreements(row, location, entry)
            or not PIN_REVIEW_METRES < distance_metres(location, panel['marker']) <= 50
            or (panel['street'] and (precision != 'building' or not street_parts(panel['street'])
                                   or not street_parts(panel['street'])[0] or reviewed_building_pin(location, entry)))):
        return None
    return review


def same_retention_panel(previous, current):
    """Only the exact optional country suffix may differ on the same checked panel."""
    return bool(previous and current and
                dict(previous, address=previous['address'].removesuffix(', United Kingdom')) ==
                dict(current, address=current['address'].removesuffix(', United Kingdom')))


def verify_within(workflow, row, location, panel):
    from venue_owner_maps import NamedPlace

    point = panel['marker']
    place = NamedPlace(panel['cid'], panel['name'], panel['address'], point['lat'], point['lng'], panel['place_id'])
    approval = visitor_approval(place, allow_country_suffix=True)
    if approval['google_link'] != location['google_listing']:
        raise MapsHold('google-primary-ambiguous-visitor-link-mismatch')
    workflow.visitor(row, location, approval, LIVE_URL + '/')


class PinCases(Intake):
    def __init__(self, workflow, identity, *, write, allow_mail):
        super().__init__(workflow.api, {'source': workflow.head, 'release': identity['release_id'], 'cases': []},
                         (identity, workflow.bundle, workflow.registry))
        self.workflow, self.write, self.allow_mail = workflow, write, allow_mail
        self.check_main()
        self.census()
        self.pair_claims = pair_claims(self.issues, self.comments)

    def pair_scope(self, pair, leads):
        return digest([pair, sorted(leads), [evidence_scope(self.rows[venue], self.bundle['locations'][venue],
                                                             self.registry['venues'][venue]) for venue in pair]])

    def investigations(self, day):
        """Return live held venues, named/pair retry cohorts and their case numbers."""
        held = {venue for venue, kind in self.conflicts if kind == 'named-listing'}
        named, pairs = {}, {}
        link_followups = set(self.link_followups())
        static_leads = duplicate_leads(self.bundle, self.registry, {})
        for pair, numbers in self.pair_claims.items():
            if any(self.issues[number]['state'] == 'open' for number in numbers):
                held.update(pair)
                if len(numbers) != 1 or len(set(pair)) != 2 or not set(pair) <= self.rows.keys():
                    for number in numbers:
                        pairs[number] = (pair, 'pair-binding-held', None)
                    continue
                number, = numbers
                issue = self.issues[number]
                try:
                    comments = self.comments.get(number, [])
                    self.check_pair_thread(issue, comments, pair)
                    if (owner := pair_receipts(issue, comments)) and owner[-1][1] == pair_binding(self.bundle, pair, comments):
                        pairs[number] = (pair, 'owner-decision-recorded', None)
                        continue
                    if pair_question(self.workflow, (issue, comments, pair, None)):
                        pairs[number] = (pair, 'owner-decision-ready', None)
                        continue
                    leads = static_leads.get(pair, set())
                    scope = self.pair_scope(pair, leads)
                    record = self.pair_retry(issue, comments, scope)
                    pairs[number] = (pair, self.cohort(record, day), record)
                except (ValueError, KeyError, TypeError):
                    pairs[number] = (pair, 'pair-binding-held', None)
        for (venue, kind), numbers in self.index.items():
            if kind != 'named-listing' or venue not in self.rows:
                continue
            if len(numbers) != 1 or (venue, kind) in self.conflicts:
                held.add(venue)
                continue
            number, = numbers
            issue = self.issues[number]
            if issue['state'] != 'open':
                continue
            comments = self.comments.get(number, [])
            try:
                self.check_thread(issue, comments)
                states = journal_states(issue, comments, venue)
                state = states[-1] if states else {}
                if state.get('status') in ('scheduled', 'retained_readback', 'complete'):
                    held.add(venue)
                    continue
                if state.get('direct_directions') or state.get('direct_decision'):
                    held.add(venue)
                    continue
                revalidating = bool(state.get('question') and state.get('google_revalidation')
                                    and (state['question'].get('proposal') or {}).get('pin_review'))
                if not state.get('pin_review') or state.get('question') and not revalidating:
                    continue
                held.add(venue)
                if (not case_identity(issue, comments)[2] or any(venue in pair for pair, _, _ in pairs.values())
                        or venue in link_followups):
                    named[number] = (venue, 'separate-route-held', None)
                    continue
                owner = latest_owner(issue, comments)
                if owner and not revalidating and (
                              (state.get('last_owner_disposition') or {}).get('owner') != receipt_key(issue, owner)
                              or not verified_original(self.workflow, issue, owner)):
                    named[number] = (venue, 'owner-history-held', None)
                    continue
                scope = evidence_scope(self.rows[venue], self.bundle['locations'][venue], self.registry['venues'][venue])
                if revalidating:
                    scope = digest([scope, 'revalidate', state['question']['id']])
                record = journal_retry(states, scope)
                named[number] = (venue, self.cohort(record, day), record)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                held.add(venue)
                named[number] = (venue, 'case-read-held', None)
        return held, named, pairs

    @staticmethod
    def cohort(record, day):
        if due(record, day):
            return 'due'
        return 'exhausted' if record['attempts'] >= MAX_ATTEMPTS else 'not-due'

    def link_followups(self):
        for (venue, kind), numbers in sorted(self.index.items()):
            if kind != 'named-listing' or len(numbers) != 1 or venue not in self.rows or (venue, kind) in self.conflicts:
                continue
            issue = self.issues[numbers[0]]
            if issue['state'] != 'open':
                continue
            try:
                comments = self.comments.get(issue['number'], [])
                self.check_thread(issue, comments)
                states = journal_states(issue, comments, venue)
            except (ValueError, KeyError, TypeError):
                continue
            state = states[-1] if states else {}
            pin = state.get('pin_review') or {}
            decision = state.get('last_owner_disposition') or {}
            if (pin and state['status'] == 'publisher_review' and decision.get('field') == 'maps_link'
                    and decision['action'] == 'published' and pin.get('link') != accepted_cid(self.bundle['locations'][venue])):
                yield venue

    def live_thread(self, number, key, *, allow_locked=False):
        issue, comments, anchored, body = super().live_thread(number, key)
        self.check_thread(issue, comments, allow_locked=allow_locked)
        return issue, comments, anchored, body

    @staticmethod
    def check_thread(issue, comments, *, allow_locked=False):
        if ((issue.get('locked') and not allow_locked) or issue.get('comments', len(comments)) != len(comments)
                or len({item['id'] for item in comments}) != len(comments)
                or any(bot(item.get('user')) and item['created_at'] != item['updated_at']
                       and any(token in item['body'] for token in (
                           '<!-- bass-maps-audit-evidence:', '<!-- bass-maps-audit-record:', '<!-- bass-maps-followup:',
                           '<!-- bass-pin-panel-lead:')) for item in comments)):
            raise ValueError('pin_case_thread_held')

    def mail_readback(self, number, expected, venue, pin):
        # Scope the read to the original issue even when the repository-wide
        # case lookup did not return it. Only mail may reserve and send.
        try:
            issue, comments, anchored, _ = self.live_thread(number, (venue, 'named-listing'), allow_locked=True)
            if issue['state'] != 'open' or issue.get('locked'):
                return 'superseded'
            states = journal_states(issue, comments, venue)
            if not anchored or not states or states[-1]['revision'] < expected['revision']:
                return 'delivery-readback-unconfirmed'
            current = (issue, states[-1], comments, self.rows[venue], self.bundle['locations'][venue],
                       self.registry['venues'][venue])
            question = expected['question']
            if not mail_current(self.workflow, current, question, expected_pin=pin):
                return 'superseded'
            return mail_slot(current, question)[0]
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError):
            return 'delivery-readback-unconfirmed'

    def mail_question(self, issue, state, venue, comparison):
        number, question = issue['number'], state['question']
        pin = (issue['id'], state['pin_review']['fingerprint'])
        comparison['delivery_binding'] = digest([*pin, question['id']])
        result = mail(self.workflow, number, question, expected_pin=pin)
        if result == 'awaiting-public-readback':
            return 'delivery-readback-unconfirmed'
        if result != 'superseded':
            return result
        for delay in (0.25, 0.75):
            sleep(delay)
            self.check_main()
            status = self.mail_readback(number, state, venue, pin)
            if status == 'delivery-readback-unconfirmed':
                continue
            if status != 'available':
                return status
            if not self.workflow.public(refresh=True):
                return 'delivery-readback-unconfirmed'
            result = mail(self.workflow, number, question, expected_pin=pin)
            if result == 'awaiting-public-readback':
                return 'delivery-readback-unconfirmed'
            if result != 'superseded':
                return result
        self.check_main()
        status = self.mail_readback(number, state, venue, pin)
        return 'delivery-pending' if status == 'available' else status

    def create(self, key, row, location, fingerprint, report):
        venue, kind = key
        title = f'{plain(row["pub_name"], 120)} — check the Maps marker'
        evidence = f'<!-- bass-maps-audit-evidence:v1:{venue}:{kind}:{fingerprint} -->'
        release = self.payload['release']
        body = (f'**Published listing.** {literal(row["pub_name"])}, {literal(row["place_name"])}, '
                f'{literal(row["postcode"])}. Pin `{location["lat"]}, {location["lng"]}`. '
                f'{link("Directory release", RELEASE_LINK)}\n\n{report}\n\n{AUDIT_END}\n\n'
                f'<!-- bass-pin-panel-review:v1:{release} -->\n\n{evidence}\n'
                f'<!-- bass-maps-audit-case:{venue}:{kind} -->')
        self.check_main()
        issue = self.api.request('POST', '', {'title': title, 'body': body})
        number = issue_number(issue)
        if not number or not bot(issue.get('user')) or issue.get('title') != title or issue.get('body') != body:
            raise ValueError('pin_issue_creation_receipt_mismatch')
        self.index[key] = [number]
        self.issues[number] = issue
        return number

    def lead(self, issue, comments, fingerprint, report):
        if any(bot(comment.get('user')) and fingerprint in LEAD.findall(comment['body']) for comment in comments):
            return 'unchanged'
        if self.write:
            self.comment(issue['number'], f'{report}\n\n<!-- bass-pin-panel-lead:v1:{fingerprint} -->')
        return 'recorded-lead' if self.write else 'would-record-lead'

    def named(self, venue, result, duplicate, *, delivery=None, day=None, scheduled=False, targeted=False):
        key = (venue, 'named-listing')
        numbers = self.index.get(key, [])
        if key in self.conflicts or len(numbers) > 1:
            return None, 'case-identity-held'
        row = self.rows[venue]
        location, entry = self.bundle['locations'][venue], self.registry['venues'][venue]
        binding = signatures(row, location)['binding_signature']
        if not material(result) and not numbers:
            return None, 'no-case'
        if duplicate and not numbers:
            return None, 'duplicate-investigation'
        panel = result.get('panel')
        problem = result.get('problem')
        outcome = result['status']
        field, kwargs, hold = None, {}, None
        if duplicate:
            hold = 'Resolve the linked duplicate investigation before assessing a change for this listing.'
        elif outcome == 'gap':
            field, kwargs, hold = result['proposal']
        fingerprint = digest([binding, location.get('google_listing'), location.get('directions_address'),
                              panel, problem, outcome, hold])
        report = self.report(result, hold)
        if not numbers:
            if delivery:
                return None, 'superseded'
            if not self.write:
                return None, 'would-ask-' + field if field else 'would-open-investigation'
            number = self.create(key, row, location, fingerprint, report)
        else:
            number, = numbers
        issue, comments, anchored, body = self.live_thread(number, key)
        if not anchored:
            if delivery:
                return number, 'delivery-readback-unconfirmed'
            if (issue['state'] != 'open' or not body or
                    not re.search(TRAILER, issue.get('body') or '') or comments):
                return number, 'case-anchor-held'
            if not self.write:
                return number, 'would-recover-anchor'
            evidence, = body
            self.evidence_comment(issue, key, 'Exact panel review case opened.\n\n'
                                  f'<!-- bass-maps-audit-evidence:v1:{venue}:{key[1]}:{evidence} -->')
            issue, comments, anchored, body = self.live_thread(number, key)
        states = journal_states(issue, comments, venue)
        previous = states[-1] if states else None
        from bass_maps_interpretation import blocks

        if blocks(issue, comments, previous):
            return number, 'reply-preserved'
        pin = (previous or {}).get('pin_review') or {}
        owner = latest_owner(issue, comments)
        question = (previous or {}).get('question')
        found = (issue, previous, comments, row, location, entry)
        closed = issue['state'] == 'closed'
        if (previous or {}).get('direct_directions'):
            return number, 'readback-preserved'
        if direct := (previous or {}).get('direct_decision'):
            prior_panels = [panel_fact(item) for item in (previous.get('google_primary') or {}).get('panels', [])]
            fact = panel_fact(panel) if panel else None
            new_panel = bool(fact and fact not in prior_panels and not any(
                item[1] == fact[0] and item[2] == fact[1] and item[3:5] == fact[4:]
                and (not item[5] or item[5] == fact[3]) for item in previous['material']))
            if new_panel:
                saved = location.get('google_listing') or {}
                new_panel = (material(result) or bool(panel.get('postcode') and different_directions(row, location, panel))
                             or bool(saved and panel.get('link') != saved.get('maps_url')
                                     and (not saved.get('place_id') or panel.get('place_id') != saved['place_id'])))
            live = listing_snapshot(row, location)
            if direct['listing'] == live and not new_panel:
                return number, 'closed-preserved' if closed else 'unchanged'
            if (field == 'maps_point' and previous['fields']['maps_point'] == 'owner_retained'
                    and direct['listing'][4] == live[4]
                    and (not new_panel or not new_point(previous, fact[4:]))):
                field, kwargs = None, {}
        if duplicate:
            return number, 'duplicate-investigation'
        if (previous and not closed and (previous['status'] == 'complete'
                                         or scheduled and previous['status'] == 'scheduled')):
            return number, 'legacy-case-preserved'
        scope = evidence_scope(row, location, entry)
        record = journal_retry(states, scope)
        question_record = (journal_retry(states, digest([scope, 'revalidate', question['id']]))
                           if question else None)
        decision = (previous or {}).get('last_owner_disposition') or {}
        prior_panel = (previous or {}).get('google_primary') or {}
        retention_question = ((question or {}).get('proposal') or {}).get('premises_retention')
        prior_panels = prior_panel.get('panels', [])
        prior_named = prior_panels[0] if len(prior_panels) == 1 else None
        same_panel = same_retention_panel(prior_named, panel)
        ready = (not closed and not question and previous and previous['status'] == 'publisher_review'
                 and previous['binding'] == binding and not previous['material'] and previous['visits'] == 0
                 and (previous['fields']['maps_point'] not in SETTLED
                      or previous['fields']['maps_point'] == 'approved_saved_point' and decision.get('field') != 'maps_point')
                 and prior_panel.get('outcome') == 'google_primary_conflict'
                 and prior_panel.get('problems') == [] and prior_panel.get('current') == published_details(row, location)
                 and prior_named and pin.get('link') == prior_named['cid']
                 and record and previous.get('investigation') == record and record['outcome'] == 'conflict'
                 and (targeted and record['attempts'] == MAX_ATTEMPTS or scheduled and due(record, day)))
        if (ready and (problem or outcome != 'gap' or not same_panel)
                and retained_premises_gap(row, location, entry, prior_named)):
            return number, 'investigation-held'
        if retention_question and (outcome != 'gap' or not same_panel):
            field, kwargs = None, {}
        if same_panel:
            prior_fingerprint = digest([binding, location.get('google_listing'), location.get('directions_address'),
                                        prior_named, None, 'gap', hold])
        else:
            prior_fingerprint = None
        if (not closed and not field and panel and not problem and outcome == 'gap' and previous
                and not previous['material'] and previous['visits'] == 0 and previous['binding'] == binding
                and not observed_cids(previous) - {panel['cid']}
                and not any(previous.get(key) for key in ('readback_failure', 'evidence_failure', 'retained_readback'))
                and same_panel
                and (retention_question or ready and prior_panel.get('reasons') == [hold]
                     and pin.get('fingerprint') == prior_fingerprint)
                and (review := retained_premises_gap(row, location, entry, panel))):
            try:
                verify_within(self.workflow, row, location, panel)
            except MapsHold:
                if not question:
                    return number, 'investigation-held'
                hold = VISITOR_HOLD
            else:
                if retention_question and retention_question != digest(review):
                    return number, 'superseded'
                field, kwargs, hold = 'maps_point', {'premises_retention': review}, None
            fingerprint = digest([prior_fingerprint if retention_question else fingerprint, 'premises-retention', review, hold])
        if (closed and not question and previous and previous['status'] == 'complete'
                and (kwargs.get('reviewed_pin') or panel and retained_premises_gap(row, location, entry, panel))
                and previous['binding'] == binding and not previous['material']
                and all(value in SETTLED for value in previous['fields'].values())
                and decision.get('field') == 'maps_point' and decision.get('action') == 'retained'
                and owner and decision.get('owner') == receipt_key(issue, owner)
                and verified_original(self.workflow, issue, owner)
                and previous['fields']['maps_point'] == 'owner_retained'
                and same_panel and not prior_panel.get('problems')
                and prior_panel.get('current') == published_details(row, location)
                and not observed_cids(previous) - {panel['cid']}
                and any(prior['binding'] == binding
                        and ((proposal := (prior.get('question') or {}).get('proposal') or {}).get('premises_retention')
                             or proposal.get('review_only') and prior_named == panel)
                        and proposal.get('evidence') == digest(prior_named) for prior in states)):
            return number, 'closed-preserved'
        new_exact = bool(panel and panel.get('postcode') and panel not in prior_panel.get('panels', []))
        if closed and decision.get('action') == 'published':
            return number, self.lead(issue, comments, fingerprint, report) if new_exact and material(result) else 'closed-preserved'
        link_followup = (decision.get('field') == 'maps_link' and decision.get('action') == 'published'
                         and pin.get('link') != accepted_cid(location))
        if (scheduled and pin and not closed and not question and not link_followup and not new_exact and not due(record, day)):
            return number, 'investigation-held'
        if (scheduled and question and previous.get('google_revalidation') and not due(question_record, day)):
            return number, 'investigation-held'
        if field and previous:
            if observed_cids(previous) - {panel['cid']}:
                hold = 'The publisher needs to resolve the other named Maps candidates on this issue.'
            if (previous['binding'] == binding and previous['fields']['maps_point'] == 'retained_reviewed_point'
                    and any(item[1] == panel['cid'] and item[3:5] == [panel['marker']['lat'], panel['marker']['lng']]
                            for item in previous['material'] if len(item) >= 5)):
                hold = 'The existing review retained this pin against the same Google marker.'
            if hold:
                field, kwargs = None, {}
                fingerprint = digest([fingerprint, hold])
                report = self.report(result, hold)

        if delivery and (closed or not question or not field or previous.get('google_revalidation')
                         or pin.get('fingerprint') != fingerprint
                         or digest([issue['id'], fingerprint, question['id']]) != delivery):
            return number, 'superseded'
        if not material(result) and not pin and not re.search(TRAILER, issue['body']):
            return number, 'legacy-case-preserved'
        comparison_resolved = (question and (question.get('proposal') or {}).get('action') == 'compare' and new_exact
                               and outcome == 'within' and not material(result)
                               and len(prior_panel.get('panels', [])) == 1
                               and prior_panel['panels'][0]['cid'] == panel['cid']
                               and authenticated_reply(self.workflow, found) is None)
        if question and not comparison_resolved and (not pin or not (question.get('proposal') or {}).get('pin_review')):
            return number, self.lead(issue, comments, fingerprint, report) if new_exact and material(result) else 'legacy-question-preserved'
        if not closed and question and outcome != 'within' and not field:
            problem = result.get('problem') or {'kind': 'ambiguous', 'reason': hold or 'incomplete-panel'}
            prior_hold = previous.get('google_revalidation') or {}
            changed_hold = prior_hold.get('fingerprint') != fingerprint
            changes = {}
            if changed_hold:
                changes['google_revalidation'] = {'at': result['at'], 'problem': problem,
                                                  'fingerprint': fingerprint}
            if day is not None:
                question_scope = digest([scope, 'revalidate', question['id']])
                retry = advance(question_record, question_scope, day, self.held_outcome(result, hold))
                if retry != question_record:
                    changes['investigation'] = retry
            if not changes:
                return number, 'unchanged-held-question'
            if self.write:
                if self.live_thread(number, key)[:2] != (issue, comments):
                    return number, 'superseded'
                update(self.workflow, found, checkpoint=not changed_hold, **changes)
            return number, 'held-question' if self.write else 'would-hold-question'
        if previous and previous['status'] == 'retained_readback':
            return number, self.lead(issue, comments, fingerprint, report) if material(result) else 'readback-preserved'
        changed = pin.get('fingerprint') != fingerprint
        if not changed and not (closed and previous.get('reopen')):
            if question and field and previous.get('google_revalidation'):
                if not self.write:
                    return number, 'would-restore-original-question'
                if self.live_thread(number, key)[:2] != (issue, comments):
                    return number, 'superseded'
                previous = update(self.workflow, found, google_revalidation=None, investigation=None)
            if question and authenticated_reply(self.workflow, found) is not None:
                return number, 'reply-preserved'
            if question and field and self.write and self.allow_mail:
                return number, self.mail_question(issue, previous, venue, result)
            if question and field and not self.write and mail_slot(found, question)[2]:
                return number, 'would-retry-mail'
            if (self.write and day is not None and not closed and not question and pin
                    and previous['status'] == 'publisher_review'
                    and (not owner or decision.get('owner') == receipt_key(issue, owner)
                         and verified_original(self.workflow, issue, owner))):
                retry = advance(record, scope, day, self.held_outcome(result, hold))
                if retry != record:
                    if self.live_thread(number, key)[:2] != (issue, comments):
                        return number, 'superseded'
                    update(self.workflow, found, checkpoint=True, investigation=retry)
            return number, 'unchanged'
        if question and authenticated_reply(self.workflow, found) is not None:
            return number, self.lead(issue, comments, fingerprint, report) if changed else 'reply-preserved'

        settled = (previous or {}).get('last_owner_disposition') or {}
        old_owner = owner and settled.get('owner') == receipt_key(issue, owner)
        may_reopen = (bot(issue.get('closed_by')) and issue.get('state_reason') == 'completed' and previous
                      and (previous.get('reopen') or previous['status'] == 'complete')
                      and (not owner or old_owner and verified_original(self.workflow, issue, owner)))
        if closed and (not may_reopen or not material(result)):
            return number, self.lead(issue, comments, fingerprint, report) if material(result) else 'closed-preserved'
        if owner and not old_owner:
            return number, self.lead(issue, comments, fingerprint, report) if material(result) else 'owner-history-preserved'
        archive = (previous or {}).get('google_reassessment')
        if closed and number in CLOSED_REASSESSMENT and not archive:
            if not reassessment_context(self.workflow, number):
                return number, self.lead(issue, comments, fingerprint, report)
            archive = dict(original=CLOSED_REASSESSMENT[number], release=digest([row, location, entry]),
                           closed_at=issue['closed_at'])

        if not changed:
            if self.write:
                self.reopen(issue, comments, key)
                if question and field and self.allow_mail:
                    return number, self.mail_question(issue, previous, venue, result)
            return number, 'reopened' if self.write else 'would-reopen'
        return number, self.assess(found, states, binding, fingerprint, result, field, kwargs, hold, archive,
                                   day=day, scope=scope, record=record)

    def reopen(self, issue, comments, key):
        if self.live_thread(issue['number'], key)[:2] != (issue, comments):
            raise ValueError('pin_case_changed_before_reopen')
        self.check_main()
        response = self.api.request('PATCH', f'/{issue["number"]}', {'state': 'open'})
        if issue_number(response) != issue['number'] or response['id'] != issue['id'] or response['state'] != 'open':
            raise ValueError('pin_case_reopen_receipt_mismatch')

    @staticmethod
    def held_outcome(result, hold):
        if hold == VISITOR_HOLD:
            return 'technical'
        return result['status'] if result['status'] in ('technical', 'unavailable', 'ambiguous', 'partial') else 'conflict'

    def assess(self, found, states, binding, fingerprint, result, field, kwargs, hold, archive, *, day, scope, record):
        issue, previous, comments, row, location, entry = found
        venue, number = row['venue_id'], issue['number']
        key = (venue, 'named-listing')
        facts = [venue, binding, None, 0, []]
        state = previous or dict(initial_state(issue, facts, row, location, entry, None), revision=0)
        fields, basis, _, postcodes = field_decisions(facts, row, location, entry)
        if previous and previous['binding'] == binding:
            protected_point = fields['maps_point'] == 'approved_saved_point'
            fields.update(previous['fields'])
            if protected_point and fields['maps_point'] != 'owner_retained':
                fields['maps_point'] = 'approved_saved_point'
        else:
            fields.update(postal_directions='source_preserved', maps_name='evidence_retained',
                          maps_link='evidence_retained')
        generation = digest(['pin-review', binding, fingerprint])
        prospective = dict(state, generation=generation, binding=binding)
        current = (issue, prospective, comments, row, location, entry)
        panel = result.get('panel')
        question = None
        if panel and material(result) and not observed_cids(state) - {panel['cid']}:
            if field in ('maps_link', 'maps_point'):
                if field == 'maps_link' and fields['maps_link'] != 'owner_retained':
                    question = make_question(current, field, **kwargs, pin_review=True)
                elif (kwargs.get('reviewed_pin') or kwargs.get('premises_retention')) and fields['maps_point'] not in {
                        'owner_retained', 'retained_reviewed_point', 'exact_visitor_readback'}:
                    question = make_question(current, field, **kwargs, pin_review=True,
                                             observation=dict(panel=panel, at=result['at']))
                    fields['maps_point'] = 'checked_marker_disagreement'
                    if kwargs.get('premises_retention'):
                        for settled_field, decision in (('maps_name', 'primary_agrees'), ('maps_link', 'evidence_retained'),
                                                        ('postal_directions', 'primary_agrees')):
                            if fields[settled_field] not in SETTLED:
                                fields[settled_field] = decision
                elif field == 'maps_point' and (fields['maps_point'] not in
                        {'approved_saved_point', 'retained_reviewed_point', 'exact_visitor_readback'}
                        and (fields['maps_point'] != 'owner_retained'
                             or new_point(state, [panel['marker']['lat'], panel['marker']['lng']]))):
                    question = make_question(current, field, **kwargs, pin_review=True)
                if question and fields['maps_point'] not in {'approved_saved_point', 'retained_reviewed_point',
                                                              'exact_visitor_readback'}:
                    fields['maps_point'] = 'checked_marker_disagreement'
            elif hold in (None, VISITOR_HOLD) or not previous:
                question = panel_question(current, panel, result['at'], fields)
        if question:
            field = question['field']
        if question and prior_proposal(states, binding, question):
            if question['proposal'].get('review_only'):
                fields['maps_point'] = 'approved_saved_point'
            question = None
            hold = 'The same proposal is already in this issue history. Fresh evidence is needed.'
        status = result['status']
        protects_point = fields['maps_point'] in {
            'owner_retained', 'approved_saved_point', 'retained_reviewed_point', 'exact_visitor_readback'}
        if status == 'within' and not protects_point and not question:
            fields['maps_point'] = 'primary_agrees'
        elif not protects_point and not question:
            fields['maps_point'] = 'checked_marker_disagreement' if material(result) else 'check_marker'
        if field == 'maps_link' and question:
            fields['maps_link'] = 'checked_destination_change'
        reasons = [hold or (f'The exact named marker is {result["metres"]:.2f} m from the saved pin.'
                            if status == 'gap' else 'The panel does not yet support a pin decision.')]
        complete = (status == 'within' and all(value in SETTLED for value in fields.values())
                    and not (state.get('google_material_hold') and not state.get('pin_review'))
                    and not (state['material'] or previous and previous['binding'] != binding)
                    and not observed_cids(state) - {(result.get('panel') or {}).get('cid')}
                    and not (state.get('readback_failure') or state.get('retained_readback')))
        if complete:
            reasons = ['The identity-bound Google marker is within 10 metres of the published pin.']
        assessment = 'owner_question' if question else 'complete' if complete else 'publisher_review'
        report = dict(at=result['at'], current=published_details(row, location),
                      panels=[result['panel']] if result.get('panel') else [],
                      problems=[result['problem']] if result.get('problem') else [],
                      outcome=('owner_question' if question else 'complete' if complete else
                               'google_primary_' + self.held_outcome(result, hold)),
                      reasons=reasons, supplementary=[], supplementary_urls=[])
        if not self.write:
            return 'would-ask-' + field if question else 'would-close' if complete else 'would-record-investigation'
        if self.live_thread(number, key)[:2] != (issue, comments):
            return 'superseded'
        changes = dict(pin_review={'fingerprint': fingerprint, 'link': accepted_cid(location)}, generation=generation, basis=basis,
                       binding=binding, status=assessment, question=question, fields=fields, postcodes=postcodes,
                       google_primary=report, google_material_hold=bool(material(result) or
                           assessment == 'publisher_review' and state.get('google_material_hold')), google_revalidation=None,
                       due=None, reopen=issue['state'] == 'closed', evidence_failure=None, evidence_retention=None)
        if state.get('direct_decision'):
            changes['direct_decision'] = None
        if archive:
            changes['google_reassessment'] = archive
        if day is not None:
            changes['investigation'] = (advance(record, scope, day, self.held_outcome(result, hold))
                                        if assessment == 'publisher_review' else None)
        updated = update(self.workflow, (issue, state, comments, row, location, entry), **changes)
        if issue['state'] == 'closed':
            current, refreshed, _, _ = self.live_thread(number, key)
            if (current['id'] != issue['id'] or current['state'] != 'closed'
                    or refreshed[:-1] != comments or journal_states(current, refreshed, venue)[-1] != updated):
                return 'superseded'
            self.reopen(current, refreshed, key)
        if complete:
            return close(self.workflow, number, updated)
        if question and self.allow_mail:
            return self.mail_question(issue, updated, venue, result)
        return 'owner-question' if question else 'investigating'

    @staticmethod
    def report(result, hold):
        evidence = result.get('panel') or (result.get('problem') or {}).get('observation', {})
        marker = evidence.get('marker')
        detail = f'Checked at {result["at"]}. Outcome {result["status"]}.'
        if marker:
            description = 'marker' if (result.get('panel') or {}).get('postcode') else 'unverified marker'
            detail += (f' {literal(evidence.get("name"))} at {literal(evidence.get("address"))}, '
                       f'{description} `{marker["lat"]}, {marker["lng"]}`, {result["metres"]:.2f} m from the saved pin.')
            if evidence.get('cid'):
                detail += ' ' + link('Google Maps CID', f'https://www.google.com/maps?cid={evidence["cid"]}') + '.'
        return (f'### Named Maps panel review\n\n{detail}\n\n'
                f'{hold or "The publisher will review the evidence and post any supported decision on this issue."} '
                'No reply is needed until a decision is posted.')

    @staticmethod
    def check_pair_thread(issue, comments, pair):
        PinCases.check_thread(issue, comments)
        records = {tag for comment in comments if bot(comment.get('user'))
                   for tag in DUPLICATE_RECORD.findall(comment['body'])}
        if (DUPLICATE.findall(issue['body']) != [pair] or not records
                or any(item[:3] != (str(issue['id']), *pair) for item in records)
                or any(issue_comment(comment) != issue['number'] or
                       (bot(comment.get('user')) and comment['created_at'] != comment['updated_at']
                        and (DUPLICATE_RECORD.search(comment['body']) or DUPLICATE_CHECK.search(comment['body'])))
                       for comment in comments)):
            raise ValueError('duplicate_case_binding_changed')

    @staticmethod
    def pair_retry(issue, comments, scope):
        history = []
        for comment in sorted(comments, key=lambda item: item['id']):
            if not bot(comment.get('user')):
                continue
            for issue_id, binding, day, attempts, outcome in DUPLICATE_CHECK.findall(comment['body']):
                if issue_id != str(issue['id']):
                    raise ValueError('duplicate_check_binding_changed')
                prior = retry_record(history, binding)
                record = dict(scope=binding, day=day, attempts=int(attempts), outcome=outcome)
                if record != advance(prior, binding, date.fromisoformat(day), outcome):
                    raise ValueError('duplicate_check_sequence_changed')
                history.append(record)
        return retry_record(history, scope)

    def recheck_pair(self, number, pair, results, day):
        if any(results.get(venue, {}).get('status', 'unreached') == 'unreached' for venue in pair):
            return 'duplicate-investigating'
        issue = self.api.request('GET', f'/{number}')
        comments = list(self.api.pages(f'/{number}/comments'))
        if (number != issue_number(issue) or issue['id'] != self.issues[number]['id']
                or not bot(issue.get('user')) or issue['state'] != 'open' or self.pair_claims[pair] != {number}):
            return 'duplicate-case-identity-held'
        self.check_pair_thread(issue, comments, pair)
        from bass_maps_interpretation import blocks

        if blocks(issue, comments):
            return 'reply-preserved'
        if (owner := pair_receipts(issue, comments)) and owner[-1][1] == pair_binding(self.bundle, pair, comments):
            return 'duplicate-already-recorded'
        if pair_question(self.workflow, (issue, comments, pair, None)):
            if self.write:
                pair_notice(self.workflow, number, allow_mail=self.allow_mail)
            return 'duplicate-already-recorded'
        scope = self.pair_scope(pair, duplicate_leads(self.bundle, self.registry, {}).get(pair, set()))
        prior = self.pair_retry(issue, comments, scope)
        statuses = {results[venue]['status'] for venue in pair}
        outcome = next((kind for kind in ('technical', 'unavailable') if kind in statuses), 'duplicate')
        record = advance(prior, scope, day, outcome)
        if record == prior:
            return 'duplicate-already-recorded'
        if (self.api.request('GET', f'/{number}') != issue
                or list(self.api.pages(f'/{number}/comments')) != comments):
            return 'duplicate-case-identity-held'
        step = (next_step(record) if record['attempts'] < MAX_ATTEMPTS else
                'The pair reached its review limit. The daily review can reassess both IDs when the recorded '
                'premises evidence materially changes.')
        self.comment(number, f'Checked both directory IDs. Panel outcomes were {", ".join(sorted(statuses))}. '
                     'The identity question remains open. Both directory entries stay in place.\n\n'
                     f'{step}\n\n'
                     f'<!-- bass-pin-duplicate-check:v1:{issue["id"]}:{scope}:{record["day"]}:'
                     f'{record["attempts"]}:{outcome} -->')
        return 'duplicate-investigating'

    def duplicate(self, pair, evidence):
        title, venues, marker = pair_listing_text(self.rows, pair)
        finding = '\n'.join(f'- {item}' for item in sorted(evidence))
        suffix = f'{venues}\n\n{finding}\n\n{marker}'
        body = f'{PAIR_OPENING}\n\n{suffix}'

        def anchors(comments):
            return {tag for comment in comments if bot(comment.get('user'))
                    for tag in DUPLICATE_RECORD.findall(comment['body'])}

        matches = [self.issues[number] for number in self.pair_claims.get(pair, set())]
        if len(matches) > 1:
            return None, 'duplicate-case-identity-held'
        fingerprint = digest([pair, finding])
        if matches:
            prior, = matches
            number = prior['number']
            issue = self.api.request('GET', f'/{number}')
            comments = list(self.api.pages(f'/{number}/comments'))
            records = anchors(comments)
            if (issue_number(issue) != number or not bot(issue.get('user')) or issue.get('locked')
                    or issue['id'] != prior['id'] or DUPLICATE.findall(issue['body']) != [pair]
                    or issue.get('comments', len(comments)) != len(comments)
                    or any(issue_comment(comment) != number or
                           (bot(comment.get('user')) and DUPLICATE_RECORD.search(comment['body'])
                            and comment['created_at'] != comment['updated_at']) for comment in comments)
                    or any(item[:3] != (str(issue['id']), *pair) for item in records)
                    or not records and issue['body'] not in
                    {f'{opening}\n\n{suffix}' for opening in pair_openings(issue['title'], title)}):
                raise ValueError('duplicate_case_binding_changed')
            if (str(issue['id']), *pair, fingerprint) in records:
                return number, 'duplicate-already-recorded'
            if not self.write:
                return number, 'would-record-duplicate-evidence'
        else:
            if not self.write:
                return None, 'would-open-duplicate'
            self.check_main()
            if self.api.label(DUPLICATE_LABEL) is None:
                self.api.configure_label(DUPLICATE_LABEL, None)
            self.check_main()
            issue = self.api.request('POST', '', dict(title=title, body=body, labels=[DUPLICATE_LABEL]))
            number = issue_number(issue)
            if not number or not bot(issue.get('user')) or issue.get('body') != body or issue.get('title') != title:
                raise ValueError('duplicate_creation_receipt_mismatch')
            if DUPLICATE_LABEL not in {label.get('name') for label in issue.get('labels', [])}:
                raise ValueError('duplicate_inbox_label_not_confirmed')
            self.issues[number] = issue
            self.pair_claims[pair].add(number)
        self.comment(number, f'### Duplicate evidence recorded\n\n{finding}\n\n'
                     f'<!-- bass-pin-duplicate-record:v1:{issue["id"]}:{pair[0]}:{pair[1]}:{fingerprint} -->')
        result = pair_notice(self.workflow, number, allow_mail=self.allow_mail)
        return number, 'duplicate-investigating' if result == 'no-owner-decision-needed' else result
