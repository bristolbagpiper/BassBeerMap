"""Issue-only Actions consumer for authenticated BassBeerMap audit evidence."""

import json
import os
from pathlib import Path
import re
from urllib.parse import urlencode

from bass_maps_cases import (AMBIGUOUS, APP_ACTOR, APP_LOGIN, HEX, IDENTITY, INPUT_LIMIT, MAX_SNAPSHOT_AGE,
                             PERMANENT, PIN, RECEIPT_VERSION, REPO, TEMPORARY, TRADING, UUID, VENUE, baseline,
                             case_key, digest, load_strict, matches, parse_utc, read_bytes, signatures, utc_now,
                             validate_payload)
from send_trading_notice_email import deliver
from venue_owner_intent import OWNER_ID, bot, identity as venue_case_identity
from venue_owner_transport import BassGitHub
from venue_review_cases import owner_user, safe_text


OWNER = REPO.split('/')[0]
ISSUES = f'https://github.com/{REPO}/issues'
API_ISSUES = f'https://api.github.com/repos/{REPO}/issues'
TYPE = r'named-listing|trading-observation'
MARKER = re.compile(rf'^<!-- bass-maps-audit-case:({VENUE}):({TYPE}) -->$', re.M)
EVIDENCE = re.compile(rf'^<!-- bass-maps-audit-evidence:v1:({VENUE}):({TYPE}):({HEX}) -->$', re.M)
RECORD = re.compile(rf'^<!-- bass-maps-audit-record:v1:([1-9][0-9]{{0,19}}):({VENUE}):({TYPE}) -->$', re.M)
MAIL = re.compile(rf'^<!-- bass-maps-audit-mail:v1:({HEX}):([0-2]):(question|reserved|accepted|failed_pre_send|uncertain) -->$', re.M)
REASON = {
    IDENTITY: 'The named Maps result differs in business identity or postcode.',
    PIN: 'The named Maps marker differs from the published pin by more than 50 metres.',
    AMBIGUOUS: 'The results were incomplete or ambiguous. The audit could not establish a unique named listing.',
    TRADING: 'Maps indicated a possible closure. Opening and Bass availability need independent evidence.',
    TEMPORARY: 'Maps indicated a temporary closure.',
    PERMANENT: 'Maps indicated a permanent closure.',
}
QUESTIONS = {
    IDENTITY: 'Does the named Maps result identify the premises in the published listing? If it does, '
              'reply with the named listing link and the premises address. If it identifies a different '
              'business or address, record what distinguishes the two.',
    PIN: 'Which point identifies the actual premises entrance or building? Reply with the address '
         'and a named Maps link or coordinates for the point you verified, or explain why the saved pin should be kept.',
}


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
    if not now - MAX_SNAPSHOT_AGE <= parse_utc(payload['finished']) <= now:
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
    evidence = {item for text in bodies for item in EVIDENCE.findall(text)}
    records = {item for text in bodies for item in RECORD.findall(text)}
    from_comments = {item[:2] for item in evidence} | {item[1:] for item in records}
    from_body = {item[:2] for item in body_evidence}
    keys = markers | from_body | from_comments
    valid = (len(keys) == 1 and bool(evidence or markers & from_body) and not (records and not evidence)
             and all(int(record) == issue['id'] for record, _, _ in records))
    return keys, valid, evidence if from_comments else body_evidence


def describe(case, row, payload, question, *, update=False):
    identifier, _, evidence, codes = case
    venue, case_type = case_key(case)
    name = ', '.join(safe_text(row[key]).replace(chr(96), '&#96;') for key in ('pub_name', 'place_name', 'postcode'))
    search = 'https://www.google.com/maps/search/?' + urlencode({
        'api': '1', 'query': ', '.join(row[k] for k in ('pub_name', 'place_name', 'postcode'))})
    reasons = '\n'.join(f'- {reason}' for flag, reason in REASON.items() if codes & flag)
    if question:
        next_step = f'**Owner decision requested.** {question} Reply on this issue with the decision and its evidence.'
    else:
        next_step = ('**Triage.** Record whether the comparison identifies these premises and what evidence supports '
                     'the disposition. Keep prior decisions and distinguish any remaining question about the pin, '
                     'address or trading status.')
    return (f'**{"Updated audit evidence" if update else "Maps audit review"}**\n\n'
            f'Published listing: {name}. Venue ID: \x60{identifier}\x60.\n\n'
            f'{reasons}\n\n{next_step} A reply here records review evidence. Any public change requires '
            f'its own checked approval and verification.\n\n'
            f'[Published release](https://bassbeermap.com/directory-release.json) · [Find the published listing]({search})\n\n'
            f'Browser execution \x60{payload["browser"]}\x60 · release \x60{payload["release"]}\x60\n\n'
            f'<!-- bass-maps-audit-evidence:v1:{venue}:{case_type}:{evidence} -->')


class Intake:
    def __init__(self, api, payload, public, *, send=deliver):
        self.api, self.payload, self.send = api, payload, send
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
        for identifier, binding, _, _ in payload['cases']:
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
                keys, valid, _ = case_identity(issue, self.comments.get(number, []))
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
        keys, valid, evidence = case_identity(issue, comments)
        if not valid or keys != {key}:
            raise ValueError('issue_identity_changed_during_intake')
        self.comments[number] = comments
        return issue, comments, {item[2] for item in evidence}

    def evidence_comment(self, issue, key, text):
        venue, case_type = key
        self.comment(issue['number'], f"{text}\n\n<!-- bass-maps-audit-record:v1:{issue['id']}:{venue}:{case_type} -->")

    def question(self, case, comments):
        identifier, _, _, codes = case
        if codes not in (IDENTITY, PIN, IDENTITY | PIN):
            return None
        if any(owner_user(comment.get('user') or {}, OWNER, OWNER_ID)
               and not comment.get('performed_via_github_app') for comment in comments):
            return None
        entry = self.registry['venues'][identifier]
        question = IDENTITY if codes & IDENTITY else PIN
        fields = ('location_approvals', 'identity_reviews', 'google_identity_review') if question == IDENTITY else (
            'location_approvals', 'google_marker_review')
        if any(entry.get(field) for field in fields):
            return None
        return QUESTIONS[question]

    def remind(self, number, case, question):
        if not question:
            return 'triage_or_prior_decision'
        key = digest([number, case[2], question])
        for attempt in range(3):
            issue, comments, _ = self.live_thread(number, case_key(case))
            if issue['state'] != 'open' or self.question(case, comments) != question:
                return 'prior_disposition'
            milestones = {status for comment in comments if bot(comment.get('user'))
                          for marker, ordinal, status in MAIL.findall(comment.get('body') or '')
                          if marker == key and int(ordinal) == attempt}
            if 'accepted' in milestones:
                return 'accepted'
            if 'uncertain' in milestones or ('reserved' in milestones and 'failed_pre_send' not in milestones):
                return 'delivery_held'
            if 'failed_pre_send' in milestones:
                continue
            marker = f'<!-- bass-maps-audit-mail:v1:{key}:{attempt}:'
            if attempt == 0 and 'question' not in milestones:
                self.comment(number, f'**Owner decision requested.** {question}\n\n{marker}question -->')
            self.comment(number, f'One owner email reserved for this decision.\n\n{marker}reserved -->')
            # Re-read the thread after reserving. A reply can arrive during intake.
            issue, comments, _ = self.live_thread(number, case_key(case))
            if issue['state'] != 'open' or self.question(case, comments) != question:
                return 'prior_disposition'
            self.check_main()
            try:
                result = self.send({'subject': f'BassBeerMap case #{number} needs a decision',
                                    'body': f'{question}\n\n{ISSUES}/{number}\n',
                                    'messageId': f'<bass-maps-{key}@bassbeermap.com>'})
            except (OSError, ValueError):
                result = 'uncertain'
            if result not in ('accepted', 'failed_pre_send'):
                result = 'uncertain'
            self.comment(number, f'Owner email delivery result: {result.replace("_", " ")}.\n\n{marker}{result} -->')
            return 'delivery_held' if result == 'uncertain' else result
        return 'delivery_failed'

    def one(self, case):
        identifier, _, evidence, codes = case
        key = case_key(case)
        row = self.rows[identifier]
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
        marker = f'<!-- bass-maps-audit-case:{identifier}:{key[1]} -->'
        if not numbers:
            question = self.question(case, [])
            body = describe(case, row, self.payload, question) + f'\n\n{marker}'
            self.check_main()
            title = f'Maps audit: {row["pub_name"]} ({row["place_name"]})'
            issue = self.api.request('POST', '', {'title': ' '.join(title.split())[:220], 'body': body})
            number = issue_number(issue)
            if not number or not bot(issue.get('user')) or issue.get('body') != body:
                raise ValueError('issue_creation_receipt_mismatch')
            self.index[key] = [number]
            self.issues[number] = issue
            # Recover identity from this separate receipt if the body is edited later.
            self.evidence_comment(issue, key, f'Audit evidence recorded for this case.\n\n'
                                  f'<!-- bass-maps-audit-evidence:v1:{identifier}:{key[1]}:{evidence} -->')
            disposition = 'created'
        else:
            number = numbers[0]
            issue, comments, prior = self.live_thread(number, key)
            question = self.question(case, comments)
            if issue['state'] == 'closed':
                if evidence in prior:
                    return dict(result, disposition='closed_identical', issue=number, issue_id=issue['id'])
                self.evidence_comment(issue, key, describe(case, row, self.payload, None, update=True))
                return dict(result, disposition='changed_closed_for_review', issue=number, issue_id=issue['id'])
            anchored = any(bot(comment.get('user')) and EVIDENCE.search(comment.get('body') or '') for comment in comments)
            if evidence in prior and anchored:
                disposition = 'reused'
            else:
                self.evidence_comment(issue, key, describe(case, row, self.payload, question, update=True))
                disposition = 'recovered' if evidence in prior else 'changed'
        return dict(result, disposition=disposition, issue=number, issue_id=issue['id'],
                    reminder=self.remind(number, case, question))

    def run(self, receipt):
        self.census()
        active = {case_key(case) for case in self.payload['cases']}
        receipt['known_outside_part'] = [
            {'venue_id': key[0], 'kind': key[1], 'in_release': key[0] in self.rows,
             'issues': sorted(set(self.index.get(key, []) + self.conflicts.get(key, []))),
             'identity_conflict': key in self.conflicts}
            for key in sorted((self.index.keys() | self.conflicts.keys()) - active)
        ]
        for case in self.payload['cases']:
            try:
                result = self.one(case)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
                venue, case_type = case_key(case)
                result = dict(venue_id=venue, kind=case_type, evidence=case[2],
                              disposition='failed', reason=type(error).__name__)
                numbers = self.index.get((venue, case_type), [])
                if len(numbers) == 1:
                    result['issue'] = numbers[0]
                    result['issue_id'] = self.issues[numbers[0]]['id']
            receipt['cases'].append(result)
        receipt['state'] = 'partial' if any(
            item['disposition'] == 'failed' or item.get('reminder') == 'failed_pre_send' for item in receipt['cases']
        ) else 'complete'


def main(env=os.environ):
    path = Path('bass-maps-receipt.json')
    receipt = dict(v=RECEIPT_VERSION, run_id=int(env['GITHUB_RUN_ID']), state='blocked', cases=[])
    try:
        payload, correlation = event_payload(env, load_strict(read_bytes(Path(env['GITHUB_EVENT_PATH']))), utc_now())
        receipt.update(audit=payload['audit'], browser=payload['browser'], part=payload['part'], correlation=correlation,
                       payload_sha256=digest(payload))
        Intake(BassGitHub(env['GH_TOKEN']), payload, baseline()).run(receipt)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        receipt['reason'] = error.args[0] if type(error) is ValueError and re.fullmatch(
            r'[a-z_]{1,80}', str(error)) else type(error).__name__
    finally:
        path.write_text(json.dumps(receipt, indent=2) + '\n', encoding='utf-8')
    return int(receipt['state'] != 'complete')


if __name__ == '__main__':
    raise SystemExit(main())
