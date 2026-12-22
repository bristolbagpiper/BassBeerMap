"""GitHub event intake, protected decision consumer, and exact readback recovery."""
import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

from directory_release import read_json
from promote_checked_commit import git, promote
from request_pages_release import DIRECTORY_PATHS, LIVE_URL, PagesReleaseError, _git_bytes, publish_and_verify
from send_trading_notice_email import deliver
from trading_review_clock import daily_intake
from venue_owner_evidence import Evidence, EvidenceHold, NeedsOwner
from venue_owner_intent import (BINDING, OWNER_ID, QUESTIONS, RECEIPT, REPOSITORY, body_hash, bot, bound_case,
                               check_payload, digest, editorial_command, google_approval, identity, latest_owner,
                               load_strict, original, owner_scope, provenance, receipt_key, receipts, typed_intent)
from venue_owner_maps import MapsHold, verify_directions, verify_visitor
from venue_owner_transport import BassGitHub, open_exact, public_assets_match
from venue_review_cases import load_cases, owner_user


def today():
    return datetime.now(timezone.utc).date()


class Workflow:
    def __init__(self, api, root, head, public, *, send=deliver, binding_time=None, pages_retry=None,
                 visitor=verify_visitor, directions_visitor=verify_directions):
        self.api, self.root, self.head = api, root, head
        self.public, self.send = public, send
        self.pages_retry = pages_retry
        self.visitor = visitor
        self.directions_visitor = directions_visitor
        self.registry = read_json(root / 'venue-registry.json')
        self.bundle = read_json(root / 'directory-release.json')
        _, self.cases = load_cases(root)
        self.binding_time = binding_time or (lambda sha: git('show', '-s', '--format=%cI', sha))

    def assert_main(self):
        if self.api.head() != self.head:
            raise ValueError('Production main advanced')

    def context(self, number):
        issue = self.api.request('GET', f'/{number}')
        tag = identity(issue)
        if issue.get('number') != number or not tag:
            return None
        siblings = [item['number'] for item in self.api.pages(query='state=open&')
                    if (marker := identity(item)) and marker[:2] == tag[:2]]
        if siblings != [number]:
            return None
        comments = list(self.api.pages(f'/{number}/comments'))
        reply = latest_owner(issue, comments)
        if not original(reply):
            return None
        direct = self.api.request('GET', f"/comments/{reply['id']}")
        fields = ('id', 'node_id', 'created_at', 'updated_at', 'body', 'html_url', 'user', 'performed_via_github_app')
        if any(direct.get(key) != reply.get(key) for key in fields) or not self.api.unedited(direct):
            return None
        return issue, tag, reply, receipts(comments)

    def bound(self, context):
        issue, tag, reply, seen = context
        evidence = bound_case(issue, tag, self.cases, self.bundle)
        if not evidence:
            return None
        earlier = seen.get(('ack', receipt_key(issue, reply)))
        if earlier and evidence != earlier:
            return None
        if tag[0] != 'trading':
            revision = BINDING.findall(issue['body'])[0][0]
            if subprocess.run(['git', 'merge-base', '--is-ancestor', revision, self.head], capture_output=True).returncode:
                return None
            replied = datetime.fromisoformat(reply['created_at'])
            if replied < datetime.fromisoformat(self.binding_time(revision)):
                return None
        return evidence

    def record(self, number, name, key, text, extra=''):
        comments = list(self.api.pages(f'/{number}/comments'))
        current = receipts(comments)
        if (name, key) in current and (not extra or current[name, key] == extra):
            return False
        marker = f"<!-- bass-owner-decision:v1:{name}:{key}{':' + extra if extra else ''} -->"
        values = {'body': f'{text}\n\n{marker}'}
        if name == 'staged' and (name, key) in current:
            matches = [comment['id'] for comment in comments if bot(comment.get('user'))
                       and any((stage, item) == (name, key) for stage, item, _ in RECEIPT.findall(comment.get('body') or ''))]
            if len(matches) != 1:
                raise ValueError('Expected one staged candidate receipt')
            self.api.request('PATCH', f'/comments/{matches[0]}', values)
        else:
            self.api.request('POST', f'/{number}/comments', values)
        current = receipts(self.api.pages(f'/{number}/comments'))
        if current.get((name, key)) != extra:
            raise RuntimeError('GitHub did not confirm the exact on-ticket receipt')
        return True

    def recover(self, context):
        issue, tag, reply, seen = context
        number, key = issue['number'], receipt_key(issue, reply)
        candidate = seen.get(('staged', key))
        venue = tag[1]
        entry = self.registry['venues'].get(venue, {})
        named = google_approval(entry, reply) if tag[0] != 'trading' else None
        if candidate and self.effect_on_main(candidate, tag, key, named=named):
            if not self.public():
                if named:
                    return 'awaiting-readback'
                published_day = datetime.fromisoformat(self.binding_time(candidate)).date()
                if not self.pages_retry or (today() - published_day).days > 3:
                    return 'awaiting-readback'
                self.assert_main()
                self.record(number, 'pages', key, 'Exact public asset readback is pending. Checking the existing Pages release.')
                if not self.pages_retry(self.head):
                    return 'awaiting-readback'
            if named:
                if not provenance(self.registry, self.bundle, tag, reply):
                    return 'awaiting-readback'
                try:
                    row = dict(entry['listing'], venue_id=venue)
                    self.visitor(row, self.bundle['locations'][venue], named, LIVE_URL + '/')
                except MapsHold as error:
                    print(f'Owner case #{number} awaits rendered public Maps readback ({error}).')
                    return 'awaiting-readback'
            self.assert_main()
            live = self.context(number)
            if not live or receipt_key(live[0], live[2]) != key or live[0]['body'] != issue['body']:
                return 'superseded'
            outstanding = tag[0] != 'trading' and tag[:2] in self.cases
            suffix = ' The case stays open for its remaining venue question.' if outstanding else ''
            self.record(number, 'public', key,
                        f'The checked venue decision is verified in the public directory at `{self.head}`.{suffix}', self.head)
            if outstanding:
                return 'published-case-open'
            live = self.context(number)
            if not live or receipt_key(live[0], live[2]) != key or live[0]['body'] != issue['body']:
                return 'superseded'
            self.assert_main()
            self.api.request('PATCH', f'/{number}', {'state': 'closed', 'state_reason': 'completed'})
            closed = self.api.request('GET', f'/{number}')
            if closed.get('state') != 'closed' or closed.get('state_reason') != 'completed':
                raise RuntimeError('GitHub did not confirm case closure')
            return 'closed'
        if named:
            # A promoted named approval must never turn into another stage or
            # send while its publication receipt or exact effect is unresolved.
            return 'awaiting-readback'
        if provenance(self.registry, self.bundle, tag, reply):
            return 'already-live' if self.public() else 'awaiting-readback'
        return None

    def effect_on_main(self, candidate, tag, key, *, named=None, policy=False, explicit_pin=None):
        if not re.fullmatch(r'[0-9a-f]{40}', candidate):
            return False
        if subprocess.run(['git', 'merge-base', '--is-ancestor', candidate, self.head], capture_output=True).returncode:
            return False
        trailer = 'Bass-Directions-Policy' if policy else 'Bass-Owner-Decision'
        if f'{trailer}: {key}' not in git('show', '-s', '--format=%B', candidate).splitlines():
            return False
        previous = json.loads(_git_bytes(candidate, 'directory-release.json'))
        venue = tag[1]
        if tag[0] == 'trading':
            return previous['trading_notices'].get(venue) == self.bundle['trading_notices'].get(venue)
        registry = json.loads(_git_bytes(candidate, 'venue-registry.json'))
        if explicit_pin and explicit_pin not in registry['venues'][venue].get('maps_point_approvals', []):
            return False
        if policy and (registry['venues'][venue].get('reviewed_postal_address') !=
                       self.registry['venues'][venue].get('reviewed_postal_address')):
            return False
        if named:
            location = previous['locations'].get(venue, {})
            entry = registry['venues'].get(venue, {})
            live = self.registry['venues'][venue]['listing']
            return (named in entry.get('location_approvals', []) and location.get('precision') == 'venue'
                    and location.get('google_listing') == named['google_link']
                    and {k: location.get(k) for k in ('lat', 'lng')} == named['approved_point']
                    and all(entry['listing'].get(k) == live[k] for k in ('pub_name', 'place_name', 'postcode')))
        return (previous['locations'].get(venue) == self.bundle['locations'].get(venue) and
                registry['venues'][venue]['listing'] == self.registry['venues'][venue]['listing'])

    def intake(self, number, event=None):
        context = self.context(number)
        if not context:
            return 'ignored'
        issue, tag, reply, seen = context
        if event and (event.get('action') != 'created' or not owner_user(event.get('sender') or {}, self.api.owner, OWNER_ID)
                      or event['issue'].get('body') != issue['body'] or
                      any(event['comment'].get(key) != reply.get(key) for key in ('id', 'body', 'created_at', 'updated_at'))):
            return 'ignored'
        if tag[0] == 'trading' and editorial_command(reply['body'], tag[2]['notice']):
            return 'trading-js-reply'
        self.assert_main()
        existing = self.recover(context)
        if existing:
            return existing
        key = receipt_key(issue, reply)
        evidence = self.bound(context)
        if not evidence or not self.public():
            return 'stale-or-awaiting-readback'
        self.record(number, 'ack', key, 'Owner reply received for checked review. This receipt records no publication.', evidence)
        if not event and ('question', key) in seen:
            for question in QUESTIONS:
                if self.question_key(number, question) == seen['question', key]:
                    self.mail(context, question)
                    break
        return 'recorded'

    def question_key(self, number, question):
        return digest([number, question])

    def mail(self, context, question):
        issue, _, reply, _ = context
        number, key = issue['number'], receipt_key(issue, reply)
        qid = self.question_key(number, question)
        self.assert_main()
        live = self.context(number)
        if not live or receipt_key(live[0], live[2]) != key or not self.bound(live):
            return
        seen = live[3]
        self.record(number, 'question', key, QUESTIONS[question], qid)
        for attempt in range(3):
            delivery_key = digest([qid, attempt])
            outcome = seen.get(('mail', delivery_key))
            if outcome in ('accepted', 'uncertain') or (('reserved', delivery_key) in seen and not outcome):
                return
            if not outcome:
                break
        else:
            return
        self.record(number, 'reserved', delivery_key, 'One targeted owner email reserved for this question.')
        try:
            result = self.send({'subject': f'BassBeerMap case #{number} needs a decision',
                                'body': f"{QUESTIONS[question]}\n\n{self.api.url(number)}\n",
                                'messageId': f'<bass-owner-{qid}@bassbeermap.com>'})
        except (OSError, ValueError):
            result = 'uncertain'
        if result not in ('accepted', 'failed_pre_send'):
            result = 'uncertain'
        self.record(number, 'mail', delivery_key, f'Targeted email result: {result.replace("_", " ")}.', result)

    def authorize(self, payload, *, require_public=True, evidence=None):
        if payload.get('intent', {}).get('action') in ('maps-directions', 'maps-link', 'maps-point', 'maps-owner-pin'):
            from bass_maps_owner import authorize

            return authorize(self, payload, evidence) if not require_public or self.public() else None
        self.assert_main()
        context = self.context(payload['issue'])
        if not context:
            return None
        issue, tag, reply, seen = context
        if reply['id'] != payload['comment'] or body_hash(reply['body']) != payload['hash']:
            return None
        if tag[0] == 'trading' and editorial_command(reply['body'], tag[2]['notice']):
            return None
        if payload['head'] != self.head or self.bound(context) != payload['evidence']:
            return None
        row = dict(self.registry['venues'][tag[1]]['listing'], venue_id=tag[1])
        scope = owner_scope(reply['body'], tag[0], row['postcode'])
        if require_public and not self.public():
            return None
        return context, row, scope

    def check_google_binding(self, context, scope):
        if scope.get('pin_source') != 'google' or scope.get('google_cid'):
            return
        issue, tag, _, _ = context
        revision = BINDING.findall(issue['body'])[0][0]
        venue = tag[1]
        try:
            bound = self.bundle if revision == self.head else json.loads(_git_bytes(revision, 'directory-release.json'))
        except (PagesReleaseError, ValueError) as error:
            raise EvidenceHold('could-not-read-original-google-link-binding') from error
        original_link = bound['locations'].get(venue, {}).get('google_listing')
        current_link = self.bundle['locations'][venue].get('google_listing')
        if original_link != current_link or (scope.get('google_linked') and not original_link):
            raise EvidenceHold('original-linked-google-business-missing-or-changed')

    def consume(self, payload, evidence, publish):
        from venue_owner_candidate import stage

        check_payload(payload)
        if payload['intent']['action'].startswith('maps-ai-'):
            from bass_maps_interpretation import consume

            return consume(self, payload, evidence)
        authorization = self.authorize(payload, require_public=False)
        if not authorization:
            return 'stale-or-superseded'
        context, row, scope = authorization
        issue, tag, reply, seen = context
        if result := self.recover(context):
            return result
        if not self.public():
            return 'awaiting-readback'
        number, key = issue['number'], receipt_key(issue, reply)
        self.record(number, 'ack', key, 'Owner reply received for checked review. This receipt records no publication.', payload['evidence'])
        if not scope:
            self.mail(context, 'trading' if tag[0] == 'trading' else 'scope')
            return 'awaiting-owner'
        if payload['intent'] != typed_intent(scope):
            return 'interpretation-disagrees-with-original'
        case = self.cases.get(tag[:2])
        try:
            self.check_google_binding(context, scope)
            with tempfile.TemporaryDirectory(prefix='bass-owner-candidate-') as directory:
                target = Path(directory)
                effect = stage(self.root, target, tag, case, row, scope, evidence, reply, self.api.owner, today())
                result = publish(target, key, number, payload, tag, case, row, scope, reply, evidence, effect)
        except NeedsOwner as error:
            self.mail(context, error.question)
            return 'awaiting-owner'
        except EvidenceHold as error:
            print(f'Owner case #{number} awaits independent evidence ({error}).')
            return 'awaiting-evidence'
        return result or 'promoted'


def recheck_owner_candidate(workflow, candidate, payload, tag, case, row, scope, reply, evidence, effect):
    from venue_owner_candidate import EXTRAS, RELEASE_FILES, stage

    def authorize():
        return workflow.authorize(payload, require_public=False, evidence=evidence)

    fresh = all(public_assets_match({path: _git_bytes(workflow.head, path) for path in DIRECTORY_PATHS}).values())
    auth = authorize() if fresh else None
    if not auth or auth[2] != scope:
        raise ValueError('The publication authority or its binding changed during protected validation')
    workflow.check_google_binding(auth[0], scope)
    # Re-run the canonical provider reads and exact stage from the parent.
    with tempfile.TemporaryDirectory(prefix='bass-owner-recheck-') as directory:
        baseline, refreshed = Path(directory) / 'base', Path(directory) / 'checked'
        sources = (*RELEASE_FILES, *EXTRAS)
        if tag[0] == 'maps-audit':
            sources += ('audit/closed-review-decisions.json',)
        for path in sources:
            file = baseline / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(_git_bytes(workflow.head, path))
        if scope['action'] == 'maps-directions':
            decision_day = date.fromisoformat(effect['directions_address']['checked_at'])
        elif scope['action'] == 'maps-owner-pin':
            decision_day = date.fromisoformat(effect['checked_at'])
        else:
            decision_day = today()
        current = stage(baseline, refreshed, tag, case, row, scope, evidence, reply, workflow.api.owner, decision_day)
        if current != effect or any((refreshed / name).read_bytes() != _git_bytes(candidate, name)
                                    for name in (*RELEASE_FILES, *EXTRAS)):
            raise EvidenceHold('fresh-evidence-or-exact-candidate-diff-changed')
    latest = authorize()
    if not latest or latest[2] != scope or latest[0][0]['body'] != auth[0][0]['body']:
        raise ValueError('The publication authority changed while refreshing evidence')


def production_publish(workflow, env, target, key, number, payload, tag, case, row, scope, reply, evidence, effect):
    from venue_owner_candidate import MUTABLE

    root = workflow.root
    if git('status', '--porcelain', '--untracked-files=no'):
        raise ValueError('Protected staging requires a clean checkout')
    changed = sorted(path for path in MUTABLE if (target / path).read_bytes() != (root / path).read_bytes())
    for path in changed:
        shutil.copyfile(target / path, root / path)
    git('add', '--', *changed)
    git('-c', 'user.name=github-actions[bot]', '-c', 'user.email=41898282+github-actions[bot]@users.noreply.github.com',
        'commit', '-m', 'Apply checked BassBeerMap owner decision', '-m', f'Bass-Owner-Decision: {key}', '--', *changed)
    candidate = git('rev-parse', 'HEAD')
    workflow.record(number, 'staged', key, f'Candidate `{candidate}` is staged for protected validation.', candidate)

    def recheck():
        recheck_owner_candidate(workflow, candidate, payload, tag, case, row, scope, reply, evidence, effect)

    execution = env['GITHUB_RUN_ID'] + '-' + env['GITHUB_RUN_ATTEMPT']
    promote(REPOSITORY, workflow.api.token, execution, before_publish=recheck, owner_venue=True)
    try:
        publish_and_verify(repository=REPOSITORY, expected_commit=candidate, token=workflow.api.token, opener=open_exact)
    except PagesReleaseError:
        print('::warning::The checked change is on main. Exact Pages readback is pending.')
    after = workflow_at(workflow.api, candidate)
    if tag[0] == 'maps-audit':
        from bass_maps_owner import recover

        return recover(after, number, today=today()) or 'awaiting-readback'
    if context := after.context(number):
        result = after.recover(context)
        if 'google_link' in effect:
            return result or 'awaiting-readback'
    if 'google_link' in effect:
        return 'awaiting-readback'


def workflow_at(api, commit, *, recover_pages=False):
    expected = {path: _git_bytes(commit, path) for path in DIRECTORY_PATHS}
    result = None

    def public(*, refresh=False):
        nonlocal result
        if result is None or refresh:
            result = all(public_assets_match(expected).values())
        return result

    def pages_retry(head):
        nonlocal result
        try:
            publish_and_verify(repository=REPOSITORY, expected_commit=head, token=api.token,
                               timeout_seconds=100, opener=open_exact)
        except PagesReleaseError:
            return False
        if head == commit:
            result = True
        return True

    return Workflow(api, Path('.'), commit, public, pages_retry=pages_retry if recover_pages else None)


def replay_request(env, event):
    inputs = event.get('inputs') or {}
    kind, raw = inputs.get('replay_kind'), inputs.get('replay_replies')
    if (env.get('GITHUB_EVENT_NAME') != 'workflow_dispatch' or env.get('GITHUB_RUN_ATTEMPT') != '1'
            or event.get('repository', {}).get('full_name') != REPOSITORY
            or not owner_user(event.get('sender') or {}, REPOSITORY.split('/')[0], OWNER_ID)
            or env.get('GITHUB_ACTOR_ID') != str(OWNER_ID)
            or kind not in ('maps', 'trading') or not isinstance(raw, str) or not 0 < len(raw) <= 300):
        raise ValueError('Use an isolated replay dispatch from the verified repository owner')
    ordinary_inputs = {'maps_issue', 'maps_reply_comment', 'maps_reconcile', 'maps_overlap', 'owner_decision',
                       'issue_number', 'daily_slot'}
    if (inputs.keys() - ordinary_inputs - {'replay_kind', 'replay_replies', 'delivery_resolution'}
            or any(inputs.get(key) not in (None, '') for key in ordinary_inputs)
            or inputs.get('delivery_resolution') not in (None, '', 'none')):
        raise ValueError('Replay cannot be combined with other workflow options')
    try:
        pairs = json.loads(raw)
    except ValueError:
        raise ValueError('Replay replies must be a JSON array of issue and comment ID pairs') from None
    if (type(pairs) is not list or not 1 <= len(pairs) <= (1 if kind == 'maps' else 5)
            or any(type(pair) is not list or len(pair) != 2 or
                   any(type(value) is not int or not 0 < value < 2**53 for value in pair) for pair in pairs)
            or any(len({pair[index] for pair in pairs}) != len(pairs) for index in (0, 1))):
        raise ValueError('Replay requires distinct positive, safe integer issue and comment IDs')
    return kind, pairs


def replay_maps(workflow, number, comment, evidence, publish, day):
    from bass_maps_owner import (RAMS_HEAD, authenticated_reply, context, directions, question_current,
                                 reply_scope, review)

    workflow.assert_main()
    if number == RAMS_HEAD[0]:
        return 'use-restricted-maps-replay'
    from bass_maps_direct import intent as direct_intent
    from bass_maps_case_intake import issue_number
    from bass_maps_owner_pin import coordinates
    from venue_owner_intent import latest_owner

    issue = workflow.api.request('GET', f'/{number}')
    if not issue_number(issue):
        return 'ineligible-maps-reply'
    original = latest_owner(issue, list(workflow.api.pages(f'/{number}/comments')))
    if original and original['id'] == comment and coordinates(original['body']):
        return review(workflow, number, evidence, publish, day, event={'issue': issue, 'comment': original},
                      original_pin_replay=True)
    if original and original['id'] == comment and direct_intent(original['body']):
        return review(workflow, number, evidence, publish, day, event={'issue': issue, 'comment': original})
    found = context(workflow, number)
    if not found:
        return 'ineligible-maps-reply'
    issue, state, _, _, location, entry = found
    reply = authenticated_reply(workflow, found)
    if (issue.get('locked') or '<!-- bassbeermap-trading-review:' in issue['body']
            or state['status'] != 'owner_question' or not reply or reply['id'] != comment
            or not question_current(found, state['question'])
            or (number == directions.ISSUE and (entry.get('reviewed_postal_address') or {}).get('policy') == directions.RULE)
            or (state['question']['field'] == 'postal_directions' and
                (location.get('directions_address') or {}).get('policy_verified'))
            or not reply_scope(reply['body'], state['question'], location=location)):
        return 'ineligible-maps-reply'
    # Pass the original GitHub records into the same event checks as issue_comment.
    return review(workflow, number, evidence, publish, day, event={'issue': issue, 'comment': reply})


def main(env=os.environ):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('intake', 'consume', 'maps-notice', 'maps-replay', 'maps-reconcile', 'replay'))
    args = parser.parse_args()
    if (env['GITHUB_REPOSITORY'] != REPOSITORY or env['GITHUB_REF'] != 'refs/heads/main'
            or env['GITHUB_REPOSITORY_OWNER_ID'] != str(OWNER_ID)):
        raise ValueError('The protected BassBeerMap main workflow is required')
    event = json.loads(Path(env['GITHUB_EVENT_PATH']).read_text(encoding='utf-8'))
    inputs = event.get('inputs') or {}
    daily = daily_intake(env, event)
    if daily is not None and args.mode != 'intake':
        raise ValueError('daily_trading_dispatch_requires_intake')
    scheduled = daily is not None or env['GITHUB_EVENT_NAME'] == 'schedule'
    if args.mode == 'replay':
        kind, pairs = replay_request(env, event)
        api = BassGitHub(env['GH_TOKEN'])
        head = git('rev-parse', 'HEAD')
        if api.head() != head:
            raise ValueError('Replay requires the current production main checkout')
        if kind == 'trading':
            return 0  # The JavaScript worker verifies and processes the target replies.
        workflow = workflow_at(api, head)
        (number, comment), = pairs
        result = replay_maps(workflow, number, comment, Evidence(),
                             lambda *values: production_publish(workflow, env, *values), today())
        print(json.dumps({'maps_issue': number, 'result': result}))
        return int(result not in ('closed', 'publisher_review', 'owner_question', 'retained-awaiting-readback',
                                  'awaiting-readback', 'awaiting-exact-release-assets', 'awaiting-rendered-readback',
                                  'already-recorded', 'clarification-recorded', 'duplicate-proposed', 'duplicate-confirmed'))
    if inputs.get('replay_replies') or inputs.get('replay_kind') not in (None, '', 'none'):
        raise ValueError('Replay inputs cannot run ordinary workflow modes')
    comment_id = inputs.get('maps_reply_comment') or ''
    reconciliation = inputs.get('maps_reconcile') or ''
    if args.mode in ('maps-notice', 'maps-replay', 'maps-reconcile'):
        number = inputs.get('maps_issue') or ''
        if (env['GITHUB_EVENT_NAME'] != 'workflow_dispatch' or env['GITHUB_RUN_ATTEMPT'] != '1'
                or not re.fullmatch(r'[1-9][0-9]{0,9}', number) or inputs.get('owner_decision')
                or inputs.get('issue_number') or inputs.get('delivery_resolution') not in (None, '', 'none')
                or event.get('repository', {}).get('full_name') != REPOSITORY
                or event.get('sender', {}).get('id') != OWNER_ID or env.get('GITHUB_ACTOR_ID') != str(OWNER_ID)):
            raise ValueError('Maps dispatch requires the repository owner and one original Maps case')
        if args.mode == 'maps-replay':
            from bass_maps_owner import RAMS_HEAD, RAMS_HEAD_REPLY

            if (number, comment_id) != (str(RAMS_HEAD[0]), str(RAMS_HEAD_REPLY)):
                raise ValueError('Maps replay is limited to the original #56 reply')
        if (bool(reconciliation) != (args.mode == 'maps-reconcile')
                or reconciliation and not re.fullmatch(r'[a-f0-9]{64}', reconciliation)
                or args.mode != 'maps-replay' and comment_id):
            raise ValueError('Use exactly one single-case Maps operation')
    elif inputs.get('maps_issue') or comment_id or reconciliation:
        raise ValueError('The single-case Maps dispatch cannot run the ordinary publisher modes')
    api = BassGitHub(env['GH_TOKEN'])
    workflow = workflow_at(api, git('rev-parse', 'HEAD'), recover_pages=scheduled)
    if args.mode == 'maps-reconcile':
        from bass_maps_owner import reconcile

        result = reconcile(workflow, int(number), reconciliation)
        print(json.dumps({'maps_issue': int(number), 'result': result}))
        return int(result not in ('closed', 'already-reconciled'))
    if args.mode == 'maps-replay':
        from bass_maps_owner import replay_rams_head_reply

        result = replay_rams_head_reply(workflow)
        print(json.dumps({'maps_issue': int(number), 'maps_reply_comment': int(comment_id), 'result': result}))
        return int(result not in ('retained', 'already-retained'))
    if args.mode == 'maps-notice':
        from bass_maps_owner import review

        result = review(workflow, int(number), Evidence(), None, today(), allow_mail=True, notice_only=True)
        print(json.dumps({'maps_issue': int(number), 'result': result}))
        return int(result not in ('notice-accepted', 'notice-already-accepted', 'no-owner-decision-needed',
                                  'closed', 'closed-reassessed', 'already-reassessed'))
    if args.mode == 'consume':
        actor = env.get('BASS_HERMES_ACTOR_ID', '')
        raw = inputs.get('owner_decision') or ''
        if (env['GITHUB_EVENT_NAME'] != 'workflow_dispatch' or not re.fullmatch(r'[1-9]\d{0,15}', actor)
                or str(event.get('sender', {}).get('id')) != actor or str(env.get('GITHUB_ACTOR_ID')) != actor
                or event.get('repository', {}).get('full_name') != REPOSITORY or len(raw) > 1000):
            raise ValueError('Rejecting dispatch outside the provisioned deterministic adapter')
        payload = load_strict(raw)
        maps_interpretation = (isinstance(payload, dict) and isinstance(payload.get('intent'), dict)
                               and str(payload['intent'].get('action', '')).startswith('maps-ai-'))
        try:
            result = workflow.consume(payload, Evidence(), lambda *values: production_publish(workflow, env, *values))
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            if not maps_interpretation:
                raise
            print('interpretation-verification-held')
            return 1
        print(result)
    elif env['GITHUB_EVENT_NAME'] == 'issue_comment' and event.get('repository', {}).get('full_name') == REPOSITORY:
        from bass_maps_owner import review

        number = event['issue']['number']
        result = 'ignored'
        if (event.get('action') == 'created' and owner_user(event.get('sender') or {}, api.owner, OWNER_ID)
                and owner_user(event['comment'].get('user') or {}, api.owner, OWNER_ID)
                and not event['issue'].get('pull_request')):
            try:
                result = review(workflow, number, Evidence(), lambda *args: production_publish(workflow, env, *args),
                                today(), event=event)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                issue_body = event['issue'].get('body') or ''
                if not any(tag in issue_body for tag in ('<!-- bass-maps-audit-case:', '<!-- bass-pin-duplicate:v1:')):
                    raise
                print('maps-verification-held')
                return 1
        print(result if result != 'ignored' else workflow.intake(number, event))
        if result.startswith('explicit-pin-') and result.endswith('-held'):
            return 1
    elif env['GITHUB_EVENT_NAME'] in ('schedule', 'workflow_dispatch') and not inputs.get('owner_decision'):
        issues = [issue['number'] for issue in api.pages(query='state=open&') if identity(issue)]
        print(json.dumps({number: workflow.intake(number) for number in issues}))
        if scheduled:
            from bass_maps_owner import MAX_CASES, publisher_batch, review

            day = today()
            allow_mail = env.get('BASS_MAPS_OWNER_EMAIL') == '1'
            numbers, cohorts = publisher_batch(workflow, day, allow_mail=allow_mail)
            results = {}
            decisions = sorted(number for number, cohort in cohorts.items() if cohort == 'decision')
            closures = sorted(number for number, cohort in cohorts.items() if cohort == 'no-change')
            for number in decisions + numbers[:MAX_CASES] + closures[:1]:
                try:
                    results[number] = review(workflow, number, Evidence(),
                        lambda *args: production_publish(workflow, env, *args), day,
                        allow_mail=allow_mail, scheduled=True)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                    results[number] = f'retry-needed:{type(error).__name__}'
                if api.head() != workflow.head or git('rev-parse', 'HEAD') != workflow.head:
                    break  # A published or rejected candidate requires a fresh checkout for the next decision.
            print(json.dumps({'maps_owner_cases': results}))


if __name__ == '__main__':
    raise SystemExit(main())
