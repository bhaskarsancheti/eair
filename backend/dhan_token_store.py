"""
Shared Dhan access-token store, for several processes using one Dhan account.

WHY THIS EXISTS
---------------
Dhan issues ONE access token per client ID ("at any given point of time, only
one token will be generated"; Renew Token "expires your current token"). Every
generateAccessToken call (account-level PIN+TOTP) therefore invalidates the
token any other process is holding. Two apps that mint independently destroy
each other's token in a loop (observed: token lifetimes of 2-7 minutes, with a
survive/die threshold matching Dhan's ~120 s token-generation cooldown).

THE FIX
-------
Neither process owns the token. Both may mint, but a mint is a CLAIM: take the
lock, RE-READ the store, and only mint if nobody beat you to it. The re-read is
the whole fix (a double-checked lock); without it the processes fight.

A token minted by either process is valid in both: Dhan's API calls carry only
`access-token` and `dhanClientId`, never an app identity.

FAIL-OPEN, ALWAYS
-----------------
Every function swallows its own errors and degrades to "caller mints its own
token", i.e. behaviour without this module. A missing, corrupt or locked store
must never make a process worse off: on a live-money system a shared file must
not become a new single point of failure.

Broker isolation: this module is Dhan-only and imports nothing Zerodha.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from typing import Optional

logger = logging.getLogger(__name__)

# ── Location ──────────────────────────────────────────────────────────────────
# Deliberately OUTSIDE every app's install dir, so a redeploy cannot clobber it
# and no app "owns" it. Overridable via DHAN_TOKEN_STORE_PATH (tests, Linux).
def _default_store_path() -> str:
    env = os.environ.get("DHAN_TOKEN_STORE_PATH")
    if env:
        return env
    if os.name == "nt":
        base = os.environ.get("ProgramData", r"C:\ProgramData")
        return os.path.join(base, "dhan-token", "token.json")
    return os.path.join(tempfile.gettempdir(), "dhan-token", "token.json")


STORE_PATH: str = _default_store_path()
LOCK_PATH:  str = STORE_PATH + ".lock"

STORE_VERSION = 1

# A lock older than this is assumed to belong to a process that died holding it.
# Generous relative to a mint (~0.5 s) but short enough that a crash cannot wedge
# every process for a whole session.
LOCK_STALE_S:   float = 30.0
LOCK_TIMEOUT_S: float = 75.0   # > worst-case mint; callers wait in a thread
LOCK_POLL_S:    float = 0.05

# Dhan refuses a second generateAccessToken inside roughly this window (Dhan's
# documented figure; observed refusals at ~60-70 s, successes after ~215 s).
MINT_COOLDOWN_S: float = 120.0


def fingerprint(token: str) -> str:
    """sha256[:8] of a token. Safe for logs — never the token itself."""
    return hashlib.sha256((token or "").encode()).hexdigest()[:8] if token else ""


def _ensure_dir() -> bool:
    try:
        os.makedirs(os.path.dirname(STORE_PATH), exist_ok=True)
        return True
    except Exception as exc:
        logger.warning(f"Dhan token store: cannot create directory ({exc}).")
        return False


def read() -> Optional[dict]:
    """The current shared record, or None if absent/unreadable/malformed.

    None always means 'no usable shared token', never an error to handle. A
    corrupt store looks like an empty one on purpose: both make the caller mint.
    """
    try:
        with open(STORE_PATH, "r", encoding="utf-8") as fh:
            rec = json.load(fh)
        if not isinstance(rec, dict) or not rec.get("access_token"):
            return None
        return rec
    except FileNotFoundError:
        return None
    except Exception as exc:
        logger.warning(f"Dhan token store: unreadable ({exc}) — treating as empty.")
        return None


def publish(access_token: str, client_id: str, expiry: str = "",
            minted_by: str = "") -> bool:
    """Write a freshly minted token for the other process to adopt.

    Atomic: temp file in the same directory + os.replace(), so a reader can
    never observe a half-written record (os.replace is atomic on Windows too).
    """
    if not access_token:
        return False
    if not _ensure_dir():
        return False
    rec = {
        "version":       STORE_VERSION,
        "client_id":     str(client_id or ""),
        "access_token":  access_token,
        "fingerprint":   fingerprint(access_token),
        "minted_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "expiry":        str(expiry or ""),
        "minted_by":     minted_by or "unknown",
    }
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(STORE_PATH), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(rec, fh, indent=2)
        os.replace(tmp, STORE_PATH)
        tmp = None
        logger.info(
            f"Dhan token store: published {rec['fingerprint']} "
            f"(by {rec['minted_by']}, expires {rec['expiry'] or 'unknown'})."
        )
        return True
    except Exception as exc:
        logger.warning(f"Dhan token store: publish failed ({exc}) — continuing.")
        return False
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except Exception:
                pass


def age_s(rec: Optional[dict] = None) -> float:
    """Seconds since the stored token was minted. inf when unknown.

    Uses the wall clock deliberately: the two processes do not share a monotonic
    clock, and this value's only job is to compare against Dhan's cooldown.
    """
    rec = rec if rec is not None else read()
    if not rec:
        return float("inf")
    try:
        # calendar.timegm, NOT time.mktime: the stamp is UTC and mktime would
        # read it as local time (5h30m off in IST), breaking every cooldown check
        # in the dangerous direction.
        import calendar
        minted = calendar.timegm(
            time.strptime(rec.get("minted_at_utc", ""), "%Y-%m-%dT%H:%M:%SZ")
        )
        return max(0.0, time.time() - minted)
    except Exception:
        return float("inf")


def newer_than(fp: str) -> Optional[dict]:
    """The shared record iff it holds a DIFFERENT token from `fp`.

    'Different' rather than 'newer by timestamp': processes may disagree on the
    wall clock, and a timestamp comparison lost to clock skew would silently
    disable adoption. A different fingerprint is unambiguous.
    """
    rec = read()
    if not rec:
        return None
    if fp and rec.get("fingerprint") == fp:
        return None
    return rec


def cooldown_active(rec: Optional[dict] = None) -> bool:
    """True when Dhan would refuse a mint because one just happened."""
    return age_s(rec) < MINT_COOLDOWN_S


def cooldown_remaining_s(rec: Optional[dict] = None) -> float:
    return max(0.0, MINT_COOLDOWN_S - age_s(rec))


# ── Cross-process lock ────────────────────────────────────────────────────────
# A mint under the lock can take >60 s (TOTP-edge wait + HTTP timeout + retry
# sleep + second attempt), so a peer must neither give up early nor break the
# lock as stale mid-mint, or the processes mint over each other again:
#   * the lock file carries "pid nonce ts"; release() only deletes OUR lock;
#   * while held, a daemon thread touches the lock's mtime every
#     LOCK_HEARTBEAT_S, so a peer's 30 s stale-breaker never fires mid-mint
#     (compatible with an older peer that only looks at mtime);
#   * heartbeating stops after LOCK_MAX_HOLD_S, so a wedged holder still
#     frees the lock through the ordinary stale rule;
#   * acquire() waits LOCK_TIMEOUT_S (above the worst-case mint) before failing
#     open. It is blocking: callers on an asyncio loop MUST use
#     asyncio.to_thread().
LOCK_HEARTBEAT_S: float = 5.0
LOCK_MAX_HOLD_S:  float = 180.0

_lock_state = {"nonce": None, "stop": None, "thread": None}
_lock_guard = threading.Lock()


def _lock_owner_nonce() -> Optional[str]:
    """Nonce in the current lock file, or None (absent / unreadable / a peer
    still on the old 'pid ts' format, which is never ours)."""
    try:
        with open(LOCK_PATH, "r", encoding="utf-8") as fh:
            parts = fh.read().split()
        return parts[1] if len(parts) >= 3 else None
    except Exception:
        return None


def _heartbeat(nonce: str, stop: "threading.Event") -> None:
    started = time.monotonic()
    while not stop.wait(LOCK_HEARTBEAT_S):
        if time.monotonic() - started > LOCK_MAX_HOLD_S:
            logger.warning(
                "Dhan token store: lock held longer than "
                f"{LOCK_MAX_HOLD_S:.0f}s — heartbeat stopped so the stale rule can free it."
            )
            return
        try:
            if _lock_owner_nonce() != nonce:
                return            # not ours any more — never refresh someone else's
            os.utime(LOCK_PATH, None)
        except Exception:
            return


def acquire(timeout_s: float = None) -> bool:
    """Take the cross-process mutex. True if held, False if not (fail-open).

    Blocking: polls the filesystem in the calling thread. On an asyncio event
    loop call it via asyncio.to_thread(), never directly. Pair with release()
    in a finally block.
    """
    timeout_s = LOCK_TIMEOUT_S if timeout_s is None else timeout_s
    deadline = time.monotonic() + max(0.0, timeout_s)
    if not _ensure_dir():
        return False
    import secrets as _secrets
    while True:
        try:
            fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            nonce = _secrets.token_hex(8)
            with os.fdopen(fd, "w") as fh:
                fh.write(f"{os.getpid()} {nonce} {time.time():.0f}")
            stop = threading.Event()
            t = threading.Thread(target=_heartbeat, args=(nonce, stop),
                                 name="dhan-token-lock-heartbeat", daemon=True)
            with _lock_guard:
                _lock_state.update(nonce=nonce, stop=stop, thread=t)
            t.start()
            return True
        except FileExistsError:
            # Break a lock left behind by a process that died holding it. A
            # live holder (either side, once upgraded) heartbeats, so its
            # mtime never gets this old.
            try:
                if time.time() - os.path.getmtime(LOCK_PATH) > LOCK_STALE_S:
                    logger.warning(
                        "Dhan token store: breaking a stale lock "
                        f"(older than {LOCK_STALE_S:.0f}s)."
                    )
                    os.unlink(LOCK_PATH)
                    continue
            except Exception:
                pass
            if time.monotonic() >= deadline:
                logger.warning(
                    "Dhan token store: could not acquire the lock within "
                    f"{timeout_s:.0f}s — proceeding WITHOUT it (fail-open)."
                )
                return False
            time.sleep(LOCK_POLL_S)
        except Exception as exc:
            logger.warning(f"Dhan token store: locking failed ({exc}) — proceeding.")
            return False


def release() -> None:
    """Release a lock taken by a True-returning acquire(). Stops the heartbeat
    and deletes the lock file ONLY if it still carries our nonce — safe to
    call even if the lock was broken or taken over by the other process."""
    with _lock_guard:
        nonce, stop = _lock_state.get("nonce"), _lock_state.get("stop")
        _lock_state.update(nonce=None, stop=None, thread=None)
    if stop is not None:
        stop.set()
    if not nonce:
        return
    try:
        if _lock_owner_nonce() == nonce:
            os.unlink(LOCK_PATH)
        else:
            logger.warning("Dhan token store: lock no longer ours at release — left untouched.")
    except Exception:
        pass


@contextmanager
def lock(timeout_s: float = None):
    """Synchronous context-manager wrapper around acquire()/release(). Yields
    True if held, False if not (fail-open). Blocking — never use it directly on
    an asyncio event loop; use asyncio.to_thread(acquire) + release()."""
    held = acquire(timeout_s)
    try:
        yield held
    finally:
        if held:
            release()


def clear() -> bool:
    """Remove the shared record. Only for an explicit operator action."""
    try:
        os.unlink(STORE_PATH)
        return True
    except FileNotFoundError:
        return True
    except Exception as exc:
        logger.warning(f"Dhan token store: clear failed ({exc}).")
        return False
