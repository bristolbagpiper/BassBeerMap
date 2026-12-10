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

import directions_policy as directions
from directory_release import read_json
from promote_checked_commit import git, promote
from request_pages_release import DIRECTORY_PATHS, LIVE_URL, PagesReleaseError, _git_bytes, publish_and_verify
from send_trading_notice_email import deliver
from venue_owner_evidence import Evidence, EvidenceHold, NeedsOwner
from venue_owner_intent import (BINDING, OWNER_ID, QUESTIONS, RECEIPT, REPOSITORY, body_hash, bot, bound_case,
                               check_payload, digest, google_approval, identity, latest_owner, load_strict, original,
                               owner_scope, provenance, receipt_key, receipts, typed_intent)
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
            return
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

    def effect_on_main(self, candidate, tag, key, *, named=None, policy=False):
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

    def authorize(self, payload, *, require_public=True):
        if payload.get('intent', {}).get('action') in ('maps-directions', 'maps-link', 'maps-point'):
            from bass_maps_owner import authorize

            return authorize(self, payload) if not require_public or self.public() else None
        self.assert_main()
        context = self.context(payload['issue'])
        if not context:
            return None
        issue, tag, reply, seen = context
        if reply['id'] != payload['comment'] or body_hash(reply['body']) != payload['hash']:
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


def production_publish(workflow, env, target, key, number, payload, tag, case, row, scope, reply, evidence, effect):
    from venue_owner_candidate import EXTRAS, MUTABLE, RELEASE_FILES, stage

    root = workflow.root
    if git('status', '--porcelain', '--untracked-files=no'):
        raise ValueError('Protected staging requires a clean checkout')
    automatic = scope['action'] == 'automatic-directions'
    if automatic:
        from bass_maps_owner import authorize_directions, directions_context, recover_directions

    def authorize():
        return authorize_directions(workflow, payload) if automatic else workflow.authorize(payload, require_public=False)

    changed = sorted(path for path in MUTABLE if (target / path).read_bytes() != (root / path).read_bytes())
    for path in changed:
        shutil.copyfile(target / path, root / path)
    git('add', '--', *changed)
    message, trailer = ('Apply checked BassBeerMap directions policy', 'Bass-Directions-Policy') if automatic else (
        'Apply checked BassBeerMap owner decision', 'Bass-Owner-Decision')
    git('-c', 'user.name=github-actions[bot]', '-c', 'user.email=41898282+github-actions[bot]@users.noreply.github.com',
        'commit', '-m', message, '-m', f'{trailer}: {key}', '--', *changed)
    candidate = git('rev-parse', 'HEAD')
    label = 'Directions policy candidate' if automatic else 'Candidate'
    workflow.record(number, 'staged', key, f'{label} `{candidate}` is staged for protected validation.', candidate)

    def recheck():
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
            owner = None if automatic else workflow.api.owner
            # Keep the decision date bound to the candidate while the provider checks use the current clock.
            decision_day = date.fromisoformat(effect['directions_address']['checked_at']) if automatic else today()
            current = stage(baseline, refreshed, tag, case, row, scope, evidence, reply, owner, decision_day)
            if current != effect or any((refreshed / name).read_bytes() != _git_bytes(candidate, name)
                                        for name in (*RELEASE_FILES, *EXTRAS)):
                raise EvidenceHold('fresh-evidence-or-exact-candidate-diff-changed')
        latest = authorize()
        if not latest or latest[2] != scope or latest[0][0]['body'] != auth[0][0]['body']:
            raise ValueError('The publication authority changed while refreshing evidence')

    execution = env['GITHUB_RUN_ID'] + '-' + env['GITHUB_RUN_ATTEMPT']
    promote(REPOSITORY, workflow.api.token, execution, before_publish=recheck, owner_venue=True)
    try:
        publish_and_verify(repository=REPOSITORY, expected_commit=candidate, token=workflow.api.token, opener=open_exact)
    except PagesReleaseError:
        print('::warning::The checked change is on main. Exact Pages readback is pending.')
    after = workflow_at(workflow.api, candidate)
    if automatic:
        found = directions_context(after)
        return recover_directions(after, found, today()) if found else 'original-named-listing-case-not-bound'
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

    def public():
        nonlocal result
        if result is None:
            result = all(public_assets_match(expected).values())
        return result

    def pages_retry(head):
        try:
            publish_and_verify(repository=REPOSITORY, expected_commit=head, token=api.token,
                               timeout_seconds=100, opener=open_exact)
        except PagesReleaseError:
            return False
        return True

    return Workflow(api, Path('.'), commit, public, pages_retry=pages_retry if recover_pages else None)


def main(env=os.environ):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('intake', 'consume', 'directions'))
    args = parser.parse_args()
    if (env['GITHUB_REPOSITORY'] != REPOSITORY or env['GITHUB_REF'] != 'refs/heads/main'
            or env['GITHUB_REPOSITORY_OWNER_ID'] != str(OWNER_ID)):
        raise ValueError('The protected BassBeerMap main workflow is required')
    event = json.loads(Path(env['GITHUB_EVENT_PATH']).read_text(encoding='utf-8'))
    inputs = event.get('inputs') or {}
    if args.mode == 'directions':
        if (env['GITHUB_EVENT_NAME'] != 'workflow_dispatch' or env['GITHUB_RUN_ATTEMPT'] != '1'
                or inputs.get('directions_issue') != str(directions.ISSUE) or inputs.get('owner_decision')
                or inputs.get('issue_number') or inputs.get('delivery_resolution') not in (None, '', 'none')
                or event.get('repository', {}).get('full_name') != REPOSITORY
                or event.get('sender', {}).get('id') != OWNER_ID or env.get('GITHUB_ACTOR_ID') != str(OWNER_ID)):
            raise ValueError('Directions dispatch requires the repository owner and original case #55 alone')
    elif inputs.get('directions_issue'):
        raise ValueError('The single-case directions dispatch cannot run the ordinary publisher modes')
    api = BassGitHub(env['GH_TOKEN'])
    workflow = workflow_at(api, git('rev-parse', 'HEAD'),
                           recover_pages=args.mode == 'directions' or env['GITHUB_EVENT_NAME'] == 'schedule')
    directions_publication_attempted = False

    def publish(*values):
        nonlocal directions_publication_attempted
        directions_publication_attempted = True
        return production_publish(workflow, env, *values)

    if args.mode == 'directions':
        from bass_maps_owner import review_directions

        result = review_directions(workflow, Evidence(), publish, today())
        print(json.dumps({'directions_issue': directions.ISSUE, 'result': result}))
        return int(result not in ('directions-verified-case-open', 'directions-already-verified'))
    if args.mode == 'consume':
        actor = env.get('BASS_HERMES_ACTOR_ID', '')
        raw = inputs.get('owner_decision') or ''
        if (env['GITHUB_EVENT_NAME'] != 'workflow_dispatch' or not re.fullmatch(r'[1-9]\d{0,15}', actor)
                or str(event.get('sender', {}).get('id')) != actor or str(env.get('GITHUB_ACTOR_ID')) != actor
                or event.get('repository', {}).get('full_name') != REPOSITORY or len(raw) > 1000):
            raise ValueError('Rejecting dispatch outside the provisioned deterministic adapter')
        result = workflow.consume(load_strict(raw), Evidence(),
                                  lambda *values: production_publish(workflow, env, *values))
        print(result)
    elif env['GITHUB_EVENT_NAME'] == 'issue_comment' and event.get('repository', {}).get('full_name') == REPOSITORY:
        from bass_maps_owner import review

        number = event['issue']['number']
        result = 'ignored'
        if (event.get('action') == 'created' and owner_user(event.get('sender') or {}, api.owner, OWNER_ID)
                and owner_user(event['comment'].get('user') or {}, api.owner, OWNER_ID)
                and not event['issue'].get('pull_request')):
            result = review(workflow, number, Evidence(), lambda *args: production_publish(workflow, env, *args),
                            today(), event=event)
        print(result if result != 'ignored' else workflow.intake(number, event))
    elif env['GITHUB_EVENT_NAME'] in ('schedule', 'workflow_dispatch') and not inputs.get('owner_decision'):
        scheduled = env['GITHUB_EVENT_NAME'] == 'schedule'
        directions_result = None
        if scheduled:
            from bass_maps_owner import MAX_CASES, candidates, review, review_directions

            day = today()
            directions_result = review_directions(workflow, Evidence(), publish, day)
            print(json.dumps({'directions_issue': directions.ISSUE, 'result': directions_result}))
            if (directions_publication_attempted or directions_result == 'directions-verified-case-open'
                    or api.head() != workflow.head):
                if output := env.get('GITHUB_OUTPUT'):
                    with Path(output).open('a', encoding='utf-8') as handle:
                        handle.write('directions_only=true\n')
                return
        issues = [issue['number'] for issue in api.pages(query='state=open&') if identity(issue)]
        print(json.dumps({number: workflow.intake(number) for number in issues}))
        if scheduled:
            numbers = sorted(number for number in candidates(api) if number != directions.ISSUE
                             or directions_result in ('directions-already-verified', 'automatic-directions-scope-held'))
            if len(numbers) > MAX_CASES:
                offset = day.toordinal() * MAX_CASES % len(numbers)
                numbers = (numbers[offset:] + numbers[:offset])[:MAX_CASES]
            results = {}
            for number in numbers:
                try:
                    results[number] = review(workflow, number, Evidence(),
                        lambda *args: production_publish(workflow, env, *args), day,
                        allow_mail=env.get('BASS_MAPS_OWNER_EMAIL') == '1')
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                    results[number] = f'retry-needed:{type(error).__name__}'
                if api.head() != workflow.head:
                    break  # The next scheduled pass must bind any remaining decisions to the new main.
            print(json.dumps({'maps_owner_cases': results}))


if __name__ == '__main__':
    raise SystemExit(main())
