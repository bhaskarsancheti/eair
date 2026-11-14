"""
loops/health.py — Health monitor loop + health-findings helper.

_compute_health_findings  — pure-logic check shared by loop and /api/debug/summary.
_health_monitor_loop      — samples every 15 min, persists to DB, Telegram alerts on new criticals.
"""
from db_models import OPEN_TRADE_STATUSES  # [2026-10-06 C1]
import asyncio
import logging

import app_state
import telegram_alerts
from config import settings
from database import (
    get_all_active_trades,
    get_all_monitor_trades,
    save_health_snapshot,
)

logger = logging.getLogger("background.health")


_alerted_health_issues: set = set()


def _compute_health_findings() -> list:
    """
    Pure-logic health check used by both _health_monitor_loop and the
    /api/debug/summary route.  Returns [{level, category, message}, ...].
    """
    findings = []

    def _add(level, cat, msg):
        findings.append({"level": level, "category": cat, "message": msg})

    if settings.KITE_ACCESS_TOKEN:
        _add("ok", "Auth", "Access token is present")
    else:
        _add("critical", "Auth", "No access token — Kite feed is disconnected.")

    if app_state.ticker_connected:
        _add("ok", "Feed", f"Ticker WebSocket is live (reconnect count: {app_state.ticker_reconnect_count})")
    else:
        level = "critical" if not settings.KITE_ACCESS_TOKEN else "warning"
        _add(level, "Feed", "Ticker WebSocket is offline — no live price feed or SL monitoring.")

    try:
        trade_map = {t.id: t for t in get_all_active_trades()}
        for t in get_all_monitor_trades():
            trade_map[t.id] = t
        active_trades = sorted(trade_map.values(), key=lambda t: t.id)
        if active_trades:
            no_sl = [t for t in active_trades
                     if t.status in OPEN_TRADE_STATUSES and not t.sl_price and not t.trailing_sl_price]
            for t in no_sl:
                _add("critical", "Risk",
                     f"Trade #{t.id} {t.tradingsymbol} MONITORING with NO stop-loss — unprotected!")
            if not no_sl:
                monitoring = [t for t in active_trades if t.status in OPEN_TRADE_STATUSES]
                if monitoring:
                    _add("ok", "Risk", f"All {len(monitoring)} MONITORING trade(s) have a stop-loss")
    except Exception as exc:
        _add("warning", "Trades", f"Trade health check error: {exc}")

    return findings


async def _health_monitor_loop():
    """
    Samples system health every 15 minutes, persists a snapshot to DB,
    and sends a Telegram alert when NEW critical issues are detected.
    """
    global _alerted_health_issues
    logger.info("Health monitor: started (15-min sampling).")
    await asyncio.sleep(60)
    while True:
        try:
            findings   = _compute_health_findings()
            n_critical = sum(1 for f in findings if f["level"] == "critical")
            n_warning  = sum(1 for f in findings if f["level"] == "warning")
            # Pass the list directly — save_health_snapshot() serialises it internally.
            # Previously a pre-serialised JSON string was passed, causing double-encoding
            # on write and a wrong-type string on read back.
            issues_list = [
                f["message"] for f in findings if f["level"] in ("critical", "warning")
            ]
            score = max(0, 100 - n_critical * 20 - n_warning * 5)
            save_health_snapshot(score, n_critical, n_warning, issues_list)

            critical_msgs = [f["message"] for f in findings if f["level"] == "critical"]
            new_critical  = [m for m in critical_msgs if m not in _alerted_health_issues]
            if new_critical:
                asyncio.create_task(telegram_alerts.alert_health_critical(score, new_critical))
                _alerted_health_issues.update(new_critical)
            current_set = set(critical_msgs)
            _alerted_health_issues &= current_set

            if hasattr(_health_monitor_loop, "_last_reconnect"):
                delta = app_state.ticker_reconnect_count - _health_monitor_loop._last_reconnect
                if delta >= 3:
                    asyncio.create_task(telegram_alerts.alert_ticker_storm(delta, 900))
            _health_monitor_loop._last_reconnect = app_state.ticker_reconnect_count

        except Exception as exc:
            logger.warning(f"Health monitor error (non-fatal): {exc}")

        await asyncio.sleep(15 * 60)
