"""
dhan_ticker_supervisor.py — Auto-reconnecting Dhan MarketFeed WebSocket supervisor.

Provides real-time Dhan ticks over WebSocket (REST polling is only a fallback).

Architecture
────────────
Dhan's MarketFeed SDK is synchronous:
  • run_forever() blocks until one WebSocket message is received, then returns.
  • get_data()    returns the decoded message payload.
  • The outer loop  `while True: feed.run_forever(); data = feed.get_data()`
    receives one tick per iteration.

Since this blocks the calling thread, the feed runs in a daemon thread
(self._thread_worker). Each tick is bridged back into the asyncio event loop
via asyncio.run_coroutine_threadsafe() — the same pattern used by
ticker_supervisor for KiteTicker.

Tick format (written to app_state.tick_queue and latest_ticks):
  {
    "instrument_token": int(security_id),   # Dhan security_id stored as int
    "last_price":       float,              # LTP
    "_source":          "dhan_ws",
    "_received_at":     float,              # time.time() at receipt
  }
  instrument_token == Dhan security_id: for Dhan trades, Trade.instrument_token
  stores the Dhan security_id (not a Kite token). The two integer spaces are
  unrelated; never read one broker's cache with the other's key.

Subscription management
───────────────────────
The subscription list is built from active Dhan trades at connect time.
When trades are added or removed, call dhan_supervisor.resubscribe().

  After adding a Dhan trade:      dhan_supervisor.resubscribe()
  After closing a Dhan trade:     dhan_supervisor.resubscribe()
  On server startup (auto):       supervisor.run_forever() → builds from DB

resubscribe() does NOT reconnect. Dhan allows only 5 concurrent WebSocket
connections per client_id (https://dhanhq.co/docs/v2/live-market-feed/) and
evicts the OLDEST on a 6th (code 805). Reconnecting on every trade add/remove
spends those slots and can get another app sharing the account evicted.
resubscribe() just flags a pending update; the live connection's list is
adjusted with the SDK's subscribe_symbols()/unsubscribe_symbols() (see
_apply_incremental_resubscribe()). A full reconnect is reserved for when there
is no live feed or its socket isn't open.

Reconnect behaviour
───────────────────
  • No active Dhan trades:      wait EMPTY_SUBSCRIPTION_WAIT seconds, recheck.
  • Dhan not logged in:         wait 10 s, recheck.
  • Feed thread dies (error):   exponential backoff 2 s → 4 → 8 → max 30 s.
  • resubscribe() called:       incremental update on the live socket, no
                                 reconnect (falls back to a full reconnect
                                 only if there is no live socket to update).
"""
import asyncio
import datetime
import logging
import random
import struct as _struct
import threading
import time
from typing import Optional, Dict

# ── TLS verification must stay ON ────────────────────────────────────────────
# Never patch ssl.create_default_context process-wide (e.g. CERT_NONE): it
# disables certificate checks for EVERY TLS client, letting anyone on the path
# read the Dhan access token from the feed URL or inject fake ticks that fire
# real orders. If a Dhan TLS failure appears, pass an explicit certifi-backed
# context to that one connection.
# ─────────────────────────────────────────────────────────────────────────────

import app_state
from config import settings
from database import log_event, get_all_active_trades
import dhan_instruments

logger = logging.getLogger("dhan_ticker_supervisor")

# Symbols already warned for "no security_id found — skipping" (per process).
_warned_no_sid: set = set()

# ── Market hours helper ───────────────────────────────────────────────────────
# Local copy (not imported) to avoid circular imports and any dependency on the
# Zerodha ticker module.

_IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def _is_market_open() -> bool:
    """Return True during NSE/BSE regular session (09:15–15:30 IST, Mon–Fri).

    Dhan's WebSocket server closes connections outside these hours; without
    this check the supervisor would cycle connect → close every few hundred ms.
    """
    now = datetime.datetime.now(_IST)
    if now.weekday() >= 5:          # Saturday / Sunday
        return False
    t = now.time()
    return datetime.time(9, 15) <= t <= datetime.time(15, 30)


def _in_recovery_window() -> bool:
    """
    True when an unattended Dhan token re-mint is allowed (Mon–Fri 07:30–15:30
    IST). Deliberately WIDER than _is_market_open().

    Starts before the open so a token that dies pre-market can be recovered
    before 09:15. The overnight/weekend guard stays because Dhan's WebSocket
    is closed then and cycling is EXPECTED; escalating would burn TOTP
    attempts for nothing.

    Kept in sync with loops/dhan_relogin.RECOVERY_WINDOW_* (duplicated rather
    than imported: that module imports this one, and a cycle here would break
    the feed).
    """
    now = datetime.datetime.now(_IST)
    if now.weekday() >= 5:
        return False
    return datetime.time(7, 30) <= now.time() <= datetime.time(15, 30)


MAX_BACKOFF_SECONDS     = 30
EMPTY_SUBSCRIPTION_WAIT = 5     # seconds between polls when no active Dhan trades
THREAD_STOP_TIMEOUT     = 8.0   # seconds to wait for thread to exit on stop/restart
                                # Long enough that the graceful close_connection()
                                # in the feed thread usually COMPLETES before the
                                # next connection opens; exiting early leaves two
                                # sockets alive against Dhan's per-client cap.

# ── Reconnect pacing ─────────────────────────────────────────────────────────
# A short flat sleep after a connect→instant-close loop burns the cycling window
# in seconds and piles up orphaned server-side connections faster than Dhan
# reaps them. An INTENTIONAL resubscribe keeps the fast path (it is on the
# monitoring hot path).
RECONNECT_RESUBSCRIBE_GAP_S = 1.0    # generation changed on purpose → stay fast
RECONNECT_MIN_GAP_S         = 5.0    # connection died on its own → back off
RECONNECT_JITTER_S          = 2.0    # + uniform(0, J) so retries never lock-step

# ── Stale-feed detection ─────────────────────────────────────────────────────
# Detects a socket that stays OPEN but silent. Only counted once the CURRENT
# connection has been up at least this long, so a reconnect storm reports via
# the cycling path instead of double-alerting here.
STALE_FEED_S            = 300.0  # 5 min — deliberately generous: an illiquid
                                 # subscribed option can genuinely be silent

# ── Cycling alert cadence ────────────────────────────────────────────────────
# Alert at >= _CYCLE_ALERT_AT (not ==, which fires once and never again) and
# re-alert periodically while the storm lasts.
DHAN_FEED_REALERT_S     = 1800.0  # re-nag every 30 min while the storm persists

# ── Forced re-login escalation ───────────────────────────────────────────────
# Cooldowns alone may not clear a cycling storm; a FRESH token can, because
# minting invalidates the old one and drops orphaned server-side connections
# still counted against Dhan's per-client WebSocket cap. So a persistent storm
# escalates to a re-login (minting is destructive, hence the caps below).
FORCED_RELOGIN_AT           = 3      # cycling events before escalating
FORCED_RELOGIN_DEBOUNCE_S   = 600.0  # min gap between forced attempts
FORCED_RELOGIN_MAX_PER_DAY  = 2      # hard cap — never spin Dhan's auth API
POST_RELOGIN_RETRY_S        = 15     # short retry after a successful re-mint

# Exception types the `websockets` library raises when the handshake gets NO
# response at all (e.g. InvalidMessage "did not receive a valid HTTP response").
# That is a Dhan-side infra failure (edge/load-balancer dropping the handshake),
# not an auth rejection, which requires the server to respond. A fresh token
# cannot fix it; see _maybe_force_relogin().
_HANDSHAKE_SILENCE_EXC_TYPES = frozenset({"InvalidMessage", "TimeoutError"})

# SUSPICIOUS_LTP threshold — canonical implementation in utils.py (shared with
# the Zerodha feed without importing it; broker isolation is preserved).
from utils import is_suspicious_move as _is_suspicious_move


# ── Zerodha exchange → Dhan MarketFeed segment constant lookup ────────────────
# The MarketFeed class exposes class-level integer constants for exchange segments.
# We store the attribute NAME here and resolve against the imported class at
# runtime so we're never hard-coded against a specific SDK integer value.
#
# Fallback integers (from Dhan API docs) are used if the attribute is absent
# in an older SDK version:
#   NSE_EQ=1, NSE_FNO=2, NSE_CURRENCY=3, BSE_EQ=4, MCX_COMM=5, BSE_FNO=7, IDX=13

_EXCHANGE_TO_SEGMENT_ATTR: Dict[str, tuple] = {
    # (MarketFeed attribute name, fallback integer)
    "NSE": ("NSE",          1),
    "BSE": ("BSE",          4),
    "NFO": ("NSE_FNO",      2),
    "BFO": ("BSE_FNO",      7),
    "CDS": ("NSE_CURRENCY", 3),
    "MCX": ("MCX",          5),
    "IDX": ("IDX",         13),
}


def _resolve_segment(exchange: str, MarketFeed_class) -> int:
    """Return the MarketFeed segment integer for a Zerodha exchange string."""
    attr, fallback = _EXCHANGE_TO_SEGMENT_ATTR.get(exchange.upper(), ("NSE", 1))
    return getattr(MarketFeed_class, attr, fallback)


# ── Dhan server-disconnect reason codes ───────────────────────────────────────
# Source: dhanhq/marketfeed.py::server_disconnection(). The SDK decodes these
# then only print()s them to stdout (not the log), so without the instrumented
# subclass below you cannot tell "too many connections" from "token expired".
_DHAN_DISCONNECT_CODES: Dict[int, str] = {
    805: "No. of active websocket connections exceeded",
    806: "Subscribe to Data APIs to continue",
    807: "Access Token is expired",
    808: "Invalid Client ID",
    809: "Authentication Failed",
}

_instrumented_feed_cls = None   # cached subclass; built on first use


def _get_instrumented_marketfeed(MarketFeed_class):
    """
    Return a MarketFeed subclass that surfaces Dhan's server-disconnect reason
    code to the event log instead of print()ing it.

    Built as a SUBCLASS (not a monkey-patch of the installed package) so a
    `pip install -U dhanhq` never silently reverts the instrumentation, and so
    nothing outside this module's own feed objects is affected.
    """
    global _instrumented_feed_cls
    if _instrumented_feed_cls is not None:
        return _instrumented_feed_cls

    class _InstrumentedMarketFeed(MarketFeed_class):
        # Last decoded server-disconnect reason for THIS feed object. Read by
        # _feed_thread_worker so the reason can be attached to the
        # DHAN_FEED_DISCONNECTED / cycling alert that follows.
        last_disconnect_code:   Optional[int] = None
        last_disconnect_reason: str           = ""

        def server_disconnection(self, data):
            code = None
            try:
                # Mirrors the SDK's own unpack: '<BHBIH' → field [4] is the code.
                code = _struct.unpack("<BHBIH", data[0:10])[4]
            except Exception:
                pass
            reason = _DHAN_DISCONNECT_CODES.get(code, f"unknown code {code}")
            self.last_disconnect_code   = code
            self.last_disconnect_reason = reason
            logger.error(
                f"Dhan feed: server sent DISCONNECT packet — code {code}: {reason}"
            )
            try:
                log_event(None, "DHAN_FEED_REJECTED", {
                    "code":    code,
                    "meaning": reason,
                })
            except Exception:
                pass
            # Deliberately NOT calling super() — the base implementation only
            # print()s the same information to stdout.
            if getattr(self, "on_close", None):
                try:
                    self.on_close(self)
                except Exception:
                    pass

    _instrumented_feed_cls = _InstrumentedMarketFeed
    return _instrumented_feed_cls


def _describe_close(exc: BaseException) -> Dict[str, object]:
    """
    Extract whatever the `websockets` library knows about HOW a connection died.

    `ConnectionClosedError: no close frame received or sent` means neither peer
    sent a close frame (abrupt TCP teardown). Telling that apart from a graceful
    close with a code helps distinguish "rejected" from "network blip";
    str(exc) alone does not.
    """
    info: Dict[str, object] = {}
    for attr in ("rcvd", "sent"):
        frame = getattr(exc, attr, None)
        if frame is not None:
            info[f"{attr}_code"]   = getattr(frame, "code", None)
            info[f"{attr}_reason"] = str(getattr(frame, "reason", ""))[:120]
    return info


class DhanTickerSupervisor:
    """
    Supervisor that keeps a Dhan MarketFeed WebSocket connection alive and
    feeds ticks into the shared app_state.tick_queue for SL/Target evaluation.
    """

    # ── Cycling-detector constants ────────────────────────────────────────────
    _CYCLE_WINDOW:    int = 60    # seconds — rolling window for cycle counting
    _CYCLE_MAX:       int = 5     # max connections within window before cooldown
    _CYCLE_WAIT_BASE: int = 30    # base cooldown seconds (doubles each event)
    _CYCLE_WAIT_MAX:  int = 600   # hard cap (10 minutes)
    _CYCLE_ALERT_AT:  int = 3     # send Telegram after this many consecutive cycling events

    def __init__(self):
        self._loop:    Optional[asyncio.AbstractEventLoop] = None
        self._task:    Optional[asyncio.Task]              = None
        self._thread:  Optional[threading.Thread]          = None

        self._running:            bool  = False
        self._generation:         int   = 0
        self._reconnect_attempts: int   = 0
        self._last_tick_ts:       float = time.time()

        # Timestamps of recent connection attempts for cycling detection
        self._connect_times:       list = []   # [float] epoch seconds
        # How many consecutive CYCLING events we've hit without recovering
        self._cycle_event_count:   int  = 0
        # Fingerprint of the access token in force when the current cooldown
        # began — lets a cooldown be cut short when another healer mints a
        # fresh token.
        self._cycle_token_fp = None
        # Current cooldown in seconds — grows exponentially on repeated cycling
        self._cycle_current_wait:  int  = self._CYCLE_WAIT_BASE

        # Broker isolation: there is deliberately NO Dhan-sid → Kite-token map.
        # For Dhan trades Trade.instrument_token IS the Dhan security_id
        # (DhanBroker.get_instrument_token), so ticks are written only to Dhan's
        # own caches (see _on_tick / _build_subscription_map).

        # Set True by _feed_thread_worker when an HTTP 429 rate-limit response
        # is detected.  Checked by run_forever() to apply a long backoff
        # instead of immediately retrying (which would cause a cycling storm).
        self._rate_limited_429: bool = False

        # Counts consecutive 429 rejections without a healthy tick in between.
        # Used as the exponent for exponential backoff: 120s → 240s → 480s → 600s.
        # Deliberately SEPARATE from _reconnect_attempts so that clean exits
        # caused by resubscribes (generation changes) never reset the penalty —
        # only receiving an actual market tick proves the ban has lifted.
        self._429_consecutive: int = 0

        # ── Feed-health / escalation state ────────────────────────────────────
        # Live MarketFeed object for the CURRENT thread. Held so the supervisor
        # side can break a recv() that is blocked forever (see _nudge_feed_closed).
        self._active_feed = None
        # time.time() when the current connection was established. The stale
        # detector needs this so a fresh connection is not instantly reported as
        # silent just because _last_tick_ts is old from a previous outage.
        self._connected_since: float = 0.0
        # Number of instruments in the last successful subscription — lets the
        # auth watchdog tell "no ticks because nothing is subscribed" (normal)
        # from "no ticks despite an active subscription" (broken).
        self._last_sub_count: int = 0
        # True once a stale-feed alert has been sent for the current silence
        # episode; reset when ticks resume, so we alert once per episode.
        self._stale_alerted: bool = False
        # time.time() at which the market last transitioned closed → open, so
        # pre-open silence can never be counted against the live session.
        self._market_open_since: float = 0.0
        # Wall-clock of the last cycling Telegram, for the 30-min re-nag.
        self._last_cycle_alert_ts: float = 0.0
        # Last decoded Dhan server-disconnect reason (code, meaning), carried
        # from the feed thread into the cycling alert.
        self._last_reject_code:   Optional[int] = None
        self._last_reject_reason: str = ""
        # How many consecutive tick failures in the CURRENT
        # storm were total handshake silence (_HANDSHAKE_SILENCE_EXC_TYPES,
        # no reject_code) vs. anything else (a decoded Dhan reject_code, or
        # a failure after the WS actually connected). Reset together with
        # _cycle_event_count in _on_tick() — see _storm_is_handshake_silence_only().
        self._handshake_silence_count:  int = 0
        self._non_handshake_fail_count: int = 0
        # Forced-re-login bookkeeping (debounce + per-day cap).
        self._last_relogin_ts:      float = 0.0
        self._forced_relogin_date:  str   = ""
        self._forced_relogin_count: int   = 0

        # {dhan_security_id: exchange} the LIVE feed is subscribed to: the
        # baseline _apply_incremental_resubscribe() diffs against. Set only on a
        # new connection and after each successful incremental update.
        self._current_sub_map: Dict[int, str] = {}
        # Set by resubscribe(); cleared once _apply_incremental_resubscribe()
        # (or the reconnect fallback inside it) has acted on it.
        self._resub_pending: bool = False

    # ── Public health accessors (read by loops/dhan_relogin.py) ───────────────

    def seconds_since_last_tick(self) -> float:
        """Age in seconds of the most recent Dhan tick. Large + subscriptions
        active during market hours ⇒ the feed is dead even if the REST token
        still verifies."""
        return max(0.0, time.time() - self._last_tick_ts)

    def has_subscriptions(self) -> bool:
        """True when the last connection attempt actually had instruments to
        subscribe to. Guards the watchdog against firing on an idle account."""
        return self._last_sub_count > 0

    def _token_changed_since_cycle(self) -> bool:
        """True when the live Dhan access token differs from the one in force
        when this cooldown began. Cheap fingerprint only — never the token."""
        try:
            import hashlib
            from config import settings as _st
            tok = (_st.DHAN_ACCESS_TOKEN or "")
            fp  = hashlib.sha256(tok.encode()).hexdigest()[:12] if tok else ""
            prev = getattr(self, "_cycle_token_fp", None)
            if prev is None:
                self._cycle_token_fp = fp
                return False
            if fp and fp != prev:
                self._cycle_token_fp = fp
                return True
            return False
        except Exception:
            return False

    def is_cycling(self) -> bool:
        """True while the reconnect storm detector is tripped."""
        return self._cycle_event_count > 0

    def claim_relogin_slot(self, min_gap_s: float) -> bool:
        """
        Cooperative debounce shared by BOTH auto-recovery paths — the supervisor's
        own cycling escalation and the auth watchdog in loops/dhan_relogin.py.

        Dhan rate-limits token generation to once per ~2 minutes, so two
        independent healers firing together would turn one real recovery into a
        spurious "Token can be generated once every 2 minutes" failure. Whoever
        claims the slot first wins; the other backs off.

        Single-threaded asyncio callers only — no lock needed.
        """
        now = time.time()
        if now - self._last_relogin_ts < min_gap_s:
            return False
        self._last_relogin_ts = now
        return True

    # ── Public API ─────────────────────────────────────────────────────────────

    def restart(self) -> Optional[asyncio.Task]:
        """
        Cancel any running supervisor task and start a fresh one.
        Call once from the FastAPI lifespan startup.
        """
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = asyncio.create_task(
            self.run_forever(), name="dhan_ticker_supervisor"
        )
        return self._task

    def resubscribe(self):
        """
        Signal that the subscription list may have changed (trade added/removed).

        Does NOT reconnect (see module docstring, "Subscription management").
        Just flags the change; the feed thread's poll loop picks it up within
        ~0.3 s and applies the delta via _apply_incremental_resubscribe() over
        the EXISTING socket. No-op if Dhan is not connected.
        """
        if not (settings.DHAN_CLIENT_ID and settings.DHAN_ACCESS_TOKEN):
            return
        self._resub_pending = True

    def _apply_incremental_resubscribe(self, my_gen: int) -> None:
        """
        Diff a freshly-built subscription map against what the LIVE feed is
        subscribed to and push ONLY the delta via the SDK's
        subscribe_symbols()/unsubscribe_symbols(). No new connection, so this
        never competes for a slot in Dhan's 5-connections-per-client cap.

        Falls back to a full reconnect (bump _generation) when there is no
        live, open socket to update, e.g. between connections during an outage.
        """
        feed = self._active_feed
        ws_open = False
        if feed is not None:
            try:
                ws_open = feed.ws is not None and not feed._is_ws_closed()
            except Exception:
                ws_open = False

        if not ws_open:
            self._generation += 1
            logger.info(
                "Dhan feed: resubscribe requested but no live open socket — "
                f"falling back to full reconnect → gen {self._generation}"
            )
            return

        try:
            from dhanhq import MarketFeed
        except Exception as exc:
            logger.warning(f"Dhan feed: incremental resubscribe import failed ({exc})")
            return

        new_map = self._build_subscription_map()
        old_map = self._current_sub_map
        added   = [sid for sid in new_map if sid not in old_map]
        removed = [sid for sid in old_map if sid not in new_map]

        if not added and not removed:
            # Nothing actually changed (e.g. resubscribe() fired for an edit
            # that didn't touch the Dhan-subscribed symbol set) — no-op.
            return

        try:
            if added:
                feed.subscribe_symbols([
                    (_resolve_segment(new_map[sid], MarketFeed), str(sid), MarketFeed.Quote)
                    for sid in added
                ])
            if removed:
                feed.unsubscribe_symbols([
                    (_resolve_segment(old_map[sid], MarketFeed), str(sid), MarketFeed.Quote)
                    for sid in removed
                ])
            self._current_sub_map = new_map
            self._last_sub_count  = len(new_map)
            logger.info(
                f"Dhan feed: incremental resubscribe (gen {my_gen}) — "
                f"+{len(added)}/-{len(removed)} instrument(s), no reconnect"
            )
            log_event(None, "DHAN_FEED_RESUBSCRIBED", {
                "gen":     my_gen,
                "added":   len(added),
                "removed": len(removed),
                "total":   len(new_map),
            })
        except Exception as exc:
            logger.warning(
                f"Dhan feed: incremental resubscribe failed ({exc}) — "
                f"falling back to full reconnect"
            )
            self._generation += 1

    def stop(self):
        """Shut down the supervisor and the feed thread."""
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()

    # ── Main coroutine ─────────────────────────────────────────────────────────

    async def run_forever(self):
        """Outer reconnect loop — boot via restart() from the FastAPI lifespan."""
        self._loop            = asyncio.get_running_loop()
        self._running         = True
        self._reconnect_attempts = 0

        while self._running:
            # ── Gate: Dhan must be logged in ─────────────────────────────────
            if not (settings.DHAN_CLIENT_ID and settings.DHAN_ACCESS_TOKEN):
                await asyncio.sleep(10)
                continue

            # ── Gate: instrument master must be loaded ────────────────────────
            # Until the CSV download finishes, every security_id lookup in
            # _build_subscription_map() fails with a WARNING; waiting costs
            # nothing since there is no subscription to maintain yet.
            if not dhan_instruments.is_loaded():
                await asyncio.sleep(2)
                continue

            # ── Build subscription map from active Dhan trades ────────────────
            # No market-hours gate here (deliberately, to serve off-hours data).
            # If Dhan closes the socket outside 09:15–15:30 IST, the cycling
            # detector below backs off progressively (30 s → … → 600 s).
            sub_map = self._build_subscription_map()
            if not sub_map:
                # Reset so has_subscriptions() reports an empty set honestly;
                # a stale non-zero count makes an idle account look like a dead
                # feed to the auth watchdog and triggers a needless re-login.
                self._last_sub_count = 0
                await asyncio.sleep(EMPTY_SUBSCRIPTION_WAIT)
                continue

            my_gen = self._generation

            # ── Cycling guard (progressive backoff) ───────────────────────────
            # If we've started more than _CYCLE_MAX connections in _CYCLE_WINDOW
            # seconds the feed is cycling (likely: server rejection, bad token,
            # or race in subscription list).
            # Each successive cycling event DOUBLES the cooldown (base 30 s,
            # max 600 s) so we stop hammering Dhan's server.
            # After _CYCLE_ALERT_AT consecutive events a Telegram is sent.
            _now = time.time()
            self._connect_times = [
                t for t in self._connect_times if _now - t < self._CYCLE_WINDOW
            ]
            self._connect_times.append(_now)
            if len(self._connect_times) > self._CYCLE_MAX:
                _rate = len(self._connect_times)
                self._cycle_event_count  += 1
                cooldown = min(
                    self._CYCLE_WAIT_BASE * (2 ** (self._cycle_event_count - 1)),
                    self._CYCLE_WAIT_MAX,
                )
                self._cycle_current_wait = cooldown
                logger.warning(
                    f"Dhan feed: rapid cycling detected "
                    f"({_rate} connects in {self._CYCLE_WINDOW}s, event #{self._cycle_event_count}) — "
                    f"forcing {cooldown}s cooldown"
                )
                log_event(None, "DHAN_FEED_CYCLING", {
                    "connects_in_window":   _rate,
                    "window_s":             self._CYCLE_WINDOW,
                    "cooldown_s":           cooldown,
                    "cycle_event_count":    self._cycle_event_count,
                    # Dhan's own reason for the rejection, when it sent one.
                    "reject_code":          self._last_reject_code,
                    "reject_reason":        self._last_reject_reason or None,
                })
                self._connect_times.clear()   # reset window after alert to avoid spam

                # ── Telegram, with a repeating cadence ────────────────────────
                # Fire at/over the threshold (not ==, which fires once ever),
                # then re-nag every DHAN_FEED_REALERT_S while the storm lasts.
                if self._cycle_event_count >= self._CYCLE_ALERT_AT:
                    if _now - self._last_cycle_alert_ts >= DHAN_FEED_REALERT_S:
                        self._last_cycle_alert_ts = _now
                        try:
                            import telegram_alerts as _ta
                            asyncio.create_task(_ta.alert_dhan_feed_dead(
                                cycle_events=self._cycle_event_count,
                                cooldown_s=cooldown,
                                code=self._last_reject_code,
                                meaning=self._last_reject_reason,
                                # Distinguishes "we are attempting a fix" from
                                # "Dhan's server, nothing to do but wait" — see
                                # _storm_is_handshake_silence_only.
                                infra_side=self._storm_is_handshake_silence_only(),
                            ))
                        except Exception:
                            pass

                # ── Escalate: a persistent storm gets a fresh token ───────────
                # Runs BEFORE the cooldown sleep so the new token is in place by
                # the time the next connect attempt fires.
                _remedied = await self._maybe_force_relogin(cooldown)
                # Also honour a token minted by SOMEONE ELSE (e.g. the daily
                # re-login) while we were cycling. The cooldown is a brake on
                # reconnect storms, not a penance: once the cause is gone,
                # serving it out just extends the outage.
                if not _remedied and self._token_changed_since_cycle():
                    logger.info(
                        "Dhan feed: a fresh token appeared from another healer — "
                        "cutting the cooldown short."
                    )
                    _remedied = True
                if _remedied:
                    # A brand-new token (which also invalidates orphaned sockets
                    # Dhan was counting) — retry promptly instead of sitting out
                    # up to 10 min. _cycle_event_count is deliberately NOT reset:
                    # if the token doesn't help the ladder must keep climbing,
                    # and the re-login debounce still blocks another mint.
                    cooldown = min(cooldown, POST_RELOGIN_RETRY_S)
                    logger.info(
                        f"Dhan feed: fresh token in place — retrying in {cooldown}s."
                    )

                await asyncio.sleep(cooldown)
                continue

            # NOTE: _cycle_event_count is deliberately NOT reset here. Since
            # connect_times is cleared after a cycling event, the next pass
            # always reaches this point, so resetting here would stop the
            # cooldown escalating past its base and the alert from ever
            # firing. Like _429_consecutive, only a genuine tick in _on_tick()
            # proves the storm is over.

            try:
                logger.info(
                    f"Dhan feed: starting ({len(sub_map)} instrument(s), gen {my_gen})"
                )
                await self._run_feed_thread(sub_map, my_gen)

                # _run_feed_thread returned normally. If it exited on an HTTP
                # 429, back off hard instead of retrying at sub-second speed.
                if self._rate_limited_429:
                    self._rate_limited_429 = False
                    # Exponential backoff on the DEDICATED 429 counter, which only
                    # a real tick in _on_tick() resets (proof the ban lifted), so
                    # it escalates even across clean resubscribe exits.
                    #   attempt 0 → 120s
                    #   attempt 1 → 240s
                    #   attempt 2 → 480s
                    #   attempt 3+ → 600s (hard cap)
                    _429_wait = min(120 * (2 ** self._429_consecutive), 600)
                    logger.warning(
                        f"Dhan feed: HTTP 429 rate-limited — "
                        f"waiting {_429_wait}s before reconnect "
                        f"(consecutive 429 #{self._429_consecutive + 1})"
                    )
                    log_event(None, "DHAN_FEED_429_BACKOFF", {
                        "wait_s":     _429_wait,
                        "attempt":    self._429_consecutive + 1,
                    })
                    await asyncio.sleep(_429_wait)
                    # Increment AFTER sleep — next 429 doubles the wait again.
                    self._429_consecutive += 1
                    # Keep _reconnect_attempts in sync so the error branch below
                    # also benefits from accumulated backoff context.
                    self._reconnect_attempts += 1
                else:
                    # Normal clean return. Do NOT touch _429_consecutive here —
                    # only a real tick proves the ban has lifted.
                    self._reconnect_attempts = 0
                    # Two reasons for a clean return (see "Reconnect pacing"):
                    #   • generation bumped → INTENTIONAL resubscribe; monitoring
                    #     hot path, keep ~1 s turnaround.
                    #   • generation unchanged → the connection died on its own;
                    #     back off 5 s + jitter so a connect→close loop neither
                    #     trips the cycling guard nor stacks orphaned sockets.
                    if self._generation != my_gen:
                        await asyncio.sleep(RECONNECT_RESUBSCRIBE_GAP_S)
                    else:
                        await asyncio.sleep(
                            RECONNECT_MIN_GAP_S
                            + random.uniform(0.0, RECONNECT_JITTER_S)
                        )

            except asyncio.CancelledError:
                break

            except Exception as exc:
                wait = min(2 ** self._reconnect_attempts, MAX_BACKOFF_SECONDS)
                logger.error(
                    f"Dhan feed error: {exc}  — reconnecting in {wait}s "
                    f"(attempt #{self._reconnect_attempts + 1})"
                )
                log_event(None, "DHAN_FEED_ERROR", {
                    "error": str(exc),
                    "attempt": self._reconnect_attempts,
                })
                self._reconnect_attempts += 1
                await asyncio.sleep(wait)

    # ── Internal helpers ───────────────────────────────────────────────────────

    def _build_subscription_map(self) -> Dict[int, str]:
        """
        Returns {dhan_security_id_int: exchange_string} for all active Dhan trades
        PLUS any open Dhan broker positions (placed outside the terminal).

        Deduplicates: if two sources share the same symbol, it is subscribed once.

        For a Dhan trade, trade.instrument_token stores the Dhan security_id
        (DhanBroker.get_instrument_token), NOT a Kite token; the brokers never
        share an ID space (see broker_interface.py). It is still re-resolved
        from the instruments master here, so the map is correct even if a DB
        row is stale.

        Open Dhan positions with no terminal trade are also subscribed; their
        ticks go to app_state.dhan_ltp_by_sid (keyed by Dhan security_id).
        """
        result:       Dict[int, str] = {}

        # ── Source 1: active terminal trades ─────────────────────────────────
        try:
            trades = get_all_active_trades()
            for t in trades:
                if getattr(t, "broker", "zerodha").lower() != "dhan":
                    continue
                exchange = getattr(t, "exchange", "NSE") or "NSE"

                # Resolved from the instruments master (see docstring).
                dhan_sid_str = dhan_instruments.get_security_id(exchange, t.tradingsymbol)
                if not dhan_sid_str:
                    # Warn once per (exchange, symbol): this runs every
                    # EMPTY_SUBSCRIPTION_WAIT seconds.
                    warn_key = f"{exchange}:{t.tradingsymbol}"
                    if warn_key not in _warned_no_sid:
                        _warned_no_sid.add(warn_key)
                        logger.warning(
                            f"Dhan feed: no security_id found for "
                            f"{t.tradingsymbol} ({exchange}) in instruments master — skipping. "
                            f"[Further warnings suppressed until server restart.]"
                        )
                    continue
                try:
                    dhan_sid = int(dhan_sid_str)
                except (ValueError, TypeError):
                    continue

                result[dhan_sid] = exchange

        except Exception as exc:
            logger.warning(f"Dhan feed: _build_subscription_map (trades) error: {exc}")

        # ── Source 2: open broker positions (placed outside the terminal) ─────
        # Subscribed so _on_tick() can populate app_state.dhan_ltp_by_sid and
        # /api/positions can overlay a live LTP.
        try:
            from app_state import broker_registry
            dhan_broker = broker_registry.get("dhan")
            if dhan_broker and dhan_broker.is_connected():
                broker_positions = dhan_broker.get_positions()
                for p in broker_positions:
                    qty      = int(p.get("quantity")     or p.get("net_qty")      or 0)
                    buy_qty  = int(p.get("buy_quantity") or p.get("buy_qty")       or 0)
                    sell_qty = int(p.get("sell_quantity") or p.get("sell_qty")     or 0)
                    # Skip only if there was zero activity today. Squared-off
                    # positions (qty==0, buy/sell_qty>0) stay subscribed so they
                    # get a Dhan-native price.
                    if qty == 0 and buy_qty == 0 and sell_qty == 0:
                        continue
                    sym      = p.get("tradingsymbol") or ""
                    exchange = p.get("exchange") or "NSE"
                    if not sym:
                        continue
                    # Prefer the position's own security_id: weekly and monthly
                    # options can share a month-granular symbol, so re-resolving
                    # could subscribe the WRONG (monthly) contract.
                    dhan_sid_str = p.get("security_id") or dhan_instruments.get_security_id(exchange, sym)
                    if not dhan_sid_str:
                        continue
                    try:
                        dhan_sid = int(dhan_sid_str)
                    except (ValueError, TypeError):
                        continue
                    # Add only if not already covered by a terminal trade above
                    if dhan_sid not in result:
                        result[dhan_sid] = exchange
        except Exception as exc:
            logger.warning(f"Dhan feed: _build_subscription_map (positions) error: {exc}")

        return result

    async def _run_feed_thread(self, sub_map: Dict[int, str], my_gen: int):
        """
        Starts the MarketFeed thread and waits for it to exit.
        Returns normally when:
          • resubscribe() bumps the generation counter (my_gen != self._generation)
          • stop() is called
          • The feed thread exits due to a connection error (raises for reconnect)
        """
        stop_event = threading.Event()

        thread = threading.Thread(
            target=self._feed_thread_worker,
            args=(sub_map, my_gen, stop_event),
            daemon=True,
            name=f"dhan_feed_gen{my_gen}",
        )
        self._thread = thread
        # Recorded for has_subscriptions() so the auth watchdog can tell an idle
        # account (no Dhan trades → no ticks, perfectly normal) from a real feed
        # failure (instruments subscribed but silent).
        self._last_sub_count = len(sub_map)
        thread.start()
        self._reconnect_attempts = 0

        try:
            while thread.is_alive() and self._running:
                # Generation changed → a full reconnect was explicitly
                # requested (dead connection, failed incremental update, etc.).
                if self._generation != my_gen:
                    logger.info(
                        f"Dhan feed: gen changed {my_gen} → {self._generation}, "
                        f"restarting feed"
                    )
                    stop_event.set()
                    break
                # An ordinary subscription change is applied as a delta on the
                # live socket (see _apply_incremental_resubscribe()).
                if self._resub_pending:
                    self._resub_pending = False
                    self._apply_incremental_resubscribe(my_gen)
                # Socket open but silent?
                self._check_stale_feed()
                await asyncio.sleep(0.3)
        finally:
            stop_event.set()
            # Brief wait to allow the thread to finish its current run_forever()
            # call AND run its graceful close_connection() teardown.
            _waited = 0.0
            _nudged = False
            while _waited < THREAD_STOP_TIMEOUT:
                if not thread.is_alive():
                    break
                # The feed thread blocks in ws.recv(); stop_event is only
                # re-checked after the next message, which on a quiet feed may be
                # never, leaving the old socket open while a second connection
                # opens. Nudging the socket closed unblocks recv() so the thread
                # reaches its own teardown.
                if not _nudged and _waited >= 1.0:
                    _nudged = True
                    self._nudge_feed_closed()
                await asyncio.sleep(0.1)
                _waited += 0.1
            if thread.is_alive():
                logger.warning(
                    f"Dhan feed: thread gen{my_gen} still alive after "
                    f"{THREAD_STOP_TIMEOUT}s — proceeding (it will close itself)."
                )

    def _nudge_feed_closed(self):
        """
        Ask the *currently running* feed's own event loop to close its WebSocket.

        Thread-safety note: MarketFeed owns a private event loop that is running
        only while the feed thread is inside run_until_complete() — i.e. exactly
        when it is blocked in recv(), which is when we need to interrupt it.
        call_soon_threadsafe() is the only sanctioned cross-thread entry point
        into a running loop; we must never call run_until_complete() on it from
        here (that would have two threads driving one loop).

        Fully best-effort — any failure just means we fall back to the timeout.
        """
        feed = self._active_feed
        if feed is None:
            return
        try:
            loop = getattr(feed, "loop", None)
            ws   = getattr(feed, "ws", None)
            if loop is None or ws is None or loop.is_closed() or not loop.is_running():
                return
            loop.call_soon_threadsafe(
                lambda: asyncio.ensure_future(ws.close(), loop=loop)
            )
        except Exception as exc:
            logger.debug(f"Dhan feed: _nudge_feed_closed no-op ({exc})")

    def _check_stale_feed(self):
        """
        Detect a connection that is OPEN but delivering nothing.

        This failure mode (Dhan accepts the socket, then sends no data) is
        invisible to the cycling detector (no cycling) and to the auth watchdog
        (the REST token verifies fine).

        Gated on the CURRENT connection having been up at least STALE_FEED_S, so
        a fresh connect during a storm reports through the cycling path instead
        of double-alerting here.
        """
        if not _is_market_open():
            # Remember when we were last shut so the open transition can be
            # detected below. Pre-open silence must never carry into the session.
            self._stale_alerted = False
            self._market_open_since = 0.0
            return
        if self._last_sub_count <= 0 or self._connected_since <= 0:
            return

        now = time.time()

        # ── Closed → open transition ─────────────────────────────────────────
        # Start the clock at the open and require a full STALE_FEED_S of
        # in-session silence; otherwise pre-open quiet gets reported as a
        # stale feed at 09:15.
        if self._market_open_since <= 0.0:
            self._market_open_since = now
            self._stale_alerted     = False
            return
        if now - self._market_open_since < STALE_FEED_S:
            return

        if now - self._connected_since < STALE_FEED_S:
            return

        age = now - self._last_tick_ts
        if age < STALE_FEED_S:
            if self._stale_alerted:
                self._stale_alerted = False
                logger.info("Dhan feed: ticks resumed after a silent period.")
                log_event(None, "DHAN_FEED_UNSTALE", {})
            return

        if self._stale_alerted:
            return          # already reported this episode
        self._stale_alerted = True
        mins = int(age // 60)
        logger.warning(
            f"Dhan feed: connected but NO tick for {mins} min during market hours "
            f"({self._last_sub_count} instrument(s) subscribed)."
        )
        log_event(None, "DHAN_FEED_STALE", {
            "no_tick_for_s": int(age),
            "instruments":   self._last_sub_count,
        })
        try:
            import telegram_alerts as _ta
            asyncio.create_task(_ta.alert_dhan_feed_stale(mins))
        except Exception:
            pass

    def _storm_is_handshake_silence_only(self) -> bool:
        """
        True when every tick failure since the last recovery (or start) has
        been total handshake silence (no HTTP response at all), as opposed to
        an application-layer rejection or a failure after the WebSocket
        connected. That is a Dhan-side infra failure no re-login can fix; used
        to (a) skip spending a scarce daily mint in _maybe_force_relogin and
        (b) tell the operator via Telegram that automation is not fixing it.
        """
        return (self._handshake_silence_count > 0
                and self._non_handshake_fail_count == 0)

    async def _maybe_force_relogin(self, cooldown: int) -> bool:
        """
        Escalation of last resort for a persistent reconnect storm: mint a fresh
        Dhan token.

        Why: a new token invalidates the old one, which drops orphaned
        server-side sockets still counted against Dhan's per-client WebSocket
        cap, where cooldowns alone may not help. It automates what the alert
        tells the operator to do by hand.

        Guard rails, because minting is destructive on a live account:
          • recovery window only (see _in_recovery_window): Dhan closes its WS
            overnight and at weekends, so cycling then is EXPECTED and must not
            burn TOTP attempts;
          • skipped when the storm is pure handshake silence (no token can fix it);
          • only after FORCED_RELOGIN_AT cycling events;
          • debounced FORCED_RELOGIN_DEBOUNCE_S and capped per calendar day;
          • shares claim_relogin_slot() with the auth watchdog so the two
            healers can never fire together into Dhan's 2-minute token
            rate-limit;
          • Dhan-only. Nothing here reads or touches Zerodha state.

        Returns True only when a fresh token was actually minted and verified,
        so the caller can cut the cooldown short instead of wasting the fix.
        """
        if self._cycle_event_count < FORCED_RELOGIN_AT:
            return False
        if not _in_recovery_window():
            return False
        if not (settings.DHAN_AUTO_LOGIN and settings.DHAN_CLIENT_ID
                and settings.DHAN_PIN and settings.DHAN_TOTP_SECRET):
            return False

        # Pure handshake silence fails before the token is ever presented, so a
        # mint cannot fix it and would waste one of the day's few re-login
        # credits. As soon as ONE failure looks different (a reject_code, or a
        # failure after connecting) the checks below run normally. Cooldown
        # still escalates either way; only the mint is skipped.
        if self._storm_is_handshake_silence_only():
            logger.info(
                f"Dhan feed: storm looks like Dhan-side handshake silence "
                f"({self._handshake_silence_count} consecutive InvalidMessage/"
                f"timeout failures, no reject_code) — skipping the re-login "
                f"mint, it can't fix a server that never answers."
            )
            log_event(None, "DHAN_FEED_RELOGIN_SKIPPED_HANDSHAKE_SILENCE", {
                "cycle_event_count":       self._cycle_event_count,
                "handshake_silence_count": self._handshake_silence_count,
            })
            return False
        # Data API plan validity is deliberately not checked here; it is
        # managed manually.

        today = datetime.datetime.now(_IST).strftime("%Y-%m-%d")
        if self._forced_relogin_date != today:
            self._forced_relogin_date  = today
            self._forced_relogin_count = 0
        if self._forced_relogin_count >= FORCED_RELOGIN_MAX_PER_DAY:
            return False
        if not self.claim_relogin_slot(FORCED_RELOGIN_DEBOUNCE_S):
            return False
        # Shared ATTEMPT budget (see the heal ledger in dhan_auth).
        # _forced_relogin_count caps DESTRUCTIVE mints and is charged only on
        # success; this gate bounds failed attempts.
        try:
            import dhan_client as _dc
            if not _dc.heal_attempt_allowed("feed_escalation"):
                return False
        except Exception:
            pass
        # Global mint circuit breaker — shared with the watchdog and the reactive
        # heal. Re-minting invalidates the live token, so once too many mints
        # have failed to fix the problem, every healer must stop, not just this
        # one. It alerts once on its own.
        try:
            import dhan_client as _dc
            if not _dc.heal_allowed("feed_escalation"):
                return False
        except Exception:
            pass

        # _forced_relogin_count is NOT incremented here: it caps destructive
        # re-mints, and a failed login destroys nothing (charging it up front
        # lets e.g. an "Invalid TOTP" exhaust the day's escalation budget).
        try:
            import dhan_client as _dc
            _dc.note_heal_attempt("feed_escalation")
        except Exception:
            pass
        logger.warning(
            f"Dhan feed: persistent storm ({self._cycle_event_count} events) — "
            f"forcing a token re-mint "
            f"({self._forced_relogin_count}/{FORCED_RELOGIN_MAX_PER_DAY} successful "
            f"mints used today)."
        )
        log_event(None, "DHAN_FEED_FORCED_RELOGIN", {
            "cycle_event_count": self._cycle_event_count,
            "cooldown_s":        cooldown,
            "mints_used":        self._forced_relogin_count,
            "max_per_day":       FORCED_RELOGIN_MAX_PER_DAY,
            "reject_code":       self._last_reject_code,
        })
        try:
            from routers.auth import perform_dhan_auto_login
            await perform_dhan_auto_login()      # verifies the new token internally
            self._forced_relogin_count += 1
            try:
                import dhan_client as _dc
                _dc.note_heal_result("feed_escalation", True)
            except Exception:
                pass
            # Belt-and-suspenders (the auth watchdog does the same): make sure a
            # still-alive feed thread picks up the just-minted token.
            try:
                self.resubscribe()
            except Exception as exc:
                logger.debug(f"Dhan feed: post-relogin resubscribe no-op ({exc})")
            logger.info("Dhan feed: forced re-login succeeded — retrying feed.")
            try:
                import telegram_alerts as _ta
                await _ta.alert_dhan_login_recovered(
                    "forced re-login triggered by a persistent feed storm"
                )
            except Exception:
                pass
            return True
        except Exception as exc:
            try:
                import dhan_client as _dc
                _dc.note_heal_result("feed_escalation", False, exc)
            except Exception:
                pass
            logger.warning(f"Dhan feed: forced re-login failed: {exc}")
            log_event(None, "DHAN_RELOGIN_FAILED", {
                "attempt":     "feed_escalation",
                "budget_kept": True,
                "error":       str(exc)[:300],
            })
            try:
                import telegram_alerts as _ta
                await _ta.alert_dhan_login_failed(
                    "Forced Dhan re-login (feed storm recovery) FAILED.",
                    context=f"error: {str(exc)[:180]}",
                )
            except Exception:
                pass
            return False

    def _feed_thread_worker(
        self,
        sub_map: Dict[int, str],
        my_gen: int,
        stop_event: threading.Event,
    ):
        """
        Runs in a daemon thread.  Connects MarketFeed and loops:
            while not stopped:
                feed.run_forever()   ← blocks until one WebSocket message
                feed.get_data()      ← decode and return the message
                bridge tick to asyncio event loop
        """
        feed = None
        connected_at = 0.0
        try:
            from dhanhq import MarketFeed
            from dhanhq.dhan_context import DhanContext

            # TLS verification stays on (see the note at the top of the file).

            # ── Build Dhan-native instrument list ─────────────────────────────
            instruments = []
            for sid, exchange in sub_map.items():
                seg = _resolve_segment(exchange, MarketFeed)
                instruments.append((seg, str(sid), MarketFeed.Quote))

            if not instruments:
                return

            ctx  = DhanContext(settings.DHAN_CLIENT_ID, settings.DHAN_ACCESS_TOKEN)
            # Instrumented subclass: identical behaviour plus a decoded
            # server_disconnection() reason in the event log (see
            # _get_instrumented_marketfeed).
            feed = _get_instrumented_marketfeed(MarketFeed)(ctx, instruments)

            # Published so the supervisor side can nudge this socket closed if
            # the thread gets stuck in recv() after a stop/resubscribe.
            self._active_feed  = feed
            connected_at       = time.time()
            self._connected_since = connected_at
            # A brand-new connection has, by definition, not gone stale yet.
            self._stale_alerted = False
            # Baseline for _apply_incremental_resubscribe(). This connection was
            # built from this exact sub_map, so any earlier resubscribe() is moot.
            self._current_sub_map = dict(sub_map)
            self._resub_pending   = False

            logger.info(
                f"Dhan feed thread gen{my_gen}: connected, "
                f"{len(instruments)} instrument(s)"
            )
            log_event(None, "DHAN_FEED_CONNECTED", {
                "instruments": len(instruments),
                "gen": my_gen,
            })

            while not stop_event.is_set() and self._running and self._generation == my_gen:
                try:
                    feed.run_forever()          # blocks until one message
                    data = feed.get_data()      # retrieve decoded payload

                    if data and not stop_event.is_set():
                        self._bridge(self._on_tick(data, my_gen))

                except Exception as tick_exc:
                    if not stop_event.is_set():
                        # Exception class distinguishes auth errors from drops.
                        exc_type = type(tick_exc).__name__
                        # Socket lifetime is the most diagnostic number: ~30–50 ms
                        # means an application-layer rejection (bad token or
                        # connection cap); minutes/hours means a network drop or
                        # idle timeout.
                        lifetime_ms = int((time.time() - connected_at) * 1000)
                        _detail = _describe_close(tick_exc)
                        logger.warning(
                            f"Dhan feed tick error (gen {my_gen}) after "
                            f"{lifetime_ms}ms: [{exc_type}] {tick_exc} "
                            f"{_detail or ''}"
                        )
                        _payload = {
                            "gen":         my_gen,
                            "exc_type":    exc_type,
                            "error":       str(tick_exc),
                            "lifetime_ms": lifetime_ms,
                        }
                        # Dhan's own disconnect reason, if decoded; carried onto
                        # the supervisor for the cycling event/alert.
                        _code = getattr(feed, "last_disconnect_code", None)
                        if _code is not None:
                            _payload["reject_code"]   = _code
                            _payload["reject_reason"] = getattr(
                                feed, "last_disconnect_reason", "")
                            self._last_reject_code   = _code
                            self._last_reject_reason = getattr(
                                feed, "last_disconnect_reason", "")
                        # Classify for the forced-relogin gate: handshake silence
                        # says nothing about our token; anything else is a real
                        # signal that can justify a re-login mint.
                        if _code is None and exc_type in _HANDSHAKE_SILENCE_EXC_TYPES:
                            self._handshake_silence_count += 1
                        else:
                            self._non_handshake_fail_count += 1
                        _payload.update(_detail)
                        log_event(None, "DHAN_FEED_TICK_ERROR", _payload)
                        # ── HTTP 429: Dhan rate-limited this connection. ──────
                        # Mark the flag so run_forever() applies a long backoff
                        # instead of immediately retrying (which causes cycling).
                        err_str = str(tick_exc)
                        if "429" in err_str or "rate limit" in err_str.lower():
                            self._rate_limited_429 = True
                    break   # exit → outer reconnect loop will restart

        except Exception as exc:
            if not stop_event.is_set():
                logger.error(
                    f"Dhan feed thread gen{my_gen} fatal error: {exc}"
                )
        finally:
            # ── Graceful teardown — required, not cosmetic ────────────────────
            # If the MarketFeed is just dropped:
            #   1. no close frame is sent, so Dhan keeps counting the socket
            #      against its per-client WebSocket cap; each retry adds an
            #      orphan until EVERY new connection is killed in ~30 ms, a
            #      self-sustaining storm only a fresh token or restart breaks;
            #   2. MarketFeed.__init__ creates an event loop per instance, so
            #      every reconnect leaks a loop and its sockets/handles.
            # close_connection() sends Dhan's RequestCode-12 disconnect and a
            # real WebSocket close frame, releasing the slot immediately.
            _lifetime_ms = int((time.time() - connected_at) * 1000) if connected_at else 0
            if feed is not None:
                try:
                    feed.close_connection()
                except Exception as exc:
                    logger.debug(
                        f"Dhan feed thread gen{my_gen}: close_connection failed "
                        f"({type(exc).__name__}: {exc}) — socket may already be dead."
                    )
                try:
                    _loop = getattr(feed, "loop", None)
                    if _loop is not None and not _loop.is_closed():
                        _loop.close()
                except Exception:
                    pass
                # MarketFeed.__init__ made its loop this thread's default; clear
                # it so nothing can later touch a closed loop through the
                # thread-local.
                try:
                    asyncio.set_event_loop(None)
                except Exception:
                    pass
                if self._active_feed is feed:
                    self._active_feed = None
            self._connected_since = 0.0

            logger.info(
                f"Dhan feed thread gen{my_gen}: exited after {_lifetime_ms}ms"
            )
            if not stop_event.is_set() and self._running and self._generation == my_gen:
                log_event(None, "DHAN_FEED_DISCONNECTED", {
                    "gen":         my_gen,
                    "lifetime_ms": _lifetime_ms,
                })

    async def _on_tick(self, data: dict, gen: int):
        """
        Process a single decoded tick from the Dhan feed.
        Updates the Dhan-only caches (dhan_ltp_by_sid, dhan_prev_close_by_sid),
        feeds the tick_queue, and broadcasts LTP_UPDATE to all connected
        frontend WebSocket clients. Never writes latest_ticks/prev_close_cache/
        protection_price_cache: those are Zerodha-only (broker isolation).
        """
        if not self._running:
            return
        # Discard ticks from a stale generation (safety — should rarely occur
        # because stop_event gates the thread, but belt-and-braces)
        if gen != self._generation and self._generation > gen:
            return

        recv_ts   = time.time()
        recv_perf = time.perf_counter()     # high-res monotonic; stamped at receipt
        self._last_tick_ts = recv_ts

        # ── 429 recovery: first real tick proves the ban has lifted ───────────
        # Reset the consecutive-429 counter so future disconnections start the
        # exponential backoff schedule from scratch rather than from a high penalty.
        if self._429_consecutive:
            logger.info(
                f"Dhan feed: first tick received after {self._429_consecutive} "
                f"consecutive 429 ban(s) — resetting backoff counter."
            )
            self._429_consecutive = 0

        # ── Cycling recovery: mirrors the 429 recovery above. Only a genuine
        # tick proves the reconnect storm has ended; a clean connect is not
        # enough (it may fail again within a second).
        if self._cycle_event_count:
            _was = self._cycle_event_count
            logger.info(
                f"Dhan feed: first tick received after {_was} "
                f"consecutive cycling event(s) — resetting cycling backoff."
            )
            self._cycle_event_count  = 0
            self._cycle_current_wait = self._CYCLE_WAIT_BASE
            # Re-arm the alert cadence and drop the stale rejection reason, so a
            # future storm alerts immediately and quotes ITS own reason code.
            self._last_cycle_alert_ts = 0.0
            self._last_reject_code    = None
            self._last_reject_reason  = ""
            # Drop the token fingerprint too, so an unrelated later re-mint
            # doesn't look like a fix and shorten the next storm's cooldown.
            self._cycle_token_fp      = None
            self._handshake_silence_count  = 0
            self._non_handshake_fail_count = 0
            log_event(None, "DHAN_FEED_RECOVERED", {"after_cycle_events": _was})
            # Only tell the operator it recovered if we told them it broke.
            if _was >= self._CYCLE_ALERT_AT:
                try:
                    import telegram_alerts as _ta
                    asyncio.create_task(_ta.alert_dhan_feed_recovered(_was))
                except Exception:
                    pass

        # A tick is also proof the feed is not silent — clear any stale flag so
        # the next silence episode alerts again.
        self._stale_alerted = False

        # ── Extract security_id and LTP ───────────────────────────────────────
        # dhanhq MarketFeed SDK (v2+) sends tick dicts with:
        #   "Security Id"  : instrument identifier — capital S, space (NOT security_id)
        #   "LTP"          : last traded price (uppercase)
        # Older / alternate SDK versions use snake_case or camelCase variants;
        # we probe all known forms in priority order.
        sid_raw = (
            data.get("Security Id")     # dhanhq MarketFeed actual key (capital S + space)
            or data.get("security_id")  # legacy / alternate SDK versions
            or data.get("securityId")
            or data.get("SecurityId")
        )
        ltp_raw = (
            data.get("LTP")
            or data.get("ltp")
            or data.get("last_price")
            or data.get("lastTradedPrice")
        )

        if sid_raw is None or ltp_raw is None:
            return

        try:
            token = int(sid_raw)
            ltp   = float(ltp_raw)
        except (ValueError, TypeError):
            return

        if ltp <= 0:
            return

        # ── LTP sanity check ──────────────────────────────────────────────────
        # A large jump vs the last known price suggests a wrong instrument
        # subscription or a corrupted packet; warn before accepting it. The
        # threshold scales with price (utils.is_suspicious_move), since cheap
        # options swing by large percentages on ordinary ticks. Compares against
        # dhan_ltp_by_sid only, never Zerodha's latest_ticks (broker isolation).
        _prev_ltp = app_state.dhan_ltp_by_sid.get(token)
        if _prev_ltp and _prev_ltp > 0:
            _deviation_pct = abs(ltp - _prev_ltp) / _prev_ltp * 100
            if _is_suspicious_move(ltp, _prev_ltp):
                logger.warning(
                    f"Dhan feed: suspicious LTP for security_id {token}: "
                    f"₹{ltp:,.2f} vs last known ₹{_prev_ltp:,.2f} "
                    f"({_deviation_pct:.1f}% deviation) — "
                    f"possible wrong instrument subscription or corrupted packet"
                )
                log_event(None, "SUSPICIOUS_LTP", {
                    "broker":        "dhan",
                    "token":         token,
                    "ltp":           ltp,
                    "prev_ltp":      _prev_ltp,
                    "deviation_pct": round(_deviation_pct, 1),
                })

        # ── Update Dhan-only caches ─────────────────────────────────────────────
        # NEVER write into app_state.latest_ticks: it is Zerodha-keyed and read
        # by order-execution paths without a broker check. A Dhan security_id
        # that numerically collides with a Kite instrument_token would overwrite
        # an unrelated Zerodha instrument's SL/Target price. Dhan prices live
        # ONLY in dhan_ltp_by_sid / dhan_ltp_ts / dhan_prev_close_by_sid;
        # execution code reads prices via app_state.ltp_for_trade(), which
        # branches on broker.
        #
        # The timestamp (time.monotonic()) lets /api/positions evict stale
        # entries and fall back to REST instead of serving an old WS price.
        import time as _time
        app_state.dhan_ltp_by_sid[token] = ltp
        app_state.dhan_ltp_ts[token]     = _time.monotonic()

        # ── Prev-close (Day %) — populated from the Quote tick's Close field ─────
        # Dhan MarketFeed Quote packets include "Close" = previous session close.
        # Stored only in dhan_prev_close_by_sid, never Zerodha's prev_close_cache
        # (same collision risk as above); _broadcast_ltp() reads from it.
        _prev_close_raw = (
            data.get("Close")           # dhanhq Quote: prev session close
            or data.get("close")        # older SDK variant
            or data.get("Prev. Close")  # alternate field name
        )
        if _prev_close_raw:
            try:
                _pc = float(_prev_close_raw)
                if _pc > 0:
                    app_state.dhan_prev_close_by_sid[token] = _pc
            except (ValueError, TypeError):
                pass

        # protection_price_cache is deliberately not written for Dhan ticks: it
        # is unread anywhere, and writing it would only add collision risk.

        # ── Feed into tick_queue for SL/Target evaluation ─────────────────────
        if app_state.tick_queue:
            tick = {
                "instrument_token": token,
                "last_price":       ltp,
                "_source":          "dhan_ws",
                "_received_at":     recv_ts,
                "_perf_recv":       recv_perf,             # high-res monotonic; set at receipt
            }
            try:
                app_state.tick_queue.put_nowait(tick)
            except asyncio.QueueFull:
                pass   # queue is 10 k deep; drop rare overflows rather than block

        # ── Broadcast LTP update to frontend UI ───────────────────────────────
        await self._broadcast_ltp(token, ltp)

    def _bridge(self, coro):
        """Submit a coroutine from the feed thread into the main asyncio event loop."""
        if self._loop:
            asyncio.run_coroutine_threadsafe(coro, self._loop)

    async def _broadcast_ltp(self, token: int, ltp: float):
        """Send LTP_UPDATE to all connected frontend WebSocket clients."""
        try:
            from broadcaster import broadcast
            # Include all known prev_close values so the frontend's
            # usePrevCloseMap() stays populated for Dhan tokens. Sourced from
            # the Dhan-only dhan_prev_close_by_sid (broker isolation).
            prev_data = {
                str(tok): pc
                for tok, pc in app_state.dhan_prev_close_by_sid.items()
            }
            await broadcast({
                "type": "LTP_UPDATE",
                "data": {str(token): ltp},
                "prev_close": prev_data,
            })
        except Exception:
            pass


# ── Module-level singleton ────────────────────────────────────────────────────
dhan_supervisor = DhanTickerSupervisor()
