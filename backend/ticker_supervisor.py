"""
ticker_supervisor.py — Auto-reconnecting Kite WebSocket supervisor.

Architecture:
  KiteTicker runs in its own background thread (threaded=True).
  Tick callbacks use asyncio.run_coroutine_threadsafe() to bridge
  back into the main asyncio event loop via app_state.tick_queue.

  A heartbeat watchdog task detects zombie connections (connected
  but silently dead) and forces a reconnect.

  Exponential backoff with a 60-second cap prevents hammering
  Zerodha's servers after repeated failures.

Race-condition safety:
  1. restart() cancels any in-flight run_forever task before creating a
     new one, so two tasks never fight over self._ticker.
  2. Generation counter: each connection bumps _generation; callbacks
     capture theirs and events from stale instances are discarded (an old
     thread's _on_connect must not touch a replaced self._ticker).
  3. The watchdog is restarted on each run_forever, so they never accumulate.
"""
import asyncio
import datetime
import logging
import time
from typing import Optional

from kiteconnect import KiteTicker
from twisted.internet import reactor
from twisted.python import threadable

import app_state
from metrics import ws_reconnects_total
from config import settings
from database import get_active_instrument_tokens, log_event

logger = logging.getLogger("ticker_supervisor")

# ── Constants ─────────────────────────────────────────────────────────────────
MAX_BACKOFF_SECONDS     = 60
HEARTBEAT_INTERVAL_SEC  = 30    # Check every 30 s
HEARTBEAT_TIMEOUT_SEC   = 90    # If no tick for 90 s during market hours → reconnect

# SUSPICIOUS_LTP rule lives in utils.py so both feeds share it without either
# broker module importing the other.
from utils import is_suspicious_move as _is_suspicious_move


# ── Market-hours helper (IST = UTC+5:30) ──────────────────────────────────────
def _is_market_hours() -> bool:
    """Return True while NSE equity is trading (Mon–Fri 09:15–15:30 IST).

    Used only by the heartbeat (zombie) watchdog. Ends at 15:30 because
    equity ticks stop at the close; a later end makes the watchdog treat
    normal post-close silence as a dead socket and force reconnects.
    """
    ist_now = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
    if ist_now.weekday() >= 5:          # Saturday=5, Sunday=6
        return False
    t = ist_now.time()
    # From 09:15: no live ticks in pre-open.
    return datetime.time(9, 15) <= t < datetime.time(15, 30)


class TickerSupervisor:
    def __init__(self):
        self._ticker: Optional[KiteTicker]    = None
        self._loop:   Optional[asyncio.AbstractEventLoop] = None

        # Task handles — tracked so restart() can cancel the old ones
        self._task:         Optional[asyncio.Task] = None
        self._watchdog_task: Optional[asyncio.Task] = None

        # Generation counter: callbacks with gen != _generation are dropped.
        self._generation: int = 0

        self._reconnect_attempts: int = 0
        self._last_tick_ts:       float = time.time()
        self._running:            bool  = True
        self._auth_failed:        bool  = False   # set True on 403
        self._auth_fail_count:    int   = 0       # consecutive 403s — drives backoff

        # ── Auth-outage evidence (consumed by loops/zerodha_relogin watchdog) ──
        # _auth_fail_since: epoch of the FIRST 403 of the current outage. The
        # durable "token confirmed dead" signal — _auth_failed flickers (the
        # backoff branch clears it each cycle) and can't be sampled reliably.
        self._auth_fail_since:  float = 0.0
        # Debounce so two healers never drive the headless browser at once.
        self._last_relogin_ts:  float = 0.0

        # ── Error deduplication ──────────────────────────────────────────────
        self._last_error_key:          str = ""
        self._consecutive_error_count: int = 0

        # ── Cycling detector ─────────────────────────────────────────────────
        self._connect_times: list = []   # [float] epoch seconds

    # ── Public API ─────────────────────────────────────────────────────────────

    def auth_status(self) -> dict:
        """
        Report CONFIRMED authentication evidence for the current outage.

        Reports facts, not a verdict: a 403 on Zerodha's WebSocket handshake is
        Zerodha saying the token is dead — far stronger than a REST probe that
        timed out. The watchdog acts only on this; treating an unanswered probe
        as death causes re-login flapping.

        Returns {"consecutive_403": int, "dead_for_s": float}. dead_for_s is
        0.0 when there is no active auth outage.
        """
        since = self._auth_fail_since
        return {
            "consecutive_403": self._auth_fail_count,
            "dead_for_s": (time.time() - since) if since > 0.0 else 0.0,
        }

    def claim_relogin_slot(self, min_gap_s: float) -> bool:
        """
        Cooperative debounce for anything that wants to drive a Zerodha
        re-login. Mirrors DhanTickerSupervisor.claim_relogin_slot.

        A Kite login is a ~5-90 s headless Chromium run behind _auto_login_lock;
        two healers together would re-mint a token that was just fixed. First
        claimant wins; the other backs off.

        Single-threaded asyncio callers only — no lock needed.
        """
        now = time.time()
        if now - self._last_relogin_ts < min_gap_s:
            return False
        self._last_relogin_ts = now
        return True

    def restart(self) -> asyncio.Task:
        """Cancel any running supervisor task and start a fresh one.

        Always use this rather than stop() + create_task(run_forever()), which
        leaves two run_forever tasks fighting over self._ticker.
        """
        # Cancel the running run_forever task (CancelledError is raised at
        # its next await point; the task exits cleanly via the except block).
        if self._task and not self._task.done():
            self._task.cancel()
        # Also cancel any lingering watchdog from the previous task.
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()
        self._task = asyncio.create_task(self.run_forever(), name="ticker_supervisor")
        return self._task

    async def run_forever(self):
        """Main coroutine — boot via restart() or as the initial task at startup."""
        self._loop          = asyncio.get_running_loop()
        self._running       = True   # re-arm: stop() sets this False
        self._auth_failed   = False  # clear any previous 403 flag
        self._auth_fail_count = 0    # reset backoff counter
        self._auth_fail_since = 0.0  # restart() follows a successful login

        # Cancel any stale watchdog then start a fresh one for this task lifetime.
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()
        self._watchdog_task = asyncio.create_task(self._heartbeat_watchdog())

        while self._running:
            # ── 403 backoff ──────────────────────────────────────────────────
            # Exponential: 30 s → 60 → 120 → 240 → 480 → 600 s (cap 10 min), so
            # an expired token doesn't cause hundreds of attempts overnight.
            if self._auth_failed:
                self._auth_fail_count += 1
                wait = min(30 * (2 ** (self._auth_fail_count - 1)), 600)
                logger.warning(
                    f"Ticker: 403 Forbidden — access token expired or invalid. "
                    f"Retrying in {wait}s (attempt #{self._auth_fail_count}). "
                    f"Click 'Login Now' to re-authenticate immediately."
                )
                await asyncio.sleep(wait)
                self._auth_failed = False
                continue

            # ── Cycling guard (mirrors dhan_ticker_supervisor) ────────────────
            _now = time.time()
            self._connect_times = [t for t in self._connect_times if _now - t < 60]
            self._connect_times.append(_now)
            if len(self._connect_times) > 10:   # Zerodha tolerance is higher (10 in 60 s)
                _rate = len(self._connect_times)
                logger.warning(
                    f"Ticker: rapid cycling detected "
                    f"({_rate} connects in 60 s) — forcing 30 s cooldown"
                )
                log_event(None, "TICKER_CYCLING", {
                    "connects_in_60s": _rate,
                    "cooldown_s": 30,
                })
                self._connect_times.clear()
                await asyncio.sleep(30)
                continue

            try:
                logger.info("Ticker: connecting…")
                await self._connect_and_monitor()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                wait = min(2 ** self._reconnect_attempts, MAX_BACKOFF_SECONDS)
                logger.error(f"Ticker crashed: {exc}. Reconnecting in {wait}s "
                             f"(attempt #{self._reconnect_attempts + 1})")
                log_event(None, "TICKER_ERROR", {"error": str(exc), "attempt": self._reconnect_attempts})
                app_state.ticker_connected = False
                self._reconnect_attempts += 1
                await asyncio.sleep(wait)

    def stop(self):
        """Signal the supervisor to stop and close the ticker socket."""
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()
        if self._ticker:
            try:
                self._in_reactor(self._ticker.close)
            except Exception:
                pass

    def resubscribe(self):
        """Call after adding a new trade to subscribe its instrument_token."""
        if self._ticker and self._ticker.is_connected():
            tokens = get_active_instrument_tokens()
            if tokens:
                t = self._ticker
                self._in_reactor(t.subscribe, tokens)
                self._in_reactor(t.set_mode, t.MODE_QUOTE, tokens)
                logger.info(f"Ticker: resubscribed to {len(tokens)} tokens")

    @staticmethod
    def _in_reactor(fn, *args, **kwargs):
        """Run a KiteTicker/Twisted call on the reactor thread.

        Twisted is not thread-safe: NEVER call KiteTicker methods directly from
        asyncio code. From another thread the work is only queued, and an idle
        epoll reactor (Linux) may sleep forever without running it, so connect
        silently never happens. callFromThread wakes the reactor. Before the
        reactor's first start, call directly (connect() starts it).
        """
        if reactor.running and not threadable.isInIOThread():
            reactor.callFromThread(fn, *args, **kwargs)
        else:
            fn(*args, **kwargs)

    # ── Internal ───────────────────────────────────────────────────────────────

    async def _connect_and_monitor(self):
        if not settings.KITE_ACCESS_TOKEN:
            logger.warning("Ticker: no access token yet. Waiting 10 s…")
            await asyncio.sleep(10)
            return

        # ── Kill the old ticker thread ────────────────────────────────────────
        if self._ticker:
            try:
                self._in_reactor(self._ticker.close)
            except Exception:
                pass
            self._ticker = None
            await asyncio.sleep(0.3)   # give the old thread time to fully exit

        # ── Bump generation BEFORE binding callbacks ──────────────────────────
        # Callbacks from the old ticker now carry a stale generation and are dropped.
        self._generation += 1
        my_gen = self._generation

        self._ticker = KiteTicker(
            api_key=settings.KITE_API_KEY,
            access_token=settings.KITE_ACCESS_TOKEN,
            reconnect=False,   # Supervisor owns ALL retry logic
        )

        # Bind generation-tagged lambdas so stale callbacks self-identify
        self._ticker.on_connect = lambda ws, r:    self._on_connect(ws, r, my_gen)
        self._ticker.on_ticks   = lambda ws, t:    self._on_ticks(ws, t, my_gen)
        self._ticker.on_error   = lambda ws, c, r: self._on_error(ws, c, r, my_gen)
        self._ticker.on_close   = lambda ws, c, r: self._on_close(ws, c, r, my_gen)

        # threaded=True: KiteTicker runs its own WebSocket thread
        self._in_reactor(self._ticker.connect, threaded=True)

        # Wait up to 8 s for the handshake to complete
        connected = False
        for _ in range(80):   # 80 × 0.1 s = 8 s
            await asyncio.sleep(0.1)
            if not self._running:
                return
            ticker = self._ticker
            if ticker is None:
                return   # cancelled by another call
            if ticker.is_connected():
                connected = True
                break
            if self._auth_failed:
                return   # 403 detected mid-handshake

        if not connected:
            raise ConnectionError("Ticker did not connect within 8 s")

        # Hold this coroutine alive while the ticker thread runs
        while self._running:
            ticker = self._ticker
            if ticker is None or not ticker.is_connected():
                break
            await asyncio.sleep(1)

        if self._running:
            raise ConnectionError("Ticker disconnected")

    # ── Callbacks (all accept gen — discard if stale) ─────────────────────────

    def _on_connect(self, ws, response, gen: int):
        if gen != self._generation:
            logger.debug(f"Stale _on_connect ignored (gen {gen} vs current {self._generation})")
            return
        tokens = get_active_instrument_tokens()
        if tokens:
            self._ticker.subscribe(tokens)
            self._ticker.set_mode(self._ticker.MODE_QUOTE, tokens)
        app_state.ticker_connected    = True
        app_state.ticker_reconnect_count += 1
        ws_reconnects_total.inc()
        self._reconnect_attempts  = 0
        self._auth_failed         = False
        self._auth_fail_count     = 0
        self._auth_fail_since     = 0.0   # outage over — stop reporting dead_for_s
        self._last_error_key      = ""
        self._consecutive_error_count = 0
        logger.info(f"Ticker: connected (gen {gen}). Monitoring {len(tokens)} instrument(s).")
        log_event(None, "TICKER_CONNECTED", {"tokens": tokens})
        self._last_tick_ts = time.time()
        self._bridge(self._broadcast_system_status())

    def _on_ticks(self, ws, ticks, gen: int):
        if gen != self._generation:
            return   # stale — discard silently
        recv_ts   = time.time()             # wall-clock timestamp for the batch
        recv_perf = time.perf_counter()     # high-res monotonic for latency measurement
        self._last_tick_ts = recv_ts
        for tick in ticks:
            # Stamp for tick-to-trigger latency; perf_counter, because
            # time.time() can have ~1 ms granularity.
            tick["_received_at"] = recv_ts
            tick["_perf_recv"]   = recv_perf
            self._bridge(app_state.tick_queue.put(tick))
            token = tick.get("instrument_token")
            if token:
                ohlc       = tick.get("ohlc") or {}
                prev_close = ohlc.get("close")
                ltp        = tick.get("last_price")
                if prev_close and ltp and prev_close > 0:
                    app_state.prev_close_cache[token] = float(prev_close)
                    app_state.day_change_cache[token] = round(
                        (ltp - prev_close) / prev_close * 100, 2
                    )
                # Pre-compute market protection prices so order placement never
                # needs to multiply ltp at trigger-fire time.
                if ltp:
                    pct = settings.MARKET_PROTECTION_PCT
                    app_state.protection_price_cache[token] = {
                        "BUY":  round(ltp * (1 + pct / 100), 1),
                        "SELL": round(ltp * (1 - pct / 100), 1),
                    }

                # ── LTP sanity check + latest_ticks update ────────────────────
                # Update latest_ticks immediately (don't wait for the queue).
                # Warn on an implausible jump vs the previous price — a sign of
                # a wrong-instrument subscription (e.g. a Dhan security_id fed
                # to KiteTicker).
                if ltp and ltp > 0:
                    _prev = app_state.latest_ticks.get(token)
                    if _prev and _prev > 0:
                        _dev_pct = abs(ltp - _prev) / _prev * 100
                        # Thresholds scale with price (utils.is_suspicious_move):
                        # cheap options move huge percentages on normal ticks.
                        if _is_suspicious_move(ltp, _prev):
                            logger.warning(
                                f"Ticker: suspicious LTP for token {token}: "
                                f"₹{ltp:,.2f} vs last known ₹{_prev:,.2f} "
                                f"({_dev_pct:.1f}% deviation) — "
                                f"possible wrong instrument subscription"
                            )
                            log_event(None, "SUSPICIOUS_LTP", {
                                "broker":        "zerodha",
                                "token":         token,
                                "ltp":           ltp,
                                "prev_ltp":      _prev,
                                "deviation_pct": round(_dev_pct, 1),
                            })
                    app_state.latest_ticks[token] = ltp

        if ticks:
            ltp_data = {
                str(t["instrument_token"]): t["last_price"]
                for t in ticks
                if t.get("instrument_token") and "last_price" in t
            }
            if ltp_data:
                self._bridge(self._broadcast_ltp(ltp_data))

    def _on_error(self, ws, code, reason, gen: int):
        if gen != self._generation:
            logger.debug(f"Stale _on_error ignored (gen {gen} vs {self._generation}): [{code}]")
            return
        app_state.ticker_connected = False
        error_key = f"{code}|{str(reason)}"

        if error_key == self._last_error_key:
            self._consecutive_error_count += 1
            if self._consecutive_error_count % 10 == 0:
                log_event(None, "TICKER_WS_ERROR", {
                    "code": code, "reason": str(reason),
                    "note": f"repeated {self._consecutive_error_count}x (suppressing duplicates)",
                })
                logger.warning(
                    f"Ticker error (repeated {self._consecutive_error_count}x): [{code}] {reason}"
                )
            else:
                logger.warning(f"Ticker error (repeat #{self._consecutive_error_count}): [{code}] {reason}")
        else:
            if self._consecutive_error_count > 1:
                log_event(None, "TICKER_WS_ERROR", {
                    "code": self._last_error_key.split("|")[0],
                    "reason": "|".join(self._last_error_key.split("|")[1:]),
                    "note": f"error resolved after {self._consecutive_error_count} occurrences",
                })
            self._last_error_key = error_key
            self._consecutive_error_count = 1
            log_event(None, "TICKER_WS_ERROR", {"code": code, "reason": str(reason)})
            logger.error(f"Ticker error: [{code}] {reason}")

        # 403 = invalid/expired token — back off instead of hammering Zerodha
        if code == 403 or "403" in str(reason) or "Forbidden" in str(reason):
            self._auth_failed = True
            # Stamp the start of the outage exactly once, so dead_for_s measures
            # the real outage and not the time since the latest retry.
            if self._auth_fail_since == 0.0:
                self._auth_fail_since = time.time()
                log_event(None, "ZERODHA_TOKEN_LOST", {
                    "code": code, "reason": str(reason)[:200],
                })
            logger.warning("Ticker: 403 Forbidden — access token expired. "
                           "Auth watchdog will attempt an unattended re-login; "
                           "click 'Login Now' to re-authenticate immediately.")
            try:
                if self._ticker:
                    self._in_reactor(self._ticker.close)
            except Exception:
                pass

    def _on_close(self, ws, code, reason, gen: int):
        if gen != self._generation:
            return   # stale — discard silently
        logger.warning(f"Ticker closed: [{code}] {reason}")
        app_state.ticker_connected = False

    async def _heartbeat_watchdog(self):
        """Detects zombie connections (connected but silently dead) and reconnects."""
        while self._running:
            await asyncio.sleep(HEARTBEAT_INTERVAL_SEC)
            if not app_state.ticker_connected:
                continue
            # Outside NSE market hours reset the clock — no ticks expected.
            if not _is_market_hours():
                self._last_tick_ts = time.time()
                continue
            # No subscribed instruments → no ticks ever → treat as alive.
            tokens = get_active_instrument_tokens()
            if not tokens:
                self._last_tick_ts = time.time()
                continue
            silence = time.time() - self._last_tick_ts
            if silence > HEARTBEAT_TIMEOUT_SEC:
                logger.warning(f"Ticker: no tick for {silence:.0f}s — forcing reconnect")
                log_event(None, "TICKER_ZOMBIE_DETECTED", {"silence_seconds": silence})
                if self._ticker:
                    try:
                        self._in_reactor(self._ticker.close)
                    except Exception:
                        pass

    def _bridge(self, coro):
        """Submit a coroutine from a non-async thread into the main event loop."""
        if self._loop:
            asyncio.run_coroutine_threadsafe(coro, self._loop)

    async def _broadcast_ltp(self, ltp_data: dict):
        from broadcaster import broadcast
        prev_data = {
            str(tok): pc
            for tok, pc in app_state.prev_close_cache.items()
            if str(tok) in ltp_data
        }
        await broadcast({"type": "LTP_UPDATE", "data": ltp_data, "prev_close": prev_data})

    async def _broadcast_system_status(self):
        from broadcaster import broadcast
        await broadcast({
            "type": "SYSTEM",
            "data": {
                "ticker_connected": app_state.ticker_connected,
                "reconnect_count":  app_state.ticker_reconnect_count,
            },
        })


# ── Module-level singleton ────────────────────────────────────────────────────
supervisor = TickerSupervisor()
