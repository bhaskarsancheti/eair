"""
loops/day_close_sl.py — EOD Check: daily scheduled SL evaluation.

Design
──────
When a trade has day_close_sl_enabled=1, the intraday SL tick evaluation is
bypassed in engine/_impl.py.  Instead this loop:

  1. Wakes every 60 s.
  2. For every MONITORING/PARTIAL_EXIT trade with day_close_sl_enabled=1,
     checks whether the current IST time has reached (or passed) the trade's
     configured day_close_sl_time today.
  3. If LTP is at or beyond the SL at that moment → fires an immediate exit
     via the engine's _fire_exit() function (same path as intraday triggers).
  4. Each check is recorded once per (trade_id, calendar_date) so a server
     restart after the check window still catches up for today without
     double-firing.

Catch-up:
  If the server is offline at 15:20 and restarts at 15:25, the loop runs
  the check immediately on the next iteration (≤ 60 s) because
  current_time (15:25) > check_time (15:20) and today's check has not
  been recorded yet.

Market-hours gate:
  Requires day-of-week Mon–Fri only.  No NSE holiday list — if the server
  runs and market data is active, the check fires; if the server is down,
  it catches up on next startup (same-day only).
"""
import asyncio
import datetime
import logging
import time
from typing import Tuple

import app_state
from broker_interface import BrokerIsolationError, token_for
from database import get_all_active_trades, log_event

logger = logging.getLogger("day_close_sl")

_IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

# (trade_id, "YYYY-MM-DD") → True once the check has been run for that day
_checked: dict = {}


def clear_eod_checked(trade_id: int) -> None:
    """
    Remove all cached check entries for this trade so the loop re-evaluates
    it on the NEXT 60-second cycle.

    Call this whenever EOD settings change (enable, disable, or time change)
    so that a user switching from 15:20 → 15:29 isn't silently skipped because
    the 15:20 catch-up already marked today's check as done.
    """
    global _checked
    _checked = {k: v for k, v in _checked.items() if k[0] != trade_id}
    logger.debug(f"[DayCloseSL] Cleared _checked cache for trade #{trade_id}")


def _ist_now() -> datetime.datetime:
    return datetime.datetime.now(_IST)


async def _check_trade(trade) -> None:
    """Evaluate one trade at its EOD check time."""
    try:
        # ── 1. Fetch LTP ──────────────────────────────────────────────────
        # [2026-08-21 broker-isolation fix] Was a raw, broker-blind
        # app_state.latest_ticks.get(trade.instrument_token) — for a Dhan
        # trade this either missed entirely or, on a numeric collision with a
        # live Kite instrument_token, silently used an unrelated Zerodha
        # instrument's price to decide this EOD forced-close. Same
        # falsy-value REST-fallback behaviour preserved below.
        try:
            ltp = app_state.ltp_for_trade(token_for(trade.instrument_token, trade.broker))
        except BrokerIsolationError:
            ltp = None
        if not ltp or ltp <= 0:
            # REST fallback via broker adapter
            try:
                broker_name = (getattr(trade, "broker", None) or "zerodha").lower()
                broker      = app_state.broker_registry.get(broker_name)
                if broker and broker.is_connected():
                    ltp = broker.get_ltp(trade.exchange, trade.tradingsymbol)
            except Exception:
                pass

        if not ltp or ltp <= 0:
            logger.warning(
                f"[DayCloseSL] Trade #{trade.id} ({trade.tradingsymbol}): "
                "no LTP available — skipping check"
            )
            log_event(trade.id, "DAY_CLOSE_SL_CHECK", {
                "symbol":   trade.tradingsymbol,
                "sl_price": float(trade.sl_price or 0),
                "ltp":      None,
                "result":   "SKIP_NO_LTP",
            })
            return

        # ── 2. Determine effective SL ─────────────────────────────────────
        effective_sl = float(trade.trailing_sl_price or trade.sl_price or 0)
        if not effective_sl:
            logger.info(
                f"[DayCloseSL] Trade #{trade.id} ({trade.tradingsymbol}): "
                "no SL configured — skipping"
            )
            return

        # ── 3. Evaluate trigger ───────────────────────────────────────────
        triggered = (
            (trade.direction == "BUY"  and ltp <= effective_sl) or
            (trade.direction == "SELL" and ltp >= effective_sl)
        )

        log_event(trade.id, "DAY_CLOSE_SL_CHECK", {
            "symbol":       trade.tradingsymbol,
            "direction":    trade.direction,
            "ltp":          ltp,
            "sl_price":     effective_sl,
            "check_time":   trade.day_close_sl_time,
            "triggered":    triggered,
        })

        if not triggered:
            logger.info(
                f"[DayCloseSL] {trade.tradingsymbol} #{trade.id}: "
                f"LTP ₹{ltp} — above SL ₹{effective_sl}, holding position"
            )
            return

        # ── 4. Fire exit ──────────────────────────────────────────────────
        logger.warning(
            f"[DayCloseSL] {trade.tradingsymbol} #{trade.id}: "
            f"LTP ₹{ltp} triggered SL ₹{effective_sl} at EOD check — firing exit"
        )
        from broadcaster import broadcast_log
        await broadcast_log(
            "DAY_CLOSE_SL_TRIGGERED",
            f"{trade.tradingsymbol}: EOD SL triggered ₹{ltp} ≤ SL ₹{effective_sl} "
            f"(check at {trade.day_close_sl_time} IST)",
            level="WARNING",
            trade_id=trade.id,
        )
        from synthetic_engine import _fire_exit
        exit_dir = "SELL" if trade.direction == "BUY" else "BUY"
        await _fire_exit(
            trade, ltp, "SL_TRIGGERED", exit_dir,
            time.time(), time.perf_counter(),
        )

    except Exception as exc:
        logger.error(f"[DayCloseSL] Trade #{trade.id} check error: {exc}")


async def run_day_close_sl_loop() -> None:
    """
    Background task: wakes every 60 s and runs EOD SL checks for eligible trades.
    Registered in main.py alongside other background loops.
    """
    global _checked
    logger.info("Day Close SL loop started")

    while not app_state.shutdown_requested:
        try:
            now      = _ist_now()
            today    = now.strftime("%Y-%m-%d")

            # Only run Monday–Friday (weekday() 0=Mon, 4=Fri)
            if now.weekday() < 5:
                trades = get_all_active_trades()
                eod_trades = [
                    t for t in trades
                    if bool(getattr(t, "day_close_sl_enabled", 0))
                    and getattr(t, "day_close_sl_time", None)
                    and t.status in ("MONITORING", "PARTIAL_EXIT")
                ]

                for trade in eod_trades:
                    already_key: Tuple = (trade.id, today)
                    if already_key in _checked:
                        continue  # already checked today

                    try:
                        # F6c: take only the first two parts so "HH:MM:SS"
                        # (returned by some browsers) doesn't raise ValueError
                        # on the 2-variable unpack and silently skip the trade.
                        _parts = trade.day_close_sl_time.split(":")
                        check_h, check_m = int(_parts[0]), int(_parts[1])
                    except (ValueError, AttributeError, IndexError):
                        logger.warning(
                            f"[DayCloseSL] Trade #{trade.id}: invalid "
                            f"day_close_sl_time={trade.day_close_sl_time!r}"
                        )
                        continue

                    check_dt = now.replace(
                        hour=check_h, minute=check_m,
                        second=0, microsecond=0,
                    )
                    if now >= check_dt:
                        # Mark before awaiting so a crash doesn't double-fire
                        _checked[already_key] = True
                        logger.info(
                            f"[DayCloseSL] Running check: trade #{trade.id} "
                            f"({trade.tradingsymbol}) at {now.strftime('%H:%M')} IST "
                            f"(configured {trade.day_close_sl_time})"
                        )
                        await _check_trade(trade)

                # Evict stale dates — keep only today's entries
                _checked = {k: v for k, v in _checked.items() if k[1] == today}

        except Exception as exc:
            logger.warning(f"[DayCloseSL] Loop error (non-fatal): {exc}")

        await asyncio.sleep(60)

    logger.info("Day Close SL loop stopped")
