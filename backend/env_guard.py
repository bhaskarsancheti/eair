"""
env_guard.py — Restrict .env file permissions at startup.

On Linux/Mac: sets chmod 600 (owner read/write only).
On Windows:   uses icacls to grant current user Full Control, remove Everyone.
Logs a WARNING if the file cannot be restricted (non-fatal).
"""
import os
import sys
import stat
import logging
import subprocess
from pathlib import Path

logger = logging.getLogger("env_guard")

def protect_file(path: str | Path, *, label: str = None) -> None:
    """
    Attempt to restrict an arbitrary file to owner-only permissions.
    Logs warning on failure — never raises, server boot continues.

    [2026-09-02 FIX] Extracted from protect_env_file() so the same Windows
    icacls / Unix chmod branch protects any sensitive at-rest file, not just
    .env — see protect_secret_key_file() below for the other caller
    (crypto.py's AES key, previously only chmod(0o600)'d, which is a no-op
    on Windows ACLs and left the key with default permissions on the VPS).
    """
    path = Path(path)
    label = label or str(path)

    if not path.exists():
        logger.debug(f"{label} not found at {path} — skipping permission check")
        return

    try:
        if sys.platform == "win32":
            _protect_windows(path)
        else:
            _protect_unix(path)
        logger.info(f"{label} permissions secured: {path}")
    except Exception as exc:
        logger.warning(
            f"Could not restrict {label} permissions at {path}: {exc}. "
            "Ensure the file is readable only by the server process user."
        )


def protect_env_file(env_path: str | Path = None) -> None:
    """
    Attempt to restrict .env to owner-only permissions.
    Logs warning on failure — never raises, server boot continues.
    """
    if env_path is None:
        # Default: .env sits one level above the backend/ directory
        env_path = Path(__file__).parent / ".env"
    protect_file(env_path, label=".env")


def protect_secret_key_file(key_path: str | Path) -> None:
    """
    Attempt to restrict crypto.py's AES key file (.secret_key, which protects
    the TOTP seed at rest) to owner-only permissions. Same treatment as
    protect_env_file() — call with crypto.KEY_FILE_PATH at startup.
    Logs warning on failure — never raises, server boot continues.
    """
    protect_file(key_path, label=".secret_key")

def _protect_unix(path: Path) -> None:
    """chmod 600 — owner read/write only."""
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    # Verify
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode != 0o600:
        raise RuntimeError(f"chmod 600 failed — actual mode: {oct(mode)}")

def _protect_windows(path: Path) -> None:
    """
    Use icacls to grant current user Full Control and remove inherited permissions.
    Equivalent to: icacls .env /inheritance:r /grant:r "%USERNAME%:F"
    """
    username = os.environ.get("USERNAME") or os.environ.get("USER", "")
    if not username:
        raise RuntimeError("Cannot determine current username for icacls")
    
    result = subprocess.run(
        ["icacls", str(path), "/inheritance:r", f"/grant:r", f"{username}:F"],
        capture_output=True, text=True, timeout=10
    )
    if result.returncode != 0:
        raise RuntimeError(f"icacls failed: {result.stderr.strip()}")

def check_env_readable_by_others(env_path: str | Path = None) -> bool:
    """
    Returns True if .env is readable by group/others (i.e., too permissive).
    Only meaningful on Unix. Always returns False on Windows.
    """
    if sys.platform == "win32":
        return False
    if env_path is None:
        env_path = Path(__file__).parent / ".env"
    env_path = Path(env_path)
    if not env_path.exists():
        return False
    mode = stat.S_IMODE(env_path.stat().st_mode)
    return bool(mode & (stat.S_IRGRP | stat.S_IROTH | stat.S_IWGRP | stat.S_IWOTH))
