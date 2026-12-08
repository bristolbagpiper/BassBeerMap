"""Authenticate the deterministic BassBeerMap adapter as its dedicated App."""
import base64
import http.client
import json
import os
import re
import stat
import sys
import urllib.error
import urllib.request
from datetime import datetime
from typing import NamedTuple
from time import time

from venue_owner_intent import OWNER_ID, REPOSITORY, load_strict
from venue_owner_transport import NoRedirect


APP_SLUG = 'bassbeermap-owner-replies'
INSTALLATION_ID = 190597798
OWNER, REPO = REPOSITORY.split('/')
PERMISSIONS = {'actions': 'write', 'contents': 'read', 'issues': 'read', 'metadata': 'read'}
INSTALLATION = f'/app/installations/{INSTALLATION_ID}'
REPO_INSTALLATION = f'/repos/{REPOSITORY}/installation'
INVENTORY = '/installation/repositories?per_page=2'
BOT = f'/users/{APP_SLUG}%5Bbot%5D'
API = 'https://api.github.com'
KEY_MAX = 16 * 1024
open_exact = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open


class AppInstallationError(RuntimeError):
    """A diagnostic with fixed text and no provider body or credential."""


class Crypto(NamedTuple):
    load_key: object
    rsa_type: object
    padding: object
    hash: object


def app_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]{0,15}', value):
        raise ValueError('Use the dedicated GitHub App’s numeric App ID')
    return int(value)


def check_key_path(key_file, *, repo, home, state=None):
    """Resolve links before enforcing containment and check file metadata without reading the PEM."""
    if not key_file.is_absolute():
        raise AppInstallationError('Use an absolute GitHub App private key path')
    if os.name == 'nt' and (key_file.drive.startswith('\\') or ':' in str(key_file)[2:]):
        raise AppInstallationError('Use a local Windows file for the GitHub App private key')
    try:
        path = key_file.resolve(strict=True)
        if os.name == 'nt' and path.drive.startswith('\\'):
            raise AppInstallationError('Use a local Windows file for the GitHub App private key')
        forbidden = [repo.resolve(), (home / 'scripts').resolve()]
        if state is not None:
            forbidden.append(state.resolve())
        if any(path.is_relative_to(root) for root in forbidden) or any((parent / '.git').exists() for parent in path.parents):
            raise AppInstallationError('The GitHub App key must be outside repositories, Hermes scripts and worker state')
        info = path.stat()
    except AppInstallationError:
        raise
    except (OSError, RuntimeError, ValueError):
        raise AppInstallationError('The GitHub App private key is inaccessible') from None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= KEY_MAX:
        raise AppInstallationError('Use a regular GitHub App private key file within the size limit')
    if os.name != 'nt' and info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise AppInstallationError('Restrict GitHub App key file permissions to its owner')
    return path


def checked_site_packages(path, home):
    if path is None:
        return None
    try:
        packages = path.resolve(strict=True)
        if packages.name == 'site-packages' and packages.is_dir() and packages.is_relative_to(home.resolve()):
            return packages
    except OSError:
        pass
    raise AppInstallationError('Use the selected Hermes installation’s site-packages directory')


def crypto_components(site_packages):
    if site_packages is not None:
        sys.path.insert(0, str(site_packages))
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
    except (ImportError, OSError):
        raise AppInstallationError('The scheduler Python cannot load the cryptography RSA dependency') from None
    finally:
        if site_packages is not None:
            sys.path.pop(0)
    return Crypto(serialization.load_pem_private_key, rsa.RSAPrivateKey, padding.PKCS1v15, hashes.SHA256)


def jwt_for(key_file, identifier, now, site_packages=None):
    crypto = crypto_components(site_packages)

    def segment(value):
        return base64.urlsafe_b64encode(value).rstrip(b'=')

    issued = int(now)
    claims = json.dumps({'iss': str(identifier), 'iat': issued - 60, 'exp': issued + 240}, separators=(',', ':'))
    signing_input = b'.'.join((segment(b'{"alg":"RS256","typ":"JWT"}'), segment(claims.encode('ascii'))))
    try:
        with key_file.open('rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError('not regular')
            pem = handle.read(KEY_MAX + 1)
        if not 0 < len(pem) <= KEY_MAX:
            raise ValueError('invalid size')
        key = crypto.load_key(pem, password=None)
        if not isinstance(key, crypto.rsa_type) or key.key_size < 2048:
            raise ValueError('invalid key type')
        signature = key.sign(signing_input, crypto.padding(), crypto.hash())
    except (ValueError, TypeError, OSError):
        raise AppInstallationError('The App private key could not be used as an RSA signing key') from None
    return b'.'.join((signing_input, segment(signature))).decode('ascii')


def same_owner(value):
    return (type(value) is dict and type(value.get('id')) is int and value['id'] == OWNER_ID
            and value.get('login') == OWNER and value.get('type') == 'User')


def repository_id(repositories):
    if not isinstance(repositories, list) or len(repositories) != 1:
        return None
    repo = repositories[0]
    if (type(repo) is dict and repo.get('full_name') == REPOSITORY and repo.get('name') == REPO
            and same_owner(repo.get('owner')) and type(repo.get('id')) is int and repo['id'] > 0):
        return repo['id']
    return None


class OwnerReplyApp:
    def __init__(self, identifier, key_file, site_packages=None, *, opener=open_exact, now=time, signer=jwt_for):
        self.identifier = app_id(identifier)
        self.key_file, self.site_packages = key_file, site_packages
        self.opener, self.now, self.signer = opener, now, signer

    def _request(self, path, bearer=None, *, payload=None):
        allowed = {INSTALLATION, REPO_INSTALLATION, INVENTORY, BOT, INSTALLATION + '/access_tokens'}
        if path not in allowed or (payload is not None) != (path == INSTALLATION + '/access_tokens'):
            raise AppInstallationError('The App request is outside its fixed endpoints')
        if (path == BOT) != (bearer is None):
            raise AppInstallationError('The App request has unexpected authentication')
        headers = {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2026-03-10',
                   'User-Agent': 'BassBeerMap-owner-replies-app', 'Cache-Control': 'no-cache'}
        if bearer is not None:
            headers['Authorization'] = 'Bearer ' + bearer
        data = None if payload is None else json.dumps(payload).encode('ascii')
        if data is not None:
            headers['Content-Type'] = 'application/json'
        url = API + path
        request = urllib.request.Request(url, data=data, headers=headers, method='GET' if data is None else 'POST')
        try:
            with self.opener(request, timeout=15) as response:
                if response.geturl() != url or response.status != (200 if data is None else 201):
                    raise AppInstallationError('The App endpoint returned an unexpected destination or status')
                raw = response.read(256_001)
        except urllib.error.HTTPError as error:
            raise AppInstallationError(f'GitHub App endpoint returned HTTP {error.code}') from None
        except (OSError, http.client.HTTPException):
            raise AppInstallationError('The GitHub App endpoint is unreachable') from None
        if len(raw) > 256_000:
            raise AppInstallationError('The GitHub App endpoint exceeded its response size limit')
        try:
            result = load_strict(raw)
        except (UnicodeError, ValueError):
            raise AppInstallationError('The GitHub App endpoint returned invalid JSON') from None
        if type(result) is not dict:
            raise AppInstallationError('The GitHub App endpoint returned an unexpected result')
        return result

    def _validate_installation(self, value):
        if (type(value.get('id')) is not int or value['id'] != INSTALLATION_ID
                or type(value.get('app_id')) is not int or value['app_id'] != self.identifier
                or value.get('app_slug') != APP_SLUG or not same_owner(value.get('account'))
                or value.get('target_id') != OWNER_ID or value.get('target_type') != 'User'
                or 'suspended_at' not in value or value['suspended_at'] is not None
                or value.get('repository_selection') != 'selected' or value.get('permissions') != PERMISSIONS):
            raise AppInstallationError('The App installation identity, owner, selection or exact permissions disagree')

    def _validated_jwt(self):
        jwt = self.signer(self.key_file, self.identifier, self.now(), self.site_packages)
        self._validate_installation(self._request(INSTALLATION, jwt))
        self._validate_installation(self._request(REPO_INSTALLATION, jwt))
        return jwt

    def readback(self):
        """GET-only verification with App authentication. No installation token is minted."""
        self._validated_jwt()
        bot = self._request(BOT)
        if (bot.get('login') != APP_SLUG + '[bot]' or bot.get('type') != 'Bot'
                or type(bot.get('id')) is not int or bot['id'] <= 0):
            raise AppInstallationError('The App bot identity could not be established')
        return {'state': 'verified', 'app': APP_SLUG, 'app_id': self.identifier, 'installation_id': INSTALLATION_ID,
                'owner': OWNER, 'repository': REPOSITORY, 'repository_selection': 'selected',
                'permissions': PERMISSIONS.copy(), 'github_actor_id': bot['id']}

    def installation_token(self):
        jwt = self._validated_jwt()
        # The name is resolved only within the already-verified installation of this owner.
        result = self._request(INSTALLATION + '/access_tokens', jwt,
                               payload={'repositories': [REPO], 'permissions': PERMISSIONS})
        token = result.get('token')
        try:
            expires = datetime.fromisoformat(result['expires_at'])
            remaining = expires.timestamp() - self.now() if expires.tzinfo is not None else -1
        except (OverflowError, TypeError, ValueError, KeyError):
            remaining = -1
        if (not isinstance(token, str) or not re.fullmatch(r'ghs_[a-zA-Z0-9_.-]{1,4096}', token)
                or result.get('permissions') != PERMISSIONS or result.get('repository_selection') != 'selected'
                or not 60 < remaining <= 3660):
            raise AppInstallationError('The minted App credential did not have the expected selection, permissions or expiry')
        # Verify the actual token's complete repository inventory before use.
        access = self._request(INVENTORY, token)
        actual = repository_id(access.get('repositories'))
        if (type(access.get('total_count')) is not int or access['total_count'] != 1
                or actual is None or ('repositories' in result and repository_id(result['repositories']) != actual)):
            raise AppInstallationError('The minted App credential did not resolve to the one approved repository')
        return token
