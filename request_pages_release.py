"""Request and verify the branch-based GitHub Pages release after workflow pushes."""
import hashlib
import http.client
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path


API_VERSION = '2026-03-10'
LIVE_URL = 'https://bassbeermap.com'
DIRECTORY_PATHS = ('directory-release.json', 'latest-bass-directory.pdf', 'pubs.csv')
ASSET_PATHS = (*DIRECTORY_PATHS, 'index.html')
WORKER_CONFIG_URL = 'https://bassbeermap.bristolbagpiper.workers.dev/api/report-problem?config=1'
VISITOR_CHECKS = {
    'problem report form': b'id="problemReportForm"',
    'directory JSON reference': b'directory-release.json',
    'original PDF reference': b'latest-bass-directory.pdf',
    'problem report endpoint': b'https://bassbeermap.bristolbagpiper.workers.dev/api/report-problem',
}


class PagesReleaseError(RuntimeError):
    def __init__(self, message, *, readback=None):
        super().__init__(message)
        self.readback = readback


class GitHubHTTPError(PagesReleaseError):
    def __init__(self, message, *, status):
        super().__init__(message)
        self.status = status


def _json_request(url, *, token, method='GET', data=None, opener=urllib.request.urlopen):
    headers = {'Accept': 'application/vnd.github+json',
               'X-GitHub-Api-Version': API_VERSION,
               'User-Agent': 'BassBeerMap-Pages-release-check'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    if data is not None:
        headers['Content-Type'] = 'application/json'
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener(request, timeout=20) as response:
            return json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as error:
        raise GitHubHTTPError(
            f'GitHub API returned HTTP {error.code} for {method} {url.rsplit("/", 1)[-1]}',
            status=error.code,
        ) from None
    except (OSError, ValueError) as error:
        raise PagesReleaseError(f'GitHub API request failed: {type(error).__name__}') from None


def _asset_bytes(path, *, opener=urllib.request.urlopen, exact_url=False):
    request = urllib.request.Request(path, headers={'Cache-Control': 'no-cache',
                                                    'User-Agent': 'BassBeerMap-Pages-readback'})
    try:
        with opener(request, timeout=30) as response:
            status = getattr(response, 'status', 200)
            if status != 200:
                raise PagesReleaseError(f'Visitor readback returned HTTP {status} for {path}')
            if exact_url and getattr(response, 'geturl', lambda: path)() != path:
                raise PagesReleaseError(f'Visitor readback redirected away from {path}')
            return response.read()
    except urllib.error.HTTPError as error:
        raise PagesReleaseError(f'Visitor readback returned HTTP {error.code} for {path}') from None
    except (OSError, http.client.HTTPException) as error:
        raise PagesReleaseError(f'Visitor readback failed for {path}: {type(error).__name__}') from None


def _git_bytes(commit, path, *, run=subprocess.run):
    try:
        result = run(['git', 'show', f'{commit}:{path}'], check=True, stdout=subprocess.PIPE,
                     stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as error:
        raise PagesReleaseError(f'Committed Pages asset could not be read: {path}') from error
    return result.stdout


def _check_site_mode(site):
    source = site.get('source') or {}
    if site.get('build_type') != 'legacy' or source.get('branch') != 'main' or source.get('path') != '/':
        raise PagesReleaseError('GitHub Pages configuration changed from branch-based main-root publishing; stop and reassess.')
    if (site.get('cname') or '').lower() != 'bassbeermap.com':
        raise PagesReleaseError('GitHub Pages custom domain no longer matches bassbeermap.com; stop and reassess.')


def _check_directory(expected, root, opener):
    hashes, errors = {}, []
    for path in DIRECTORY_PATHS:
        try:
            served = _asset_bytes(root + path, opener=opener)
        except PagesReleaseError as error:
            errors.append(str(error))
            continue
        if served != expected[path]:
            errors.append(f'{path} differs from the exact committed bytes')
        else:
            hashes[path] = hashlib.sha256(served).hexdigest()

    return {'asset_sha256': hashes, 'directory_errors': errors}


def _check_homepage(expected, root, opener):
    home = {'url': root, 'problems': [], 'expected_sha256': hashlib.sha256(expected).hexdigest()}
    try:
        served = _asset_bytes(root, opener=opener, exact_url=True)
    except PagesReleaseError as error:
        home['problems'].append(str(error))
    else:
        home['served_sha256'] = hashlib.sha256(served).hexdigest()
        if served != expected:
            home['problems'].append('Served HTML differs from the exact committed index.html bytes')
        missing = [name for name, marker in VISITOR_CHECKS.items() if marker not in served]
        if missing:
            home['problems'].append('Missing visitor markers: ' + ', '.join(missing))
    return home


def check_readback(commit, expected, *, base_url, opener):
    root = base_url.rstrip('/') + '/'
    return dict(_check_directory(expected, root, opener), commit=commit,
                homepage=_check_homepage(expected['index.html'], root, opener))


def readback_at(commit, *, opener=urllib.request.urlopen):
    expected = {path: _git_bytes(commit, path) for path in ASSET_PATHS}
    return check_readback(commit, expected, base_url=LIVE_URL, opener=opener)


def verify_directory_at(commit, *, opener=urllib.request.urlopen):
    expected = {path: _git_bytes(commit, path) for path in DIRECTORY_PATHS}
    require_directory(_check_directory(expected, LIVE_URL + '/', opener))


def require_directory(readback):
    if readback['directory_errors'] or set(readback['asset_sha256']) != set(DIRECTORY_PATHS):
        problems = '; '.join(readback['directory_errors']) or 'missing directory file readback evidence'
        raise PagesReleaseError(f'Directory data verification failed: {problems}', readback=readback)


def homepage_note(homepage):
    if homepage and homepage['problems']:
        return ('The public PDF, directory JSON and CSV matched the release. The homepage failed its separate '
                'health check. Visitors may have trouble opening or using the map.')
    return ''


def _feedback_configured(opener):
    try:
        config = json.loads(_asset_bytes(WORKER_CONFIG_URL, opener=opener))
        return isinstance(config, dict) and bool(config.get('turnstileSiteKey'))
    except (PagesReleaseError, UnicodeDecodeError, ValueError):
        return False


def publish_and_verify(*, repository, expected_commit, token, base_url=LIVE_URL,
                       timeout_seconds=600, poll_seconds=10, opener=urllib.request.urlopen,
                       sleep=time.sleep, run=subprocess.run, monotonic=time.monotonic):
    if not repository or '/' not in repository or not expected_commit:
        raise PagesReleaseError('Repository and expected commit are required.')
    if not token:
        raise PagesReleaseError('GITHUB_TOKEN is missing; Pages:write is required for the build request.')

    current = run(['git', 'rev-parse', 'HEAD'], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode().strip()
    if current != expected_commit:
        raise PagesReleaseError(f'Checkout HEAD {current} does not match expected release {expected_commit}.')

    api = f'https://api.github.com/repos/{repository}'
    site = _json_request(api + '/pages', token=token, opener=opener)
    _check_site_mode(site)
    main = _json_request(api + '/commits/main', token=token, opener=opener)
    if main.get('sha') != expected_commit:
        raise PagesReleaseError('main advanced after publication; no Pages request was made.')

    expected = {path: _git_bytes(expected_commit, path, run=run) for path in ASSET_PATHS}
    latest_url = api + '/pages/builds/latest'
    latest = _json_request(latest_url, token=token, opener=opener)
    requested = False
    if latest.get('commit') != expected_commit or latest.get('status') == 'errored':
        _json_request(api + '/pages/builds', token=token, method='POST', data=b'{}', opener=opener)
        requested = True

    deadline = monotonic() + timeout_seconds
    build = latest
    while not (build.get('commit') == expected_commit and build.get('status') == 'built'):
        if (build.get('commit') == expected_commit and build.get('status') == 'errored'
                and (not requested or build != latest)):
            raise PagesReleaseError('GitHub Pages reported a failed build for the expected commit.')
        if monotonic() >= deadline:
            raise PagesReleaseError('Timed out waiting for GitHub Pages to build the expected commit.')
        sleep(poll_seconds)
        build = _json_request(latest_url, token=token, opener=opener)

    while True:
        readback = check_readback(expected_commit, expected, base_url=base_url, opener=opener)
        if not readback['directory_errors']:
            return dict(readback, build_status='built', build_requested=requested,
                        feedback_endpoint_configured=_feedback_configured(opener))
        if monotonic() >= deadline:
            problems = '; '.join(readback['directory_errors'])
            raise PagesReleaseError(f'Pages build completed but directory visitor readback did not match: {problems}',
                                    readback=readback)
        sleep(poll_seconds)


def main():
    repository = os.environ.get('GITHUB_REPOSITORY', '')
    expected_commit = os.environ.get('EXPECTED_PAGES_COMMIT', '')
    token = os.environ.get('GH_TOKEN', '')
    try:
        result = publish_and_verify(repository=repository, expected_commit=expected_commit, token=token)
    except PagesReleaseError as error:
        if error.readback is not None:
            _write_readback_output(error.readback)
        raise
    _write_readback_output(result)
    print(json.dumps(result, sort_keys=True))
    summary_path = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary_path:
        with open(summary_path, 'a', encoding='utf-8') as summary:
            summary.write('## GitHub Pages release readback\n\n')
            summary.write(f"- Expected commit: `{result['commit']}`\n")
            summary.write(f"- Pages build status: `{result['build_status']}`\n")
            summary.write(f"- Build requested in this run: `{str(result['build_requested']).lower()}`\n")
            for path, digest in result['asset_sha256'].items():
                summary.write(f'- Served `{path}` SHA-256: `{digest}`\n')
            problems = result['homepage']['problems']
            summary.write(f'- Homepage health: {"; ".join(problems) if problems else "passed"}\n')
            feedback = 'configured' if result['feedback_endpoint_configured'] else 'unavailable or unconfigured'
            summary.write(f'- Feedback endpoint config GET: {feedback}\n')
    warn_health(result)


def _write_readback_output(result):
    if output := os.environ.get('GITHUB_OUTPUT'):
        with open(output, 'a', encoding='utf-8') as stream:
            stream.write(f'readback={json.dumps(result)}\n')


def warn_health(result):
    for reason in result['homepage']['problems']:
        print(f'::warning::Homepage health check failed. {reason}.')
    if not result['feedback_endpoint_configured']:
        print('::warning::The public feedback endpoint configuration could not be verified.')


if __name__ == '__main__':
    main()
