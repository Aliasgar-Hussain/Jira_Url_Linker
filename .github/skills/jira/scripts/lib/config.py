"""Environment configuration handling for Jira CLI scripts."""

import ctypes
import os
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

# === INLINE_START: config ===

DEFAULT_ENV_FILE = Path.home() / ".env.jira"

#: A key written with this suffix holds a DPAPI-protected value.  ``load_env``
#: decrypts it into the key without the suffix, so the rest of the code never
#: needs to know how the value was stored.
DPAPI_SUFFIX = '_DPAPI'

# ctypes.wintypes cannot even be imported on a non-Windows host, and this skill
# also runs under WSL.
_DWORD = ctypes.c_ulong


def parse_value(raw: str) -> str:
    """Decode one ``key=value`` right-hand side.

    A token may legitimately begin or end with a quote character, so a naive
    ``strip('"')`` would silently mangle it and the user would face an endless
    401 with nothing to go on.  A value is therefore only unquoted when it is
    wrapped in a *matching pair*:

    * ``"..."`` - the C-style escapes ``\\"`` and ``\\\\`` are decoded, so any
      byte can be stored, including quotes, leading and trailing blanks.
    * ``'...'`` - taken literally, as in a POSIX shell.
    * anything else - used as it stands.

    Args:
        raw: Text to the right of the first ``=``.

    Returns:
        The value the user actually typed.
    """
    value = raw.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        body = value[1:-1]
        out = []
        escaped = False
        for char in body:
            if escaped:
                out.append(char)
                escaped = False
            elif char == '\\':
                escaped = True
            else:
                out.append(char)
        if escaped:
            out.append('\\')
        return ''.join(out)
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1]
    return value


def format_value(value: str) -> str:
    """Encode *value* so that :func:`parse_value` returns it unchanged."""
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


class _DataBlob(ctypes.Structure):
    _fields_ = [('cbData', _DWORD), ('pbData', ctypes.POINTER(ctypes.c_char))]


def dpapi_available() -> bool:
    """True when secrets can be stored encrypted instead of in clear text."""
    return os.name == 'nt'


def _dpapi_call(function_name: str, payload: bytes) -> Optional[bytes]:
    """Run CryptProtectData/CryptUnprotectData over *payload*."""
    if not dpapi_available():
        return None
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        function = getattr(crypt32, function_name)
    except (AttributeError, OSError):
        return None

    buffer = ctypes.create_string_buffer(payload, len(payload))
    blob_in = _DataBlob(len(payload), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DataBlob()
    ok = function(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out))
    if not ok:
        return None
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def dpapi_protect(secret: str) -> Optional[str]:
    """Encrypt *secret* for the current Windows user.

    The result is the same hex string PowerShell's ``ConvertFrom-SecureString``
    produces, so the dialog and this module can write and read each other's
    files.  Only this Windows account on this machine can decrypt it; a copied
    credential file is worthless to anyone else.

    Returns:
        Hex text, or None when DPAPI is unavailable.
    """
    blob = _dpapi_call('CryptProtectData', secret.encode('utf-16-le'))
    return blob.hex().upper() if blob is not None else None


def dpapi_unprotect(protected: str) -> Optional[str]:
    """Decrypt a value produced by :func:`dpapi_protect`.

    Returns:
        The secret, or None when the value is not decryptable here - a file
        copied from another account or machine, or a corrupted entry.
    """
    try:
        raw = bytes.fromhex(protected.strip())
    except ValueError:
        return None
    blob = _dpapi_call('CryptUnprotectData', raw)
    if blob is None:
        return None
    try:
        return blob.decode('utf-16-le')
    except UnicodeDecodeError:
        return None

# Cloud authentication:     JIRA_USERNAME + JIRA_API_TOKEN
# Server/DC authentication: JIRA_PERSONAL_TOKEN (PAT)
# Windows SSO (Server/DC):  no credentials at all - Kerberos/SSPI against the
#                           SSO login endpoint, which hands back a session cookie
REQUIRED_URL = 'JIRA_URL'
CLOUD_VARS = ['JIRA_USERNAME', 'JIRA_API_TOKEN']
SERVER_VARS = ['JIRA_PERSONAL_TOKEN']
OPTIONAL_VARS = [
    'JIRA_CLOUD',
    'JIRA_USER_ID',
    'JIRA_DEFAULT_PROJECTS',
    'JIRA_DEFAULT_ASSIGNEE',
    'JIRA_PROJECT_ALIASES',
    'JIRA_AUTH_MODE',
    'JIRA_SSO',
    'JIRA_SSO_LOGIN_PATH',
    'JIRA_USE_PROXY',
]

# Values of JIRA_SSO that switch the SSO fallback off.
SSO_DISABLED_VALUES = {'0', 'false', 'no', 'off'}
# Values of JIRA_USE_PROXY that keep HTTP(S)_PROXY for the Jira host.
PROXY_KEEP_VALUES = {'1', 'true', 'yes', 'on'}
PROXY_VARS = ('HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy', 'ALL_PROXY', 'all_proxy')
ALL_VARS = [REQUIRED_URL] + CLOUD_VARS + SERVER_VARS + OPTIONAL_VARS


def load_env(env_file: Optional[str] = None) -> dict:
    """Load configuration from file with environment variable fallback.

    Priority order:
    1. Explicit env_file parameter (must exist if specified)
    2. ~/.env.jira (if exists)
    3. Environment variables (fallback for missing values)

    Supports two authentication modes:
    - Cloud: JIRA_URL + JIRA_USERNAME + JIRA_API_TOKEN
    - Server/DC: JIRA_URL + JIRA_PERSONAL_TOKEN

    A ``<KEY>_DPAPI`` entry written by the token dialog is decrypted on the way
    in, so callers always see the plain key.

    Args:
        env_file: Path to environment file. If specified, file must exist.

    Returns:
        Dictionary of configuration values

    Raises:
        FileNotFoundError: If explicit env_file doesn't exist
    """
    config = {}
    path = Path(env_file) if env_file else DEFAULT_ENV_FILE

    # Load from file if it exists (or raise if explicitly specified but missing)
    if path.exists():
        with open(path, encoding='utf-8-sig') as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    key, _, value = line.partition('=')
                    config[key.strip()] = parse_value(value)
    elif env_file:
        # Explicit file was specified but doesn't exist
        raise FileNotFoundError(f"Environment file not found: {path}")

    for key in [k for k in config if k.endswith(DPAPI_SUFFIX)]:
        plain = dpapi_unprotect(config[key])
        if plain is not None:
            config.setdefault(key[:-len(DPAPI_SUFFIX)], plain)

    # Fill in missing values from environment variables
    for var in ALL_VARS:
        if var not in config and var in os.environ:
            config[var] = os.environ[var]

    bypass_proxy(config)
    return config


def bypass_proxy(config: dict) -> Optional[str]:
    """Reach a Jira Server/DC host directly, not through HTTP(S)_PROXY.

    A local proxy in HTTPS_PROXY (e.g. px on 127.0.0.1:3128) also forwards
    internal hosts, and Jira then answers as the anonymous user - which looks
    exactly like an expired token. The Jira host is therefore added to
    NO_PROXY for this process. Jira Cloud (*.atlassian.net) keeps the proxy,
    and JIRA_USE_PROXY=true keeps it for any host.

    Args:
        config: Configuration dictionary with JIRA_URL

    Returns:
        The host added to NO_PROXY, or None if nothing was changed
    """
    host = (urlparse(config.get(REQUIRED_URL) or '').hostname or '').lower()
    if not host or str(config.get('JIRA_USE_PROXY', '')).strip().lower() in PROXY_KEEP_VALUES:
        return None
    if host == 'atlassian.net' or host.endswith('.atlassian.net'):
        return None
    if not any(os.environ.get(var) for var in PROXY_VARS):
        return None
    current = os.environ.get('no_proxy') or os.environ.get('NO_PROXY') or ''
    entries = [e.strip() for e in current.split(',') if e.strip()]
    for entry in entries:
        suffix = entry.lstrip('*').lstrip('.').lower()
        if entry == '*' or host == suffix or host.endswith('.' + suffix):
            return None
    os.environ['no_proxy'] = os.environ['NO_PROXY'] = ','.join(entries + [host])
    return host


def validate_config(config: dict) -> list:
    """Validate configuration has all required variables.

    Supports two authentication modes:
    - Cloud: JIRA_URL + JIRA_USERNAME + JIRA_API_TOKEN
    - Server/DC: JIRA_URL + JIRA_PERSONAL_TOKEN

    Args:
        config: Configuration dictionary

    Returns:
        List of validation errors (empty if valid)
    """
    errors = []

    # JIRA_URL is always required
    if REQUIRED_URL not in config or not config[REQUIRED_URL]:
        errors.append(f"Missing required variable: {REQUIRED_URL}")

    # Validate URL format
    if REQUIRED_URL in config and config[REQUIRED_URL]:
        url = config[REQUIRED_URL]
        if not url.startswith(('http://', 'https://')):
            errors.append(f"JIRA_URL must start with http:// or https://: {url}")

    # Check for valid authentication configuration
    has_cloud_auth = all(config.get(var) for var in CLOUD_VARS)
    has_server_auth = config.get('JIRA_PERSONAL_TOKEN')

    if not has_cloud_auth and not has_server_auth and not sso_supported(config):
        errors.append(
            "Missing authentication credentials. Provide either:\n"
            "    - JIRA_USERNAME + JIRA_API_TOKEN (for Cloud)\n"
            "    - JIRA_PERSONAL_TOKEN (for Server/DC)\n"
            "    - or use Windows SSO (Windows only, requires requests-negotiate-sspi)"
        )

    return errors


def sso_supported(config: dict) -> bool:
    """Report whether Windows SSO (Kerberos/SSPI) can be attempted.

    SSO needs three things: a Windows host, the requests-negotiate-sspi package,
    and no explicit opt-out via JIRA_SSO.

    Args:
        config: Configuration dictionary

    Returns:
        True if an SSO login may be attempted
    """
    if str(config.get('JIRA_SSO', '')).strip().lower() in SSO_DISABLED_VALUES:
        return False
    if sys.platform != 'win32':
        return False
    try:
        import requests_negotiate_sspi  # noqa: F401
    except ImportError:
        return False
    return True


def get_auth_mode(config: dict) -> str:
    """Determine authentication mode from config.

    JIRA_AUTH_MODE overrides the automatic choice. Otherwise a Personal Access
    Token wins, then Cloud credentials, then Windows SSO.

    Args:
        config: Configuration dictionary

    Returns:
        'pat' for Personal Access Token, 'cloud' for Cloud auth, 'sso' for
        Windows SSO
    """
    explicit = str(config.get('JIRA_AUTH_MODE', '')).strip().lower()
    if explicit in ('pat', 'cloud', 'sso'):
        return explicit

    if config.get('JIRA_PERSONAL_TOKEN'):
        return 'pat'
    if all(config.get(var) for var in CLOUD_VARS):
        return 'cloud'
    if sso_supported(config):
        return 'sso'
    return 'cloud'


def get_project_aliases(config: dict) -> dict:
    """Parse JIRA_PROJECT_ALIASES into a {alias_lower: PROJECT_KEY} map.

    The env value is a comma-separated list of `alias=KEY` pairs, e.g.
    `cariad=RAGVIICAR,radar7=RAGVII`. Aliases are matched case-insensitively;
    project keys are returned upper-cased.

    Args:
        config: Configuration dictionary

    Returns:
        Mapping of lower-cased alias -> upper-cased project key
    """
    raw = config.get('JIRA_PROJECT_ALIASES', '') or ''
    aliases = {}
    for pair in raw.split(','):
        pair = pair.strip()
        if '=' not in pair:
            continue
        alias, _, key = pair.partition('=')
        alias = alias.strip().lower()
        key = key.strip().upper()
        if alias and key:
            aliases[alias] = key
    return aliases


def resolve_project_alias(name: str, config: dict) -> str:
    """Resolve a friendly project name to its Jira project key.

    Resolution order:
    1. If `name` matches a configured alias (case-insensitive), return the
       mapped project key.
    2. Otherwise return `name` upper-cased (assumed to already be a key).

    Args:
        name: User-supplied project name or alias
        config: Configuration dictionary

    Returns:
        Resolved Jira project key
    """
    aliases = get_project_aliases(config)
    return aliases.get(name.strip().lower(), name.strip().upper())

# === INLINE_END: config ===
