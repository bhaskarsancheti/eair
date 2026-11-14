"""
loops/zerodha_relogin.py — Unattended Zerodha token refresh (daily + watchdog).

Two loops live here, mirroring loops/dhan_relogin.py:

1. run_zerodha_relogin_loop      — clock-driven, re-mints once daily at
                                   ZERODHA_RELOGIN_TIME (default 08:45).
2. run_zerodha_auth_watchdog_loop — event-driven, heals a token that dies
                                   MID-SESSION, which the daily loop
                                   structurally cannot catch (it has already
                                   marked the day done).

Why the watchdog exists (added 2026-07-27)
──────────────────────────────────────────
Dhan had four recovery paths; Zerodha had two. A Kite token that died during
the session hit `ticker_supervisor._on_error` → `_auth_failed = True` → an
exponential 30 s→10 min backoff that retried FOREVER with the same dead token.
Nothing called perform_zerodha_auto_login, and ticker_supervisor.py contained
no Telegram call at all, so the failure was also silent: a red badge in the UI
and a log line, nothing more. With open option positions and no feed, that is
the expensive failure in this codebase.

Why this exists
───────────────
Zerodha (Kite Connect) access tokens expire every trading day, and the headless
Playwright auto-login can only re-mint one AFTER the server is accepting
connections (the OAuth flow redirects the browser to the server's own
/api/auth/callback — see docs/ARCHITECTURE.md 2026-07-24: running it inline during lifespan
startup caused net::ERR_CONNECTION_REFUSED). This background loop re-mints the
token once per day at ZERODHA_RELOGIN_TIME, well after startup, so the callback
is always reachable.

Broker isolation
────────────────
Touches ONLY Zerodha (perform_zerodha_auto_login). Never references Dhan.

Schedule & catch-up
────────────────────
Wakes every 30 s, fires once per calendar day when IST reaches
ZERODHA_RELOGIN_TIME (default 08:45). Restart catch-up: if the server (re)starts
after that time and today's refresh hasn't run, it fires on the next cycle.

Retry policy
────────────
The browser login is heavy (~5–90 s) and self-serialises via _auto_login_lock in
routers.auth, so retries are conservative: at most MAX_ATTEMPTS/day, spaced
RETRY_GAP_S apart. On give-up, a Telegram alert fires. Emits
ZERODHA_RELOGIN_ATTEMPT / ZERODHA_RELOGIN_FAILED events for visibility.

Only active when ZERODHA_AUTO_LOGIN is enabled AND the required credentials are
configured (user id, password, TOTP seed, API key & secret).
"""
import asyncio
import datetime
import logging

import app_state
import telegram_alerts
from config import settings
from database import log_event
from ticker_supervisor import supervisor
from utils import ist_now

logger = logging.getLogger("zerodha_relogin")

MAX_ATTEMPTS: int  = 2       # attempts per calendar day (browser login is heavy)
RETRY_GAP_S: float = 240.0   # gap between retries

_last_success_date: str = ""
_fail_date: str = ""
_fail_count: int = 0
_next_attempt_ts: float = 0.0
_alerted_date: str = ""


def _credentials_ready() -> bool:
    try:
        from crypto import get_totp_key as _gtk
        totp = _gtk(settings)
    except Exception:
        totp = ""
    return bool(
        settings.ZERODHA_AUTO_LOGIN
        and settings.ZERODHA_USER_ID
        and settings.ZERODHA_PASSWORD
        and totp
        and settings.KITE_API_KEY
        and settings.KITE_API_SECRET
    )


def _parse_relogin_time() -> tuple:
    raw = (getattr(settings, "ZERODHA_RELOGIN_TIME", "") or "08:45").strip()
    try:
        parts = raw.split(":")
        h, m = int(parts[0]), int(parts[1])
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError("out of range")
        return h, m
    except (ValueError, IndexError):
        logger.warning(f"[ZerodhaRelogin] invalid ZERODHA_RELOGIN_TIME={raw!r} — using 08:45.")
        return 8, 45


async def run_zerodha_relogin_loop() -> None:
    """Re-mints the Zerodha token once daily at ZERODHA_RELOGIN_TIME. Wakes every 30 s."""
    global _last_success_date, _fail_date, _fail_count, _next_attempt_ts, _alerted_date
    logger.info("Zerodha daily re-login loop started")

    while not app_state.shutdown_requested:
        try:
            if _credentials_ready():
                now   = ist_now()
                today = now.strftime("%Y-%m-%d")
                mono  = asyncio.get_event_loop().time()

                if _fail_date != today:
                    _fail_date       = today
                    _fail_count      = 0
                    _next_attempt_ts = 0.0

                done      = (today == _last_success_date)
                exhausted = (_fail_count >= MAX_ATTEMPTS)

                if not done and not exhausted and mono >= _next_attempt_ts:
                    h, m = _parse_relogin_time()
                    fire_dt = now.replace(hour=h, minute=m, second=0, microsecond=0)
                    if now >= fire_dt:
                        attempt = _fail_count + 1
                        log_event(None, "ZERODHA_RELOGIN_ATTEMPT",
                                  {"attempt": attempt, "max": MAX_ATTEMPTS,
                                   "ist": now.strftime("%H:%M:%S")})
                        logger.info(
                            f"[ZerodhaRelogin] Daily token refresh — attempt "
                            f"{attempt}/{MAX_ATTEMPTS} at {now.strftime('%H:%M')} IST."
                        )
                        try:
                            from routers.auth import perform_zerodha_auto_login
                            await perform_zerodha_auto_login(timeout=90.0)
                            _last_success_date = today
                            logger.info("[ZerodhaRelogin] Daily token refresh succeeded.")
                        except Exception as exc:
                            _fail_count += 1
                            log_event(None, "ZERODHA_RELOGIN_FAILED",
                                      {"attempt": attempt, "error": str(exc)[:300]})
                            _next_attempt_ts = mono + RETRY_GAP_S
                            logger.warning(
                                f"[ZerodhaRelogin] Daily refresh failed (attempt "
                                f"{attempt}/{MAX_ATTEMPTS}): {exc} — next try in {RETRY_GAP_S:.0f}s."
                            )
                            if _fail_count >= MAX_ATTEMPTS and _alerted_date != today:
                                _alerted_date = today
                                try:
                                    await telegram_alerts.send(
                                        "\U0001F534 <b>[Z] ZERODHA LOGIN FAILED</b>\n"
                                        f"Daily auto-login failed after {MAX_ATTEMPTS} attempts.\n"
                                        f"<i>last error: {str(exc)[:180]}</i>\n"
                                        "Zerodha holdings/feed unavailable until you click "
                                        "<b>Login Now</b>."
                                    )
                                except Exception:
                                    pass
        except Exception as exc:
            logger.warning(f"[ZerodhaRelogin] Loop error (non-fatal): {exc}")

        await asyncio.sleep(30)

    logger.info("Zerodha daily re-login loop stopped")


# ── 2. Mid-session auth watchdog ──────────────────────────────────────────────
#
# Trigger discipline — the whole point of this loop's design.
#
# This watchdog does NOT poll a REST probe on a timer. It consumes CONFIRMED
# evidence: a 403 returned by Zerodha's own WebSocket handshake, which is the
# broker explicitly rejecting the token. That is categorically stronger than
# "a probe did not answer", and it is why this loop cannot reproduce the
# 2026-07-27 Dhan flap, where an inconclusive probe was read as proof of death
# and authorised a re-mint that invalidated a working token every 5-9 minutes.
#
# There is no UNKNOWN state to mishandle here, because we never ask a question
# that can return one — we only react to an answer Zerodha volunteered.
WATCHDOG_PERIOD_S: float        = 60.0    # sampling cadence
WATCHDOG_CONFIRM_403: int       = 2       # consecutive 403 cycles before acting
WATCHDOG_DEAD_FOR_S: float      = 120.0   # …and the outage must have lasted this long
WATCHDOG_HEAL_DEBOUNCE_S: float = 900.0   # min gap between watchdog-driven heals
WATCHDOG_MAX_HEALS_PER_DAY: int = 2       # hard daily cap (browser login is heavy)
WATCHDOG_GRACE_MIN: int         = 10      # start this long after ZERODHA_RELOGIN_TIME
WATCHDOG_REALERT_S: float       = 1800.0  # keep nagging while the session stays dead

WINDOW_END = datetime.time(15, 30)

_wd_heal_date: str    = ""      # calendar day _wd_heal_count belongs to
_wd_heal_count: int   = 0
_wd_last_alert_ts: float = 0.0
_wd_alerting: bool    = False   # True while an outage alert is outstanding


def _watchdog_window(now: datetime.datetime) -> bool:
    """
    True when a Kite 403 is worth acting on.

    Starts AFTER the daily refresh has had its chance (ZERODHA_RELOGIN_TIME +
    WATCHDOG_GRACE_MIN), deliberately unlike the Dhan watchdog's 07:30 start.
    The Kite token rolls over around 07:00 every morning and the 08:45 loop owns
    that; a window opening earlier would alert on the routine overnight rollover
    every single day, and an alert that cries wolf daily is an alert you learn
    to ignore — which would defeat the entire purpose of adding it.
    """
    if now.weekday() >= 5:
        return False
    h, m = _parse_relogin_time()
    start_dt = now.replace(hour=h, minute=m, second=0, microsecond=0) \
               + datetime.timedelta(minutes=WATCHDOG_GRACE_MIN)
    return start_dt.time() <= now.time() <= WINDOW_END


async def run_zerodha_auth_watchdog_loop() -> None:
    """
    Self-heals a Kite access token that dies mid-session, and — critically —
    makes the failure audible even when it cannot be healed.

    Alerting is gated ONLY on the outage, never on ZERODHA_AUTO_LOGIN or on
    credentials being present. That asymmetry is deliberate: the case where
    automation is switched off is precisely the case where a human has to be
    told, and gating the alert behind the same flag as the heal is how the
    2026-07-23 Dhan incident stayed invisible for a full session.
    """
    global _wd_heal_date, _wd_heal_count, _wd_last_alert_ts, _wd_alerting
    logger.info("Zerodha auth watchdog loop started")

    while not app_state.shutdown_requested:
        try:
            now   = ist_now()
            today = now.strftime("%Y-%m-%d")

            if _wd_heal_date != today:          # new day → reset the heal budget
                _wd_heal_date  = today
                _wd_heal_count = 0

            status  = supervisor.auth_status()
            n403    = status.get("consecutive_403", 0)
            dead_s  = status.get("dead_for_s", 0.0)
            confirmed = (n403 >= WATCHDOG_CONFIRM_403 and dead_s >= WATCHDOG_DEAD_FOR_S)

            if not confirmed:
                # Recovered (or never broken). Announce recovery once, if we had
                # previously reported this outage.
                if _wd_alerting and app_state.ticker_connected:
                    _wd_alerting = False
                    _wd_last_alert_ts = 0.0
                    log_event(None, "ZERODHA_AUTH_RECOVERED", {"ist": now.strftime("%H:%M:%S")})
                    try:
                        await telegram_alerts.alert_zerodha_login_recovered(
                            "feed reconnected with a valid token"
                        )
                    except Exception:
                        pass
                await asyncio.sleep(WATCHDOG_PERIOD_S)
                continue

            if not _watchdog_window(now):
                # Outside the window a 403 is expected (overnight rollover) and
                # the daily loop owns it. Stay quiet.
                await asyncio.sleep(WATCHDOG_PERIOD_S)
                continue

            # ── Confirmed mid-session auth outage ─────────────────────────────
            mono = asyncio.get_event_loop().time()
            first_report = not _wd_alerting
            if first_report:
                _wd_alerting = True
                log_event(None, "ZERODHA_AUTH_LOST", {
                    "consecutive_403": n403,
                    "dead_for_s": round(dead_s),
                    "ist": now.strftime("%H:%M:%S"),
                })
                logger.error(
                    f"[ZerodhaWatchdog] Kite token rejected mid-session "
                    f"({n403} consecutive 403s, dead {dead_s:.0f}s)."
                )

            healed = False
            if _credentials_ready():
                if _wd_heal_count >= WATCHDOG_MAX_HEALS_PER_DAY:
                    if first_report:
                        logger.warning(
                            "[ZerodhaWatchdog] Daily heal cap reached — manual "
                            "'Login Now' required."
                        )
                elif supervisor.claim_relogin_slot(WATCHDOG_HEAL_DEBOUNCE_S):
                    _wd_heal_count += 1
                    log_event(None, "ZERODHA_WATCHDOG_HEAL", {
                        "heal": _wd_heal_count,
                        "max": WATCHDOG_MAX_HEALS_PER_DAY,
                        "dead_for_s": round(dead_s),
                    })
                    logger.warning(
                        f"[ZerodhaWatchdog] Attempting unattended re-login "
                        f"({_wd_heal_count}/{WATCHDOG_MAX_HEALS_PER_DAY})."
                    )
                    try:
                        from routers.auth import perform_zerodha_auto_login
                        await perform_zerodha_auto_login(timeout=90.0)
                        healed = True
                        _wd_alerting = False
                        _wd_last_alert_ts = 0.0
                        logger.info("[ZerodhaWatchdog] Mid-session re-login succeeded.")
                        log_event(None, "ZERODHA_AUTH_RECOVERED",
                                  {"via": "watchdog", "heal": _wd_heal_count})
                        try:
                            await telegram_alerts.alert_zerodha_login_recovered(
                                f"watchdog re-login succeeded "
                                f"(attempt {_wd_heal_count}/{WATCHDOG_MAX_HEALS_PER_DAY})"
                            )
                        except Exception:
                            pass
                    except Exception as exc:
                        log_event(None, "ZERODHA_WATCHDOG_HEAL_FAILED",
                                  {"heal": _wd_heal_count, "error": str(exc)[:300]})
                        logger.error(f"[ZerodhaWatchdog] Re-login failed: {exc}")

            # ── Alert (and keep nagging) while the session is still dead ──────
            if not healed and (first_report or mono - _wd_last_alert_ts >= WATCHDOG_REALERT_S):
                _wd_last_alert_ts = mono
                if not _credentials_ready():
                    reason = ("Kite token rejected mid-session and unattended "
                              "recovery is unavailable.")
                    ctx = ("ZERODHA_AUTO_LOGIN is off or credentials are incomplete "
                           "— no automatic re-login is possible.")
                elif _wd_heal_count >= WATCHDOG_MAX_HEALS_PER_DAY:
                    reason = ("Kite token rejected mid-session; automatic re-login "
                              f"exhausted ({WATCHDOG_MAX_HEALS_PER_DAY} attempts today).")
                    ctx = f"dead for {dead_s / 60:.0f} min"
                else:
                    reason = "Kite token rejected mid-session; re-login in progress."
                    ctx = f"dead for {dead_s / 60:.0f} min, {n403} consecutive 403s"
                try:
                    await telegram_alerts.alert_zerodha_login_failed(reason, context=ctx)
                except Exception:
                    pass

        except Exception as exc:
            logger.warning(f"[ZerodhaWatchdog] Loop error (non-fatal): {exc}")

        await asyncio.sleep(WATCHDOG_PERIOD_S)

    logger.info("Zerodha auth watchdog loop stopped")
