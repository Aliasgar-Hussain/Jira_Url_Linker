"""Jira client initialization for CLI scripts."""

import os
from typing import Optional

import requests
from requests import Response

from . import credentials
from .config import CLOUD_VARS, PROXY_VARS, get_auth_mode, load_env, sso_supported, validate_config

# === INLINE_START: client ===

# Seconds to wait for the SSO handshake and the identity check.
SSO_TIMEOUT = 30


class CaptchaError(Exception):
    """Error raised when Jira requires CAPTCHA resolution.

    This happens when Jira Server/DC detects suspicious login activity
    and requires the user to complete a CAPTCHA challenge in the web UI.
    """

    def __init__(self, message: str, login_url: str):
        super().__init__(message)
        self.login_url = login_url


class JiraRestClient:
    """Small Jira REST client with the subset required by this skill."""

    def __init__(self, jira_url: str, session: requests.Session, auth_mode: str,
                 env_file: Optional[str]):
        self.url = jira_url.rstrip('/')
        self._session = session
        self._auth_mode = auth_mode
        self._env_file = env_file
        self._give_up = auth_mode != 'pat'

    def _request(self, method: str, path: str, **kwargs) -> Response:
        timeout = kwargs.pop('timeout', SSO_TIMEOUT)
        response = self._session.request(method, f"{self.url}{path}", timeout=timeout, **kwargs)
        _check_captcha_challenge(response, self.url)

        if response.status_code == 401 and not self._give_up:
            if _refresh_token(self, self._env_file):
                response = self._session.request(method, f"{self.url}{path}", timeout=timeout, **kwargs)
                _check_captcha_challenge(response, self.url)
                if response.status_code == 401:
                    self._give_up = True
            else:
                self._give_up = True

        if response.status_code >= 400:
            body = response.text.strip().replace('\n', ' ')
            if len(body) > 400:
                body = body[:397] + '...'
            raise ConnectionError(
                f"Jira API {method.upper()} {path} failed with HTTP {response.status_code}. {body}"
            )
        return response

    def myself(self) -> dict:
        response = self._request('GET', '/rest/api/2/myself')
        return response.json() if response.headers.get('Content-Type', '').startswith('application/json') else {}

    def project(self, project_key: str) -> dict:
        response = self._request('GET', f"/rest/api/2/project/{project_key}")
        return response.json()

    def issue(self, issue_key: str, fields: str | None = None) -> dict:
        params = {'fields': fields} if fields else None
        response = self._request('GET', f"/rest/api/2/issue/{issue_key}", params=params)
        return response.json()

    def get_issue_remote_links(self, issue_key: str) -> list:
        response = self._request('GET', f"/rest/api/2/issue/{issue_key}/remotelink")
        payload = response.json()
        return payload if isinstance(payload, list) else []

    def create_or_update_issue_remote_links(self, issue_key: str, url: str, title: str) -> dict:
        payload = {'object': {'url': url, 'title': title}}
        response = self._request('POST', f"/rest/api/2/issue/{issue_key}/remotelink", json=payload)
        if 'json' in response.headers.get('Content-Type', ''):
            return response.json()
        return {}


def _check_captcha_challenge(response: Response, jira_url: str) -> None:
    """Check response for CAPTCHA challenge and raise exception if found."""
    header_name = 'X-Authentication-Denied-Reason'
    if header_name not in response.headers:
        return

    header_value = response.headers[header_name]
    if 'CAPTCHA_CHALLENGE' not in header_value:
        return

    login_url = f"{jira_url}/login.jsp"
    if '; login-url=' in header_value:
        login_url = header_value.split('; login-url=')[1].strip()

    raise CaptchaError(
        f"CAPTCHA challenge detected!\n\n"
        f"  Jira requires you to solve a CAPTCHA before API access is allowed.\n\n"
        f"  To resolve:\n"
        f"    1. Open {login_url} in your web browser\n"
        f"    2. Log in and complete the CAPTCHA challenge\n"
        f"    3. Retry this command\n\n"
        f"  This typically happens after several failed login attempts.",
        login_url=login_url,
    )


def _refresh_token(client: JiraRestClient, env_file: Optional[str]) -> bool:
    """Ask for a new personal access token and apply it to the live session."""
    if not credentials.prompt_for_token(
        env_file=env_file,
        reason='HTTP 401 - the stored token was rejected. Please re-enter it.',
    ):
        return False

    token = load_env(env_file).get(credentials.TOKEN_KEY, '')
    if not token:
        return False

    client._session.headers['Authorization'] = f'Bearer {token}'
    return True


def _sso_auth():
    """Return a Windows SSPI/Negotiate auth handler, or None if unavailable."""
    try:
        from requests_negotiate_sspi import HttpNegotiateAuth
    except ImportError:
        return None
    return HttpNegotiateAuth()


def _windows_login_under_wsl() -> None:
    """Without a token of its own, a WSL call runs on Windows with the Windows SSO."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'lib'))
    import winhost

    winhost.require_windows_side(sys.argv[0])


def whoami(session: requests.Session, jira_url: str) -> Optional[str]:
    """Return the authenticated user name, or None for an anonymous session."""
    try:
        response = session.get(f"{jira_url.rstrip('/')}/rest/api/2/myself", timeout=SSO_TIMEOUT)
    except Exception:
        return None

    if response.status_code != 200:
        return None
    if 'json' not in response.headers.get('Content-Type', ''):
        return None
    try:
        user = response.json()
    except ValueError:
        return None
    return user.get('name') or user.get('displayName') or user.get('accountId')


def _discover_sso_login_url(jira_url: str, config: dict) -> str:
    """Locate the SSO login endpoint."""
    base = jira_url.rstrip('/')
    configured = (config.get('JIRA_SSO_LOGIN_PATH') or '').strip()
    if configured:
        if configured.startswith(('http://', 'https://')):
            return configured
        return f"{base}/{configured.lstrip('/')}"

    try:
        response = requests.get(
            f"{base}/secure/Dashboard.jspa", allow_redirects=False, timeout=SSO_TIMEOUT
        )
        location = response.headers.get('Location', '')
        if response.is_redirect and 'login' in location.lower():
            return location.split('?')[0]
    except Exception:
        pass

    return f"{base}/login.jsp"


def sso_login(jira_url: str, config: dict) -> Optional[requests.Session]:
    """Authenticate via Windows SSO and return the resulting session."""
    auth = _sso_auth()
    if auth is None:
        return None

    session = requests.Session()
    session.auth = auth
    try:
        session.get(_discover_sso_login_url(jira_url, config), timeout=SSO_TIMEOUT)
    except Exception:
        return None
    finally:
        session.auth = None

    return session if whoami(session, jira_url) else None


def _apply_sso_session(client: JiraRestClient, sso_session: requests.Session) -> None:
    """Move an SSO session's cookies onto the client and drop stale credentials."""
    client._session.headers.pop('Authorization', None)
    client._session.auth = None
    client._session.cookies.update(sso_session.cookies)


def _build_client(jira_url: str, config: dict, auth_mode: str,
                  _is_cloud: bool, env_file: Optional[str]) -> JiraRestClient:
    """Construct a Jira client for the given authentication mode."""
    session = requests.Session()
    session.headers.update({'Accept': 'application/json'})

    if auth_mode == 'pat':
        session.headers['Authorization'] = f"Bearer {config['JIRA_PERSONAL_TOKEN']}"
    elif auth_mode == 'cloud':
        session.auth = (config['JIRA_USERNAME'], config['JIRA_API_TOKEN'])

    return JiraRestClient(jira_url, session, auth_mode, env_file)


def _anonymous_session_error(jira_url: str, auth_mode: str, config: dict,
                             sso_attempted: bool) -> str:
    """Build an error that names the real cause instead of Jira's symptoms."""
    causes = {
        'pat': 'JIRA_PERSONAL_TOKEN is missing, expired or revoked',
        'cloud': 'JIRA_USERNAME / JIRA_API_TOKEN are wrong or expired',
        'sso': 'the Windows SSO login did not return a valid session',
    }
    if sso_attempted:
        sso_note = 'Windows SSO fallback was tried and also failed.'
    elif sso_supported(config):
        sso_note = 'Windows SSO fallback was not tried.'
    else:
        sso_note = (
            'Windows SSO fallback unavailable - needs Windows plus the\n'
            '  requests-negotiate-sspi package, and JIRA_SSO must not be off.'
        )
    proxy = next((os.environ[v] for v in PROXY_VARS if os.environ.get(v)), '')
    proxy_note = ''
    if proxy and not requests.utils.should_bypass_proxies(jira_url, no_proxy=None):
        proxy_note = (
            f'  Requests go through the proxy {proxy}. A proxy that forwards\n'
            f'  internal hosts yields exactly this anonymous session - remove\n'
            f'  JIRA_USE_PROXY or add the Jira host to NO_PROXY before renewing\n'
            f'  the token.\n\n'
        )

    return (
        f'Not authenticated at {jira_url}\n\n'
        f'  The session is ANONYMOUS. Jira does not reject anonymous requests\n'
        f'  outright. It answers them with misleading errors such as\n'
        f'    "The value \'X\' does not exist for the field \'project\'"\n'
        f'    "... cannot be viewed by anonymous users"\n'
        f'  Those are symptoms of the missing login, not the cause.\n\n'
        f'  Auth mode: {auth_mode}\n'
        f'  Likely cause: {causes.get(auth_mode, "no usable credentials")}\n'
        f'  {sso_note}\n\n'
        f'{proxy_note}'
        f'  To fix, renew the token in a GUI dialog:\n'
        f'    uv run .github/skills/jira/scripts/core/jira-password.py\n'
        f'  or reconfigure everything:\n'
        f'    uv run .github/skills/jira/scripts/core/jira-setup.py\n'
        f'  or force Windows SSO:\n'
        f'    JIRA_AUTH_MODE=sso\n'
    )


def get_jira_client(env_file: Optional[str] = None) -> JiraRestClient:
    """Initialize and return an authenticated Jira client."""
    config = load_env(env_file)

    if not config.get('JIRA_PERSONAL_TOKEN') and not all(config.get(v) for v in CLOUD_VARS):
        _windows_login_under_wsl()

    errors = validate_config(config)
    if errors:
        raise ValueError('Configuration errors:\n  ' + '\n  '.join(errors))

    url = config['JIRA_URL']
    auth_mode = get_auth_mode(config)

    is_cloud = config.get('JIRA_CLOUD', '').lower() == 'true'
    if 'JIRA_CLOUD' not in config:
        from urllib.parse import urlparse
        netloc = urlparse(url).netloc.lower()
        is_cloud = netloc == 'atlassian.net' or netloc.endswith('.atlassian.net')

    try:
        client = _build_client(url, config, auth_mode, is_cloud, env_file)
    except CaptchaError:
        raise
    except Exception as e:
        if auth_mode == 'pat':
            raise ConnectionError(
                f'Failed to connect to Jira at {url}\n\n'
                f'  Error: {e}\n\n'
                f'  Please verify:\n'
                f'    - JIRA_URL is correct\n'
                f'    - JIRA_PERSONAL_TOKEN is a valid Personal Access Token\n'
            )
        if auth_mode == 'sso':
            raise ConnectionError(
                f'Failed to connect to Jira at {url}\n\n'
                f'  Error: {e}\n\n'
                f'  Please verify:\n'
                f'    - JIRA_URL is correct\n'
                f'    - the machine is on the corporate network\n'
            )
        raise ConnectionError(
            f'Failed to connect to Jira at {url}\n\n'
            f'  Error: {e}\n\n'
            f'  Please verify:\n'
            f'    - JIRA_URL is correct\n'
            f'    - JIRA_USERNAME is your email (Cloud) or username (Server/DC)\n'
            f'    - JIRA_API_TOKEN is valid\n'
        )

    if whoami(client._session, url):
        return client

    sso_attempted = False
    if sso_supported(config):
        sso_attempted = True
        sso_session = sso_login(url, config)
        if sso_session is not None:
            _apply_sso_session(client, sso_session)
            if whoami(client._session, url):
                return client

    raise ConnectionError(_anonymous_session_error(url, auth_mode, config, sso_attempted))

# === INLINE_END: client ===
