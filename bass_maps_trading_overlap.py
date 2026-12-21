"""Preview or settle one original Maps trading observation on protected main."""

from datetime import date
import json
import os
from pathlib import Path
import re

from bass_maps_case_intake import (
    EVIDENCE, MARKER, OWNER, Intake, IntakeGitHub, baseline_lookup, covered_trading_observation,
    issue_number, presentation_key,
)
from bass_maps_case_evidence import describe
from bass_maps_cases import (
    HEX, REPO, SHA, TEMPORARY, TRADING, UUID, baseline, digest, load_strict, signatures, utc_now,
)
from hermes_google_audit import PUBLIC_RELEASE, RAW_ROOT
from hermes_google_runner import validate_inputs
from venue_inbox import checked_comments, names
from venue_owner_intent import OWNER_ID, bot
from venue_review_cases import owner_user


KIND = 'trading-observation'
STAMP = r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ'
BROWSER = re.compile(rf'^<!-- bass-maps-audit-browser:({UUID}) release:({HEX}) -->$', re.M)
SOURCE = re.compile(rf'\[Registry at the checked GitHub commit\]\(<https://github\.com/'
                    rf'{re.escape(REPO)}/blob/({SHA})/venue-registry\.json>\)')
OBSERVED = re.compile(r'^- (\d{4})&#45;(\d\d)&#45;(\d\d) UTC · '
                      r'\[Observed Maps candidate\]\(<([^<>\r\n]+)>\)', re.M)
SETTLEMENT = re.compile(rf'^<!-- bass-maps-trading-overlap:v1:({HEX}):({STAMP}) -->$', re.M)
ISSUE_FIELDS = ('number', 'id', 'node_id', 'html_url', 'created_at', 'user', 'title', 'body',
                'locked', 'active_lock_reason', 'assignee', 'assignees', 'milestone', 'performed_via_github_app')


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def exact_issue(issue):
    return [[issue.get(key) for key in ISSUE_FIELDS], sorted(names(issue))]


def receipt_body(token, updated):
    return (
        'No change to the directory or trading notice. The retained Maps temporary-closure observation concerns '
        'the published Maps listing and is covered by the existing notice reporting the operator’s statement '
        'that the venue stopped trading as a pub. This closes the duplicate observation. Maps supplied no '
        'verification of current trading, reopening or Bass availability.\n\n'
        f'<!-- bass-maps-trading-overlap:v1:{token}:{updated} -->'
    )


def venue_inputs(bundle, registry, venue):
    row, = [row for row in bundle['rows'] if row['venue_id'] == venue]
    return row, bundle['locations'][venue], registry['venues'][venue], bundle['trading_notices'].get(venue, {})


def original_inputs(api, lookup, head, source, release, bundle, registry):
    if source != head:
        comparison = api.json(f'/compare/{source}...{head}')
        require(comparison.get('status') == 'ahead'
                and (comparison.get('merge_base_commit') or {}).get('sha') == source,
                'Original audit source is outside current main history')
        bundle, registry = (lookup(f'{RAW_ROOT}/{source}/{name}')
                            for name in ('directory-release.json', 'venue-registry.json'))
        validate_inputs(bundle, registry)
    require(bundle['release_id'] == release, 'Original audit release differs from its checked revision')
    return bundle, registry


def original_observation(api, lookup, public, issue, anchor):
    identity, bundle, registry = public
    body = issue['body']
    (venue, kind), = MARKER.findall(body)
    require(kind == KIND, 'Issue is outside the trading observation scope')
    (browser, release), = BROWSER.findall(body)
    source, = SOURCE.findall(body)
    (year, month, day, url), = OBSERVED.findall(body)
    url = url.replace('&amp;', '&')
    old_bundle, old_registry = original_inputs(api, lookup, identity['source_commit'], source, release, bundle, registry)
    row, location, entry, notice = historical = venue_inputs(old_bundle, old_registry, venue)
    live = venue_inputs(bundle, registry, venue)
    # Compare venue inputs and the published notice. Registry audit bookkeeping
    # may advance independently of the original published listing.
    require((row, location, notice) == (live[0], live[1], live[3]),
            'Original venue or notice has changed in the live directory')
    (_, _, evidence), = EVIDENCE.findall(body)
    binding = signatures(row, location)['binding_signature']
    flags = TRADING | TEMPORARY
    case = [venue, binding, evidence, flags, [[flags, f'{year}-{month}-{day}', url]]]
    require(covered_trading_observation(case, *historical, date.fromisoformat(issue['created_at'][:10]))
            and covered_trading_observation(case, *live, utc_now().date()),
            'The exact observation is outside the published cessation notice')
    title, readable = describe(case, *historical, dict(browser=browser, release=release), source)
    evidence_tag = f'<!-- bass-maps-audit-evidence:v1:{venue}:{KIND}:{evidence} -->'
    presentation = f'<!-- bass-maps-audit-presentation:v2:{presentation_key(case)}:review -->'
    marker = f'<!-- bass-maps-audit-case:{venue}:{KIND} -->'
    record = f'<!-- bass-maps-audit-record:v1:{issue["id"]}:{venue}:{KIND} -->'
    require((issue['title'], body) == (title, f'{readable}\n\n{evidence_tag}\n{presentation}\n{marker}')
            and anchor['body'] == f'Audit evidence recorded for this case.\n\n{evidence_tag}\n{presentation}\n\n{record}',
            'Original canonical body or anchored receipt differs')
    return case, browser, live[3]


def reconcile(api, lookup, checkout, number, expected=None):
    public = baseline(lookup)
    identity, bundle, _ = public
    require(identity['source_commit'] == checkout, 'Workflow checkout is stale against protected main')

    def thread():
        issue = api.request('GET', f'/{number}')
        require(issue_number(issue) == number and bot(issue.get('user')) and issue.get('locked') is False
                and issue['state'] in ('open', 'closed') and isinstance(issue.get('body'), str)
                and re.fullmatch(STAMP, issue['created_at'])
                and re.fullmatch(STAMP, issue['updated_at']) and api.unedited_issue(issue),
                'Original bot issue or its edit metadata could not be verified')
        comments = checked_comments(issue, list(api.pages(f'/{number}/comments')))
        require(len(comments) in (1, 2) and all(
            bot(c.get('user')) and re.fullmatch(STAMP, c['created_at']) and c['updated_at'] == c['created_at']
            and c['created_at'] >= issue['created_at'] and api.unedited(c) for c in comments),
            'The case contains replies, edited evidence or unexpected activity')
        return issue, comments

    def guard(case, browser):
        require(lookup(PUBLIC_RELEASE) == bundle, 'The public release changed during reconciliation')
        intake = Intake(api, dict(source=checkout, release=identity['release_id'], cases=[case]), public)
        intake.census()
        venue = case[0]
        key, named = (venue, KIND), (venue, 'named-listing')
        require(intake.index.get(key) == [number] and key not in intake.conflicts and named not in intake.conflicts
                and venue not in intake.trading and not any(
                    intake.issues[n]['state'] == 'open'
                    or any(audit == browser for audit, _ in BROWSER.findall(intake.issues[n]['body'])
                           + BROWSER.findall('\n'.join(c['body'] for c in intake.comments.get(n, []))))
                    for n in intake.index.get(named, [])),
                'A competing or ambiguous case is present')
        require(api.head() == checkout, 'Protected main changed during reconciliation')

    issue, comments = thread()
    anchor, *later = comments
    case, browser, notice = original_observation(api, lookup, public, issue, anchor)
    completion = later[0] if later else None
    original_updated = issue['updated_at']
    if completion:
        (token, original_updated), = SETTLEMENT.findall(completion['body'])
        require(completion['body'] == receipt_body(token, original_updated)
                and completion['created_at'] >= original_updated, 'Existing settlement receipt differs')
    fingerprint = digest([1, checkout, identity['release_id'], notice, exact_issue(issue), anchor, original_updated])
    require(not completion or token == fingerprint, 'Existing settlement receipt is stale or inconsistent')
    if issue['state'] == 'closed':
        require(completion and issue['state_reason'] == 'completed' and bot(issue.get('closed_by'))
                and issue['updated_at'] == issue.get('closed_at') and issue['closed_at'] >= completion['created_at'],
                'The original case was closed outside this settlement')
    else:
        require(issue.get('state_reason') is None and issue.get('closed_at') is None
                and issue.get('closed_by') is None and (not completion or
                    issue['updated_at'] in (original_updated, completion['created_at'])),
                'The open case changed after its original inventory')
    guard(case, browser)
    require(thread() == (issue, comments), 'The issue or comments changed during reconciliation')
    require(api.head() == checkout, 'Protected main changed before settlement')
    if expected is None:
        return 'preview', fingerprint
    require(expected == fingerprint, 'Inventory fingerprint differs from the owner approval')
    if issue['state'] == 'closed':
        return 'already-closed', fingerprint
    if not completion:
        message = receipt_body(fingerprint, original_updated)
        posted = api.request('POST', f'/{number}/comments', {'body': message})
        require(posted.get('body') == message and bot(posted.get('user')), 'Settlement comment response differs')
        after, comments = thread()
        require(comments == [anchor, posted] and exact_issue(after) == exact_issue(issue)
                and after['state'] == 'open' and after.get('state_reason') is None and after.get('closed_at') is None
                and after.get('closed_by') is None and posted['created_at'] >= original_updated
                and after['updated_at'] in (original_updated, posted['created_at']),
                'Settlement thread readback differs or contains new activity')
        issue, completion = after, posted
        guard(case, browser)
        require(thread() == (issue, comments), 'The issue or comments changed before closure')
        require(api.head() == checkout, 'Protected main changed before closure')
    patch = {'state': 'closed', 'state_reason': 'completed'}
    response = api.request('PATCH', f'/{number}', patch)
    guard(case, browser)
    closed, readback = thread()
    require(issue_number(response) == number and response['id'] == issue['id']
            and exact_issue(closed) == exact_issue(issue)
            and all(item.get(k) == v for item in (response, closed) for k, v in patch.items())
            and bot(closed.get('closed_by'))
            and response.get('closed_at') == closed.get('closed_at') == closed['updated_at']
            and closed['closed_at'] >= completion['created_at'] and readback == [anchor, completion],
            'Exact issue closure readback differs')
    return 'closed', fingerprint


def dispatch(env, event):
    inputs = event.get('inputs') or {}
    number, operation = (inputs.get(key, '') for key in ('maps_issue', 'maps_overlap'))
    repository = event.get('repository') or {}
    require(env.get('GITHUB_EVENT_NAME') == 'workflow_dispatch' and env.get('GITHUB_RUN_ATTEMPT') == '1'
            and env.get('GITHUB_REPOSITORY') == repository.get('full_name') == REPO
            and env.get('GITHUB_REF') == 'refs/heads/main' and env.get('GITHUB_REF_PROTECTED') == 'true'
            and event.get('ref') in ('main', 'refs/heads/main') and repository.get('default_branch') == 'main'
            and env.get('GITHUB_ACTOR_ID') == str(OWNER_ID)
            and owner_user(event.get('sender') or {}, OWNER, OWNER_ID)
            and owner_user(repository.get('owner') or {}, OWNER, OWNER_ID)
            and re.fullmatch(SHA, env.get('GITHUB_SHA', ''))
            and re.fullmatch(r'[1-9][0-9]{0,9}', number)
            and (operation == 'preview' or re.fullmatch(HEX, operation))
            and not any(value for key, value in inputs.items()
                        if key not in ('maps_issue', 'maps_overlap')
                        and not (key in ('delivery_resolution', 'replay_kind') and value == 'none')),
            'Use the repository owner’s protected-main dispatch for one Maps overlap')
    return int(number), None if operation == 'preview' else operation


def main():
    event = load_strict(Path(os.environ['GITHUB_EVENT_PATH']).read_bytes())
    number, expected = dispatch(os.environ, event)
    api = IntakeGitHub(os.environ['GH_TOKEN'])
    result, token = reconcile(api, lambda url: baseline_lookup(api, url), os.environ['GITHUB_SHA'], number, expected)
    print(json.dumps(dict(issue=number, result=result, inventory_sha256=token)))


if __name__ == '__main__':
    main()
