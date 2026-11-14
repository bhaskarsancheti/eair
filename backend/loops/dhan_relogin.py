"""
loops/dhan_relogin.py — Daily unattended Dhan token refresh + market-hours auth
watchdog.

Dhan direct-login (PIN+TOTP) access tokens carry a 24 h TTL from mint. Minting
only at process boot leaves a long-running server on an expiring token
(green badge, blank holdings, WebSocket cycling). Two Dhan-only safety nets:

1. run_dhan_relogin_loop — re-mints once per day at DHAN_RELOGIN_TIME, before
   the 09:15 open, anchoring the 24 h clock to a safe pre-market time.

2. run_dhan_auth_watchdog_loop — detects a token (or feed) that dies during the
   session and self-heals with a re-login.

Both loops write event-log rows (DHAN_RELOGIN_ATTEMPT / DHAN_RELOGIN_FAILED /
DHAN_TOKEN_LOST) and alert on Telegram on give-up, so a failed login is never
silent (a logger-only failure is indistinguishable from "never ran").

Retry policy is gentle — Dhan throttles repeated TOTP attempts and can answer
with a spurious "Invalid TOTP" when hammered: at most MAX_ATTEMPTS per day,
RETRY_GAP_S apart, and a longer gap after "Invalid TOTP".

Active only when DHAN_AUTO_LOGIN is on AND client-id / PIN / TOTP seed are set.
"""
import asyncio
import datetime
import logging

import app_state
import dhan_client
import telegram_alerts
from config import settings
from database import log_event
from utils import ist_now

logger = logging.getLogger("dhan_relogin")

_IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

# ── Daily refresh policy ──────────────────────────────────────────────────────
MAX_ATTEMPTS: int          = 3       # attempts per calendar day
RETRY_GAP_S: float         = 180.0   # gap between normal retries
INVALID_TOTP_GAP_S: float  = 300.0   # longer gap after an "Invalid TOTP" (anti-throttle)
# A token minted (by us or a sibling app sharing the token store) more recently
# than this counts as today's refresh, so the daily slot skips. Above Dhan's
# 120 s mint cooldown (dhan_token_store.MINT_COOLDOWN_S) so it can't cause a
# cooldown collision, far below the 24 h TTL so yesterday's mint never counts.
RECENT_MINT_WINDOW_S: float = 900.0

# ── Watchdog policy ───────────────────────────────────────────────────────────
WATCHDOG_PERIOD_S: float        = 90.0    # probe cadence during market hours
WATCHDOG_CONFIRM_FAILS: int     = 2       # consecutive probe failures before acting
WATCHDOG_HEAL_DEBOUNCE_S: float = 900.0   # min gap between watchdog-driven heals.
                                          # Each mint invalidates the previous
                                          # token, so healing fast is healing
                                          # destructively (300 s allowed a flap of
                                          # up to 12 re-mints/hour).
WATCHDOG_MAX_HEALS_PER_DAY: int = 2       # hard daily cap, mirroring the feed
                                          # supervisor's escalation cap
FEED_STALE_S: float             = 300.0   # no Dhan tick for this long ⇒ feed dead


# ── Shared helpers ────────────────────────────────────────────────────────────

def _credentials_ready() -> bool:
    return bool(
        settings.DHAN_AUTO_LOGIN
        and settings.DHAN_CLIENT_ID
        and settings.DHAN_PIN
        and settings.DHAN_TOTP_SECRET
    )


def _parse_relogin_time() -> tuple:
    """Parse DHAN_RELOGIN_TIME ('HH:MM', 24h) → (hour, minute); default 08:50."""
    raw = (getattr(settings, "DHAN_RELOGIN_TIME", "") or "08:50").strip()
    try:
        parts = raw.split(":")
        h, m = int(parts[0]), int(parts[1])
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError("out of range")
        return h, m
    except (ValueError, IndexError):
        logger.warning(f"[DhanRelogin] invalid DHAN_RELOGIN_TIME={raw!r} — using 08:50.")
        return 8, 50


def _is_market_hours(now: datetime.datetime) -> bool:
    """True during NSE/BSE regular session (Mon–Fri 09:15–15:30 IST)."""
    if now.weekday() >= 5:
        return False
    return datetime.time(9, 15) <= now.time() <= datetime.time(15, 30)


# ── Token-recovery window ─────────────────────────────────────────────────────
# Deliberately WIDER than market hours. Dhan tokens have been observed dying in
# the early morning (Zerodha's rolls over ~07:00 too); gating recovery at 09:15
# left a long dead window every morning. Starting at 07:30 covers that, while
# the overnight/weekend guard stays: Dhan's WebSocket is genuinely closed then,
# cycling is EXPECTED, and hitting the auth API would burn TOTP attempts.
RECOVERY_WINDOW_START = datetime.time(7, 30)
RECOVERY_WINDOW_END   = datetime.time(15, 30)


def _in_recovery_window(now: datetime.datetime) -> bool:
    """True when unattended Dhan token recovery is allowed to act."""
    if now.weekday() >= 5:
        return False
    return RECOVERY_WINDOW_START <= now.time() <= RECOVERY_WINDOW_END


# ── 1. Daily scheduled re-login ───────────────────────────────────────────────

_last_success_date: str = ""
_fail_date: str = ""
_fail_count: int = 0
_next_attempt_ts: float = 0.0   # monotonic; earliest time the next attempt may run
_alerted_date: str = ""         # calendar day we already sent a give-up alert for


async def run_dhan_relogin_loop() -> None:
    """Re-mints the Dhan token once daily at DHAN_RELOGIN_TIME. Wakes every 30 s."""
    global _last_success_date, _fail_date, _fail_count, _next_attempt_ts, _alerted_date
    logger.info("Dhan daily re-login loop started")

    while not app_state.shutdown_requested:
        try:
            if _credentials_ready():
                now   = ist_now()
                today = now.strftime("%Y-%m-%d")
                mono  = asyncio.get_event_loop().time()

                if _fail_date != today:      # new day → reset per-day counters
                    _fail_date       = today
                    _fail_count      = 0
                    _next_attempt_ts = 0.0

                done      = (today == _last_success_date)
                exhausted = (_fail_count >= MAX_ATTEMPTS)

                if not done and not exhausted and mono >= _next_attempt_ts:
                    h, m = _parse_relogin_time()
                    fire_dt = now.replace(hour=h, minute=m, second=0, microsecond=0)
                    if now >= fire_dt:
                        # Judge freshness by WHEN the live token was minted (via
                        # the shared store, so a sibling app's mint counts), NOT
                        # by whether it still verifies. Dhan tokens have a flat
                        # 24 h TTL from mint (per Dhan's expiryTime field), so a
                        # token minted by a mid-morning heal still verifies here
                        # ~22 h later; skipping on "still valid" would never move
                        # the mint anchor and the token would keep expiring
                        # mid-session. Skip only if someone just refreshed
                        # (RECENT_MINT_WINDOW_S); otherwise force today's mint at
                        # this pre-market slot to re-anchor the 24 h clock.
                        _shared_age_s = float("inf")
                        try:
                            import dhan_token_store as _store
                            _shared_age_s = await asyncio.to_thread(_store.age_s)
                        except Exception:
                            pass
                        if _shared_age_s < RECENT_MINT_WINDOW_S:
                            # Adopt it here too (no-op if we already hold it).
                            try:
                                await asyncio.to_thread(dhan_client.adopt_from_store)
                            except Exception:
                                pass
                            _last_success_date = today
                            logger.info(
                                "[DhanRelogin] Dhan token was minted "
                                f"{_shared_age_s:.0f}s ago (us or a sibling app) — recent "
                                "enough to count as today's refresh, skipping "
                                "the daily mint."
                            )
                            log_event(None, "DHAN_RELOGIN_OK",
                                      {"attempt": "daily", "method": "recent_mint",
                                       "age_s": round(_shared_age_s, 1)})
                            await asyncio.sleep(30)
                            continue
                        attempt = _fail_count + 1
                        log_event(None, "DHAN_RELOGIN_ATTEMPT",
                                  {"attempt": attempt, "max": MAX_ATTEMPTS,
                                   "ist": now.strftime("%H:%M:%S")})
                        logger.info(
                            f"[DhanRelogin] Daily Dhan token refresh — attempt "
                            f"{attempt}/{MAX_ATTEMPTS} at {now.strftime('%H:%M')} IST."
                        )
                        try:
                            # force=True: this mint is genuinely due, so skip
                            # perform_dhan_auto_login()'s own "adopt if it still
                            # verifies" shortcut (the same validity-vs-age trap).
                            # It still takes the shared lock and publishes for
                            # sibling apps, so it can't start a mint war.
                            from routers.auth import perform_dhan_auto_login
                            await perform_dhan_auto_login(force=True)
                            _last_success_date = today
                            logger.info("[DhanRelogin] Daily Dhan token refresh succeeded.")
                            if _fail_count > 0:
                                await telegram_alerts.alert_dhan_login_recovered(
                                    f"daily refresh recovered on attempt {attempt}"
                                )
                        except Exception as exc:
                            _fail_count += 1
                            msg = str(exc)
                            log_event(None, "DHAN_RELOGIN_FAILED",
                                      {"attempt": attempt, "error": msg[:300]})
                            gap = (INVALID_TOTP_GAP_S if "invalid totp" in msg.lower()
                                   else RETRY_GAP_S)
                            _next_attempt_ts = mono + gap
                            logger.warning(
                                f"[DhanRelogin] Daily refresh failed (attempt "
                                f"{attempt}/{MAX_ATTEMPTS}): {exc} — next try in {gap:.0f}s."
                            )
                            if _fail_count >= MAX_ATTEMPTS and _alerted_date != today:
                                _alerted_date = today
                                await telegram_alerts.alert_dhan_login_failed(
                                    f"Daily auto-login failed after {MAX_ATTEMPTS} attempts.",
                                    context=f"last error: {msg[:180]}",
                                )
        except Exception as exc:
            logger.warning(f"[DhanRelogin] Loop error (non-fatal): {exc}")

        await asyncio.sleep(30)

    logger.info("Dhan daily re-login loop stopped")


# ── 2. Market-hours auth watchdog (mid-day dead-token recovery) ───────────────

_wd_consecutive_fails: int = 0
_wd_last_heal_ts: float = 0.0


def _claim_shared_relogin_slot() -> bool:
    """
    Take the re-login debounce slot shared with dhan_ticker_supervisor.

    Returns True if this caller may proceed. If the supervisor is unavailable for
    any reason we return True rather than blocking recovery — a missing debounce
    is a far smaller problem than a watchdog that never heals.
    """
    try:
        from dhan_ticker_supervisor import dhan_supervisor
        return dhan_supervisor.claim_relogin_slot(WATCHDOG_HEAL_DEBOUNCE_S)
    except Exception:
        return True


_wd_heal_date:  str = ""
_wd_heal_count: int = 0


def _wd_heal_budget_ok(today: str) -> bool:
    """Daily cap on watchdog-driven re-mints. Re-mints are destructive (each one
    invalidates the live token), so 'try again forever' is the wrong default."""
    global _wd_heal_date, _wd_heal_count
    if _wd_heal_date != today:
        _wd_heal_date  = today
        _wd_heal_count = 0
    return _wd_heal_count < WATCHDOG_MAX_HEALS_PER_DAY


def _feed_is_stale() -> bool:
    """
    True when the Dhan WebSocket has produced no tick for FEED_STALE_S despite
    having live subscriptions.

    The REST probe alone isn't enough: a REST-valid token with a WebSocket
    that rejects every connect is a real, recurring state, and the only known
    cure is a fresh token.

    Returns False (i.e. "not a problem") on any error or when nothing is
    subscribed, so this can never manufacture a re-login on an idle account.
    """
    # Only meaningful while the market trades. The watchdog runs from 07:30 and
    # a silent feed before 09:15 is NORMAL — counting it would re-mint a good
    # token every few minutes all pre-open and burn TOTP attempts.
    if not _is_market_hours(ist_now()):
        return False
    try:
        from dhan_ticker_supervisor import dhan_supervisor
        if not dhan_supervisor.has_subscriptions():
            return False
        return dhan_supervisor.seconds_since_last_tick() >= FEED_STALE_S
    except Exception as exc:
        logger.debug(f"[DhanWatchdog] feed-staleness probe unavailable: {exc}")
        return False


async def run_dhan_auth_watchdog_loop() -> None:
    """
    During the recovery window, probe the Dhan token and self-heal if it (or
    the feed) has gone dead mid-day. Wakes every WATCHDOG_PERIOD_S.
    """
    global _wd_consecutive_fails, _wd_last_heal_ts, _wd_heal_count
    logger.info("Dhan auth watchdog loop started")

    while not app_state.shutdown_requested:
        try:
            now = ist_now()
            today_str = now.strftime("%Y-%m-%d")
            # Deliberately NOT gated on app_state.dhan_authenticated:
            # dhan_client._note_auth_failure() clears that flag, so gating on it
            # would switch the watchdog off exactly when it is needed.
            if _credentials_ready() and _in_recovery_window(now):
                # ── Honour an already-CONFIRMED diagnosis first ──────────────
                # Set when a worker thread proved the token dead (VERIFY_INVALID)
                # but couldn't schedule the heal. That's evidence, so don't
                # re-probe (another chance to get UNKNOWN and stall).
                _forced = bool(getattr(app_state, "dhan_heal_requested", False))
                if _forced:
                    app_state.dhan_heal_requested = False
                    logger.warning(
                        "[DhanWatchdog] acting on a CONFIRMED token loss reported "
                        "by a worker thread — skipping the probe."
                    )
                    log_event(None, "DHAN_HEAL_REQUESTED",
                              {"ist": now.strftime("%H:%M:%S")})
                    # Pre-arm the confirm counter. Every budget / circuit-breaker
                    # / shared-slot check below still applies; only the probe is
                    # skipped.
                    _wd_consecutive_fails = max(_wd_consecutive_fails,
                                                WATCHDOG_CONFIRM_FAILS - 1)

                # Tri-state probe. VERIFY_UNKNOWN (timeout, rate limit, 5xx,
                # non-auth failure) is NOT evidence of a dead token and must never
                # authorise a re-mint — conflating "the call failed" with "the
                # token failed" makes the watchdog destroy working tokens.
                # force=True: the watchdog is the ONE caller allowed past the REST
                # backoff; otherwise the 2.5 s pollers win every reopened gate and
                # the probe never gets a real answer. One call per 90 s.
                state      = (dhan_client.VERIFY_INVALID if _forced
                              else await asyncio.to_thread(
                                  dhan_client.verify_session_state, True))
                ok         = (state == dhan_client.VERIFY_VALID)
                dead       = (state == dhan_client.VERIFY_INVALID)
                feed_stale = _feed_is_stale()
                if state == dhan_client.VERIFY_UNKNOWN:
                    # Explicitly inconclusive: hold position, don't count it as a
                    # failure, don't touch the flag.
                    _wd_consecutive_fails = 0
                    logger.info(
                        "[DhanWatchdog] token probe inconclusive (UNKNOWN) — "
                        "taking no action."
                    )
                    log_event(None, "DHAN_VERIFY_UNKNOWN",
                              {"ist": now.strftime("%H:%M:%S")})
                    await asyncio.sleep(WATCHDOG_PERIOD_S)
                    continue
                if ok and not feed_stale:
                    _wd_consecutive_fails = 0
                    # Self-repair a spuriously-red badge WITHOUT a re-login: the
                    # token demonstrably works, so whatever cleared the flag was
                    # wrong. Costs one REST call we already made.
                    if not app_state.dhan_authenticated:
                        app_state.dhan_authenticated = True
                        logger.info(
                            "[DhanWatchdog] dhan_authenticated was False but the "
                            "token verifies — restoring the flag (no re-login needed)."
                        )
                        log_event(None, "DHAN_AUTH_FLAG_RESTORED",
                                  {"detected_by": "auth_watchdog",
                                   "ist": now.strftime("%H:%M:%S")})
                else:
                    # Data API plan validity is deliberately not checked here
                    # (managed manually).
                    _wd_consecutive_fails += 1
                    _why = "token CONFIRMED invalid" if dead else "feed stale (token still valid)"
                    logger.warning(
                        f"[DhanWatchdog] {_why} "
                        f"({_wd_consecutive_fails}/{WATCHDOG_CONFIRM_FAILS})."
                    )
                    # Require consecutive failures so a single transient / rate-limit
                    # blip never triggers a needless re-login.
                    if _wd_consecutive_fails >= WATCHDOG_CONFIRM_FAILS:
                        mono = asyncio.get_event_loop().time()
                        if mono - _wd_last_heal_ts >= WATCHDOG_HEAL_DEBOUNCE_S:
                            # ── Budget checks, cheapest first ────────────────
                            # Re-minting is DESTRUCTIVE (Dhan invalidates the
                            # previous token); each gate below stops a healer that
                            # can't fix the problem from making it permanent.
                            # Adopt first: if a sibling app already minted, healing
                            # here would destroy its token and start a mint war.
                            if await asyncio.to_thread(dhan_client.adopt_from_store):
                                _st2 = await asyncio.to_thread(
                                    dhan_client.verify_session_state, True)
                                if _st2 != dhan_client.VERIFY_INVALID:
                                    logger.info(
                                        "[DhanWatchdog] adopted the shared token — "
                                        "no re-login needed."
                                    )
                                    log_event(None, "DHAN_AUTH_FLAG_RESTORED",
                                              {"detected_by": "auth_watchdog",
                                               "method": "adopted"})
                                    _wd_consecutive_fails = 0
                                    await asyncio.sleep(WATCHDOG_PERIOD_S)
                                    continue
                            if not _wd_heal_budget_ok(today_str):
                                logger.info(
                                    f"[DhanWatchdog] daily heal cap "
                                    f"({WATCHDOG_MAX_HEALS_PER_DAY}) reached — "
                                    f"not re-minting again today."
                                )
                                await asyncio.sleep(WATCHDOG_PERIOD_S)
                                continue
                            if not dhan_client.heal_allowed("auth_watchdog"):
                                # Circuit open — it alerts once, on its own.
                                await asyncio.sleep(WATCHDOG_PERIOD_S)
                                continue
                            # The feed supervisor also escalates storms to a
                            # re-login, and Dhan allows ~1 token per 2 min; the
                            # first to claim the shared slot wins.
                            if not _claim_shared_relogin_slot():
                                logger.info(
                                    "[DhanWatchdog] A Dhan re-login was just "
                                    "attempted elsewhere — deferring this heal."
                                )
                                await asyncio.sleep(WATCHDOG_PERIOD_S)
                                continue
                            # Shared ATTEMPT budget, separate from the destructive
                            # daily cap: stops us spinning Dhan's auth API when
                            # login itself is broken, without disarming recovery.
                            if not dhan_client.heal_attempt_allowed("auth_watchdog"):
                                await asyncio.sleep(WATCHDOG_PERIOD_S)
                                continue
                            _wd_last_heal_ts = mono
                            _wd_consecutive_fails = 0
                            # _wd_heal_count caps DESTRUCTIVE re-mints, so it is
                            # charged only after a mint succeeds — charging before
                            # trying lets failed logins eat the budget.
                            dhan_client.note_heal_attempt("auth_watchdog")
                            # Clear the badge ONLY when the token is CONFIRMED
                            # rejected. In the feed-stale case the token works,
                            # and clearing it would blank holdings/positions.
                            if dead:
                                app_state.dhan_authenticated = False
                            log_event(None, "DHAN_TOKEN_LOST",
                                      {"detected_by": "auth_watchdog",
                                       "reason": "verify_invalid" if dead else "feed_stale",
                                       "heal_used": f"{_wd_heal_count}/{WATCHDOG_MAX_HEALS_PER_DAY}",
                                       "attempts_today": dhan_client.heal_attempts_today(),
                                       "ist": now.strftime("%H:%M:%S")})
                            logger.warning(
                                "[DhanWatchdog] Dhan session unhealthy "
                                f"({'token confirmed invalid' if dead else 'feed dead, token valid'}) "
                                f"— attempting unattended re-login "
                                f"({_wd_heal_count}/{WATCHDOG_MAX_HEALS_PER_DAY} successful "
                                f"mints used today)."
                            )
                            # No "attempting"/"recovered" Telegram: a working
                            # self-heal belongs in the event log, not on the phone
                            # (a flap would bury the signal). Only a FAILED heal or
                            # the circuit opening is actionable.
                            try:
                                from routers.auth import perform_dhan_auto_login
                                await perform_dhan_auto_login()
                                _wd_heal_count += 1
                                dhan_client.note_heal_result("auth_watchdog", True)
                                logger.info("[DhanWatchdog] Mid-session re-login succeeded.")
                                log_event(None, "DHAN_RELOGIN_OK",
                                          {"attempt": "watchdog",
                                           "heal": f"{_wd_heal_count}/{WATCHDOG_MAX_HEALS_PER_DAY}"})
                                # Tell the feed supervisor a fresh token exists:
                                # resubscribe() bumps the generation so the feed
                                # reconnects now, not whenever its own retry
                                # timing next gets there.
                                try:
                                    from dhan_ticker_supervisor import dhan_supervisor
                                    dhan_supervisor.resubscribe()
                                except Exception as exc:
                                    logger.debug(
                                        f"[DhanWatchdog] post-heal resubscribe "
                                        f"no-op ({exc})"
                                    )
                            except Exception as exc:
                                dhan_client.note_heal_result("auth_watchdog", False, exc)
                                log_event(None, "DHAN_RELOGIN_FAILED",
                                          {"attempt": "watchdog", "budget_kept": True,
                                           "error": str(exc)[:300]})
                                logger.warning(
                                    f"[DhanWatchdog] Mid-session re-login failed: {exc}"
                                )
                                await telegram_alerts.alert_dhan_login_failed(
                                    "Mid-session Dhan auto-recovery FAILED.",
                                    context=f"error: {str(exc)[:180]}",
                                )
            else:
                _wd_consecutive_fails = 0
        except Exception as exc:
            logger.warning(f"[DhanWatchdog] Loop error (non-fatal): {exc}")

        await asyncio.sleep(WATCHDOG_PERIOD_S)

    logger.info("Dhan auth watchdog loop stopped")
