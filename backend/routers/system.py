"""
routers/system.py — Minimal system endpoints: frontend, health check, WebSocket.

Routes:
    GET /           — serve index.html
    GET /api/health — JSON health status
    WS  /ws         — real-time push to connected frontend tabs

WebSocket auth:
    When TERMINAL_PASSWORD is set the WS endpoint requires authentication.
    Browsers send the kt_auth session cookie automatically on the upgrade
    request (same-origin), so normal browser tabs need no change.
    API clients (scripts, MCP tools) pass ?token=<jwt> as a query param.
    Unauthorised connections receive close code 4003 (Policy Violation).
"""
from db_models import OPEN_TRADE_STATUSES
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Query
from fastapi.responses import HTMLResponse

import app_state
import kite_client
import dhan_instruments
from auth import _verify_jwt, _is_valid_session, _AUTH_COOKIE
from config import settings
# active_trade_count is served from app_state (no DB query needed)

router = APIRouter()

STATIC_DIR = Path(__file__).parent.parent / "static"


# ── Frontend ──────────────────────────────────────────────────────────────────

@router.get("/", response_class=HTMLResponse)
async def serve_frontend():
    index = STATIC_DIR / "index.html"
    return HTMLResponse(index.read_text(encoding="utf-8"))


# ── Health ────────────────────────────────────────────────────────────────────

_BROKER_DISPLAY = {"zerodha": "Zerodha", "dhan": "Dhan"}


@router.get("/api/health")
async def health():
    # Rich per-broker status so the System tab needn't cross-reference other
    # UI state (which may not have loaded yet).
    brokers_status = {}
    for name, b in app_state.broker_registry.items():
        try:
            connected = b.is_connected()
        except Exception:
            connected = False
        # has_credentials = at least one credential env-var is set for this broker
        if name == "dhan":
            has_creds = bool(settings.DHAN_CLIENT_ID and settings.DHAN_ACCESS_TOKEN)
        else:
            has_creds = bool(settings.KITE_API_KEY and settings.KITE_ACCESS_TOKEN)
        brokers_status[name] = {
            "connected":       connected,
            "has_credentials": has_creds,
            "display_name":    _BROKER_DISPLAY.get(name, name.capitalize()),
        }
    return {
        "ticker_connected":          app_state.ticker_connected,
        "active_trades":             app_state.active_trade_count,  # in-memory counter
        "access_token_configured":   bool(settings.KITE_ACCESS_TOKEN),
        "api_key_configured":        bool(settings.KITE_API_KEY),
        "telegram_configured":       bool(settings.TELEGRAM_BOT_TOKEN and settings.TELEGRAM_CHAT_ID),
        "dhan_instruments_loaded":   dhan_instruments.instrument_count(),
        "active_broker":             app_state.active_broker_name,
        "brokers":                   brokers_status,
        "schema_migration_failed":   bool(getattr(app_state, "schema_migration_failed", False)),
    }


# ── WebSocket ─────────────────────────────────────────────────────────────────

@router.websocket("/ws")
async def websocket_endpoint(
    ws: WebSocket,
    token: Optional[str] = Query(None),
):
    """
    Real-time push channel to all connected frontend tabs.

    Auth (when TERMINAL_PASSWORD is set):
      • Browser path  — session cookie sent automatically on the upgrade
      • API/script    — pass ?token=<jwt> as a query param
      Unauthorised connections receive close code 4003 (Policy Violation)
      so that the frontend reconnect loop stops rather than retrying forever.
    """
    # ── Auth guard ────────────────────────────────────────────────────────────
    if settings.TERMINAL_PASSWORD:
        cookie = ws.cookies.get(_AUTH_COOKIE, "")
        jwt_ok = bool(
            token
            and settings.TERMINAL_JWT_SECRET
            and _verify_jwt(token, settings.TERMINAL_JWT_SECRET)
        )
        if not _is_valid_session(cookie) and not jwt_ok:
            # Close before accept: Starlette auto-accepts and sends close frame.
            await ws.close(code=4003)
            return

    await ws.accept()
    app_state.connected_ws_clients.add(ws)
    # Read timeout so dead/half-open connections are evicted: after an idle
    # window we ping; a second silent window closes the socket. Healthy clients
    # send periodic frames and never hit it.
    import asyncio as _asyncio
    _IDLE_TIMEOUT = 35.0   # seconds with no inbound frame before we probe
    try:
        while True:
            try:
                await _asyncio.wait_for(ws.receive_text(), timeout=_IDLE_TIMEOUT)
            except _asyncio.TimeoutError:
                # Probe the client; if the socket is dead this raises and we
                # fall through to the finally block to clean up.
                try:
                    await ws.send_json({"type": "PING"})
                except Exception:
                    break
    except WebSocketDisconnect:
        pass
    except Exception:
        # Any unexpected socket error -> drop the client cleanly.
        pass
    finally:
        app_state.connected_ws_clients.discard(ws)


# ═══════════════════════════════════════════════════════════════════════════
# Debug / Diagnostic & Admin endpoints
# ═══════════════════════════════════════════════════════════════════════════

import asyncio
import datetime
import json
import logging as _logging
from pathlib import Path as _Path

from fastapi import HTTPException as _HTTPException
# Routes below raise plain HTTPException — keep this import.
from fastapi import HTTPException
from fastapi.responses import PlainTextResponse

import app_state as _app_state_dbg
import kite_client as _kite_client_dbg
from broker_interface import BrokerIsolationError as _BrokerIsolationError_dbg, token_for as _token_for_dbg
from broadcaster import broadcast_log as _broadcast_log_dbg
from config import settings as _settings_dbg
from database import (
    log_event as _log_event_dbg,
    get_all_trades as _get_all_trades_dbg,
    get_all_active_trades as _get_all_active_trades_dbg,
    get_all_monitor_trades as _get_all_monitor_trades_dbg,
    get_recent_logs as _get_recent_logs_dbg,
    get_pending_orders as _get_pending_orders_dbg,
    get_completed_orders_for_slippage as _get_completed_orders_dbg,
    get_todays_closed_trades as _get_todays_closed_trades_dbg,
    get_health_trend as _get_health_trend_dbg,
)
from dhan_ticker_supervisor import dhan_supervisor as _dhan_supervisor_dbg

_logger_dbg = _logging.getLogger('routers.system.debug')
_LOG_DIR_DBG  = _Path(__file__).parent.parent / 'logs'
_LOG_FILE_DBG = _LOG_DIR_DBG / 'server.log'
# ── Debug / Diagnostic Report ─────────────────────────────────────────────────

@router.get("/api/debug/report", response_class=PlainTextResponse)
async def debug_report():
    """Returns a plain-text Markdown diagnostic snapshot of the terminal's live state."""
    lines = []
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    lines.append("# Kite Terminal — Debug Report")
    lines.append(f"Generated : {now}")
    lines.append("")

    # Section 1: System Health
    lines.append("=" * 68)
    lines.append("## Section 1 — System Health")
    lines.append("=" * 68)
    lines.append("")
    try:
        ticker_ok      = _app_state_dbg.ticker_connected
        token_ok       = bool(_settings_dbg.KITE_ACCESS_TOKEN)
        api_key_ok     = bool(_settings_dbg.KITE_API_KEY)
        ltp_count      = len(_app_state_dbg.latest_ticks)
        reconnect_cnt  = _app_state_dbg.ticker_reconnect_count

        try:
            _get_recent_logs_dbg(1)
            db_ok  = True
            db_err = ""
        except Exception as db_exc:
            db_ok  = False
            db_err = str(db_exc)

        lines.append(f"  Ticker Connected     : {'✅ YES' if ticker_ok else '❌ NO'}")
        lines.append(f"  Ticker Reconnects    : {reconnect_cnt}")
        lines.append(f"  Access Token Present : {'✅ YES' if token_ok else '❌ NO'}")
        lines.append(f"  API Key Present      : {'✅ YES' if api_key_ok else '❌ NO'}")
        lines.append(f"  Database OK          : {'✅ YES' if db_ok else f'❌ ERROR — {db_err}'}")
        lines.append(f"  Live LTP Cache Size  : {ltp_count} instruments subscribed")
    except Exception as exc:
        lines.append(f"  ⚠ Section 1 failed: {exc}")
    lines.append("")

    # Section 2: Active Monitor State
    lines.append("=" * 68)
    lines.append("## Section 2 — Active Monitor State")
    lines.append("=" * 68)
    lines.append("")
    active_trades = []
    try:
        trade_map = {t.id: t for t in _get_all_active_trades_dbg()}
        for t in _get_all_monitor_trades_dbg():
            trade_map[t.id] = t
        active_trades = sorted(trade_map.values(), key=lambda t: t.id)

        if not active_trades:
            lines.append("  No active trades found.")
        else:
            lines.append(f"  Total active trades: {len(active_trades)}")
            lines.append("")
            for t in active_trades:
                target_str     = f"₹{t.target_price:.2f}"      if t.target_price      else "Not set"
                sl_str         = f"₹{t.sl_price:.2f}"          if t.sl_price          else "Not set"
                trail_str      = f"₹{t.trailing_sl_price:.2f}" if t.trailing_sl_price else "Not set"
                eff_sl         = t.trailing_sl_price if t.trailing_sl_price else t.sl_price
                eff_sl_str     = f"₹{eff_sl:.2f}" if eff_sl else "Not set"
                lines.append(f"  ### Trade #{t.id} — {t.tradingsymbol} [{t.status}]")
                lines.append(f"    Ref          : {t.trade_ref}")
                lines.append(f"    Direction    : {t.direction}  |  Product: {t.product}")
                lines.append(f"    Quantity     : {t.quantity}")
                lines.append(f"    Entry Price  : ₹{t.entry_price:.2f}")
                lines.append(f"    Target       : {target_str}")
                lines.append(f"    SL           : {sl_str}")
                lines.append(f"    Trailing SL  : {trail_str}")
                lines.append(f"    Effective SL : {eff_sl_str}")
                lines.append(f"    Token        : {t.instrument_token}")
                lines.append(f"    Created      : {t.created_at}")
                lines.append("")
    except Exception as exc:
        lines.append(f"  ⚠ Section 2 failed: {exc}")
        lines.append("")

    # Section 3: Recent Logs
    lines.append("=" * 68)
    lines.append("## Section 3 — Recent Logs (last 100, oldest → newest)")
    lines.append("=" * 68)
    lines.append("")
    try:
        logs = list(reversed(_get_recent_logs_dbg(100)))
        if not logs:
            lines.append("  No logs found.")
        else:
            for log in logs:
                trade_part   = f" | trade={log['trade_id']}" if log["trade_id"] else ""
                payload_part = f" | {log['payload']}"        if log["payload"]  else ""
                lines.append(f"  [{log['logged_at']}] {log['event_type']}{trade_part}{payload_part}")
    except Exception as exc:
        lines.append(f"  ⚠ Section 3 failed: {exc}")
    lines.append("")

    # Section 4: Data Integrity Audit
    lines.append("=" * 68)
    lines.append("## Section 4 — Data Integrity Audit")
    lines.append("=" * 68)
    lines.append("")
    try:
        failures = []

        for t in active_trades:
            label  = f"Trade #{t.id} ({t.tradingsymbol} {t.direction})"
            # Broker-checked lookup: a raw latest_ticks read is wrong for Dhan
            # trades (and could show another instrument's price on an id collision).
            try:
                ltp = _app_state_dbg.ltp_for_trade(
                    _token_for_dbg(t.instrument_token, getattr(t, "broker", "zerodha") or "zerodha")
                )
            except _BrokerIsolationError_dbg:
                ltp = None
            eff_sl = t.trailing_sl_price if t.trailing_sl_price else t.sl_price

            if ltp is None:
                failures.append(
                    f"  ⚠  {label}: No live tick in cache — "
                    f"P&L cannot be verified (token {t.instrument_token} not subscribed?)."
                )
            elif ltp == 0:
                failures.append(f"  ⚠  {label}: LTP is ₹0.00 — stale tick or token mismatch.")

            if t.direction == "BUY":
                if t.sl_price is not None and not t.trailing_sl_price:
                    if t.sl_price >= t.entry_price:
                        failures.append(
                            f"  ❌ {label}: SL ₹{t.sl_price:.2f} ≥ Entry ₹{t.entry_price:.2f} "
                            f"[BUY risk bounds violated]"
                        )
                if t.target_price is not None and t.target_price <= t.entry_price:
                    failures.append(
                        f"  ❌ {label}: Target ₹{t.target_price:.2f} ≤ Entry ₹{t.entry_price:.2f} "
                        f"[BUY risk bounds violated]"
                    )
            elif t.direction == "SELL":
                if t.sl_price is not None and not t.trailing_sl_price:
                    if t.sl_price <= t.entry_price:
                        failures.append(
                            f"  ❌ {label}: SL ₹{t.sl_price:.2f} ≤ Entry ₹{t.entry_price:.2f} "
                            f"[SELL risk bounds violated]"
                        )
                if t.target_price is not None and t.target_price >= t.entry_price:
                    failures.append(
                        f"  ❌ {label}: Target ₹{t.target_price:.2f} ≥ Entry ₹{t.entry_price:.2f} "
                        f"[SELL risk bounds violated]"
                    )

            if t.status in OPEN_TRADE_STATUSES and ltp is not None and eff_sl is not None:
                if t.direction == "BUY" and ltp <= eff_sl:
                    failures.append(
                        f"  🚨 {label}: GHOST TRIGGER — LTP ₹{ltp:.2f} ≤ "
                        f"SL ₹{eff_sl:.2f} but status is still MONITORING"
                    )
                elif t.direction == "SELL" and ltp >= eff_sl:
                    failures.append(
                        f"  🚨 {label}: GHOST TRIGGER — LTP ₹{ltp:.2f} ≥ "
                        f"SL ₹{eff_sl:.2f} but status is still MONITORING"
                    )

        if not failures:
            lines.append("  ✅ All mathematical invariants passed.")
        else:
            lines.append(f"  Found {len(failures)} issue(s):")
            lines.append("")
            lines.extend(failures)

        lines.append("")
        lines.append("  ### Live P&L Snapshot")
        lines.append("")
        header = f"  {'ID':<6} {'Symbol':<14} {'Dir':<5} {'Qty':>5} {'Entry':>10} {'LTP':>10} {'Live P&L':>12}  Status"
        lines.append(header)
        lines.append("  " + "-" * 72)
        for t in active_trades:
            # Broker-checked lookup (see Data Integrity Audit above).
            try:
                ltp = _app_state_dbg.ltp_for_trade(
                    _token_for_dbg(t.instrument_token, getattr(t, "broker", "zerodha") or "zerodha")
                )
            except _BrokerIsolationError_dbg:
                ltp = None
            ltp_str = f"₹{ltp:.2f}" if (ltp is not None and ltp > 0) else "N/A"

            if t.status in ("WAITING_ENTRY", "ORDER_PLACED"):
                pnl_str = "—  (unfilled)"
            elif ltp is not None and ltp > 0 and t.entry_price:
                pnl = (ltp - t.entry_price) * t.quantity if t.direction == "BUY" \
                      else (t.entry_price - ltp) * t.quantity
                pnl_str = f"₹{pnl:+.2f}"
            else:
                pnl_str = "N/A"

            lines.append(
                f"  {t.id:<6} {t.tradingsymbol:<14} {t.direction:<5} {t.quantity:>5} "
                f"₹{t.entry_price:>8.2f} {ltp_str:>10} {pnl_str:>12}  {t.status}"
            )

    except Exception as exc:
        lines.append(f"  ⚠ Section 4 failed: {exc}")

    # Section 5: Smart Auto-Diagnosis
    lines.append("")
    lines.append("=" * 68)
    lines.append("## Section 5 — Smart Auto-Diagnosis")
    lines.append("=" * 68)
    lines.append("")
    try:
        criticals = []
        warnings  = []
        ok_checks = []

        if _settings_dbg.KITE_ACCESS_TOKEN:
            ok_checks.append("Access token is present")
        else:
            criticals.append("No access token — Kite feed is disconnected. Click 'Login Now'.")

        if _app_state_dbg.ticker_connected:
            ok_checks.append(f"Ticker WebSocket is live (reconnects: {_app_state_dbg.ticker_reconnect_count})")
        else:
            if _settings_dbg.KITE_ACCESS_TOKEN:
                warnings.append("Ticker disconnected despite a valid token — may reconnect automatically.")
            else:
                criticals.append("Ticker offline — no access token to authenticate the WebSocket feed.")

        from crypto import get_totp_key as _get_totp_key
        creds_ok = bool(_settings_dbg.ZERODHA_USER_ID and _settings_dbg.ZERODHA_PASSWORD and _get_totp_key(_settings_dbg))
        if creds_ok:
            ok_checks.append("Auto-login credentials (User ID, Password, TOTP key) are set")
        else:
            missing_creds = [
                n for n, v in {
                    "ZERODHA_USER_ID":   _settings_dbg.ZERODHA_USER_ID,
                    "ZERODHA_PASSWORD":  _settings_dbg.ZERODHA_PASSWORD,
                    "ZERODHA_TOTP_KEY":  "***" if _get_totp_key(_settings_dbg) else "",
                }.items() if not v
            ]
            warnings.append(f"Auto-login credentials missing: {', '.join(missing_creds)}. "
                            f"Set them in ⚙ Settings → Auto-Login.")

        no_sl = [t for t in active_trades
                 if t.status in OPEN_TRADE_STATUSES
                 and not t.sl_price and not t.trailing_sl_price]
        if no_sl:
            for t in no_sl:
                criticals.append(f"Trade #{t.id} ({t.tradingsymbol}) is MONITORING with NO stop-loss set — unprotected position!")
        else:
            ok_checks.append("All MONITORING trades have a stop-loss configured")

        try:
            stale_threshold = datetime.datetime.now() - datetime.timedelta(minutes=30)
            pending_orders  = _get_pending_orders_dbg()
            pending_by_trade = {}
            for o in pending_orders:
                if o.trade_id and o.kite_order_id:
                    try:
                        created = datetime.datetime.fromisoformat(str(o.created_at))
                        if o.trade_id not in pending_by_trade or created < pending_by_trade[o.trade_id]:
                            pending_by_trade[o.trade_id] = created
                    except Exception:
                        pass

            stale_orders = []
            for t in active_trades:
                if t.status in ("WAITING_ENTRY", "ORDER_PLACED") and t.id in pending_by_trade:
                    if pending_by_trade[t.id] < stale_threshold:
                        stale_orders.append(t)

            if stale_orders:
                for t in stale_orders:
                    warnings.append(
                        f"Trade #{t.id} ({t.tradingsymbol}): Kite order placed but "
                        f"UNFILLED for >30 min — check Kite for rejection or partial fill."
                    )
            else:
                ok_checks.append("No Kite orders sitting unfilled for >30 min")
        except Exception:
            pass

        try:
            from database import get_active_instrument_tokens
            subscribed = set(get_active_instrument_tokens())
            # Dhan trades are on DhanTickerSupervisor, not the Kite ticker;
            # exclude them to avoid a false CRITICAL.
            trade_tokens = {t.instrument_token for t in active_trades
                            if t.instrument_token
                            and t.status not in ("WAITING_ENTRY", "ORDER_PLACED")
                            and getattr(t, "broker", None) != "dhan"}
            unsubscribed = trade_tokens - subscribed
            if unsubscribed:
                for tok in unsubscribed:
                    sym = next((t.tradingsymbol for t in active_trades if t.instrument_token == tok), str(tok))
                    criticals.append(f"Token {tok} ({sym}) is in an active trade but NOT subscribed to the ticker — no live LTP or SL monitoring!")
            else:
                ok_checks.append(f"All active trade tokens are subscribed to the ticker ({len(subscribed)} token(s))")
        except Exception as exc:
            warnings.append(f"Token subscription check failed: {exc}")

        try:
            all_trades_list = _get_all_trades_dbg()
            bad_r = [t for t in all_trades_list
                     if t.r_multiple is not None and abs(t.r_multiple) > 20]
            if bad_r:
                for t in bad_r:
                    warnings.append(f"Trade #{t.id} ({t.tradingsymbol}) has R={t.r_multiple:.2f} — "
                                    f"unusually large. Check entry/exit/SL prices for data error.")
            else:
                ok_checks.append("No trades with suspiciously large R-multiples (>20)")
        except Exception:
            pass

        try:
            kite = _kite_client_dbg.get_kite()
            if kite and _settings_dbg.KITE_ACCESS_TOKEN:
                kite_orders = kite.orders() or []
                rejected = [o for o in kite_orders if o.get("status") == "REJECTED"]
                if rejected:
                    for o in rejected[-5:]:
                        warnings.append(
                            f"Kite REJECTED order: {o.get('tradingsymbol')} "
                            f"{o.get('transaction_type')} {o.get('quantity')} — "
                            f"reason: {o.get('status_message', 'unknown')}"
                        )
                else:
                    ok_checks.append("No rejected orders in today's Kite order book")

                local_pending = _get_pending_orders_dbg()
                kite_order_ids = {str(o.get("order_id")) for o in kite_orders}
                ghost_orders = [o for o in local_pending
                                if o.status in ("PENDING", "OPEN")
                                and o.kite_order_id
                                and o.kite_order_id not in kite_order_ids]
                if ghost_orders:
                    for go in ghost_orders:
                        warnings.append(f"Local order #{go.id} (kite_id={go.kite_order_id}) "
                                        f"is PENDING in DB but missing from Kite order book.")
                else:
                    ok_checks.append("All local pending orders are present in Kite order book")
            else:
                warnings.append("Kite client not authenticated — skipped live order cross-check.")
        except Exception as exc:
            warnings.append(f"Kite order cross-check failed: {exc}")

        try:
            closed_today = _get_todays_closed_trades_dbg()
            if closed_today:
                priced = [t for t in closed_today if t.exit_price and t.entry_price and t.quantity]
                no_price = len(closed_today) - len(priced)
                total_pnl = sum(
                    ((t.exit_price - t.entry_price) * t.quantity if t.direction == "BUY"
                     else (t.entry_price - t.exit_price) * t.quantity)
                    for t in priced
                )
                winners = [t for t in priced
                           if (t.direction == "BUY" and t.exit_price > t.entry_price) or
                              (t.direction == "SELL" and t.exit_price < t.entry_price)]
                losers  = len(priced) - len(winners)
                summary = f"  Today's closed trades : {len(closed_today)}"
                if priced:
                    summary += f"  ({len(winners)}W / {losers}L  |  Realized P&L: ₹{total_pnl:+.2f})"
                if no_price:
                    summary += f"  [{no_price} reconciled without exit price — P&L not calculable]"
                lines.append(summary)
                lines.append("")
        except Exception:
            pass

        if criticals:
            lines.append(f"  🔴 CRITICAL ({len(criticals)} issue(s)):")
            for c in criticals:
                lines.append(f"     {c}")
            lines.append("")
        if warnings:
            lines.append(f"  🟡 WARNINGS ({len(warnings)} issue(s)):")
            for w in warnings:
                lines.append(f"     {w}")
            lines.append("")
        if ok_checks:
            lines.append(f"  ✅ OK ({len(ok_checks)} check(s)):")
            for o in ok_checks:
                lines.append(f"     ✓ {o}")

    except Exception as exc:
        lines.append(f"  ⚠ Section 5 failed: {exc}")

    lines.append("")
    lines.append("─" * 68)
    lines.append("End of Report")

    return PlainTextResponse("\n".join(lines))


# ── Debug: Structured JSON Summary ────────────────────────────────────────────

@router.get("/api/debug/summary")
async def debug_summary():
    """Returns a structured JSON diagnostic summary for the AI Analyze modal."""
    findings = []

    def _add(level: str, category: str, message: str):
        findings.append({"level": level, "category": category, "message": message})

    try:
        if _settings_dbg.KITE_ACCESS_TOKEN:
            _add("ok", "Auth", "Access token is present")
        else:
            _add("critical", "Auth", "No access token — Kite feed is disconnected. Click 'Login Now' in the header.")

        if _app_state_dbg.ticker_connected:
            _add("ok", "Feed", f"Ticker WebSocket is live (reconnect count: {_app_state_dbg.ticker_reconnect_count})")
        else:
            level = "critical" if not _settings_dbg.KITE_ACCESS_TOKEN else "warning"
            _add(level, "Feed", "Ticker WebSocket is offline — no live price feed or SL monitoring.")

        from crypto import get_totp_key as _get_totp_key
        creds_ok = bool(_settings_dbg.ZERODHA_USER_ID and _settings_dbg.ZERODHA_PASSWORD and _get_totp_key(_settings_dbg))
        if creds_ok:
            _add("ok", "Auto-Login", "All auto-login credentials are configured")
        else:
            missing = [n for n, v in {"User ID": _settings_dbg.ZERODHA_USER_ID,
                                       "Password": _settings_dbg.ZERODHA_PASSWORD,
                                       "TOTP Key": _get_totp_key(_settings_dbg)}.items() if not v]
            _add("warning", "Auto-Login", f"Auto-login credentials missing: {', '.join(missing)}. "
                                          f"Set in ⚙ Settings → Auto-Login.")
    except Exception as exc:
        _add("warning", "Auth", f"Auth check failed: {exc}")

    try:
        trade_map = {t.id: t for t in _get_all_active_trades_dbg()}
        for t in _get_all_monitor_trades_dbg():
            trade_map[t.id] = t
        active_trades = sorted(trade_map.values(), key=lambda t: t.id)

        if not active_trades:
            _add("ok", "Trades", "No active trades — monitor is idle")
        else:
            _add("ok", "Trades", f"{len(active_trades)} active trade(s) in monitor")

        no_sl = [t for t in active_trades
                 if t.status in OPEN_TRADE_STATUSES and not t.sl_price and not t.trailing_sl_price]
        for t in no_sl:
            _add("critical", "Risk", f"Trade #{t.id} {t.tradingsymbol} is MONITORING with NO stop-loss — unprotected!")

        if not no_sl:
            monitoring = [t for t in active_trades if t.status in OPEN_TRADE_STATUSES]
            if monitoring:
                _add("ok", "Risk", f"All {len(monitoring)} MONITORING trade(s) have a stop-loss set")

        stale_threshold  = datetime.datetime.now() - datetime.timedelta(minutes=30)
        pending_orders   = _get_pending_orders_dbg()
        pending_by_trade = {}
        for o in pending_orders:
            if o.trade_id and o.kite_order_id:
                try:
                    created = datetime.datetime.fromisoformat(str(o.created_at))
                    if o.trade_id not in pending_by_trade or created < pending_by_trade[o.trade_id]:
                        pending_by_trade[o.trade_id] = created
                except Exception:
                    pass
        for t in active_trades:
            if t.status in ("WAITING_ENTRY", "ORDER_PLACED") and t.id in pending_by_trade:
                if pending_by_trade[t.id] < stale_threshold:
                    _add("warning", "Orders",
                         f"Trade #{t.id} {t.tradingsymbol}: Kite order placed but unfilled for >30 min — "
                         f"check Kite for rejection or partial fill.")

        try:
            from database import get_active_instrument_tokens
            subscribed = set(get_active_instrument_tokens())
            for t in active_trades:
                # Dhan-broker trades are covered by DhanTickerSupervisor, not the
                # Kite ticker — skip them to avoid a false-positive CRITICAL alert.
                if getattr(t, "broker", None) == "dhan":
                    continue
                if t.instrument_token and t.status not in ("WAITING_ENTRY", "ORDER_PLACED"):
                    if t.instrument_token not in subscribed:
                        _add("critical", "Feed", f"Token {t.instrument_token} ({t.tradingsymbol}) is NOT subscribed — no live LTP or SL monitoring!")
            if not any(f["category"] == "Feed" and f["level"] == "critical" for f in findings):
                _add("ok", "Feed", f"All active trade tokens are subscribed ({len(subscribed)} total)")
        except Exception as exc:
            _add("warning", "Feed", f"Token subscription check error: {exc}")

    except Exception as exc:
        _add("warning", "Trades", f"Trade health check failed: {exc}")

    try:
        kite = _kite_client_dbg.get_kite()
        if kite and _settings_dbg.KITE_ACCESS_TOKEN:
            kite_orders = kite.orders() or []
            rejected = [o for o in kite_orders if o.get("status") == "REJECTED"]
            if rejected:
                for o in rejected[-3:]:
                    _add("warning", "Orders",
                         f"Kite REJECTED: {o.get('tradingsymbol')} "
                         f"{o.get('transaction_type')} qty={o.get('quantity')} — "
                         f"{o.get('status_message', 'unknown reason')}")
            else:
                _add("ok", "Orders", "No rejected orders in today's Kite order book")

            pending_local  = _get_pending_orders_dbg()
            kite_order_ids = {str(o.get("order_id")) for o in kite_orders}
            ghosts = [
                o for o in pending_local
                if o.status in ("PENDING", "OPEN")
                and o.kite_order_id
                and o.kite_order_id not in kite_order_ids
            ]
            if ghosts:
                for g in ghosts:
                    _add("warning", "Orders", f"Local pending order #{g.id} (Kite ID {g.kite_order_id}) missing from Kite — may have been cancelled externally.")
            else:
                _add("ok", "Orders", "All local pending orders match Kite order book")
        else:
            _add("warning", "Orders", "Not authenticated with Kite — skipped live order cross-check")
    except Exception as exc:
        _add("warning", "Orders", f"Kite order check failed: {exc}")

    try:
        all_trades = _get_all_trades_dbg()
        bad_r = [t for t in all_trades if t.r_multiple is not None and abs(t.r_multiple) > 20]
        if bad_r:
            for t in bad_r:
                _add("warning", "Data", f"Trade #{t.id} {t.tradingsymbol} has R={t.r_multiple:.2f} — suspiciously large. Possible data error in entry/exit/SL.")
        else:
            _add("ok", "Data", "No trades with abnormal R-multiples (all within ±20R)")
    except Exception as exc:
        _add("warning", "Data", f"R-multiple check failed: {exc}")

    try:
        closed = _get_todays_closed_trades_dbg()
        if closed:
            priced   = [t for t in closed if t.exit_price and t.entry_price and t.quantity]
            no_price = len(closed) - len(priced)
            total_pnl = sum(
                ((t.exit_price - t.entry_price) * t.quantity if t.direction == "BUY"
                 else (t.entry_price - t.exit_price) * t.quantity)
                for t in priced
            )
            winners = sum(1 for t in priced
                          if (t.direction == "BUY" and t.exit_price > t.entry_price) or
                             (t.direction == "SELL" and t.exit_price < t.entry_price))
            losers  = len(priced) - winners
            msg = f"Today: {len(closed)} closed"
            if priced:
                msg += f" — {winners}W/{losers}L — Realized ₹{total_pnl:+.2f}"
            if no_price:
                msg += f" ({no_price} reconciled, no exit price)"
            _add("ok", "P&L", msg)
        else:
            _add("ok", "P&L", "No trades closed today")
    except Exception as exc:
        _add("warning", "P&L", f"P&L summary failed: {exc}")

    error_patterns = []
    try:
        recent_logs = _get_recent_logs_dbg(limit=200)
        _ep_counts: dict = {}
        for log in recent_logs:
            if log.event_type in ("ORDER_ERROR", "ENTRY_REJECTED", "TICKER_ERROR",
                                  "TICKER_WS_ERROR", "SYNC_ERROR"):
                key = f"{log.event_type}"
                _ep_counts[key] = _ep_counts.get(key, 0) + 1
        for ep_key, ep_count in sorted(_ep_counts.items(), key=lambda x: -x[1]):
            error_patterns.append({"type": ep_key, "count": ep_count})
    except Exception as exc:
        error_patterns.append({"type": "CHECK_FAILED", "count": 0, "error": str(exc)})

    n_critical = sum(1 for f in findings if f["level"] == "critical")
    n_warning  = sum(1 for f in findings if f["level"] == "warning")
    n_ok       = sum(1 for f in findings if f["level"] == "ok")

    return {
        "findings":       findings,
        "counts":         {"critical": n_critical, "warning": n_warning, "ok": n_ok},
        "error_patterns": error_patterns,
        "generated_at":   datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


@router.get("/api/debug/health-trend")
async def health_trend():
    """Returns the last 96 health snapshots (≈24 hours at 15-min sampling).

    Items are plain dicts (snapshot_at, score, critical_count, warning_count,
    issues), returned as-is.
    """
    try:
        snapshots = _get_health_trend_dbg(limit=96)
        return {"snapshots": snapshots}
    except Exception as exc:
        _logger_dbg.warning(f"Health trend query failed: {exc}")
        return {"snapshots": []}


@router.get("/api/debug/latency-stats")
async def latency_stats():
    """Aggregates tick-to-trigger latency from today's event_log rows."""
    try:
        from database import get_db, EventLog
        today_str = datetime.datetime.now().strftime("%Y-%m-%d")
        trigger_types = {"ENTRY_TRIGGERED", "ENTRY_TRIGGERED_ICEBERG",
                         "SL_TRIGGERED", "TARGET_TRIGGERED"}
        rows = []
        with get_db() as db:
            rows = (
                db.query(EventLog)
                  .filter(
                      EventLog.event_type.in_(trigger_types),
                      EventLog.logged_at >= today_str,
                  )
                  .order_by(EventLog.logged_at.desc())
                  .limit(500)
                  .all()
            )

        parsed = []
        for r in rows:
            try:
                p = json.loads(r.payload) if r.payload else {}
                ms = p.get("latency_ms")
                if ms is not None:
                    parsed.append({
                        "id":         r.id,
                        "trade_id":   r.trade_id,
                        "event_type": r.event_type,
                        "logged_at":  r.logged_at,
                        "latency_ms": float(ms),
                        "ltp":        p.get("ltp"),
                        "symbol":     p.get("tradingsymbol") or p.get("symbol"),
                    })
            except Exception:
                pass

        from collections import defaultdict
        buckets: dict = defaultdict(list)
        for p in parsed:
            buckets[p["event_type"]].append(p["latency_ms"])

        stats = []
        for etype, vals in sorted(buckets.items()):
            sv = sorted(vals)
            n  = len(sv)
            stats.append({
                "event_type": etype,
                "count":      n,
                "avg_ms":     round(sum(sv) / n, 1),
                "p95_ms":     round(sv[int(n * 0.95)], 1) if n >= 2 else sv[-1],
                "max_ms":     round(sv[-1], 1),
                "min_ms":     round(sv[0],  1),
            })

        all_vals = [p["latency_ms"] for p in parsed]
        overall = None
        if all_vals:
            sv = sorted(all_vals)
            n  = len(sv)
            overall = {
                "count":  n,
                "avg_ms": round(sum(sv) / n, 1),
                "p95_ms": round(sv[int(n * 0.95)], 1) if n >= 2 else sv[-1],
                "max_ms": round(sv[-1], 1),
                "min_ms": round(sv[0],  1),
            }

        recent = parsed[:20]

        return {
            "overall":      overall,
            "by_type":      stats,
            "recent":       recent,
            "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    except Exception as exc:
        _logger_dbg.warning(f"Latency stats query failed: {exc}")
        return {"overall": None, "by_type": [], "recent": [], "generated_at": ""}


@router.get("/api/debug/logs/download")
async def download_server_log(lines: int = Query(default=1000, ge=1, le=50000)):
    """Download the tail of the persistent server log file as plain text."""
    if not _LOG_FILE_DBG.exists():
        raise HTTPException(
            404,
            "Log file not found. The server may have just started and not written "
            "any log lines yet, or the logs/ directory is missing."
        )
    try:
        raw = _LOG_FILE_DBG.read_text(encoding="utf-8", errors="replace")
        all_lines = raw.splitlines()
        tail = "\n".join(all_lines[-lines:])
        filename = f"server-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
        return PlainTextResponse(
            content=tail,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except Exception as exc:
        raise HTTPException(500, f"Could not read log file: {exc}")


# ── One-shot Dhan token correction endpoint ───────────────────────────────────

@router.post("/api/debug/fix-dhan-token/{trade_id}")
async def fix_dhan_token(
    trade_id: int,
    security_id: int = Query(..., description="Correct Dhan security_id (from Dhan holdings/positions API)"),
):
    """Immediately correct the instrument_token stored for a Dhan trade."""
    from database import get_db, Trade as _Trade

    with get_db() as db:
        trade = db.query(_Trade).filter(_Trade.id == trade_id).first()
        if not trade:
            raise HTTPException(404, f"Trade #{trade_id} not found")

        old_token = trade.instrument_token
        if old_token == security_id:
            return {
                "status": "no_change",
                "trade_id": trade_id,
                "tradingsymbol": trade.tradingsymbol,
                "instrument_token": old_token,
                "message": "Token already matches the requested security_id — no update needed.",
            }

        trade.instrument_token = security_id
        db.commit()

    _log_event_dbg(trade_id, "DHAN_TOKEN_CORRECTED", {
        "symbol": trade.tradingsymbol,
        "old_token": old_token,
        "new_token": security_id,
        "source": "manual_debug_endpoint",
    })
    _logger_dbg.info(
        f"[fix-dhan-token] Trade #{trade_id} {trade.tradingsymbol}: "
        f"instrument_token {old_token} → {security_id} (manual correction via debug endpoint)"
    )

    try:
        _dhan_supervisor_dbg.resubscribe()
        _logger_dbg.info(f"[fix-dhan-token] Dhan feed resubscribed after token correction for #{trade_id}")
    except Exception as _resub_exc:
        _logger_dbg.warning(f"[fix-dhan-token] Dhan resubscribe failed (non-fatal): {_resub_exc}")

    await _broadcast_log_dbg(
        "DHAN_TOKEN_CORRECTED",
        f"Trade #{trade_id} {trade.tradingsymbol}: Dhan security_id corrected "
        f"{old_token} → {security_id} (manual). Feed resubscribed.",
        level="INFO",
        trade_id=trade_id,
    )

    return {
        "status": "corrected",
        "trade_id": trade_id,
        "tradingsymbol": trade.tradingsymbol,
        "old_token": old_token,
        "new_token": security_id,
        "message": (
            f"instrument_token updated from {old_token} to {security_id}. "
            "Dhan feed resubscribed — monitoring should resume within seconds."
        ),
    }


# ── Backtest replay ───────────────────────────────────────────────────────────

from decimal import Decimal
from typing import List, Optional
from pydantic import BaseModel

class ReplayBar(BaseModel):
    """One OHLCV bar for the replay simulation."""
    ts:  str            # ISO timestamp for this bar
    o:   float          # Open
    h:   float          # High
    l:   float          # Low
    c:   float          # Close
    v:   int = 0        # Volume (informational only)


class ReplayRequest(BaseModel):
    """
    Trade configuration and historical OHLCV data for in-memory backtest.

    entry_price               : trigger / fill price
    sl_price                  : stop-loss level (None = no SL)
    target_price              : profit target (None = no target)
    direction                 : "BUY" (long) or "SELL" (short)
    quantity                  : number of shares / units
    entry_trigger_direction   : "ABOVE" | "BELOW" | "IMMEDIATE" (default)
        ABOVE     → entry is triggered when bar.high ≥ entry_price
        BELOW     → entry is triggered when bar.low  ≤ entry_price
        IMMEDIATE → treat first bar as entry bar
    bars                      : list of ReplayBar in chronological order
    """
    entry_price:             float
    sl_price:                Optional[float] = None
    target_price:            Optional[float] = None
    direction:               str             = "BUY"
    quantity:                int             = 1
    entry_trigger_direction: str             = "IMMEDIATE"
    bars:                    List[ReplayBar]


@router.post("/api/debug/replay")
async def replay_trade(req: ReplayRequest):
    """
    In-memory backtest: simulate a trade against historical OHLCV bars.

    No broker orders are placed.  Returns trigger events with bar indices and
    timestamps so the user can understand how a setup would have behaved
    historically.

    Response shape:
      {
        "entry_triggered":     bool,
        "entry_bar_index":     int | null,
        "entry_bar_ts":        str | null,
        "exit_type":           "TARGET_TRIGGERED" | "SL_TRIGGERED" | "NO_EXIT" | null,
        "exit_bar_index":      int | null,
        "exit_bar_ts":         str | null,
        "exit_price":          float | null,
        "pnl":                 float | null,
        "max_adverse_excursion":   float | null,   # worst unrealised loss from entry
        "max_favorable_excursion": float | null,   # best unrealised gain from entry
        "bars_in_trade":       int,
        "events":              [ { "bar_index", "ts", "type", "price" } ]
      }
    """
    if not req.bars:
        raise HTTPException(400, "bars list must not be empty")
    if req.quantity <= 0:
        raise HTTPException(400, "quantity must be > 0")

    direction = req.direction.upper()
    if direction not in ("BUY", "SELL"):
        raise HTTPException(400, "direction must be BUY or SELL")

    trigger_dir = req.entry_trigger_direction.upper()
    if trigger_dir not in ("ABOVE", "BELOW", "IMMEDIATE"):
        raise HTTPException(400, "entry_trigger_direction must be ABOVE, BELOW, or IMMEDIATE")

    entry  = req.entry_price
    sl     = req.sl_price
    tgt    = req.target_price
    qty    = req.quantity

    events: list = []
    entry_bar_idx: Optional[int] = None
    entry_ts:      Optional[str] = None
    exit_type:     Optional[str] = None
    exit_bar_idx:  Optional[int] = None
    exit_ts:       Optional[str] = None
    exit_price_val: Optional[float] = None
    mae = 0.0   # max adverse excursion (always ≥ 0)
    mfe = 0.0   # max favorable excursion (always ≥ 0)
    bars_in_trade = 0

    for i, bar in enumerate(req.bars):

        # ── Check entry trigger ───────────────────────────────────────────────
        if entry_bar_idx is None:
            triggered = False
            if trigger_dir == "IMMEDIATE":
                triggered = True
            elif trigger_dir == "ABOVE" and bar.h >= entry:
                triggered = True
            elif trigger_dir == "BELOW" and bar.l <= entry:
                triggered = True

            if triggered:
                entry_bar_idx = i
                entry_ts      = bar.ts
                events.append({"bar_index": i, "ts": bar.ts, "type": "ENTRY_TRIGGERED", "price": entry})
            else:
                continue   # not yet in trade

        # ── In trade: evaluate SL and target on this bar ──────────────────────
        bars_in_trade += 1

        close = bar.c
        # Unrealised P&L for MAE/MFE (using close price for simplicity)
        if direction == "BUY":
            unrealised = (close - entry) * qty
        else:
            unrealised = (entry - close) * qty

        if unrealised > mfe:
            mfe = unrealised
        if unrealised < 0 and abs(unrealised) > mae:
            mae = abs(unrealised)

        # Evaluate SL / target — check intra-bar extremes
        # For BUY: SL triggered if bar.low ≤ sl; target if bar.high ≥ target
        # For SELL: SL triggered if bar.high ≥ sl; target if bar.low ≤ target
        if direction == "BUY":
            sl_hit  = sl  is not None and bar.l <= sl
            tgt_hit = tgt is not None and bar.h >= tgt
        else:
            sl_hit  = sl  is not None and bar.h >= sl
            tgt_hit = tgt is not None and bar.l <= tgt

        # Determine exit in this bar (target takes priority if both hit)
        if tgt_hit:
            exit_type    = "TARGET_TRIGGERED"
            exit_bar_idx = i
            exit_ts      = bar.ts
            exit_price_val = float(tgt)
            events.append({"bar_index": i, "ts": bar.ts, "type": "TARGET_TRIGGERED", "price": tgt})
            break
        elif sl_hit:
            exit_type    = "SL_TRIGGERED"
            exit_bar_idx = i
            exit_ts      = bar.ts
            exit_price_val = float(sl)
            events.append({"bar_index": i, "ts": bar.ts, "type": "SL_TRIGGERED", "price": sl})
            break

    # ── Build result ──────────────────────────────────────────────────────────
    pnl = None
    if entry_bar_idx is not None and exit_price_val is not None:
        from utils import calc_pnl, to_float
        pnl = to_float(calc_pnl(entry, exit_price_val, qty, direction))

    if entry_bar_idx is not None and exit_type is None:
        exit_type = "NO_EXIT"   # bars exhausted without hitting SL or target

    return {
        "entry_triggered":            entry_bar_idx is not None,
        "entry_bar_index":            entry_bar_idx,
        "entry_bar_ts":               entry_ts,
        "exit_type":                  exit_type,
        "exit_bar_index":             exit_bar_idx,
        "exit_bar_ts":                exit_ts,
        "exit_price":                 exit_price_val,
        "pnl":                        pnl,
        "max_adverse_excursion":      round(mae, 2),
        "max_favorable_excursion":    round(mfe, 2),
        "bars_in_trade":              bars_in_trade,
        "events":                     events,
        "bars_total":                 len(req.bars),
    }


# ── Admin: EventLog maintenance ───────────────────────────────────────────────

@router.delete("/api/admin/event-log/purge")
async def purge_event_log(days: int = 30):
    """Delete EventLog rows older than *days* calendar days.

    Defaults to 30 days; minimum enforced at 7 to prevent accidental full wipe.
    Also runs automatically on every server startup via auto_clear_previous_day_trades().

    Query params:
        days (int, default 30): rows older than this many days are deleted.
    """
    from database import auto_purge_event_log
    if days < 7:
        from fastapi import HTTPException
        raise HTTPException(400, "days must be ≥ 7 to prevent accidental full wipe")
    deleted = await asyncio.to_thread(auto_purge_event_log, days)
    return {"status": "ok", "rows_deleted": deleted, "days_retained": days}
