"""Read-only feature-branch acceptance. Run with python -m tests.accept_live_readback."""
import io
import tempfile
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from functools import lru_cache
from pathlib import Path
from unittest.mock import MagicMock, patch

from homepage_health import MARKER, TITLE
from location_review import notification_items
from notify_location_review import GitHubIssueStateStore, issue_body, notify_live_review
from pdf_upload_outcome import ImportRun, finalize
from request_pages_release import DIRECTORY_PATHS, LIVE_URL, readback_at, require_directory
from tests.test_venue_review_cases import NUMBERS, OWNER, REPO, SMTP, THREE_CROWNS, Transports
from venue_review_cases import VenueIssues, case_marker, cases_at_revision


PINNED = '139e632cd858c2f74341831c557dc7b2d114e0b8'


class PublicResponse(io.BytesIO):
    def __init__(self, status, url, body):
        super().__init__(body)
        self.status = status
        self.url = url

    def geturl(self):
        return self.url


def accept(open_public=urllib.request.urlopen):
    urls = {LIVE_URL + '/', *(LIVE_URL + '/' + path for path in DIRECTORY_PATHS)}

    @lru_cache(maxsize=len(urls))
    def fetch(url, timeout):
        assert url in urls, f'Unexpected public URL {url}'
        request = urllib.request.Request(url, headers={'Cache-Control': 'no-cache',
                                                       'User-Agent': 'BassBeerMap-Pages-readback'})
        try:
            with open_public(request, timeout=timeout) as response:
                return response.status, response.geturl(), response.read()
        except urllib.error.HTTPError as error:
            error.close()
            return error.code, url, b''

    def replay(request, timeout):
        assert request.get_method() == 'GET'
        return PublicResponse(*fetch(request.full_url, timeout))

    readback = readback_at(PINNED, opener=replay)
    for path, sha256 in readback['asset_sha256'].items():
        print(f'Exact public {path} SHA-256 {sha256}')
    homepage_problems = readback['homepage']['problems']
    print('Homepage health: ' + ('; '.join(homepage_problems) if homepage_problems else 'passed'))
    require_directory(readback)

    report, cases = cases_at_revision(PINNED)
    assert set(cases) == set(NUMBERS), 'Unexpected venue cases at the pinned deployment'
    services = Transports(Path('.'))
    for identity, case in cases.items():
        services.issue(NUMBERS[identity], case_marker(case))
    acknowledged = cases[THREE_CROWNS]['item_key']
    services.issue(5, issue_body('Legacy venue ledger', {'items': {acknowledged: notification_items(report)[acknowledged]}}))
    services.issues[5]['state'] = 'closed'
    cases_api = VenueIssues(REPO, 'stub', OWNER['login'], OWNER['id'], services.open)
    store = GitHubIssueStateStore(REPO, 'stub', opener=services.open)
    smtp = MagicMock()
    send = smtp.return_value.__enter__.return_value.send_message
    send.return_value = {}
    env = dict(SMTP, GITHUB_REPOSITORY=REPO, GITHUB_RUN_ID='1')

    with (tempfile.TemporaryDirectory() as directory, patch('notify_location_review.set_workflow_result'),
          redirect_stdout(io.StringIO())):
        def venue():
            return notify_live_review(PINNED, report, store, cases_api, opener=replay,
                                      smtp_factory=smtp, environ=env)

        assert venue()
        venue_messages = [call.args[0] for call in send.call_args_list]
        expected = 3 if homepage_problems else 2
        assert len(venue_messages) == expected
        assert cases_api.url(28) in venue_messages[0].get_content()
        assert cases_api.url(29) in venue_messages[1].get_content()
        assert all(cases_api.url(27) not in mail.get_content() for mail in venue_messages)
        if homepage_problems:
            alert = venue_messages[-1]
            ticket, = [issue for issue in services.issues.values() if issue['title'] == TITLE]
            assert ticket['body'].startswith(MARKER)
            assert cases_api.url(ticket['number']) in alert.get_content()
            assert all(problem in alert.get_content() for problem in homepage_problems)
        assert not venue()
        assert send.call_count == expected

        upload = ImportRun(Path(directory) / 'upload.json', env)
        upload.save(event_id='push:1', kind='push', mode='upload', unchanged=True,
                    baseline_commit=PINNED, sha256=readback['asset_sha256']['latest-bass-directory.pdf'])
        for _ in range(2):
            result = finalize(upload, store, opener=replay, smtp_factory=smtp, case_api=cases_api)
            assert result['status'] == 'already_live'
        assert send.call_count == expected + 1
        pdf_message = send.call_args.args[0]
        assert all(cases_api.url(number) in pdf_message.get_content() for number in NUMBERS.values())
        assert ('The homepage failed its separate health check' in pdf_message.get_content()) == bool(homepage_problems)
        assert services.issues[5]['state'] == 'closed'
        assert MARKER not in services.issues[5]['body']
    print('Verified venue routing, identical PDF outcome and quiet reruns with in-memory ticket and SMTP stubs.')


if __name__ == '__main__':
    accept()
