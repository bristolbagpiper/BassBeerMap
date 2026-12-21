"""Fixed network routes for the owner reply adapter and Actions consumer."""
import json
import re
import urllib.request
from pathlib import Path

from request_pages_release import DIRECTORY_PATHS, LIVE_URL, _asset_bytes
from venue_owner_intent import OWNER_ID, REPOSITORY, check_payload
from venue_review_cases import SHA, VenueIssues


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


open_exact = urllib.request.build_opener(NoRedirect()).open
CASE_FILES = ('location-review.json', 'venue-registry.json', 'coordinate-verification.json', 'pubs.csv', 'directory-release.json')


class BassGitHub(VenueIssues):
    def __init__(self, token='', opener=open_exact):
        self.repository, self.owner, self.owner_id = REPOSITORY, REPOSITORY.split('/')[0], OWNER_ID
        self.token, self.opener = token, opener

    def json(self, path, method='GET', payload=None):
        return self._json(f'https://api.github.com/repos/{REPOSITORY}{path}', method, payload)

    def _json(self, url, method, payload):
        headers = {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2026-03-10',
                   'User-Agent': 'BassBeerMap-owner-review', 'Cache-Control': 'no-cache'}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        if payload is not None:
            headers['Content-Type'] = 'application/json'
        data = None if payload is None else json.dumps(payload).encode('utf-8')
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        with self.opener(request, timeout=25) as response:
            raw = response.read(8_000_001)
            if len(raw) > 8_000_000:
                raise ValueError('GitHub reply exceeded its bound')
            return json.loads(raw) if raw else None

    def request(self, method, endpoint, payload=None):
        return self.json('/issues' + endpoint, method, payload)

    def head(self):
        sha = self.json('/git/ref/heads/main')['object']['sha']
        if not re.fullmatch(SHA, sha):
            raise ValueError('Invalid GitHub main revision')
        return sha

    def dispatch(self, payload):
        if not self.token:
            raise ValueError('A repository-scoped Actions dispatch credential is required')
        self.json('/actions/workflows/trading-notice-review.yml/dispatches', 'POST', {
            'ref': 'main', 'inputs': {'owner_decision': json.dumps(check_payload(payload), separators=(',', ':'))}})

    def unedited(self, comment):
        return self._unedited(comment, 'IssueComment')

    def unedited_issue(self, issue):
        return self._unedited(issue, 'Issue')

    def _unedited(self, item, kind):
        node = item.get('node_id')
        if not self.token or not isinstance(node, str) or not re.fullmatch(r'[a-zA-Z0-9_+=/-]{1,160}', node):
            return False
        result = self._json('https://api.github.com/graphql', 'POST', {'variables': {'id': node}, 'query':
            'query($id: ID!) { node(id: $id) { ... on ' + kind +
            ' { id url body createdAt updatedAt lastEditedAt } } }'})
        if result.get('errors'):
            raise RuntimeError('GitHub edit metadata is unavailable')
        current = result.get('data', {}).get('node') or {}
        return (current.get('id') == node and current.get('url') == item['html_url']
                and current.get('body') == item['body'] and current.get('createdAt') == item['created_at']
                and current.get('updatedAt') == item['updated_at'] and 'lastEditedAt' in current
                and current['lastEditedAt'] is None)


def remote_snapshot(head, directory, opener=open_exact):
    if not re.fullmatch(SHA, head):
        raise ValueError('An exact main revision is required')
    expected = {}
    for path in dict.fromkeys((*CASE_FILES, *DIRECTORY_PATHS)):
        url = f'https://raw.githubusercontent.com/{REPOSITORY}/{head}/{path}'
        expected[path] = _asset_bytes(url, opener=opener, exact_url=True)
        if path in CASE_FILES:
            (Path(directory) / path).write_bytes(expected[path])
    return all(public_assets_match(expected, opener).values())


def public_assets_match(expected, opener=open_exact):
    from request_pages_release import PagesReleaseError
    matches = {}
    for path in DIRECTORY_PATHS:
        try:
            matches[path] = expected[path] == _asset_bytes(f'{LIVE_URL}/{path}', opener=opener, exact_url=True)
        except PagesReleaseError:
            matches[path] = False
    return matches
