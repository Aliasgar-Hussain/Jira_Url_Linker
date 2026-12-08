"""Interactive credential refresh for the Jira skill.

Why this module exists
----------------------
Jira Server/DC authenticates with a personal access token, and an AD password
change can invalidate it. Until now the only way to renew it was
``jira-setup.py``, an interactive terminal wizard - and a terminal started by
an AI agent swallows the user's keystrokes, so the wizard cannot be answered at
all. Typing a secret into such a terminal is also unsafe: it may be echoed into
the agent's transcript.

So the refresh happens in a *native GUI window* instead. The window owns the
keyboard focus, the secret never passes through stdout, a command line, an
environment variable or a chat transcript, and the dialog writes the new value
straight into ``~/.env.jira`` itself.

The dialog is opened automatically by ``lib.client`` when the server answers
HTTP 401, and manually by ``core/jira-password.py``.

Set ``JIRA_NO_GUI=1`` to switch the automatic popup off (CI, headless sessions).

This mirrors the codebeamer skill's ``lib/credentials.py``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

from .config import (
    DEFAULT_ENV_FILE,
    DPAPI_SUFFIX,
    dpapi_protect,
    format_value,
    load_env,
    parse_value,
)

#: Set to "1"/"true" to suppress the popup, e.g. on a build agent.
NO_GUI_VAR = "JIRA_NO_GUI"

#: Key holding the secret for Jira Server/DC.
TOKEN_KEY = "JIRA_PERSONAL_TOKEN"

_PS_DIALOG = Path(__file__).resolve().parent.parent / "core" / "jira-password.ps1"

#: Guards against a popup storm: several 401s in one process must not open
#: several dialogs on top of each other.
_prompt_in_progress = False


def gui_disabled() -> bool:
    """True when the automatic token dialog must not be opened."""
    return os.environ.get(NO_GUI_VAR, "").strip().lower() in {"1", "true", "yes"}


def _powershell() -> Optional[str]:
    """Path of a PowerShell that can host Windows Forms, or None."""
    if os.name != "nt":
        return None
    return shutil.which("powershell") or shutil.which("pwsh")


def restrict_to_owner(path: Path) -> None:
    """Let only the current account read the credential file.

    Without this the file merely inherits the permissions of the user profile,
    which on a domain machine can include administrators and backup agents.
    POSIX gets ``chmod 600``; Windows gets an ACL with inheritance switched off
    and a single entry for the current user.  Failure is not fatal - a readable
    credential file still beats a skill that cannot log in.
    """
    try:
        if os.name == "posix":
            path.chmod(0o600)
            return
        if os.name != "nt":
            return
        account = os.environ.get("USERNAME", "")
        domain = os.environ.get("USERDOMAIN", "")
        if not account:
            return
        principal = f"{domain}\\{account}" if domain else account
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{principal}:F"],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _prompt_windows(env_file: Path, username: str, url: str, reason: str) -> bool:
    """Show the WinForms dialog; it writes *env_file* itself."""
    shell = _powershell()
    if not shell or not _PS_DIALOG.is_file():
        return False

    command = [
        shell,
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-STA",
        "-File", str(_PS_DIALOG),
        "-EnvFile", str(env_file),
    ]
    if url:
        command += ["-Url", url]
    if username:
        command += ["-Username", username]
    if reason:
        command += ["-Reason", reason]

    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def _prompt_tkinter(env_file: Path, username: str, url: str, reason: str) -> bool:
    """GUI fallback for non-Windows hosts (and for a PowerShell-less Windows)."""
    try:
        import tkinter as tk
        from tkinter import simpledialog
    except Exception:
        return False

    try:
        root = tk.Tk()
        root.withdraw()
        title = "Jira personal access token"
        message = "\n".join(filter(None, [reason, f"Server: {url}", f"User: {username}",
                                          "", "Personal access token:"]))
        token = simpledialog.askstring(title, message, show="*", parent=root)
        root.destroy()
    except Exception:
        return False

    if not token:
        return False
    write_token(token, env_file=env_file, username=username, url=url)
    return True


def write_token(
    token: str,
    env_file: Optional[Path] = None,
    username: str = "",
    url: str = "",
) -> Path:
    """Store *token* in the credential file, keeping every other key.

    On Windows the secret is encrypted with DPAPI and stored as
    ``JIRA_PERSONAL_TOKEN_DPAPI``; elsewhere it stays in clear text, protected
    only by the file mode.  Every value is quoted, so a token containing quotes,
    backslashes or trailing blanks survives the round trip.

    Only used by the fallback paths - the Windows dialog writes the file on its
    own so that the secret never reaches this process.
    """
    path = Path(env_file) if env_file else DEFAULT_ENV_FILE
    values: dict[str, str] = {}
    order: list[str] = []

    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, _, value = stripped.partition("=")
            key = key.strip()
            if key not in values:
                order.append(key)
            values[key] = parse_value(value)

    def put(key: str, value: str) -> None:
        if key not in values:
            order.append(key)
        values[key] = value

    def drop(key: str) -> None:
        values.pop(key, None)
        if key in order:
            order.remove(key)

    protected = dpapi_protect(token) if token else None
    if protected is not None:
        put(TOKEN_KEY + DPAPI_SUFFIX, protected)
        drop(TOKEN_KEY)
    else:
        put(TOKEN_KEY, token)
        drop(TOKEN_KEY + DPAPI_SUFFIX)
    if url:
        put("JIRA_URL", url)
    if username:
        put("JIRA_USER_ID", username)

    lines = [
        "# Jira credentials - managed by the jira skill",
        "# DO NOT commit this file to version control.",
    ]
    lines += [f"{key}={format_value(values[key])}" for key in order]

    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    restrict_to_owner(path)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    restrict_to_owner(path)
    return path


def prompt_for_token(
    env_file: Optional[str] = None,
    reason: str = "",
    allow_terminal: bool = False,
) -> bool:
    """Ask the user for a new personal access token and store it.

    Tries the native dialog first, then tkinter, and only falls back to the
    terminal when *allow_terminal* is set AND stdin is a real TTY - a terminal
    an agent owns is never a real TTY from the user's point of view.

    Returns:
        True when a new token was saved.
    """
    global _prompt_in_progress
    if _prompt_in_progress or gui_disabled():
        return False

    path = Path(env_file) if env_file else DEFAULT_ENV_FILE
    config = load_env(env_file)
    url = config.get("JIRA_URL", "")
    username = config.get("JIRA_USER_ID", "")

    _prompt_in_progress = True
    try:
        print(f"[INFO] Opening the Jira token dialog ({path})...", file=sys.stderr)
        if _prompt_windows(path, username, url, reason):
            print("[OK] New token stored; retrying the request.", file=sys.stderr)
            return True
        if _prompt_tkinter(path, username, url, reason):
            print("[OK] New token stored; retrying the request.", file=sys.stderr)
            return True

        if allow_terminal and sys.stdin is not None and sys.stdin.isatty():
            import getpass

            token = getpass.getpass("Jira personal access token: ")
            if token:
                write_token(token, env_file=path, username=username, url=url)
                return True
        return False
    finally:
        _prompt_in_progress = False


def open_env_file(env_file: Optional[str] = None) -> Path:
    """Open the credential file in the platform's default editor.

    The escape hatch for a host without any GUI toolkit: the user edits
    ``JIRA_PERSONAL_TOKEN=`` by hand.
    """
    path = Path(env_file) if env_file else DEFAULT_ENV_FILE
    if not path.exists():
        write_token("", env_file=path)
    try:
        if os.name == "nt":
            os.startfile(str(path))  # noqa: S606 - opening a local text file
        elif sys.platform == "darwin":
            subprocess.run(["open", str(path)], check=False)
        else:
            subprocess.run(["xdg-open", str(path)], check=False)
    except OSError:
        pass
    return path
