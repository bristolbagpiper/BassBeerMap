"""Run the protected entry point against saved issue pages and disposable release files."""
import argparse
import copy
import io
import json
import re
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from bass_pin_review import direct_intent
from convert_pdf_to_csv import PdfReader, parse_pdf_rows
from directory_release import REDIRECTS, RELEASE_FILES, read_json, write_rows
from ingest_directory import stage_import
from tests.rehearse_maps_inventory import OfflineInventoryApi, load_fixture
from venue_owner_intent import OWNER_ID, REPOSITORY, bot
from venue_owner_survivor import (EXTRAS, ISSUE_EDITS_QUERY, LIVE_URL, OWNER, OUTPUTS, PDF, WORKFLOW,
                                  SurvivorGitHub, copy_inputs, execute, require, validate_candidate)

ROOT = Path(__file__).resolve().parents[1]
BASE, PUBLISHED = 'a' * 40, 'b' * 40
OWNER_USER = dict(id=OWNER_ID, login=OWNER, type='User')
SIMULATED_ACTIONS_APP = dict(id=15368, slug='github-actions', node_id='fictional_actions_app',
                             client_id='fictional_client_id')


class SavedGraphQL(SurvivorGitHub):
    def __init__(self, responses):
        super().__init__('offline-fixture')
        self.responses = responses

    def _json(self, url, method, payload):
        require(url == 'https://api.github.com/graphql' and method == 'POST'
                and payload['query'].strip().startswith('query('), 'Unexpected GraphQL operation')
        identifier = payload['variables']['id']
        require(identifier in self.responses, 'A required GraphQL readback is missing')
        response = copy.deepcopy(self.responses[identifier])
        node = (response.get('data') or {}).get('node')
        if node and payload['query'] != ISSUE_EDITS_QUERY and '... on Issue {' in payload['query']:
            response['data']['node'] = {key: node[key] for key in ('id', 'url', 'body', 'lastEditedAt') if key in node}
        return response


class Inventory(OfflineInventoryApi):
    def __init__(self, issues, comments, number, graphql=None):
        super().__init__(issues, comments)
        self.target = number
        self.graphql = SavedGraphQL(graphql) if graphql is not None else None
        latest = max(datetime.fromisoformat(item['created_at'].replace('Z', '+00:00'))
                     for item in self.comments[number])
        self.stamp = (latest + timedelta(seconds=1)).isoformat().replace('+00:00', 'Z')

    def unedited(self, comment):
        if self.graphql and comment.get('node_id') != 'simulated_receipt':
            return self.graphql.unedited(comment)
        return not comment.get('lastEditedAt') and super().unedited(comment)

    def unedited_issue(self, issue):
        if self.graphql:
            return self.graphql.unedited_issue(issue)
        return bool(issue.get('node_id')) and not issue.get('lastEditedAt')

    def issue_edit_history(self, issue):
        return self.graphql.issue_edit_history(issue) if self.graphql else None

    def actions_run(self, run_id):
        return dict(id=int(run_id), run_attempt=1, status='in_progress', event='workflow_dispatch',
                    path=WORKFLOW, head_branch='main', head_sha=BASE if run_id == '1' else PUBLISHED,
                    repository={'full_name': REPOSITORY}, head_repository={'full_name': REPOSITORY},
                    actor=OWNER_USER, triggering_actor=OWNER_USER)

    def request(self, method, endpoint, payload=None):
        result = super().request(method, endpoint, payload)
        if method == 'POST':
            saved = self.comments[self.target][-1]
            saved['node_id'] = result['node_id'] = 'simulated_receipt'
            saved['performed_via_github_app'] = dict(SIMULATED_ACTIONS_APP)
            result['performed_via_github_app'] = {key: value for key, value in SIMULATED_ACTIONS_APP.items()
                                                  if key != 'client_id'}
            result['reactions'] = {'total_count': 0}
            self.issues[self.target]['comments'] += 1
        elif method == 'GET' and endpoint.startswith('/comments/') and bot(result.get('user')):
            app = result.get('performed_via_github_app') or {}
            if app.get('id') == 15368 and app.get('slug') == 'github-actions':
                app.pop('client_id', None)
            result['reactions'] = {'total_count': 1}
        return result


class Response(io.BytesIO):
    def __init__(self, data, url):
        super().__init__(data)
        self.url = url

    def geturl(self):
        return self.url


class Offline:
    def __init__(self, source, output, api):
        self.root, self.public = output / 'main', output / 'public'
        copy_inputs(source, self.root)
        copy_inputs(source, self.public)
        self.api = api
        self.sha, self.promotions, self.deployments = BASE, 0, 0
        self.render_checks = 0
        self.render_available = True

    def check_remote(self, sha):
        require(self.sha == sha, 'Simulated protected main moved')

    check_head = check_remote

    def check_candidate(self, target):
        require(all((self.candidate / name).read_bytes() == (target / name).read_bytes()
                    for name in RELEASE_FILES), 'Simulated commit lost staged bytes')

    def promote(self, head, target, before_publish, execution):
        self.check_remote(head)
        self.candidate = target
        before_publish()
        self.check_remote(head)
        self.promotions += 1
        self.sha = PUBLISHED
        for name in OUTPUTS:
            (self.root / name).write_bytes((target / name).read_bytes())
        return self.sha

    def publication_commit(self, head, retired, record):
        self.check_remote(head)
        require(self.promotions == 1 and self.candidate.is_dir()
                and read_json(self.candidate / 'venue-registry.json')[REDIRECTS][retired] == record,
                'Simulated commit is missing the original redirect')
        return PUBLISHED

    def deploy(self, commit):
        self.check_remote(commit)
        self.deployments += 1
        copy_inputs(self.root, self.public)

    def opener(self, request, timeout):
        url = request.full_url
        match = re.fullmatch(re.escape(LIVE_URL) + r'/(pubs\.csv|directory-release\.json|latest-bass-directory\.pdf)?', url)
        if not match:
            raise AssertionError('Unexpected external URL in rehearsal')
        served = (self.public / (match[1] or 'index.html')).read_bytes()
        if not match[1]:
            served += b'\n<!-- fictional Pages delivery insertion -->\n'
        return Response(served, url)

    def rendered(self, survivor, retired, bundle):
        if not self.render_available:
            raise OSError('Simulated visitor browser is inaccessible')
        require(bundle['venue_id_aliases'][retired] == survivor, 'Simulated visitor alias did not resolve')
        require([row['venue_id'] for row in bundle['rows']].count(survivor) == 1
                and retired not in {row['venue_id'] for row in bundle['rows']},
                'Simulated visitor bundle does not contain exactly one surviving listing')
        for selected in (survivor, retired):
            destination = bundle['venue_id_aliases'].get(selected, selected)
            location = bundle['locations'][destination]
            require(location['premises_precision'] == 'building' and location['google_listing']['maps_url']
                    and location['directions_address']['street'], 'Simulated visitor route lacks building or directions')
        self.render_checks += 1


def request(head, number, comment, survivor, retired, run_id=None):
    env = dict(GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_REPOSITORY=REPOSITORY, GITHUB_ACTOR=OWNER,
               GITHUB_TRIGGERING_ACTOR=OWNER, GITHUB_ACTOR_ID=str(OWNER_ID), GITHUB_REF='refs/heads/main',
               GITHUB_SHA=head, GITHUB_RUN_ATTEMPT='1', GITHUB_RUN_ID=run_id or ('1' if head == BASE else '2'))
    event = dict(repository={'full_name': REPOSITORY}, sender=OWNER_USER, ref=env['GITHUB_REF'],
                 inputs=dict(expected_head=head, issue=str(number), comment=str(comment),
                             survivor=survivor, retired=retired, consolidate='true'))
    return env, event


def import_again(root, output, source_pdf=None):
    output.mkdir()
    pdf = source_pdf or root / PDF
    source = output / 'source.csv'
    write_rows(source, parse_pdf_rows(PdfReader(str(pdf))))
    target = output / 'release'
    report = stage_import(source, root, target, check_sources=False, source_pdf=pdf, cached_postcodes_only=True)
    require(report['valid'], '\n'.join(report['errors']))
    copy_inputs(root, target, names=(*EXTRAS, 'index.html'))
    validate_candidate(target, root)
    return target


def rehearse(source, output, api, comment, survivor, retired):
    runtime = Offline(source, output, api)
    number = api.target
    baseline = {name: (source / name).read_bytes() for name in RELEASE_FILES}
    with patch('socket.getaddrinfo', side_effect=AssertionError('Offline rehearsal cannot resolve network names')), \
            patch('socket.socket', side_effect=AssertionError('Offline rehearsal cannot open sockets')):
        api.fail_close = True
        try:
            execute(*request(BASE, number, comment, survivor, retired), runtime, output / 'initial')
        except OSError as error:
            require(str(error) == 'Simulated interruption before closure', 'Unexpected rehearsal interruption')
        else:
            raise ValueError('The interrupted run unexpectedly completed')
        require(runtime.promotions == runtime.deployments == 1 and len(api.mutations) == 1,
                'The first run must publish once and write only one verified receipt')
        api.fail_close = False
        require(execute(*request(PUBLISHED, number, comment, survivor, retired), runtime, output / 'settle') ==
                'completed', 'The published pair did not settle')
        require(execute(*request(PUBLISHED, number, comment, survivor, retired, '3'), runtime, output / 'repeat') ==
                'already-completed', 'An already completed case did not verify as a no-op')
        require(runtime.promotions == runtime.deployments == 1 and runtime.render_checks == 3
                and [item[0] for item in api.mutations] == ['POST', 'PATCH'], 'The retry produced duplicate writes')
        reimport = import_again(runtime.root, output / 'reimport')
    require(all((reimport / name).read_bytes() == (runtime.root / name).read_bytes() for name in RELEASE_FILES),
            'Reimport did not reproduce the exact published release')
    require(all((source / name).read_bytes() == data for name, data in baseline.items()),
            'The source checkout changed')
    return runtime


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--issues', type=Path)
    parser.add_argument('--comments', type=Path)
    parser.add_argument('--graphql-readbacks', type=Path)
    parser.add_argument('--issue', type=int)
    parser.add_argument('--comment', type=int)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if not any(vars(args).values()):
        from tests.test_venue_survivor import REPLY, fixture

        with tempfile.TemporaryDirectory(prefix='fictional-venue-survivor-') as directory:
            output = Path(directory)
            api, survivor, retired, _ = fixture(output / 'source', asymmetric=True)
            rehearse(output / 'source', output, api, REPLY, survivor, retired)
        print('Validated fictional edited pair, carried premises, same-PDF reimport and settlement replay.')
        return
    if not all(vars(args).values()):
        parser.error('Saved-inventory mode requires all six arguments, including raw GraphQL readbacks.')
    output = args.output.resolve()
    require(not output.is_relative_to(ROOT), 'Use a new disposable output directory outside the checkout')
    issues, comments = load_fixture(args.issues, args.comments)
    readbacks = json.loads(args.graphql_readbacks.read_text(encoding='utf-8-sig'))
    require(isinstance(readbacks, dict), 'GraphQL readbacks must be keyed by REST node_id')
    api = Inventory(issues, comments, args.issue, graphql=readbacks)
    issue, thread = api.issues[args.issue], api.comments[args.issue]
    from bass_pin_review import DUPLICATE

    pair, = DUPLICATE.findall(issue['body'])
    reply, = (item for item in thread if item['id'] == args.comment)
    survivor = direct_intent(reply['body'])['venue']
    require(survivor in pair, 'The survivor reply is not about the selected pair')
    retired, = set(pair) - {survivor}
    output.mkdir()
    rehearse(ROOT, output, api, args.comment, survivor, retired)
    print('Validated exact candidate and same-PDF reimport. Simulated one publication, interrupted closure, '
          'settlement and a verified no-op repeat.')


if __name__ == '__main__':
    main()
