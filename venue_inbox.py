"""Reconcile the presentation of existing BassBeerMap venue cases."""

import argparse
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote

from bass_maps_case_intake import MARKER as MAPS_MARKER, case_identity, issue_comment, issue_number
from bass_maps_cases import APP_ACTOR, MAX_RECHECKS
from bass_maps_followthrough import journal_states
from pin_review_clock import WORKFLOW_PATH, daily_run
from venue_owner_intent import (OWNER_ID, REPOSITORY, TRADING, bot, digest, identity,
                               latest_owner, original, receipt_key, receipts)
from venue_owner_transport import BassGitHub
from venue_review_cases import head_commit


COLORS = {'Action required': 'd73a4a', 'Investigating': 'fbca04',
          'Approved': '0075ca', 'Blocked': 'd93f0b'}
WORKFLOWS = {
    '.github/workflows/bass-maps-audit-cases.yml': {'workflow_dispatch'},
    '.github/workflows/trading-notice-review.yml': {'issue_comment', 'schedule', 'workflow_dispatch'},
    '.github/workflows/approve-location.yml': {'issue_comment'},
    '.github/workflows/update-csv-from-pdf.yml': {'push', 'schedule', 'workflow_dispatch'},
    WORKFLOW_PATH: {'workflow_dispatch'},
}
BRANCH = 'refs/heads/main'
ISSUE_FIELDS = ('id', 'number', 'html_url', 'user', 'state', 'state_reason', 'closed_at',
                'locked', 'title', 'body', 'updated_at', 'comments')
MACHINE = re.compile(r'<!-- bass(?:beermap)?-[^\r\n]*? -->')
MAPS_WRAPPER = '<!-- bass-maps-inbox:v1:'
COMMAND = re.compile(r'/(?:review-trading-notice|review-venue|verify-location) [0-9a-f]{24,64}\b')
MAPS_TRAILER = re.compile(r'\n<!-- bass-maps-audit-evidence:[^\r\n]* -->\n(?:<!-- [^\r\n]* -->\n)*'
                          r'<!-- bass-maps-audit-case:[^\r\n]* -->\Z')
CASE_HINTS = ('<!-- bass-maps-audit-', '<!-- bassbeermap-trading-review:')
ROOT = Path(__file__).resolve().parent


class InboxError(ValueError):
    """An error safe to report without exposing ticket content or credentials."""


def read_json(path):
    def unique_pairs(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise InboxError('Duplicate JSON key in inbox input')
        return result

    return json.loads(Path(path).read_text(encoding='utf-8-sig'), object_pairs_hook=unique_pairs)


def positive(value):
    return type(value) is int and value > 0


def names(issue):
    labels = [label.get('name') for label in issue['labels']]
    if any(not isinstance(name, str) or not name for name in labels) or len(set(labels)) != len(labels):
        raise InboxError('Invalid issue labels')
    return set(labels)


def snapshot(issue):
    return [*(issue.get(key) for key in ISSUE_FIELDS), sorted(names(issue))]


def checked_comments(issue, comments):
    number = issue['number']
    if (not isinstance(comments, list) or type(issue.get('comments')) is not int
            or len(comments) != issue['comments']
            or any(not isinstance(item, dict) or issue_comment(item) != number
                   or not isinstance(item.get('body'), str) for item in comments)
            or len({item['id'] for item in comments}) != len(comments)):
        raise InboxError(f'Incomplete or inconsistent comment read for #{number}')
    return sorted(comments, key=lambda item: item['id'])


def claims(issue, comments):
    maps, _, _, _ = case_identity(issue, comments)
    trading = identity(dict(issue, state='open'))
    keys = {('maps', *key) for key in maps}
    if trading and trading[0] == 'trading':
        keys.add(('trading', trading[1], trading[2]['key']))
    return keys


def valid_binding(issue, comments, key):
    if key[0] == 'maps':
        body = issue['body']
        _, valid, anchored, body_evidence = case_identity(issue, comments)
        # Intake's interrupted-creation recovery still needs the original
        # title and body until the immutable record comment exists.
        return valid and bool(anchored) and body_evidence <= anchored and len(MAPS_MARKER.findall(body)) == 1
    return issue['body'].count('<!-- bassbeermap-trading-review:') == 1


def protected_text(issue, comments, key, proposed):
    if key[0] == 'maps':
        # Reassessment and notice-retirement replay tokens hash the raw title and body.
        records = journal_states(issue, comments, key[1])
        if any(record.get('reconciled_notice') for record in records):
            return True
        if any(record.get('google_reassessment') for record in records):
            try:
                from venue_inbox_maps import original_issue

                before = original_issue(issue)
                after = original_issue(dict(issue, title=proposed['title'], body=proposed['body']))
                return (before['title'], before['body']) != (after['title'], after['body'])
            except (ImportError, KeyError, TypeError, ValueError):
                return True
        state = records[-1] if records else {}
        question = state.get('question') or {}
        return (state.get('status') == 'owner_question'
                and state.get('attempts') == state.get('visits') == MAX_RECHECKS
                and (question.get('proposal') or {}).get('action') == 'retain')
    # The original issue_comment event in the plain-reply consumer compares the
    # issue body byte for byte. Wait for its receipt before changing that body.
    reply = latest_owner(issue, comments)
    if not original(reply):
        return False
    stages = receipts(comments)
    key = receipt_key(issue, reply)
    return not any((stage, key) in stages for stage in ('ack', 'staged', 'public'))


def render(issue, comments, bundle, registry, key, presenters):
    results = [present(deepcopy(issue), deepcopy(comments), bundle, registry) for present in presenters]
    found = [result for result in results if result is not None]
    if len(found) != 1:
        return None
    proposal = found[0]
    if (not isinstance(proposal, dict) or set(proposal) != {'label', 'title', 'body'}
            or not all(isinstance(value, str) for value in proposal.values())
            or proposal['label'] not in COLORS or not proposal['title'].strip()
            or len(proposal['title']) > 256 or proposal['title'].splitlines() != [proposal['title']]
            or not proposal['body'] or len(proposal['body']) > 65536):
        raise InboxError(f'Invalid presentation for #{issue["number"]}')
    if protected_text(issue, comments, key, proposal):
        return dict(proposal, title=issue['title'], body=issue['body'])
    before, after = issue['body'], proposal['body']
    # Peer presenters may add their own presentation delimiter. The existing
    # protocol marker lines must survive verbatim and in order.
    old = [marker for marker in MACHINE.findall(before) if not marker.startswith(MAPS_WRAPPER)]
    known = set(old)
    protocol = tuple(f'<!-- bass-maps-audit-{kind}:' for kind in ('case', 'evidence', 'record', 'presentation', 'browser'))
    protocol += ('<!-- bassbeermap-trading-review:',
                '<!-- bass-venue-review', '<!-- bass-venue-evidence:')
    if [marker for marker in MACHINE.findall(after) if marker in known or marker.startswith(protocol)] != old:
        raise InboxError(f'Presentation changed a marker on #{issue["number"]}')
    original_lines = Counter(line for line in before.splitlines() if line in known)
    if original_lines - Counter(after.splitlines()):
        raise InboxError(f'Presentation moved a marker off its own line on #{issue["number"]}')
    if ((old and before.startswith(old[0] + '\n') and not after.startswith(old[0] + '\n'))
            or (old and before.endswith('\n' + old[-1]) and not after.endswith('\n' + old[-1]))):
        raise InboxError(f'Presentation moved an outer marker on #{issue["number"]}')
    if Counter(COMMAND.findall(before)) - Counter(COMMAND.findall(after)):
        raise InboxError(f'Presentation removed an existing command token on #{issue["number"]}')
    if key[0] == 'trading':
        previous, proposed = TRADING.search(before), TRADING.search(after)
        if not previous or not proposed or previous[0] != proposed[0]:
            raise InboxError(f'Presentation moved a trading marker on #{issue["number"]}')
    elif trailer := MAPS_TRAILER.search(before):
        if not after.endswith(trailer[0]):
            raise InboxError(f'Presentation moved a Maps trailer on #{issue["number"]}')
    rendered = dict(issue, body=after)
    if claims(rendered, comments) != {key} or not valid_binding(rendered, comments, key):
        raise InboxError(f'Presentation changed the case binding on #{issue["number"]}')
    return proposal


@dataclass
class Change:
    issue: dict
    comments: list
    label: str | None
    fields: dict

    @property
    def number(self):
        return self.issue['number']

    @property
    def remove(self):
        return sorted((names(self.issue) & COLORS.keys()) - {self.label})

    @property
    def add(self):
        return self.label if self.label not in names(self.issue) else None

    def operations(self):
        return [*sorted(self.fields), *('remove ' + name for name in self.remove),
                *(['add ' + self.add] if self.add else [])]


def make_plan(issues, comments, bundle, registry, presenters, only=None):
    originals, by_key, seen = {}, defaultdict(set), set()
    for issue in issues:
        if not isinstance(issue, dict) or not positive(issue.get('number')) or issue['number'] in seen:
            raise InboxError('Invalid or duplicate issue in inventory')
        seen.add(issue['number'])
        if 'pull_request' in issue or not bot(issue.get('user')):
            continue
        number = issue_number(issue)
        if number is None or issue.get('state') not in ('open', 'closed'):
            raise InboxError('Invalid bot issue in inventory')
        if not isinstance(issue.get('body'), str):
            continue
        thread = checked_comments(issue, comments.get(str(number), []))
        keys = claims(issue, thread)
        if not keys and not any(hint in issue['body'] for hint in CASE_HINTS):
            continue
        originals[number] = (issue, thread, keys)
        for key in keys:
            by_key[key].add(number)

    changes, held = [], []
    for number, (issue, thread, keys) in sorted(originals.items()):
        if only is not None and number != only:
            continue
        if issue['state'] == 'closed':
            if len(keys) == 1 and (names(issue) & COLORS.keys() or only == number):
                changes.append(Change(issue, thread, None, {}))
            continue
        if len(keys) != 1:
            held.append(number)
            continue
        key = next(iter(keys))
        if len(by_key[key]) != 1 or not valid_binding(issue, thread, key):
            held.append(number)
            continue
        proposal = render(issue, thread, bundle, registry, key, presenters)
        if proposal is None:
            held.append(number)
            continue
        fields = {name: proposal[name] for name in ('title', 'body') if issue[name] != proposal[name]}
        changes.append(Change(issue, thread, proposal['label'], fields))
    if only is not None and not changes and only not in held:
        raise InboxError(f'Issue #{only} has no eligible inbox presentation or cleanup')

    # Include all competing bindings (even on a one-issue rollout), the inputs
    # to the projection, and the proposed writes. Ignore unrelated audit issues.
    inventory = [[snapshot(issue), thread] for _, (issue, thread, _) in sorted(originals.items())
                 if issue['state'] == 'open' or names(issue) & COLORS.keys() or issue['number'] == only]
    bindings = [[key, sorted(numbers)] for key, numbers in sorted(by_key.items())]
    fingerprint = digest([1, only, bundle, registry, inventory, bindings, held,
                          [[change.number, change.label, change.fields, change.operations()] for change in changes]])
    return changes, held, fingerprint


class InboxGitHub(BassGitHub):
    def census(self):
        issues = list(self.pages(query='state=all&sort=created&direction=asc&'))
        ids = {issue['number'] for issue in issues if issue_number(issue) and bot(issue.get('user'))}
        urls = {f'https://api.github.com/repos/{REPOSITORY}/issues/{number}': str(number) for number in ids}
        comments = defaultdict(list)
        for comment in self.pages('/comments', query='sort=created&direction=asc&'):
            if number := urls.get(comment.get('issue_url')):
                comments[number].append(comment)
        return issues, comments

    def thread(self, number):
        comments = list(self.pages(f'/{number}/comments'))
        issue = self.request('GET', f'/{number}')
        if issue_number(issue) != number:
            raise InboxError(f'Issue identity changed on #{number}')
        return issue, checked_comments(issue, comments)

    def label(self, name):
        try:
            result = self.json(f'/labels/{quote(name, safe="")}')
        except HTTPError as error:
            if error.code != 404:
                raise
            return None
        if result.get('name') != name or not isinstance(result.get('color'), str):
            raise InboxError(f'Conflicting repository label for {name}')
        return result['color'].lower()

    def configure_label(self, name, prior):
        payload = {'color': COLORS[name]}
        if prior is None:
            self.json('/labels', 'POST', dict(payload, name=name))
        else:
            self.json(f'/labels/{quote(name, safe="")}', 'PATCH', payload)
        if self.label(name) != COLORS[name]:
            raise InboxError(f'Repository label readback failed for {name}')


def summarize(changes, held, fingerprint, colors, *, show_titles=False):
    counts = Counter(change.label for change in changes if change.label)
    print(f'Inventory SHA-256 {fingerprint}')
    print(' | '.join(f'{name} {counts[name]}' for name in COLORS))
    print(f'Issue changes {sum(bool(change.operations()) for change in changes)}'
          f' | Closed cleanup {sum(change.label is None and bool(change.remove) for change in changes)}'
          f' | Held {len(held)} | Label setup {sum(colors[key] != COLORS[key] for key in colors)}')
    for change in changes:
        action = ', '.join(change.operations()) or 'unchanged'
        title = json.dumps(change.fields.get('title', change.issue['title'])) if show_titles else ''
        print(f'#{change.number} {change.label or "Closed"} | {action}' + (f' | {title}' if title else ''))
    for number in held:
        print(f'#{number} held: no unique safe presentation')


def rehearse(issues, comments, changes, held, bundle, registry, presenters, only, *, report=True):
    projected = {issue['number']: deepcopy(issue) for issue in issues}
    for change in changes:
        issue = projected[change.number]
        issue.update(change.fields)
        issue['labels'] = [label for label in issue['labels'] if label['name'] not in change.remove]
        if change.add:
            issue['labels'].append({'name': change.add, 'color': COLORS[change.add]})
    replay, replay_held, _ = make_plan(list(projected.values()), comments, bundle, registry, presenters, only)
    if any(change.operations() for change in replay) or replay_held != held:
        raise InboxError('Second pass would change the projected presentation')
    if report:
        print('Offline second pass would make zero writes.')


def apply(api, changes, colors, head):
    def check_head():
        if api.head() != head:
            raise InboxError('Trusted main changed during inbox reconciliation')

    issue_writes = label_writes = 0
    for change in changes:
        label = change.label
        needs_color = label is not None and colors[label] != COLORS[label]
        if not change.operations() and not needs_color:
            continue
        number = change.number
        path = f'/{number}'

        def confirm(expected, *, readback=False):
            check_head()
            live, comments = api.thread(number)
            if readback:
                # A successful write may advance updated_at.
                expected = dict(expected, updated_at=live.get('updated_at'))
            if snapshot(live) != snapshot(expected) or comments != change.comments:
                raise InboxError(f'Issue or comments changed during inbox reconciliation on #{number}')
            return live

        current = confirm(change.issue)
        if needs_color:
            prior = api.label(label)
            if prior != colors[label]:
                raise InboxError(f'Repository label changed during reconciliation for {label}')
            api.configure_label(label, prior)
            colors[label] = COLORS[label]
            label_writes += 1
            current = confirm(current)
        if change.fields:
            api.request('PATCH', path, change.fields)
            current = confirm(dict(current, **change.fields), readback=True)
            issue_writes += 1
        for stale in change.remove:
            # Label-specific endpoints preserve labels from other workflows.
            api.request('DELETE', f'{path}/labels/{quote(stale, safe="")}')
            expected = dict(current, labels=[item for item in current['labels'] if item['name'] != stale])
            current = confirm(expected, readback=True)
            issue_writes += 1
        if change.add:
            api.request('POST', f'{path}/labels', {'labels': [change.add]})
            expected = dict(current, labels=[*current['labels'], {'name': change.add}])
            confirm(expected, readback=True)
            issue_writes += 1
    print(f'Verified issue writes {issue_writes} | Verified label setup writes {label_writes}')


def workflow_mode(env, event):
    repository = event.get('repository') or {}
    if (env.get('GITHUB_ACTIONS') != 'true' or env.get('GITHUB_REPOSITORY') != REPOSITORY
            or env.get('GITHUB_REF') != BRANCH or repository.get('full_name') != REPOSITORY
            or repository.get('default_branch') != 'main' or not positive(repository.get('id'))):
        raise InboxError('Trusted BassBeerMap main Actions context required')
    if env.get('GITHUB_EVENT_NAME') == 'workflow_dispatch' and event.get('ref') in ('main', BRANCH):
        inputs = event.get('inputs') or {}
        mode = inputs.get('mode', 'preview')
        number = inputs.get('issue_number') or ''
        expected = inputs.get('expected_inventory_digest') or ''
        if (mode not in ('preview', 'apply') or not re.fullmatch(r'(?:[1-9][0-9]{0,19})?', number)
                or not re.fullmatch(r'(?:[0-9a-f]{64})?', expected)):
            raise InboxError('Invalid inbox workflow inputs')
        return mode, int(number) if number else None, expected
    if env.get('GITHUB_EVENT_NAME') == 'workflow_run':
        run = event.get('workflow_run') or {}
        path = (run.get('path') or '').removesuffix('@' + BRANCH)
        actor = (run.get('actor') or {}).get('id')
        source = run.get('event')
        if (event.get('action') == 'completed' and source in WORKFLOWS.get(path, ())
                and run.get('head_branch') == 'main'
                and run.get('conclusion') in ('success', 'failure', 'timed_out')
                and (run.get('head_repository') or {}).get('id') == repository['id']
                and (path, source, run.get('display_title')) !=
                    ('.github/workflows/trading-notice-review.yml', 'workflow_dispatch', 'Maps trading overlap')
                and (source != 'issue_comment' or actor == OWNER_ID)
                and (path != WORKFLOW_PATH or
                     (actor == OWNER_ID and run.get('display_title') in (
                         'Maps pin review · pilot', 'Maps pin review · retrospective')) or
                     (run.get('status') == 'completed' and run.get('conclusion') in ('success', 'failure')
                      and daily_run(run)))
                and (path != '.github/workflows/bass-maps-audit-cases.yml' or actor == APP_ACTOR)):
            return 'apply', None, ''
    raise InboxError('Untrusted inbox workflow trigger')


def run_online(api, bundle, registry, presenters, mode, only, expected, head):
    if api.head() != head:
        raise InboxError('Inbox checkout is stale against trusted main')
    issues, comments = api.census()
    changes, held, fingerprint = make_plan(issues, comments, bundle, registry, presenters, only)
    colors = {label: api.label(label) for label in COLORS if any(change.label == label for change in changes)}
    fingerprint = digest([fingerprint, colors])
    summarize(changes, held, fingerprint, colors)
    if expected and expected != fingerprint:
        raise InboxError('Expected inventory digest does not match current inputs; run a fresh preview')
    rehearse(issues, comments, changes, held, bundle, registry, presenters, only, report=False)
    if mode == 'apply':
        if only in held:
            raise InboxError(f'Issue #{only} has no unique safe presentation')
        apply(api, changes, colors, head)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--issues', type=Path, help='offline GitHub issue-list capture')
    parser.add_argument('--comments', type=Path, help='offline comments keyed by issue number')
    parser.add_argument('--issue', type=int, help='offline preview for one issue')
    parser.add_argument('--github-actions', action='store_true', help='read mode and scope from a guarded Actions event')
    args = parser.parse_args(argv)
    if args.github_actions:
        if args.issues or args.comments or args.issue is not None:
            parser.error('Actions mode accepts only event inputs')
    elif not args.issues or not args.comments or (args.issue is not None and not positive(args.issue)):
        parser.error('Offline rehearsal requires --issues and --comments with an optional positive --issue')

    try:
        if args.github_actions:
            env = os.environ
            mode, only, expected = workflow_mode(env, read_json(env['GITHUB_EVENT_PATH']))
        import venue_inbox_maps
        import venue_inbox_trading
        presenters = (venue_inbox_maps.present, venue_inbox_trading.present)
        bundle = read_json(ROOT / 'directory-release.json')
        registry = read_json(ROOT / 'venue-registry.json')
        if args.github_actions:
            token = env.get('GH_TOKEN')
            if not token:
                raise InboxError('Missing job-scoped GitHub token')
            run_online(InboxGitHub(token), bundle, registry, presenters, mode, only, expected, head_commit())
        else:
            issues, comments = read_json(args.issues), read_json(args.comments)
            if not isinstance(issues, list) or not isinstance(comments, dict):
                raise InboxError('Expected an issue list and comment map')
            changes, held, fingerprint = make_plan(issues, comments, bundle, registry, presenters, args.issue)
            summarize(changes, held, fingerprint, {}, show_titles=True)
            rehearse(issues, comments, changes, held, bundle, registry, presenters, args.issue)
    except InboxError as error:
        print(f'Inbox: {error}', file=sys.stderr)
        return 1
    except HTTPError as error:
        print(f'Inbox: GitHub returned HTTP {error.code}', file=sys.stderr)
        return 1
    except (ValueError, KeyError, TypeError, AttributeError, ImportError, OSError, URLError) as error:
        print(f'Inbox: input, renderer or transport failed ({type(error).__name__})', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
