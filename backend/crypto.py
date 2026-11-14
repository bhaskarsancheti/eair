"""
crypto.py — AES-256-GCM encryption for sensitive credentials at rest.

Used to protect ZERODHA_TOTP_KEY (the permanent BASE32 TOTP seed) so that
a leaked .env file cannot be used directly to access the trading account.

Key management
──────────────
A 32-byte random key is generated once and stored in:
    ~/.kite-terminal/.secret_key      (chmod 600, never committed to git)

This file lives alongside the SQLite DB in the persistent data directory
and is separate from the project folder.  An attacker who obtains .env but
not .secret_key cannot decrypt the TOTP seed.

Encryption scheme
─────────────────
  Algorithm : AES-256-GCM (authenticated encryption — detects tampering)
  Nonce     : 12 random bytes prepended to the ciphertext (standard AESGCM nonce)
  Wire format: base64url( nonce[12] + ciphertext )
  Stored as : ZERODHA_TOTP_KEY_ENC=<base64url-string> in .env

Migration
─────────
  auto_migrate_totp_key() is called at startup.  If ZERODHA_TOTP_KEY is set
  in plaintext and ZERODHA_TOTP_KEY_ENC is empty, it encrypts and replaces
  the plaintext entry automatically — no manual action required.
"""
from __future__ import annotations

import base64
import logging
import os
from pathlib import Path

logger = logging.getLogger("crypto")

# Key file lives in the persistent data directory, not the project folder.
_KEY_DIR  = Path(os.path.expanduser("~")) / ".kite-terminal"
_KEY_FILE = _KEY_DIR / ".secret_key"

# [2026-09-02 FIX] Public alias so main.py's startup security checks can pass
# this path to env_guard.protect_secret_key_file() — same Windows icacls
# treatment protect_env_file() already gives .env. chmod(0o600) below is a
# no-op on Windows ACLs, which is exactly the gap that fix closes.
KEY_FILE_PATH = _KEY_FILE


# ── Key management ────────────────────────────────────────────────────────────

def _load_or_create_key() -> bytes:
    """
    Return the 32-byte AES key, creating it on first call.

    The key file is created with mode 0o600 (owner read/write only).
    If the key already exists it is returned unchanged — the same key
    persists across server restarts so previously-encrypted values remain
    decryptable.
    """
    _KEY_DIR.mkdir(parents=True, exist_ok=True)

    if _KEY_FILE.exists():
        raw = _KEY_FILE.read_bytes()
        if len(raw) == 32:
            return raw
        logger.warning(
            f"Key file {_KEY_FILE} has unexpected length {len(raw)} bytes — regenerating."
        )

    # Generate and persist a fresh 32-byte key.
    key = os.urandom(32)
    _KEY_FILE.write_bytes(key)
    _KEY_FILE.chmod(0o600)
    logger.info(f"Generated new AES-256 key → {_KEY_FILE}  (mode 600)")
    return key


# ── Encryption / Decryption ───────────────────────────────────────────────────

def encrypt(plaintext: str) -> str:
    """
    Encrypt a plaintext string with AES-256-GCM.

    Returns base64url( nonce[12] + ciphertext ).
    A fresh 12-byte nonce is generated per call — repeated encryptions of the
    same value produce different ciphertexts (avoids nonce reuse which would
    be catastrophic for GCM mode).
    """
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise RuntimeError("cryptography package not installed. Run: pip install cryptography") from exc

    key   = _load_or_create_key()
    nonce = os.urandom(12)
    ct    = AESGCM(key).encrypt(nonce, plaintext.encode(), associated_data=None)
    return base64.urlsafe_b64encode(nonce + ct).decode()


def decrypt(token: str) -> str:
    """
    Decrypt a base64url-encoded AES-256-GCM ciphertext produced by encrypt().

    Returns the original plaintext string.
    Raises ValueError if the ciphertext is malformed or has been tampered with.
    """
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise RuntimeError("cryptography package not installed. Run: pip install cryptography") from exc

    try:
        raw = base64.urlsafe_b64decode(token.encode())
    except Exception as exc:
        raise ValueError(f"Malformed ciphertext (base64 decode failed): {exc}") from exc

    if len(raw) < 13:
        raise ValueError("Ciphertext too short — data is corrupt or truncated.")

    nonce = raw[:12]
    ct    = raw[12:]
    key   = _load_or_create_key()

    try:
        return AESGCM(key).decrypt(nonce, ct, associated_data=None).decode()
    except Exception as exc:
        raise ValueError(
            "Decryption failed — ciphertext may be tampered with, or the key file has changed."
        ) from exc


# ── TOTP key helpers ──────────────────────────────────────────────────────────

def get_totp_key(settings) -> str:
    """
    Single authoritative source for the plaintext TOTP seed.

    Priority:
      1. ZERODHA_TOTP_KEY_ENC (encrypted) — decrypted and returned
      2. ZERODHA_TOTP_KEY     (plaintext legacy fallback)
      3. ""                   (nothing configured)

    All callers must use this function instead of reading
    settings.ZERODHA_TOTP_KEY directly.
    """
    enc = getattr(settings, "ZERODHA_TOTP_KEY_ENC", "") or ""
    if enc:
        try:
            return decrypt(enc)
        except Exception as exc:
            logger.error(
                f"Failed to decrypt ZERODHA_TOTP_KEY_ENC: {exc}. "
                "Falling back to plaintext ZERODHA_TOTP_KEY if set."
            )
    return getattr(settings, "ZERODHA_TOTP_KEY", "") or ""


def auto_migrate_totp_key(settings, save_fn) -> bool:
    """
    One-time startup migration: encrypts a plaintext ZERODHA_TOTP_KEY if
    ZERODHA_TOTP_KEY_ENC is not yet set, then clears the plaintext entry.

    Parameters
    ----------
    settings : pydantic Settings instance
    save_fn  : callable(dict) — _save_to_env from routers/auth.py

    Returns True if migration was performed, False if already encrypted or
    no key was configured.  Safe to call on every startup.
    """
    plaintext = getattr(settings, "ZERODHA_TOTP_KEY",     "") or ""
    enc       = getattr(settings, "ZERODHA_TOTP_KEY_ENC", "") or ""

    if not plaintext or enc:
        return False   # nothing to do

    try:
        encrypted = encrypt(plaintext)
        save_fn({
            "ZERODHA_TOTP_KEY_ENC": encrypted,
            "ZERODHA_TOTP_KEY":     "",
        })
        object.__setattr__(settings, "ZERODHA_TOTP_KEY_ENC", encrypted)
        object.__setattr__(settings, "ZERODHA_TOTP_KEY",     "")
        logger.info(
            "TOTP key migrated: plaintext ZERODHA_TOTP_KEY encrypted → "
            "ZERODHA_TOTP_KEY_ENC and cleared from .env."
        )
        return True
    except Exception as exc:
        logger.error(
            f"TOTP key migration failed: {exc}. "
            "Plaintext key left unchanged — fix the .secret_key file and restart."
        )
        return False


# ── Generic secret-at-rest helpers (broker creds + tokens) ────────────────────
# These plaintext env keys are encrypted on disk as <KEY>_ENC and transparently
# decrypted back into the in-memory Settings object at load time
# (see config.Settings.model_post_init).  The TOTP seed keeps its own bespoke
# accessor (get_totp_key) for backward compatibility and is NOT listed here.

SECRET_ENV_KEYS = (
    "KITE_API_SECRET",
    "KITE_ACCESS_TOKEN",
    "DHAN_APP_SECRET",
    "DHAN_ACCESS_TOKEN",
    "DHAN_PIN",
    "DHAN_TOTP_SECRET",
    "ZERODHA_PASSWORD",
    "TELEGRAM_BOT_TOKEN",
    # 2026-10-10 Firstock login
    "FIRSTOCK_API_KEY",
    "FIRSTOCK_PASSWORD_SHA256",
    "FIRSTOCK_TOTP_SECRET",
    "FIRSTOCK_SESSION_TOKEN",
)


def auto_migrate_secrets(settings, save_fn) -> int:
    """
    One-time startup migration for SECRET_ENV_KEYS.

    For each secret key that is still stored in plaintext (KEY set, KEY_ENC
    empty), encrypt it to KEY_ENC and blank the plaintext KEY in .env.
    The in-memory plaintext value is left intact so running code is unaffected.

    Returns the number of keys migrated.  Idempotent — safe on every startup.
    """
    # NOTE: save_fn is _save_to_env, which itself encrypts SECRET_ENV_KEYS and
    # blanks the plaintext on disk.  So migration only needs to hand it the
    # plaintext value for any key not yet stored encrypted; the in-memory
    # plaintext (already populated by Settings.model_post_init) is untouched.
    pending: dict = {}
    for key in SECRET_ENV_KEYS:
        plain = getattr(settings, key, "") or ""
        enc   = getattr(settings, f"{key}_ENC", "") or ""
        if plain and not enc:
            pending[key] = plain
    if not pending:
        return 0
    try:
        save_fn(pending)
        logger.info(f"Secret migration: {len(pending)} credential(s) encrypted at rest.")
    except Exception as exc:
        logger.error(f"Secret migration: failed to persist encrypted secrets: {exc}")
        return 0
    return len(pending)
