"""Reach the Windows session from inside WSL.

Outlook, OneNote, the GUI inspector, the Toolbase doctor and the two
Edge-driven skills (msteams, demand-report) need things that only exist in the
Windows session: COM servers, the Windows UI and a browser that carries the
Windows SSO session. WSL cannot borrow them over the network - the DevTools
port binds to the Windows loopback, and the Windows firewall drops what the
WSL adapters send - but WSL can start Windows executables. So the rule is:
the script runs on the Windows side, WSL only forwards the call.

``require_windows_side`` does that forwarding for Python scripts,
``winps.py`` for the PowerShell scripts. Outside WSL every function here is a
no-op, so callers need no branch of their own.
"""

from __future__ import annotations

import functools
import os
import subprocess
import sys
from pathlib import Path

POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"

#: Set in the forwarded process so it never forwards again.
FORWARD_MARKER = "NAS_SKILL_WINDOWS_SIDE"

SKILLS = Path(__file__).resolve().parents[1]


def _is_skill_script(script: str | Path) -> bool:
    """Only skill entry points are forwarded - never pytest or another host."""
    try:
        Path(script).resolve().relative_to(SKILLS)
    except (OSError, ValueError):
        return False
    return Path(script).suffix == ".py"


@functools.lru_cache(maxsize=1)
def is_wsl() -> bool:
    if sys.platform != "linux":
        return False
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        return "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        return False


def powershell() -> str:
    return POWERSHELL if Path(POWERSHELL).exists() else "powershell.exe"


def run_powershell(command: str, timeout: int = 60) -> str:
    """Run one PowerShell command on the Windows side and return its stdout."""
    try:
        done = subprocess.run(
            [powershell(), "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip()


def to_windows_path(path: str | Path) -> str:
    if not is_wsl():
        return str(path)
    try:
        done = subprocess.run(
            ["wslpath", "-w", str(path)], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return str(path)
    return done.stdout.strip() or str(path)


def to_wsl_path(path: str) -> str:
    if not is_wsl():
        return path
    try:
        done = subprocess.run(
            ["wslpath", "-u", path], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return path
    return done.stdout.strip() or path


def translate_argument(argument: str) -> str:
    """Turn a WSL path argument into the Windows path the callee will see."""
    if not is_wsl() or not argument:
        return argument
    if argument.startswith(("/mnt/", "/home/", "/tmp/")) or Path(argument).exists():
        return to_windows_path(argument)
    return argument


@functools.lru_cache(maxsize=8)
def windows_env(name: str) -> str:
    """A Windows environment variable, e.g. LOCALAPPDATA."""
    if not is_wsl():
        return os.environ.get(name, "")
    return run_powershell(f"[Environment]::GetEnvironmentVariable('{name}')")


@functools.lru_cache(maxsize=1)
def windows_uv() -> str:
    """The uv launcher of the Windows installation, as a WSL path."""
    source = run_powershell("(Get-Command uv -ErrorAction SilentlyContinue).Source")
    return to_wsl_path(source) if source else ""


def require_windows_side(script: str | Path) -> None:
    """Re-run this script on the Windows side and exit with its result.

    Called at import time by the modules that drive the Windows Edge session.
    On Windows, and in the forwarded process, it returns immediately.
    """
    if not is_wsl() or os.environ.get(FORWARD_MARKER) or not _is_skill_script(script):
        return

    uv = windows_uv()
    if not uv:
        raise SystemExit(
            "ERROR: this script needs the Windows session and Windows uv was not "
            "found. Install uv on the Windows side or run the script from a "
            "Windows shell."
        )

    environment = dict(os.environ, **{FORWARD_MARKER: "1"})
    shared = environment.get("WSLENV", "")
    environment["WSLENV"] = f"{shared}:{FORWARD_MARKER}" if shared else FORWARD_MARKER
    command = [
        uv,
        "run",
        "--script",
        to_windows_path(Path(script).resolve()),
        *[translate_argument(argument) for argument in sys.argv[1:]],
    ]
    print("Forwarding to the Windows session...", file=sys.stderr)
    raise SystemExit(subprocess.call(command, env=environment))


@functools.lru_cache(maxsize=1)
def windows_python() -> str:
    """The python of the Windows installation, as a WSL path."""
    source = run_powershell("(Get-Command python -ErrorAction SilentlyContinue).Source")
    return to_wsl_path(source) if source else ""


def require_windows_python(script: str | Path) -> None:
    """Like ``require_windows_side`` for scripts without inline uv metadata.

    They run with the Windows python, which carries the packages of the NAS
    Control Center.
    """
    if not is_wsl() or os.environ.get(FORWARD_MARKER) or not _is_skill_script(script):
        return

    python = windows_python()
    if not python:
        raise SystemExit(
            "ERROR: this step needs the Windows session and no python was found "
            "on the Windows side. Run it from a Windows shell."
        )

    environment = dict(os.environ, **{FORWARD_MARKER: "1"})
    shared = environment.get("WSLENV", "")
    environment["WSLENV"] = f"{shared}:{FORWARD_MARKER}" if shared else FORWARD_MARKER
    command = [
        python,
        to_windows_path(Path(script).resolve()),
        *[translate_argument(argument) for argument in sys.argv[1:]],
    ]
    print("Forwarding to the Windows session...", file=sys.stderr)
    raise SystemExit(subprocess.call(command, env=environment))


def require_sso(script: str | Path) -> None:
    """Under WSL, log in with the Windows login - no kinit, no Kerberos packages.

    ``SSO_AUTH_MODE=gssapi`` keeps the script in WSL with its own Kerberos
    ticket (run it with ``uv run --with requests-gssapi``). On Windows and plain
    Linux this returns immediately.
    """
    if is_wsl() and os.environ.get("SSO_AUTH_MODE", "auto").lower() == "auto":
        require_windows_side(script)
