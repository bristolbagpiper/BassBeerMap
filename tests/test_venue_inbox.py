import base64
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import unquote

import venue_inbox as inbox
from venue_review_cases import BOT


VENUE = 'v-00000000-0000-4000-8000-000000000001'
API = f'https://api.github.com/repos/{inbox.REPOSITORY}/issues'
WEB = f'https://github.com/{inbox.REPOSITORY}/issues'
MARKER = f'<!-- bass-maps-audit-case:{VENUE}:named-listing -->'
EVIDENCE = f'<!-- bass-maps-audit-evidence:v1:{VENUE}:named-listing:{"1" * 64} -->'
HEAD = 'a' * 40
OWNER = {'login': inbox.REPOSITORY.split('/')[0], 'id': inbox.OWNER_ID, 'type': 'User'}


def packed(state):
    return base64.urlsafe_b64encode(json.dumps(state, separators=(',', ':'), sort_keys=True).encode()).decode().rstrip('=')


def issue(number=101, labels=(), *, state='open', family='maps'):
    if family == 'maps':
        body = f'Map evidence\n\n{EVIDENCE}\n{MARKER}'
    else:
        notice = {'venue_id': VENUE, 'text': 'Check current hours'}
        suffix = packed({'notice': notice, 'venue': {'venue_id': VENUE}, 'key': inbox.digest(notice)[:24]})
        body = f'Trading evidence\n\n<!-- bassbeermap-trading-review:v1:{suffix} -->'
    return {'number': number, 'id': number + 400, 'user': dict(BOT), 'html_url': f'{WEB}/{number}',
            'state': state, 'state_reason': 'completed' if state == 'closed' else None,
            'title': 'Old title', 'body': body, 'comments': int(family == 'maps'), 'updated_at': '2026-01-01T00:00:00Z',
            'labels': [{'name': name} for name in labels]}


def comment(number, body, *, author=BOT, comment_id=1001):
    return {'id': comment_id, 'body': body, 'user': dict(author),
            'issue_url': f'{API}/{number}', 'html_url': f'{WEB}/{number}#issuecomment-{comment_id}',
            'created_at': '2026-01-01T00:00:00Z', 'updated_at': '2026-01-01T00:00:00Z'}


def anchor(item):
    record = f'<!-- bass-maps-audit-record:v1:{item["id"]}:{VENUE}:named-listing -->'
    return comment(item['number'], f'{EVIDENCE}\n{record}', comment_id=item['id'])


def default_threads(issues):
    return {str(item['number']): [anchor(item)] for item in issues
            if inbox.MAPS_MARKER.search(item['body'])}


def stub(family, label):
    def present(item, comments, bundle, registry):
        if family not in item['body']:
            return None
        lead = 'Next: Check the evidence for the named premises.\n\n'
        return {'label': label, 'title': 'Example Pub, Example Town | Check the evidence',
                'body': lead + item['body'].removeprefix(lead)}
    return present


PRESENTERS = (stub('bass-maps-audit', 'Investigating'), stub('bassbeermap-trading-review', 'Action required'))


class FakeAPI:
    def __init__(self, issues, comments=None):
        self.issues = {item['number']: deepcopy(item) for item in issues}
        self.comments = deepcopy(default_threads(issues) if comments is None else comments)
        self.colors = dict(inbox.COLORS)
        self.writes = []
        self.check = lambda: None

    def head(self):
        return HEAD

    def census(self):
        return deepcopy(list(self.issues.values())), deepcopy(self.comments)

    def thread(self, number):
        self.check()
        return deepcopy(self.issues[number]), deepcopy(self.comments.get(str(number), []))

    def label(self, name):
        return self.colors.get(name)

    def configure_label(self, name, prior):
        self.writes.append(('LABEL', name, prior))
        self.colors[name] = inbox.COLORS[name]

    def request(self, method, endpoint, payload=None):
        self.writes.append((method, endpoint, payload))
        number, _, relative = endpoint[1:].partition('/')
        item = self.issues[int(number)]
        if method == 'PATCH':
            assert not relative and set(payload) <= {'title', 'body'}
            item.update(payload)
        elif method == 'DELETE':
            label = unquote(relative.removeprefix('labels/'))
            item['labels'] = [entry for entry in item['labels'] if entry['name'] != label]
        elif method == 'POST':
            assert relative == 'labels'
            item['labels'].extend({'name': name} for name in payload['labels'])
        else:
            raise AssertionError(method)


class TestVenueInbox(unittest.TestCase):
    def plan(self, issues, comments=None, presenters=PRESENTERS, only=None):
        return inbox.make_plan(issues, default_threads(issues) if comments is None else comments, {}, {}, presenters, only)

    def run_sync(self, api, mode='apply', only=None, expected=''):
        with redirect_stdout(StringIO()) as stdout:
            inbox.run_online(api, {}, {}, PRESENTERS, mode, only, expected, HEAD)
        return stdout.getvalue()

    def test_exclusive_labels_closed_cleanup_and_repeat(self):
        open_case = issue(labels=('Blocked', 'someone else'))
        closed = issue(102, ('Approved', 'someone else'), state='closed', family='trading')
        owner_issue = dict(issue(103, ('Blocked',), state='closed'), user=OWNER)
        pr = dict(issue(104, ('Blocked',)), pull_request={})
        api = FakeAPI([open_case, closed, owner_issue, pr])
        self.run_sync(api)
        self.assertEqual(inbox.names(api.issues[101]), {'Investigating', 'someone else'})
        self.assertEqual(api.issues[102], dict(closed, labels=[{'name': 'someone else'}]))
        self.assertEqual(api.issues[103], owner_issue)
        self.assertEqual(api.issues[104], pr)
        self.assertEqual(api.writes[0][:2], ('PATCH', '/101'))
        self.assertEqual(api.writes[1:], [('DELETE', '/101/labels/Blocked', None),
                                         ('POST', '/101/labels', {'labels': ['Investigating']}),
                                         ('DELETE', '/102/labels/Approved', None)])
        api.writes.clear()
        self.run_sync(api)
        self.run_sync(api, only=102)
        self.assertEqual(api.writes, [])

    def test_preview_digest_binds_scope_and_thread_and_label_definition(self):
        item = issue()
        api = FakeAPI([item, issue(109, family='trading')])
        output = self.run_sync(api, mode='preview', only=101)
        digest = re.search(r'Inventory SHA-256 ([0-9a-f]{64})', output)[1]
        self.assertEqual(api.writes, [])
        with self.assertRaisesRegex(inbox.InboxError, 'digest does not match'):
            self.run_sync(api, expected=digest)
        api.colors['Investigating'] = 'ffffff'
        with self.assertRaisesRegex(inbox.InboxError, 'digest does not match'):
            self.run_sync(api, only=101, expected=digest)
        api.colors['Investigating'] = inbox.COLORS['Investigating']
        api.issues[101]['comments'] = 2
        api.comments['101'].append(comment(101, 'New reply', author=OWNER))
        with self.assertRaisesRegex(inbox.InboxError, 'digest does not match'):
            self.run_sync(api, only=101, expected=digest)
        self.assertEqual(api.writes, [])
        fresh = re.search(r'Inventory SHA-256 ([0-9a-f]{64})', self.run_sync(api, mode='preview', only=101))[1]
        self.run_sync(api, only=101, expected=fresh)
        self.assertEqual(api.issues[109]['title'], 'Old title')
        self.assertEqual(api.comments['101'][1]['body'], 'New reply')

    def test_new_or_edited_reply_stops_writes(self):
        item = dict(issue(), comments=2)
        api = FakeAPI([item], {'101': [anchor(item), comment(101, 'First reply', author=OWNER)]})
        api.check = lambda: api.comments['101'][1].update(body='Edited reply')
        with self.assertRaisesRegex(inbox.InboxError, 'comments changed'):
            self.run_sync(api)
        self.assertEqual(api.writes, [])

    def test_readback_failure_stops_further_writes(self):
        api = FakeAPI([issue(labels=('Blocked',))])
        api.request = Mock()  # GitHub claims success but leaves the original issue unchanged.
        with self.assertRaisesRegex(inbox.InboxError, 'comments changed'):
            self.run_sync(api)
        api.request.assert_called_once()
        self.assertEqual(api.request.call_args.args[:2], ('PATCH', '/101'))

    def test_create_color_only_when_needed_and_verify(self):
        api = FakeAPI([issue(), issue(102, family='trading')])
        api.colors = {'Action required': 'ffffff'}
        self.run_sync(api, only=101)
        self.assertEqual(api.writes[0], ('LABEL', 'Investigating', None))
        self.assertEqual(api.label('Action required'), 'ffffff')
        self.run_sync(api, only=102)
        self.assertIn(('LABEL', 'Action required', 'ffffff'), api.writes)

    def test_ambiguous_cases_and_renderers_hold(self):
        duplicate = issue(102, state='closed')
        changes, held, _ = self.plan([issue(), duplicate])
        self.assertEqual((changes, held), ([], [101]))
        marker_twice = issue()
        marker_twice['body'] += '\n' + MARKER
        self.assertEqual(self.plan([marker_twice])[:2], ([], [101]))
        self.assertEqual(self.plan([issue()], presenters=(PRESENTERS[0], PRESENTERS[0]))[:2], ([], [101]))
        self.assertEqual(self.plan([dict(issue(), comments=0)], comments={})[:2], ([], [101]))

    def test_moved_trading_or_maps_marker_is_rejected(self):
        for family in ('maps', 'trading'):
            with self.subTest(family=family):
                item = issue(family=family)
                broken = dict(label='Investigating', title='Example Pub, Example Town', body=item['body'] + '\nMore')
                with self.assertRaisesRegex(inbox.InboxError, 'moved a'):
                    self.plan([item], presenters=(lambda *args: broken,))

    def test_maps_presentation_envelope_can_refresh_as_status_changes(self):
        inserted = f'{inbox.MAPS_WRAPPER}older -->'
        replacement = f'{inbox.MAPS_WRAPPER}newer -->'
        item = issue()
        item['body'] = item['body'].replace(EVIDENCE, f'{inserted}\n{EVIDENCE}')
        proposed = dict(label='Blocked', title='Example Pub, Example Town | Resolve conflicting evidence',
                        body=item['body'].replace(inserted, replacement))
        changes, held, _ = self.plan([item], presenters=(lambda *args: proposed,))
        self.assertEqual(held, [])
        self.assertEqual(changes[0].fields, {'title': proposed['title'], 'body': proposed['body']})

    def test_protect_reassessment_text_binding_and_pending_original_reply(self):
        maps = dict(issue(), comments=2)
        journal = packed({'issue': maps['number'], 'issue_id': maps['id'], 'venue': VENUE,
                          'revision': 1, 'google_reassessment': {'original': '2' * 64}})
        trading = dict(issue(102, family='trading'), comments=1)
        comments = {'101': [anchor(maps), comment(101, f'<!-- bass-maps-followup:v1:{journal} -->')],
                    '102': [comment(102, 'Please review the notice', author=OWNER, comment_id=1002)]}
        changes, held, _ = self.plan([maps, trading], comments)
        self.assertEqual(held, [])
        self.assertEqual([change.fields for change in changes], [{}, {}])
        self.assertEqual([change.add for change in changes], ['Investigating', 'Action required'])

    def test_incomplete_or_misbound_thread_never_plans(self):
        item = dict(issue(), comments=1)
        for comments in ({}, {'101': [comment(102, 'Wrong issue')]}):
            with self.assertRaisesRegex(inbox.InboxError, 'comment read'):
                self.plan([item], comments)

    def test_offline_rehearsal_and_nondeterministic_renderer(self):
        cases = [issue(), issue(102, family='trading')]
        changes, held, _ = self.plan(cases)
        with redirect_stdout(StringIO()) as output:
            inbox.rehearse(cases, default_threads(cases), changes, held, {}, {}, PRESENTERS, None)
        self.assertIn('zero writes', output.getvalue())
        self.assertEqual(cases[0]['title'], 'Old title')

        def stacks(item, *args):
            return dict(label='Investigating', title=item['title'], body='Another prefix\n' + item['body'])

        changes, held, _ = self.plan([cases[0]], presenters=(stacks,))
        with self.assertRaisesRegex(inbox.InboxError, 'Second pass'):
            inbox.rehearse(cases[:1], default_threads(cases[:1]), changes, held, {}, {}, (stacks,), None)

    def test_offline_cli_never_uses_github_or_prints_case_evidence(self):
        cases = [issue(), issue(102, family='trading')]
        modules = {'venue_inbox_maps': SimpleNamespace(present=PRESENTERS[0]),
                   'venue_inbox_trading': SimpleNamespace(present=PRESENTERS[1])}
        with TemporaryDirectory() as directory, patch.object(inbox, 'ROOT', Path(directory)):
            for filename, payload in {'directory-release.json': {}, 'venue-registry.json': {},
                                      'cases.json': cases, 'comments.json': default_threads(cases)}.items():
                (Path(directory) / filename).write_text(json.dumps(payload), encoding='utf-8')
            with patch.dict(sys.modules, modules), patch.object(inbox, 'InboxGitHub') as github:
                with redirect_stdout(StringIO()) as output:
                    self.assertEqual(inbox.main(['--issues', str(Path(directory) / 'cases.json'),
                                                 '--comments', str(Path(directory) / 'comments.json')]), 0)
                github.assert_not_called()
        self.assertIn('Offline second pass would make zero writes.', output.getvalue())
        self.assertNotIn('Trading evidence', output.getvalue())
        self.assertNotIn(EVIDENCE, output.getvalue())

    def test_trusted_workflow_inputs_and_isolated_workflow(self):
        env = {'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': inbox.REPOSITORY, 'GITHUB_REF': inbox.BRANCH,
               'GITHUB_EVENT_NAME': 'workflow_dispatch'}
        repo = dict(id=12, full_name=inbox.REPOSITORY, default_branch='main')
        dispatch = dict(ref='main', repository=repo, inputs={'mode': 'apply', 'issue_number': '101'})
        self.assertEqual(inbox.workflow_mode(env, dispatch), ('apply', 101, ''))
        with self.assertRaises(inbox.InboxError):
            inbox.workflow_mode(dict(env, GITHUB_REF='refs/heads/other'), dispatch)
        env['GITHUB_EVENT_NAME'] = 'workflow_run'
        run = dict(path='.github/workflows/bass-maps-audit-cases.yml', event='workflow_dispatch',
                   head_repository=repo, head_branch='main', conclusion='success', actor={'id': inbox.APP_ACTOR})
        event = dict(action='completed', repository=repo, workflow_run=run)
        self.assertEqual(inbox.workflow_mode(env, event), ('apply', None, ''))
        for invalid in ({'head_repository': {'id': 14}}, {'head_branch': 'fork'},
                        {'event': 'pull_request_target'}, {'actor': {'id': 14}},
                        {'path': '.github/workflows/venue-inbox.yml'}):
            with self.assertRaises(inbox.InboxError):
                inbox.workflow_mode(env, dict(event, workflow_run=dict(run, **invalid)))
        workflow = (Path(inbox.__file__).parent / '.github/workflows/venue-inbox.yml').read_text(encoding='utf-8')
        for required in ('group: directory-data', 'queue: max', 'persist-credentials: false', 'ref: refs/heads/main'):
            self.assertIn(required, workflow)
        for forbidden in ('issue_comment:', 'issues:', 'schedule:', 'secrets.', 'actions: write', 'contents: write'):
            self.assertNotIn(forbidden, workflow.replace('issues: write', '').replace('issues: read', ''))

    def test_trading_overlap_workflow_cannot_trigger_inbox_apply(self):
        env = dict(GITHUB_ACTIONS='true', GITHUB_REPOSITORY=inbox.REPOSITORY, GITHUB_REF=inbox.BRANCH,
                   GITHUB_EVENT_NAME='workflow_run')
        repo = dict(id=12, full_name=inbox.REPOSITORY, default_branch='main')
        path = '.github/workflows/trading-notice-review.yml'
        run = dict(path=path, event='workflow_dispatch', head_branch='main', head_repository=repo,
                   conclusion='success', actor={'id': inbox.OWNER_ID}, display_title='Trading notice review')
        event = dict(action='completed', repository=repo, workflow_run=run)
        self.assertEqual(inbox.workflow_mode(env, event), ('apply', None, ''))
        for source in (path, path + '@' + inbox.BRANCH):
            with self.subTest(source=source), self.assertRaises(inbox.InboxError):
                inbox.workflow_mode(env, dict(event, workflow_run=dict(run, path=source,
                                                                      display_title='Maps trading overlap')))
        root = Path(inbox.__file__).parent
        self.assertIn("inputs.maps_overlap && 'Maps trading overlap'", (root / path).read_text(encoding='utf-8'))
        workflow = (root / '.github/workflows/venue-inbox.yml').read_text(encoding='utf-8')
        self.assertIn("github.event.workflow_run.display_title == 'Maps trading overlap'", workflow)

    def test_pin_workflow_run_uses_producer_path_with_dynamic_run_names(self):
        env = dict(GITHUB_ACTIONS='true', GITHUB_REPOSITORY=inbox.REPOSITORY, GITHUB_REF=inbox.BRANCH,
                   GITHUB_EVENT_NAME='workflow_run')
        repo = dict(id=12, full_name=inbox.REPOSITORY, default_branch='main')
        pin_path = '.github/workflows/bass-pin-review.yml'
        dry = dict(path=pin_path, name='Maps pin review · dry-run', display_title='Maps pin review · dry-run',
                   event='workflow_dispatch', head_branch='main', head_repository=repo, conclusion='success',
                   actor={'id': inbox.OWNER_ID})

        def decision(run):
            return inbox.workflow_mode(env, dict(action='completed', repository=repo, workflow_run=run))

        for mode in ('pilot', 'retrospective'):
            title = f'Maps pin review · {mode}'
            self.assertEqual(decision(dict(dry, name=title, display_title=title)), ('apply', None, ''))
        bot = {'id': inbox.APP_ACTOR, 'login': 'bassbeermap-owner-replies[bot]', 'type': 'Bot'}
        daily = dict(dry, name='Maps pin review', display_title='Maps pin review · daily 2026-12-15',
                     workflow_id=453941745, run_attempt=1, status='completed', actor=bot, triggering_actor=bot)
        conclusions = ('success', 'failure')
        for conclusion in conclusions:
            self.assertEqual(decision(dict(daily, conclusion=conclusion)), ('apply', None, ''))
        self.assertEqual(decision(dict(daily, event='schedule', path='.github/workflows/update-csv-from-pdf.yml',
                                       name='Update CSV From PDF')), ('apply', None, ''))
        for conclusion in conclusions:
            trusted = dict(daily, conclusion=conclusion, path=pin_path + '@refs/heads/main')
            self.assertEqual(decision(trusted), ('apply', None, ''))
            for bad in (dict(event='schedule'), dict(event='push'), dict(event='pull_request_target'),
                        dict(workflow_id=11), dict(run_attempt=2), dict(status='queued'),
                        dict(conclusion='skipped'), dict(conclusion='cancelled'), dict(conclusion='timed_out'),
                        dict(actor=dry['actor']), dict(actor=dict(bot, type='User')),
                        dict(triggering_actor=dry['actor']), dict(triggering_actor=dict(bot, login='other[bot]')),
                        dict(head_branch='try'), dict(head_repository={'id': 14}), dict(path=pin_path + '@refs/heads/try'),
                        dict(display_title='Maps pin review · daily 2026-02-30')):
                with self.subTest(conclusion=conclusion, bad=bad), self.assertRaises(inbox.InboxError):
                    decision(dict(trusted, **bad))
        pilot = dict(dry, name='Maps pin review · pilot', display_title='Maps pin review · pilot')
        for run in (dry, dict(dry, name='Maps pin review · repeat', display_title='Maps pin review · repeat'),
                    dict(dry, name=pilot['name']), dict(pilot, actor={'id': 14}), dict(pilot, head_branch='try'),
                    dict(pilot, head_repository={'id': 14}), dict(pilot, event='push'),
                    dict(pilot, conclusion='cancelled'), dict(pilot, path=pin_path + '@refs/heads/try'),
                    dict(pilot, path='.github/workflows/impostor.yml')):
            with self.subTest(run=run), self.assertRaises(inbox.InboxError):
                decision(run)

        workflow = (Path(inbox.__file__).parent / '.github/workflows/venue-inbox.yml').read_text(encoding='utf-8')
        gate = ' '.join(workflow.partition('  reconcile:\n')[2].partition('    permissions:')[0].split())
        path_lists = [set(json.loads(values)) for values in re.findall(
            r"contains\(fromJSON\('(\[[^']+\])'\), github\.event\.workflow_run\.path\)", gate)]
        other_paths = inbox.WORKFLOWS.keys() - {pin_path}
        self.assertEqual(path_lists, [other_paths | {path + '@' + inbox.BRANCH for path in other_paths},
                                      {pin_path, pin_path + '@' + inbox.BRANCH}])
        self.assertIn("(github.event.workflow_run.event == 'workflow_dispatch' && "
                      "github.event.workflow_run.actor.id == 85064083 && "
                      'contains(fromJSON(\'["Maps pin review · pilot","Maps pin review · retrospective"]\'), '
                      'github.event.workflow_run.display_title)', gate)
        daily_gate = gate[gate.index("((github.event.workflow_run.event == 'workflow_dispatch' &&"):
                          gate.index(" || (github.event.workflow_run.event == 'workflow_dispatch' &&")]
        for required in ("github.event.workflow_run.event == 'workflow_dispatch'",
                         'github.event.workflow_run.workflow_id == 453941745',
                         'github.event.workflow_run.run_attempt == 1',
                         "github.event.workflow_run.status == 'completed'",
                         "startsWith(github.event.workflow_run.display_title, 'Maps pin review · daily ')"):
            self.assertIn(required, daily_gate)
        for actor in ('actor', 'triggering_actor'):
            self.assertIn(f'github.event.workflow_run.{actor}.id == 366681427', daily_gate)
            self.assertIn(f"github.event.workflow_run.{actor}.login == 'bassbeermap-owner-replies[bot]'", daily_gate)
            self.assertIn(f"github.event.workflow_run.{actor}.type == 'Bot'", daily_gate)
        allowed = re.search(r"contains\(fromJSON\('([^']+)'\), github\.event\.workflow_run\.conclusion\)", daily_gate)
        self.assertIsNotNone(allowed)
        self.assertEqual(tuple(json.loads(allowed[1])), conclusions)
        self.assertNotIn("github.event.workflow_run.name != 'Maps pin review'", gate)
        self.assertEqual(gate.count('('), gate.count(')'))


if __name__ == '__main__':
    unittest.main()
