"""Record homepage incidents and deliver their owner alerts independently of venue receipts."""
import json
import os
import smtplib
from email.message import EmailMessage
from pathlib import Path

from notify_location_review import (_deliver, _resolve_pending, _smtp_settings, active_reservations,
                                    decode_state, item_fingerprint, issue_body, normalize_state)
from request_pages_release import DIRECTORY_PATHS
from venue_review_cases import MARKER as VENUE_MARKER, trusted_issue


TITLE = 'BassBeerMap homepage health check failed'
MARKER = '<!-- bassbeermap-homepage-health:v1 -->'
KEY = 'homepage'


def run_channels(primary, homepage):
    errors = []
    result = None
    for label, channel in (('Venue or PDF outcome', primary), ('Homepage health', homepage)):
        try:
            value = channel()
            if channel is primary:
                result = value
        except Exception as error:
            error.add_note(f'{label} notification channel')
            errors.append(error)
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise ExceptionGroup('Owner notification channels failed', errors)
    return result


def _workflow_result(environ, value):
    if output := environ.get('GITHUB_OUTPUT'):
        with Path(output).open('a', encoding='utf-8') as stream:
            stream.write(f'homepage_delivery={value}\n')


class HomepageIssue:
    def __init__(self, api):
        self.api = api
        matches = [issue for issue in api.pages(query='state=all&')
                   if trusted_issue(issue, api.owner, api.owner_id)
                   and (issue.get('body') or '').splitlines()[:1] == [MARKER]
                   and not VENUE_MARKER.search(issue['body'])]
        if len(matches) > 1:
            raise RuntimeError('Multiple trusted homepage health tickets have the same marker.')
        self.issue = matches[0] if matches else None
        self.report = ''
        self.state = normalize_state({})
        if self.issue:
            body = self.issue['body']
            self.state = decode_state(body)
            if self.state is None or (self.state['items'].keys() | self.state['pending'].keys()) - {KEY}:
                raise RuntimeError('The homepage ticket has missing or invalid delivery state.')

    def save(self, state, *, should_open=True):
        body = issue_body(self.report, state, resolution_input='homepage_resolution')
        status = 'open' if should_open else 'closed'
        if self.issue is None:
            saved = self.api.request('POST', '', {'title': TITLE, 'body': body})
        elif self.issue['body'] == body and self.issue['state'] == status:
            return
        else:
            saved = self.api.request('PATCH', f"/{self.issue['number']}", {'body': body, 'state': status})
        if (not trusted_issue(saved, self.api.owner, self.api.owner_id)
                or (self.issue and saved['number'] != self.issue['number'])
                or saved.get('state') != status or saved.get('body') != body):
            raise RuntimeError('GitHub did not persist the expected homepage ticket state.')
        self.issue = saved


def notify_homepage(readback, api, environ, *, smtp_factory=smtplib.SMTP, resolution='none'):
    if readback is None:
        return False
    home = readback['homepage']
    problems = home['problems']
    ticket = HomepageIssue(api)
    if not problems and ticket.issue is None:
        return False

    state = ticket.state
    current = {KEY: problems} if problems else {}
    resolved = _resolve_pending(state, current, resolution)
    if not problems:
        if ticket.issue['state'] == 'closed' and not resolved and not state['pending']:
            return False
        state['items'].clear()
        ticket.report = (f'{MARKER}\n\nThe homepage passed byte, transport and visitor marker checks '
                         f'for commit `{readback["commit"]}`.')
        if state['pending']:
            ticket.report += '\n\nThe previous alert still has a held email delivery receipt.'
            _workflow_result(environ, 'held')
        ticket.save(state, should_open=bool(state['pending']))
        return False

    fingerprint = item_fingerprint(problems)
    acknowledged = state['items'].get(KEY) == fingerprint
    held = active_reservations(state)
    data_verified = (not readback['directory_errors']
                     and set(readback['asset_sha256']) == set(DIRECTORY_PATHS))
    data_status = ('The public PDF, directory JSON and CSV matched the pinned release.' if data_verified
                   else 'Directory data verification also failed. Check the directory readback in the workflow run.')
    if (not resolved and ticket.issue and ticket.issue['state'] == 'open'
            and data_status in ticket.issue['body'] and all(reason in ticket.issue['body'] for reason in problems)
            and (acknowledged or held.get(KEY, {}).get('item_hash') == fingerprint)):
        print(f'::warning::Homepage health check failed. Owner ticket {api.url(ticket.issue["number"])}')
        if held:
            _workflow_result(environ, 'held')
        return False
    lines = [f'The homepage health check failed for {home["url"]}', '',
             *(f'- {problem}' for problem in problems), '',
             'Visitors may have trouble opening or using the map and its report form.', data_status, '',
             'Next action: check the homepage HTTP response and compare its raw HTML with the pinned index.html. '
             'Check CDN or Pages changes and rerun Location review notifications after repair.', '',
             f'Pinned commit: {readback["commit"]}', f'Expected homepage SHA-256: {home["expected_sha256"]}']
    if home.get('served_sha256'):
        lines.append(f'Served homepage SHA-256: {home["served_sha256"]}')
    run = environ.get('GITHUB_RUN_ID', '')
    if run.isdecimal():
        lines.append(f'Workflow run: https://github.com/{api.repository}/actions/runs/{run}')
    ticket.report = MARKER + '\n\n' + '\n'.join(lines)
    ticket.save(state)
    url = api.url(ticket.issue['number'])
    print(f'::warning::Homepage health check failed. Owner ticket {url}')
    if held:
        _workflow_result(environ, 'held')
    if acknowledged or held:
        return False

    smtp_env = _smtp_settings(environ)
    message = EmailMessage()
    message['From'] = smtp_env['ALERT_FROM'] or smtp_env['SMTP_USERNAME']
    message['To'] = smtp_env['ALERT_TO']
    message['Subject'] = f'{TITLE} (#{ticket.issue["number"]})'
    message.set_content('\n'.join([*lines, f'Homepage ticket: {url}']))
    _deliver(message, current, state, ticket.save, smtp_factory, smtp_env, environ,
             workflow_result=lambda result: _workflow_result(environ, 'held' if result == 'uncertain' else result))
    _workflow_result(environ, 'accepted')
    return True


if __name__ == '__main__':
    from venue_review_cases import VenueIssues

    notify_homepage(json.loads(os.environ['PAGES_READBACK']), VenueIssues.from_env(os.environ), os.environ)
