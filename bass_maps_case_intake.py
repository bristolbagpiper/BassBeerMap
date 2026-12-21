"""Issue-only Actions consumer for authenticated BassBeerMap audit evidence."""

from datetime import date, datetime
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.parse import unquote_plus, urlsplit

from hermes_google_audit import INPUT_FILES, MAIN_REF, PUBLIC_RELEASE, RAW_ROOT, public_json

from bass_maps_cases import (APP_ACTOR, APP_LOGIN, HEX, INPUT_LIMIT, MAX_RECHECKS, MAX_RECHECK_AGE, MAX_SNAPSHOT_AGE,
                             RECEIPT_VERSION, REPO, TEMPORARY, TRADING, UUID, VENUE, baseline,
                             case_key, digest, feature, google_result, load_strict, matches, named_marker, parse_utc,
                             read_bytes, signatures, utc_now,
                             validate_payload)
from bass_maps_case_evidence import describe
from bass_maps_followthrough import (SETTLED, accepted_cid, initial_state, journal_comment, next_due, read_journal,
                                     receipt_followup, request_for, resolve_state)
from directory_release import distance_metres
from hermes_google_review import marker_signature
from venue_owner_intent import OWNER_ID, bot, identity as venue_case_identity, latest_owner, original, receipt_key
from venue_owner_transport import BassGitHub, open_exact
from venue_review_cases import owner_user


OWNER = REPO.split('/')[0]
ISSUES = f'https://github.com/{REPO}/issues'
API_ISSUES = f'https://api.github.com/repos/{REPO}/issues'
TYPE = r'named-listing|trading-observation'
MARKER = re.compile(rf'^<!-- bass-maps-audit-case:({VENUE}):({TYPE}) -->$', re.M)
EVIDENCE = re.compile(rf'^<!-- bass-maps-audit-evidence:v1:({VENUE}):({TYPE}):({HEX}) -->$', re.M)
RECORD = re.compile(rf'^<!-- bass-maps-audit-record:v1:([1-9][0-9]{{0,19}}):({VENUE}):({TYPE}) -->$', re.M)
PRESENTATION = re.compile(rf'^<!-- bass-maps-audit-presentation:v2:({HEX}):(review|informational) -->$', re.M)
BODY_LIMIT = 24_000
HTTP_PHASES = {'baseline', 'initialization', 'census', 'outside-part-readback', 'case'}
HTTP_ENDPOINTS = {'main-ref', 'raw-input', 'public-release', 'source-lineage', 'issues', 'issue-comments'}


def http_call(endpoint, call, *args):
    try:
        return call(*args)
    except HTTPError as error:
        error.intake_endpoint = endpoint
        raise


def log_http(phase, error):
    if not isinstance(error, HTTPError):
        return
    phase = phase if phase in HTTP_PHASES else 'unknown'
    endpoint = getattr(error, 'intake_endpoint', None)
    status = error.code
    endpoint = endpoint if type(endpoint) is str and endpoint in HTTP_ENDPOINTS else 'unknown'
    status = status if type(status) is int and 100 <= status <= 599 else 'unknown'
    print(f'Intake HTTP failure phase={phase} status={status} endpoint={endpoint}')


class IntakeGitHub(BassGitHub):
    def __init__(self, token, *, opener=open_exact):
        def open_request(request, *, timeout):
            response = opener(request, timeout=timeout)
            if request.full_url == MAIN_REF and (response.status != 200 or response.geturl() != MAIN_REF):
                response.close()
                raise ValueError('unexpected_public_response')
            return response

        super().__init__(token, opener=open_request)

    def json(self, path, method='GET', payload=None):
        route = path.split('?', 1)[0]
        endpoint = ('main-ref' if route == '/git/ref/heads/main' else
                    'source-lineage' if route.startswith('/compare/') else
                    'issue-comments' if route.startswith('/issues/') and '/comments' in route else
                    'issues' if route == '/issues' or route.startswith('/issues/') else None)
        return http_call(endpoint, super().json, path, method, payload)


def baseline_lookup(api, url):
    if url == MAIN_REF:
        # The intake workflow already has contents: read. Keep baseline's ref,
        # commit and public-release validation, and scope the token to this API.
        return api.json('/git/ref/heads/main')
    endpoint = ('public-release' if url == PUBLIC_RELEASE else 'raw-input'
                if any(re.fullmatch(re.escape(RAW_ROOT) + r'/[0-9a-f]{40}/' + re.escape(name), url)
                       for name in INPUT_FILES) else None)
    if not endpoint:
        raise ValueError('unexpected_baseline_endpoint')
    return http_call(endpoint, public_json, url)


def event_payload(env, event, now):
    sender, repository = event['sender'], event['repository']
    if (env['GITHUB_EVENT_NAME'] != 'workflow_dispatch' or env['GITHUB_REPOSITORY'] != REPO
            or env['GITHUB_REF'] != 'refs/heads/main' or env['GITHUB_RUN_ATTEMPT'] != '1'
            or env['GITHUB_ACTOR_ID'] != str(APP_ACTOR)
            or (sender.get('id'), sender.get('login'), sender.get('type')) != (APP_ACTOR, APP_LOGIN, 'Bot')
            or event['ref'] not in ('main', 'refs/heads/main') or repository['full_name'] != REPO
            or repository['default_branch'] != 'main'
            or not owner_user(repository['owner'], OWNER, OWNER_ID)
            or set(event['inputs']) != {'audit_cases', 'correlation'}
            or not matches(event['inputs']['correlation'], UUID)):
        raise ValueError('untrusted_dispatch')
    raw = event['inputs']['audit_cases']
    if not isinstance(raw, str) or len(raw) > INPUT_LIMIT:
        raise ValueError('oversize_dispatch')
    payload = validate_payload(load_strict(raw))
    age = MAX_RECHECK_AGE if 'recheck' in payload else MAX_SNAPSHOT_AGE
    if not now - age <= parse_utc(payload['finished']) <= now:
        raise ValueError('stale_dispatch')
    return payload, event['inputs']['correlation']


def issue_number(issue):
    number, record = issue.get('number'), issue.get('id')
    if (type(number) is int and number > 0 and 'pull_request' not in issue
            and type(record) is int and 0 < record < 10**20
            and issue.get('html_url') == f'{ISSUES}/{number}'):
        return number
    return None


def issue_comment(comment):
    url = re.fullmatch(re.escape(API_ISSUES) + r'/([1-9]\d*)', comment.get('issue_url') or '')
    if url:
        number, comment_id = int(url[1]), comment.get('id')
        if type(comment_id) is int and comment_id > 0 and comment.get('html_url') == f'{ISSUES}/{number}#issuecomment-{comment_id}':
            return number
    return None


def case_identity(issue, comments):
    body = issue.get('body') or ''
    markers = set(MARKER.findall(body))
    body_evidence = set(EVIDENCE.findall(body))
    bodies = [comment.get('body') or '' for comment in comments if bot(comment.get('user'))]
    comment_evidence = {item for text in bodies for item in EVIDENCE.findall(text)}
    records = {item for text in bodies for item in RECORD.findall(text)}
    from_comments = {item[:2] for item in comment_evidence} | {item[1:] for item in records}
    from_body = {item[:2] for item in body_evidence}
    keys = markers | from_body | from_comments
    anchored = {item for text in bodies for item in EVIDENCE.findall(text)
                if (str(issue['id']), *item[:2]) in RECORD.findall(text)}
    valid = (len(keys) == 1 and bool(anchored or markers & from_body)
             and comment_evidence == anchored and not (records and not anchored)
             and all(int(record) == issue['id'] for record, _, _ in records))
    return keys, valid, anchored, body_evidence


def presentation_key(case):
    # Dates and camera positions can change on a repeat visit.
    results = [[flag, re.sub(r'/@[^/]+', '', url)] for flag, _, url in case[4]]
    return digest([case[2], results])


def covered_trading_observation(case, row, location, entry, notice, today):
    """An exact temporary-closure observation already covered by published operator cessation."""
    identifier, binding, evidence, codes, observations = case
    if (codes != TRADING | TEMPORARY or len(observations) != 1
            or set(notice) != {'venue_id', 'source', 'source_url', 'text', 'published_at'}
            or notice['venue_id'] != identifier or notice['source'] != 'Operator statement'
            or not re.fullmatch(r'https://[^/\s<>@?#:]+(?:/[^\s<>]*)?', notice['source_url'])):
        return False
    statement = re.fullmatch(r'The operator says the ' + re.escape(row['pub_name'])
                             + r' stopped trading as a pub on ([1-9]\d? [A-Z][a-z]+ \d{4})\.', notice['text'])
    if not statement:
        return False
    flag, day, url = observations[0]
    try:
        ended = datetime.strptime(statement[1], '%d %B %Y').date()
        published, observed = map(date.fromisoformat, (notice['published_at'], day))
    except ValueError:
        return False
    if (not ended <= published <= observed <= today or flag != codes
            or not url.startswith('https://') or google_result(url) != url):
        return False
    listing = entry.get('google_listing') or {}
    label = unquote_plus(urlsplit(url).path.split('/')[3])
    names = {row['pub_name'].casefold()}
    if (listing.get('maps_url') == (location.get('google_listing') or {}).get('maps_url')
            and listing.get('postcode') == row['postcode'] and listing.get('matched_name')):
        names.add(listing['matched_name'].casefold())
    marker = marker_signature(binding, url)
    point = named_marker(url)
    cid = accepted_cid(location)
    return bool(cid and feature(url) == cid and label.casefold() in names and marker
                and point and distance_metres(location, point) <= 50
                and evidence == digest([binding, [(codes, marker)]]))


class Intake:
    def __init__(self, api, payload, public, *, now=None):
        self.api, self.payload, self.now = api, payload, now or utc_now()
        identity, self.bundle, self.registry = public
        self.head = identity['source_commit']
        if payload['release'] != identity['release_id']:
            raise ValueError('dispatch_release_is_no_longer_live')
        if payload['source'] != self.head:
            lineage = api.json(f'/compare/{payload["source"]}...{self.head}')
            if (lineage.get('status') not in ('ahead', 'identical')
                    or (lineage.get('merge_base_commit') or {}).get('sha') != payload['source']):
                raise ValueError('audit_source_is_not_on_main')
        self.rows = {row['venue_id']: row for row in self.bundle['rows']}
        for identifier, binding, *_ in payload['cases']:
            if (identifier not in self.rows
                    or signatures(self.rows[identifier], self.bundle['locations'][identifier])['binding_signature'] != binding):
                raise ValueError('dispatch_venue_binding_mismatch')

    def census(self):
        self.issues, self.comments, self.index = {}, {}, {}
        self.conflicts = {}
        self.trading = {}
        for issue in self.api.pages(query='state=all&'):
            if number := issue_number(issue):
                self.issues[number] = issue
                if tag := venue_case_identity(issue):
                    if tag[0] == 'trading' and issue['state'] == 'open' and self.bundle['trading_notices'].get(tag[1]) == tag[2]['notice']:
                        self.trading[tag[1]] = number
            elif bot(issue.get('user')) and 'pull_request' not in issue and MARKER.search(issue.get('body') or ''):
                raise ValueError('invalid_bot_issue_record')
        for comment in self.api.pages('/comments'):
            if (number := issue_comment(comment)) in self.issues:
                self.comments.setdefault(number, []).append(comment)
        for number, issue in self.issues.items():
            if bot(issue.get('user')):
                keys, valid, _, _ = case_identity(issue, self.comments.get(number, []))
                for key in keys:
                    (self.index if valid else self.conflicts).setdefault(key, []).append(number)

    def check_main(self):
        if self.api.head() != self.head:
            raise ValueError('main_changed_during_intake')

    def comment(self, number, body):
        self.check_main()
        comment = self.api.request('POST', f'/{number}/comments', {'body': body})
        if issue_comment(comment) != number or not bot(comment.get('user')) or comment.get('body') != body:
            raise ValueError('issue_comment_receipt_mismatch')
        self.comments.setdefault(number, []).append(comment)

    def live_thread(self, number, key):
        issue = self.api.request('GET', f'/{number}')
        if (issue_number(issue) != number or issue['id'] != self.issues[number]['id']
                or not bot(issue.get('user'))):
            raise ValueError('issue_readback_mismatch')
        comments = list(self.api.pages(f'/{number}/comments'))
        if any(issue_comment(comment) != number for comment in comments):
            raise ValueError('comment_readback_mismatch')
        keys, valid, anchored, body = case_identity(issue, comments)
        if not valid or keys != {key}:
            raise ValueError('issue_identity_changed_during_intake')
        self.comments[number] = comments
        return issue, comments, {item[2] for item in anchored}, {item[2] for item in body}

    def evidence_comment(self, issue, key, text):
        venue, case_type = key
        self.comment(issue['number'], f"{text}\n\n<!-- bass-maps-audit-record:v1:{issue['id']}:{venue}:{case_type} -->")

    def render(self, case, notice):
        identifier = case[0]
        title, body = describe(case, self.rows[identifier], self.bundle['locations'][identifier],
                               self.registry['venues'][identifier], notice, self.payload, self.head)
        if len(body.encode('utf-8')) > BODY_LIMIT:
            raise ValueError('oversize_issue_evidence')
        return title, body

    def record_case(self, case):
        identifier, _, evidence, codes, _ = case
        key = case_key(case)
        result = dict(venue_id=identifier, kind=key[1], evidence=evidence)
        notice = self.bundle['trading_notices'].get(identifier, {})
        number = self.trading.get(identifier)
        if codes & TRADING and (number or notice.get('review_by')):
            return dict(result, disposition='separate_trading_review', issue=number,
                        review_by=notice.get('review_by'))
        numbers = self.index.get(key, [])
        if key in self.conflicts:
            return dict(result, disposition='case_identity_conflict', issues=sorted(set(numbers + self.conflicts[key])))
        if len(numbers) > 1:
            return dict(result, disposition='duplicate_trusted_cases', issues=sorted(numbers))
        named = (identifier, 'named-listing')
        # The installed producer sorts by venue then kind before splitting. A
        # named case could precede a trading case at a dispatch-part boundary.
        first = self.payload['cases'][0]
        if (not numbers and codes == TRADING | TEMPORARY
                and not (self.payload['part'] > 1 and first == case)
                and not any(case_key(other) == named for other in self.payload['cases'])
                and named not in self.conflicts
                and not any(self.issues[n]['state'] == 'open' for n in self.index.get(named, []))
                and covered_trading_observation(case, self.rows[identifier], self.bundle['locations'][identifier],
                                                self.registry['venues'][identifier], notice, self.now.date())):
            self.check_main()
            return dict(result, disposition='separate_trading_review', issue=None, review_by=None,
                        reason='published_operator_cessation')
        marker = f'<!-- bass-maps-audit-case:{identifier}:{key[1]} -->'
        evidence_tag = f'<!-- bass-maps-audit-evidence:v1:{identifier}:{key[1]}:{evidence} -->'
        version = presentation_key(case)
        review_tag = f'<!-- bass-maps-audit-presentation:v2:{version}:review -->'
        info_tag = f'<!-- bass-maps-audit-presentation:v2:{version}:informational -->'
        if not numbers:
            title, readable = self.render(case, notice)
            body = f'{readable}\n\n{evidence_tag}\n{review_tag}\n{marker}'
            self.check_main()
            issue = self.api.request('POST', '', {'title': title, 'body': body})
            number = issue_number(issue)
            if not number or not bot(issue.get('user')) or issue.get('body') != body or issue.get('title') != title:
                raise ValueError('issue_creation_receipt_mismatch')
            self.index[key] = [number]
            self.issues[number] = issue
            # Recover identity from this separate receipt if the body is edited later.
            self.evidence_comment(issue, key, f'Audit evidence recorded for this case.\n\n{evidence_tag}\n{review_tag}')
            disposition = 'created'
        else:
            number = numbers[0]
            issue, comments, prior, body_evidence = self.live_thread(number, key)
            closed = issue['state'] == 'closed'
            decision = dict(result, issue=number, issue_id=issue['id'])
            if not prior:
                title, readable = self.render(case, notice)
                expected = f'{readable}\n\n{evidence_tag}\n{review_tag}\n{marker}'
                if closed or issue['body'] != expected or issue['title'] != title or body_evidence != {evidence}:
                    return dict(decision, disposition='case_identity_conflict', issues=[number])
                self.evidence_comment(issue, key, f'Audit evidence recorded for this case.\n\n{evidence_tag}\n{review_tag}')
                return dict(decision, disposition='recovered')
            if key[1] == 'named-listing' and (previous := read_journal(issue, comments, key[0])):
                current = initial_state(issue, case, self.rows[identifier], self.bundle['locations'][identifier],
                                        self.registry['venues'][identifier], previous)
                if current == previous:
                    return dict(decision, disposition='closed_identical' if closed else 'reused')
            record_tag = (str(issue['id']), *key)
            seen = {item for comment in comments if bot(comment.get('user'))
                    and record_tag in RECORD.findall(comment.get('body') or '')
                    for item in PRESENTATION.findall(comment.get('body') or '')}
            if (version, 'review') in seen or (version, 'informational') in seen:
                if closed:
                    return dict(decision, disposition='closed_identical')
                return dict(decision, disposition='reused')
            # An unchanged old-format case may still be present before rollout.
            # Its existing intake decision holds until new material is found.
            if evidence in prior and not seen:
                return dict(decision, disposition='closed_identical' if closed else 'reused')
            same_evidence = evidence in prior | body_evidence
            _, readable = self.render(case, notice)
            self.evidence_comment(issue, key, f'{readable}\n\n{evidence_tag}\n{info_tag}')
            disposition = 'recovered' if same_evidence else 'changed'
            if closed:
                return dict(decision, disposition='changed_closed_for_review')
        return dict(result, disposition=disposition, issue=number, issue_id=issue['id'])

    def followthrough(self, case, result, check=None):
        key, number = case_key(case), result['issue']
        issue, comments, anchored, _ = self.live_thread(number, key)
        previous = read_journal(issue, comments, key[0])
        owner = latest_owner(issue, comments)
        accepted_owner = (previous or {}).get('last_owner_disposition') or {}
        may_reopen = not owner or (original(owner) and accepted_owner.get('owner') == receipt_key(issue, owner))
        if not anchored:
            raise ValueError('followup_requires_immutable_issue_anchor')
        from bass_maps_interpretation import blocks

        if blocks(issue, comments, previous):
            if check:
                return dict(result, disposition='recheck_held')
            if previous:
                return dict(result, followup=receipt_followup(previous))
            return result
        direct = previous and (previous.get('direct_decision') or previous.get('direct_directions'))
        if check and direct:
            return dict(result, disposition='recheck_held')
        if direct and issue['state'] == 'closed':
            may_reopen = (may_reopen and owner and accepted_owner.get('owner') == receipt_key(issue, owner)
                          and self.api.unedited(owner))
        if previous and previous.get('direct_directions') and previous['binding'] != case[1]:
            return result
        if previous and previous.get('pin_review') and not direct and previous['binding'] == case[1]:
            if check:
                return dict(result, disposition='recheck_held')
            assessed = initial_state(issue, case, self.rows[key[0]], self.bundle['locations'][key[0]],
                                     self.registry['venues'][key[0]], previous)
            if assessed == previous or owner and not may_reopen:
                followup = receipt_followup(previous)
                if issue['state'] == 'closed' and previous['status'] != 'complete':
                    followup.update(status='closed_externally', due=None)
                return dict(result, followup=followup)
        if check and (not previous or previous['binding'] != case[1] or case[2] not in anchored
                      or issue['id'] != check['issue_id']):
            return dict(result, disposition='recheck_held')
        reopening = False
        if issue['state'] != 'open' and not check and previous and bot(issue.get('closed_by')):
            assessed = initial_state(issue, case, self.rows[key[0]], self.bundle['locations'][key[0]],
                                     self.registry['venues'][key[0]], previous)
            reopening = (previous['status'] == 'complete' and assessed != previous and
                         (bool(assessed['material']) or bool(previous.get('direct_decision')))
                         and may_reopen)
            if previous.get('reopen') and previous['binding'] == case[1] and may_reopen:
                assessed, reopening = previous, True
        if issue['state'] != 'open' and not reopening:
            if check and 'on_demand' in check:
                return dict(result, disposition='recheck_held')
            if previous and previous['binding'] == case[1]:
                followup = receipt_followup(previous)
                if previous['status'] != 'complete':
                    followup.update(status='closed_externally', due=None)
                return dict(result, followup=followup)
            return result
        location = self.bundle['locations'][key[0]]
        if reopening:
            state = dict(assessed, reopen=True)
        elif check:
            state = resolve_state(previous, location, check, self.now, finished=parse_utc(self.payload['finished']))
            if state is None:
                return dict(result, disposition='recheck_held')
        else:
            state = initial_state(issue, case, self.rows[key[0]], location, self.registry['venues'][key[0]],
                                  previous)
            if previous and previous.get('question') and owner:
                entry = self.registry['venues'][key[0]]
                recorded = [entry.get('reviewed_postal_address') or {}, *entry.get('maps_link_approvals', []),
                            *entry.get('maps_point_approvals', [])]
                if any(item.get('review_url') == owner['html_url'] for item in recorded):
                    state = previous
        if state['status'] == 'assessment':
            pending = {field for field, value in state['fields'].items() if value not in SETTLED}
            if not pending:
                status = 'publisher_review'
            elif pending == {'postal_directions'} or state['attempts'] >= MAX_RECHECKS:
                status = 'publisher_review'
            else:
                status = 'scheduled'
            state = dict(state, status=status, due=next_due(self.now) if status == 'scheduled' else None)
        if state != previous:
            self.comment(number, journal_comment(state))
        if reopening:
            self.check_main()
            reply = self.api.request('PATCH', f'/{number}', {'state': 'open'})
            if issue_number(reply) != number or reply['id'] != issue['id'] or reply['state'] != 'open':
                raise ValueError('issue_reopen_receipt_mismatch')
        return dict(result, followup=receipt_followup(state), recheck=request_for(state))

    def one(self, case):
        identifier, _, evidence, _, _ = case
        key = case_key(case)
        check = self.payload.get('recheck')
        if check:
            number = check['issue']
            if key in self.conflicts or self.index.get(key) != [number]:
                return dict(venue_id=identifier, kind=key[1], evidence=evidence, disposition='recheck_held')
            result = dict(venue_id=identifier, kind=key[1], evidence=evidence, disposition='rechecked',
                          issue=number, issue_id=self.issues[number]['id'])
            return self.followthrough(case, result, check)
        result = self.record_case(case)
        if key[1] == 'named-listing' and result['disposition'] in {'created', 'recovered', 'reused', 'changed',
                                                                  'closed_identical', 'changed_closed_for_review'}:
            return self.followthrough(case, result)
        return result

    def run(self, receipt):
        try:
            self.census()
        except HTTPError as error:
            log_http('census', error)
            raise
        active = {case_key(case) for case in self.payload['cases']}
        receipt['known_outside_part'] = [
            {'venue_id': key[0], 'kind': key[1], 'in_release': key[0] in self.rows,
             'issues': sorted(set(self.index.get(key, []) + self.conflicts.get(key, []))),
             'identity_conflict': key in self.conflicts}
            for key in sorted((self.index.keys() | self.conflicts.keys()) - active)
        ]
        if 'recheck' not in self.payload and self.payload['part'] == 1:
            # A rotating audit may omit a resolved venue. Return its terminal
            # revision through the same authenticated intake receipt.
            completed = []
            for item in receipt['known_outside_part']:
                key = item['venue_id'], item['kind']
                if (key[1] != 'named-listing' or not item['in_release'] or item['identity_conflict']
                        or len(item['issues']) != 1):
                    continue
                number, = item['issues']
                issue = self.issues[number]
                comments = self.comments.get(number, [])
                _, valid, anchored, _ = case_identity(issue, comments)
                if not valid or not anchored:
                    continue
                try:
                    latest = read_journal(issue, comments, key[0])
                except (ValueError, KeyError, TypeError):
                    continue
                direct = latest and (latest.get('direct_decision') or latest.get('direct_directions'))
                if not latest or (not direct and (
                        latest['status'] != 'complete' or not latest.get('evidence_retention'))):
                    continue
                try:
                    issue, comments, anchored, _ = self.live_thread(number, key)
                    if (not anchored or issue.get('locked') or read_journal(issue, comments, key[0]) != latest
                            or (not direct and (issue['state'] != 'closed' or issue.get('state_reason') != 'completed'
                                                or not bot(issue.get('closed_by'))))):
                        continue
                except (OSError, ValueError, KeyError, TypeError) as error:
                    log_http('outside-part-readback', error)
                    continue
                completed.append({field: latest[field] for field in ('venue', 'binding', 'issue', 'issue_id', 'revision',
                                                                     'status', 'due', 'attempts', 'visits', 'result')})
                # V4 acknowledges the end of the browser request separately from
                # any remaining publisher work on the original issue.
                if direct:
                    completed[-1].update(status='complete', due=None)
            if completed:
                receipt['completed_followups'] = completed
        for case in self.payload['cases']:
            try:
                result = self.one(case)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
                log_http('case', error)
                venue, case_type = case_key(case)
                result = dict(venue_id=venue, kind=case_type, evidence=case[2],
                              disposition='failed', reason=type(error).__name__)
                numbers = self.index.get((venue, case_type), [])
                if len(numbers) == 1:
                    result['issue'] = numbers[0]
                    result['issue_id'] = self.issues[numbers[0]]['id']
            receipt['cases'].append(result)
        receipt['state'] = 'partial' if any(item['disposition'] == 'failed' for item in receipt['cases']) else 'complete'


def main(env=os.environ):
    path = Path('bass-maps-receipt.json')
    receipt = dict(v=RECEIPT_VERSION, run_id=int(env['GITHUB_RUN_ID']), state='blocked', cases=[])
    try:
        payload, correlation = event_payload(env, load_strict(read_bytes(Path(env['GITHUB_EVENT_PATH']))), utc_now())
        receipt.update(audit=payload['audit'], browser=payload['browser'], part=payload['part'], correlation=correlation,
                       payload_sha256=digest(payload))
        api = IntakeGitHub(env['GH_TOKEN'])
        try:
            public = baseline(lambda url: baseline_lookup(api, url))
        except HTTPError as error:
            log_http('baseline', error)
            raise
        try:
            intake = Intake(api, payload, public)
        except HTTPError as error:
            log_http('initialization', error)
            raise
        intake.run(receipt)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        receipt['reason'] = error.args[0] if type(error) is ValueError and re.fullmatch(
            r'[a-z_]{1,80}', str(error)) else type(error).__name__
    finally:
        path.write_text(json.dumps(receipt, indent=2) + '\n', encoding='utf-8')
    return int(receipt['state'] != 'complete')


if __name__ == '__main__':
    raise SystemExit(main())
