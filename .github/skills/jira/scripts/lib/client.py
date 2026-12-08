"""Jira client initialization for CLI scripts."""

import os
from typing import Optional
from atlassian import Jira
import requests
from requests import Response

from . import credentials
from .config import CLOUD_VARS, PROXY_VARS, load_env, validate_config, get_auth_mode, sso_supported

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


def _check_captcha_challenge(response: Response, jira_url: str) -> None:
    """Check response for CAPTCHA challenge and raise exception if found.

    Jira Server/DC may require CAPTCHA resolution after failed login attempts.
    This is indicated by the X-Authentication-Denied-Reason header containing
    'CAPTCHA_CHALLENGE'.

    Args:
        response: HTTP response to check
        jira_url: Base Jira URL for constructing login URL

    Raises:
        CaptchaError: If CAPTCHA challenge is detected
    """
    header_name = "X-Authentication-Denied-Reason"
    if header_name not in response.headers:
        return

    header_value = response.headers[header_name]
    if "CAPTCHA_CHALLENGE" not in header_value:
        return

    # Extract login URL if present in header
    login_url = f"{jira_url}/login.jsp"
    if "; login-url=" in header_value:
        login_url = header_value.split("; login-url=")[1].strip()

    raise CaptchaError(
        f"CAPTCHA challenge detected!\n\n"
        f"  Jira requires you to solve a CAPTCHA before API access is allowed.\n\n"
        f"  To resolve:\n"
        f"    1. Open {login_url} in your web browser\n"
        f"    2. Log in and complete the CAPTCHA challenge\n"
        f"    3. Retry this command\n\n"
        f"  This typically happens after several failed login attempts.",
        login_url=login_url
    )


def _refresh_token(client: Jira, env_file: Optional[str]) -> bool:
    """Ask for a new personal access token and apply it to the live session.

    Returns:
        True when a new token was stored and installed, so the caller can
        repeat the request.
    """
    if not credentials.prompt_for_token(
        env_file=env_file,
        reason="HTTP 401 - the stored token was rejected. Please re-enter it.",
    ):
        return False

    token = load_env(env_file).get(credentials.TOKEN_KEY, "")
    if not token:
        return False

    client._session.headers["Authorization"] = f"Bearer {token}"
    return True


def _patch_session(client: Jira, jira_url: str, auth_mode: str,
                   env_file: Optional[str]) -> None:
    """Patch the Jira session to detect CAPTCHA challenges and expired tokens.

    The atlassian-python-api library checks for neither, so the session's
    request method is wrapped once.

    On HTTP 401 in token mode the credential dialog is opened and the request
    repeated, so a token that expires mid-session does not abort the running
    command. The dialog is offered only once per session: if the user cancels
    it, or the fresh token is rejected as well, later 401s pass straight
    through instead of reopening the window.

    Args:
        client: Jira client instance to patch
        jira_url: Base Jira URL for error messages
        auth_mode: Active authentication mode; only 'pat' can be refreshed
        env_file: Optional path to the credential file
    """
    original_request = client._session.request
    state = {"give_up": auth_mode != "pat"}

    def patched_request(method: str, url: str, **kwargs) -> Response:
        response = original_request(method, url, **kwargs)
        _check_captcha_challenge(response, jira_url)

        if response.status_code == 401 and not state["give_up"]:
            if _refresh_token(client, env_file):
                response = original_request(method, url, **kwargs)
                _check_captcha_challenge(response, jira_url)
                if response.status_code == 401:
                    state["give_up"] = True
            else:
                state["give_up"] = True

        return response

    client._session.request = patched_request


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

    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "lib"))
    import winhost

    winhost.require_windows_side(sys.argv[0])


def whoami(session: requests.Session, jira_url: str) -> Optional[str]:
    """Return the authenticated user name, or None for an anonymous session.

    Jira answers /rest/api/2/myself with 401 when nobody is logged in, so this
    doubles as the authentication check.

    Args:
        session: HTTP session to test
        jira_url: Base Jira URL

    Returns:
        The Jira user name, or None if the session is not authenticated
    """
    try:
        response = session.get(
            f"{jira_url.rstrip('/')}/rest/api/2/myself", timeout=SSO_TIMEOUT
        )
    except Exception:
        return None

    if response.status_code != 200:
        return None
    if 'json' not in response.headers.get('Content-Type', ''):
        return None
    try:
        return response.json().get('name')
    except ValueError:
        return None


def _discover_sso_login_url(jira_url: str, config: dict) -> str:
    """Locate the SSO login endpoint.

    The REST API only advertises `WWW-Authenticate: OAuth`, so an SSPI handler
    never fires against it. The login page does challenge with Negotiate, and
    Jira points at that page by redirecting any protected resource - which is
    what this follows. JIRA_SSO_LOGIN_PATH overrides the discovery.

    Args:
        jira_url: Base Jira URL
        config: Configuration dictionary

    Returns:
        Absolute URL of the login endpoint
    """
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
    """Authenticate via Windows SSO and return the resulting session.

    Args:
        jira_url: Base Jira URL
        config: Configuration dictionary

    Returns:
        An authenticated session, or None if SSO is unavailable or was rejected
    """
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
        # From here on the session cookies carry the login. Dropping the SSPI
        # handler keeps a failed handshake from masking real API errors.
        session.auth = None

    return session if whoami(session, jira_url) else None


def _apply_sso_session(client: Jira, sso_session: requests.Session) -> None:
    """Move an SSO session's cookies onto the client and drop stale credentials."""
    client._session.headers.pop('Authorization', None)
    client._session.auth = None
    client._session.cookies.update(sso_session.cookies)


def _build_client(jira_url: str, config: dict, auth_mode: str, is_cloud: bool) -> Jira:
    """Construct a Jira client for the given authentication mode."""
    if auth_mode == 'pat':
        return Jira(url=jira_url, token=config['JIRA_PERSONAL_TOKEN'], cloud=is_cloud)
    if auth_mode == 'cloud':
        return Jira(
            url=jira_url,
            username=config['JIRA_USERNAME'],
            password=config['JIRA_API_TOKEN'],
            cloud=is_cloud,
        )
    # SSO: start anonymous, the session cookies are attached after login.
    return Jira(url=jira_url, cloud=is_cloud)


def _anonymous_session_error(jira_url: str, auth_mode: str, config: dict,
                            sso_attempted: bool) -> str:
    """Build an error that names the real cause instead of Jira's symptoms."""
    causes = {
        'pat': "JIRA_PERSONAL_TOKEN is missing, expired or revoked",
        'cloud': "JIRA_USERNAME / JIRA_API_TOKEN are wrong or expired",
        'sso': "the Windows SSO login did not return a valid session",
    }
    if sso_attempted:
        sso_note = "Windows SSO fallback was tried and also failed."
    elif sso_supported(config):
        sso_note = "Windows SSO fallback was not tried."
    else:
        sso_note = (
            "Windows SSO fallback unavailable - needs Windows plus the\n"
            "  requests-negotiate-sspi package, and JIRA_SSO must not be off."
        )
    proxy = next((os.environ[v] for v in PROXY_VARS if os.environ.get(v)), '')
    proxy_note = ""
    if proxy and not requests.utils.should_bypass_proxies(jira_url, no_proxy=None):
        proxy_note = (
            f"  Requests go through the proxy {proxy}. A proxy that forwards\n"
            f"  internal hosts yields exactly this anonymous session - remove\n"
            f"  JIRA_USE_PROXY or add the Jira host to NO_PROXY before renewing\n"
            f"  the token.\n\n"
        )

    return (
        f"Not authenticated at {jira_url}\n\n"
        f"  The session is ANONYMOUS. Jira does not reject anonymous requests\n"
        f"  outright. It answers them with misleading errors such as\n"
        f"    \"The value 'X' does not exist for the field 'project'\"\n"
        f"    \"... cannot be viewed by anonymous users\"\n"
        f"  Those are symptoms of the missing login, not the cause.\n\n"
        f"  Auth mode: {auth_mode}\n"
        f"  Likely cause: {causes.get(auth_mode, 'no usable credentials')}\n"
        f"  {sso_note}\n\n"
        f"{proxy_note}"
        f"  To fix, renew the token in a GUI dialog:\n"
        f"    uv run .github/skills/jira/scripts/core/jira-password.py\n"
        f"  or reconfigure everything:\n"
        f"    uv run .github/skills/jira/scripts/core/jira-setup.py\n"
        f"  or force Windows SSO:\n"
        f"    JIRA_AUTH_MODE=sso\n"
    )


def get_jira_client(env_file: Optional[str] = None) -> Jira:
    """Initialize and return an authenticated Jira client.

    Supports three authentication modes:
    - Cloud: JIRA_USERNAME + JIRA_API_TOKEN
    - Server/DC: JIRA_PERSONAL_TOKEN (Personal Access Token)
    - Server/DC: Windows SSO (Kerberos/SSPI), used as a fallback when the
      configured credentials turn out to be anonymous

    Args:
        env_file: Optional path to environment file

    Returns:
        Configured Jira client instance

    Raises:
        FileNotFoundError: If env file doesn't exist
        ValueError: If configuration is invalid
        ConnectionError: If cannot connect to or authenticate with Jira
    """
    config = load_env(env_file)

    if not config.get('JIRA_PERSONAL_TOKEN') and not all(config.get(v) for v in CLOUD_VARS):
        _windows_login_under_wsl()

    errors = validate_config(config)
    if errors:
        raise ValueError("Configuration errors:\n  " + "\n  ".join(errors))

    url = config['JIRA_URL']
    auth_mode = get_auth_mode(config)

    # Determine if Cloud or Server/DC
    is_cloud = config.get('JIRA_CLOUD', '').lower() == 'true'

    # Auto-detect if not specified
    if 'JIRA_CLOUD' not in config:
        # Strict check: must end with .atlassian.net (not just contain it)
        # This prevents bypass via malicious domains like attacker-atlassian.net.evil.com
        from urllib.parse import urlparse
        netloc = urlparse(url).netloc.lower()
        is_cloud = netloc == 'atlassian.net' or netloc.endswith('.atlassian.net')

    try:
        client = _build_client(url, config, auth_mode, is_cloud)

        # Patch session to detect CAPTCHA challenges and expired tokens
        _patch_session(client, url, auth_mode, env_file)
    except CaptchaError:
        # Re-raise CAPTCHA errors with full context
        raise
    except Exception as e:
        if auth_mode == 'pat':
            raise ConnectionError(
                f"Failed to connect to Jira at {url}\n\n"
                f"  Error: {e}\n\n"
                f"  Please verify:\n"
                f"    - JIRA_URL is correct\n"
                f"    - JIRA_PERSONAL_TOKEN is a valid Personal Access Token\n"
            )
        elif auth_mode == 'sso':
            raise ConnectionError(
                f"Failed to connect to Jira at {url}\n\n"
                f"  Error: {e}\n\n"
                f"  Please verify:\n"
                f"    - JIRA_URL is correct\n"
                f"    - the machine is on the corporate network\n"
            )
        else:
            raise ConnectionError(
                f"Failed to connect to Jira at {url}\n\n"
                f"  Error: {e}\n\n"
                f"  Please verify:\n"
                f"    - JIRA_URL is correct\n"
                f"    - JIRA_USERNAME is your email (Cloud) or username (Server/DC)\n"
                f"    - JIRA_API_TOKEN is valid\n"
            )

    # An unauthenticated Jira session fails silently: it simply acts as the
    # anonymous user, and every later call reports a misleading permission or
    # "field does not exist" error. Establish the identity once, up front.
    if whoami(client._session, url):
        return client

    # Windows SSO is the login of the 'sso' mode and the fallback of all others:
    # the 'sso' client starts anonymous and gets its session cookies here.
    sso_attempted = False
    if sso_supported(config):
        sso_attempted = True
        sso_session = sso_login(url, config)
        if sso_session is not None:
            _apply_sso_session(client, sso_session)
            return client

    raise ConnectionError(
        _anonymous_session_error(url, auth_mode, config, sso_attempted)
    )

# === INLINE_END: client ===
