"""
main.py — FastAPI application entry point.

Startup wiring only — all route handlers live in routers/:
  routers/system.py    GET /  · GET /api/health  · WS /ws
  routers/auth.py      /login · /api/auth/* · /api/broker/* · /api/settings/*
  routers/trades.py    /api/trade* · /api/orders · /api/logs
  routers/holdings.py  /api/holdings* · /api/positions · /api/funds · /api/icebergs*
  routers/system.py    /api/debug/* · /api/admin/*
  routers/risk.py      /api/risk/*

Startup sequence (order matters):
  1. Init DB (create tables / run migrations)
  2. Create asyncio primitives (lock, queues)
  3. Start command_worker task
  4. Start synthetic engine tick consumer task
  5. Start ticker supervisor task (connects to Zerodha WebSocket)
  6. Start Dhan MarketFeed supervisor task
  7. Start order-status sync loop
  8. Start LTP poll fallback loop
  9. Start startup reconciliation (deferred 12 s)
 10. Start iceberg executor loop
 11. Start health monitor loop
 12. Start SL recovery loop
 13. Start drift detection loop
 14. Load Dhan instrument master (async, non-blocking)
 15. Load & schedule pending TIF jobs
"""
from db_models import OPEN_TRADE_STATUSES
import asyncio
import base64
import datetime
import hashlib
import logging
import logging.handlers as _log_handlers
import re as _re
import traceback as _traceback
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

import app_state
import command_worker
import synthetic_engine
import iceberg_executor
import dhan_instruments
import dhan_client
import kite_client
from broker_interface import token_for
from broadcaster import broadcast_log, broadcast
from config import settings
from utils import ist_now
from database import (
    log_event,
    get_orders_needing_sync,
    update_order_status,
    auto_clear_previous_day_trades,
    get_pending_tif_jobs,
)
from ticker_supervisor import supervisor
from dhan_ticker_supervisor import dhan_supervisor

# Auth middleware + startup security helpers (extracted to avoid circular imports)
from auth import PasswordAuthMiddleware, _check_env_permissions, _ensure_jwt_secret, _ensure_terminal_password

# Background loops (extracted from main.py to keep this file startup-only)
from loops.positions_poller import run_positions_poll_loop
from loops.task_supervisor import run_task_supervisor_loop
from background import (
    _order_status_sync_loop,
    _ltp_poll_loop,
    _startup_reconciliation,
    _dhan_entry_rescue_loop,
    _health_monitor_loop,
    _sl_recovery_loop,
    _drift_detection_loop,
    run_day_close_sl_loop,
    run_dhan_relogin_loop,
    run_dhan_auth_watchdog_loop,
    run_zerodha_relogin_loop,
    run_zerodha_auth_watchdog_loop,
)

# ── Routers ───────────────────────────────────────────────────────────────────
from routers import system as system_router
from routers import auth as auth_router
from routers import trades as trades_router
from routers import holdings as holdings_router
from routers import firstock as firstock_router
import firstock_session
from routers import risk      as risk_router
from routers import webhook   as webhook_router
# Charts is UI-only: a missing/broken charts module disables the Charts tab
# instead of crashing the trading backend.
try:
    from routers import charts as charts_router
except Exception as _charts_imp_exc:          # noqa: BLE001 - intentional broad catch
    charts_router = None
    logging.getLogger("main").warning(
        f"Charts router unavailable ({_charts_imp_exc}); the Charts tab will be "
        "disabled. Deploy routers/charts.py + chart_data.py to restore it. "
        "Core trading is unaffected."
    )


# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s — %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("main")


# ── Persistent rotating log file ──────────────────────────────────────────────
# All logging also goes to logs/server.log (download: GET /api/debug/logs/download).
# 10 MB per file, 5 backups → at most ~50 MB.

_LOG_DIR  = Path(__file__).parent / "logs"
_LOG_FILE = _LOG_DIR / "server.log"


def _init_rotating_log_file() -> None:
    """Attach a RotatingFileHandler to the root logger at startup."""
    try:
        # Idempotent: called again after the Alembic migration, because
        # alembic's fileConfig() can replace the root handlers.
        for _h in logging.getLogger().handlers:
            if isinstance(_h, _log_handlers.RotatingFileHandler) and \
                    getattr(_h, "baseFilename", None) == str(_LOG_FILE.resolve()):
                return
        _LOG_DIR.mkdir(parents=True, exist_ok=True)
        _fh = _log_handlers.RotatingFileHandler(
            _LOG_FILE,
            maxBytes=10 * 1024 * 1024,   # 10 MB
            backupCount=5,
            encoding="utf-8",
        )
        _fh.setFormatter(logging.Formatter(
            fmt="%(asctime)s  %(levelname)-8s  %(name)s — %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        ))
        _fh.setLevel(logging.INFO)
        logging.getLogger().addHandler(_fh)
        logger.info(f"Log file: {_LOG_FILE}")
    except Exception as _log_exc:
        logger.warning(f"Could not initialise log file ({_LOG_FILE}): {_log_exc}")


# ── Suppress 401 Unauthorized access-log spam ─────────────────────────────────
# Logged-out tabs and post-restart sessions produce expected bursts of 401s.
# Access-log lines contain ANSI colour codes, so strip them before matching.

_ANSI_RE = _re.compile(r'\x1b\[[0-9;]*m')


class _Suppress401(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        plain = _ANSI_RE.sub('', record.getMessage())
        return ' 401 ' not in plain


logging.getLogger("uvicorn.access").addFilter(_Suppress401())


# ── Static file paths ────────────────────────────────────────────────

STATIC_DIR  = Path(__file__).parent / "static"

# ── TIF job helpers ────────────────────────────────────────────────────────────
# Only called from lifespan() at startup (needs a running loop).

def _restore_tif_jobs() -> None:
    """Re-schedule any TIF jobs that were pending when the server last stopped."""
    jobs = get_pending_tif_jobs()
    now  = datetime.datetime.now()
    for job in jobs:
        try:
            expiry = datetime.datetime.fromisoformat(job.expiry_at)
            if expiry <= now:
                asyncio.create_task(
                    _run_tif_job(job.id, job.order_id, job.fallback_action, expired=True)
                )
            else:
                delay = (expiry - now).total_seconds()
                asyncio.get_running_loop().call_later(
                    delay,
                    lambda j=job: asyncio.create_task(
                        _run_tif_job(j.id, j.order_id, j.fallback_action)
                    ),
                )
        except Exception as exc:
            logger.error(f"Failed to restore TIF job {job.id}: {exc}")


async def _run_tif_job(
    job_id: int, order_id: int, fallback_action: str, expired: bool = False
) -> None:
    """Thin wrapper — delegates to tif_runner so synthetic_engine shares the same logic."""
    from tif_runner import run_tif_job
    await run_tif_job(job_id, order_id, fallback_action)


# ── Lifespan ──────────────────────────────────────────────────────────────────


async def _event_log_pruning_loop() -> None:
    """Nightly job: delete EventLog rows older than _EVENT_LOG_RETENTION_DAYS.

    Runs at 00:15 IST (not midnight, to avoid the 00:00 day-end trade clear).
    Failures are logged, never fatal.
    """
    from database import auto_purge_event_log
    while True:
        now = ist_now()
        midnight = (now + datetime.timedelta(days=1)).replace(
            hour=0, minute=15, second=0, microsecond=0
        )
        await asyncio.sleep((midnight - now).total_seconds())
        try:
            deleted = auto_purge_event_log()
            logger.info(
                f"[EventLog] Nightly prune complete: {deleted} row(s) older than "
                f"{30} days removed."
            )
        except Exception as exc:
            logger.warning(f"[EventLog] Nightly prune failed (non-fatal): {exc}")



async def _trades_push_loop() -> None:
    """
    Broadcast TRADES_UPDATE to all WS clients every 2 s. The frontend falls
    back to a 30 s REST poll when the WebSocket is silent.
    """
    from database import get_all_trades
    from broadcaster import broadcast_trades_update
    from utils import calc_pnl, to_float
    while not app_state.shutdown_requested:
        try:
            if app_state.connected_ws_clients:
                trades = get_all_trades()
                result = []
                for t in trades:
                    ltp = app_state.ltp_for_trade(
                        token_for(t.instrument_token, getattr(t, "broker", "zerodha") or "zerodha"),
                        t.exchange, t.tradingsymbol,
                    )
                    pnl = None
                    if ltp and t.entry_price and t.status in ("MONITORING", "PARTIAL_EXIT"):
                        pnl = to_float(calc_pnl(t.entry_price, ltp, t.quantity, t.direction))
                    result.append({
                        "id":                      t.id,
                        "trade_ref":               t.trade_ref,
                        "instrument_token":        t.instrument_token,
                        "tradingsymbol":           t.tradingsymbol,
                        "exchange":                t.exchange,
                        "product":                 t.product,
                        "direction":               t.direction,
                        "quantity":                t.quantity,
                        "entry_price":             t.entry_price,
                        "target_price":            t.target_price,
                        "sl_price":                t.sl_price,
                        "trailing_sl_price":       t.trailing_sl_price,
                        "trailing_sl_offset":      t.trailing_sl_offset,
                        "broker_limit_price":      t.broker_limit_price,
                        "entry_trigger_direction": t.entry_trigger_direction,
                        "status":                  t.status,
                        "created_at":              t.created_at,
                        "ltp":                     ltp,
                        "pnl":                     pnl,
                        "exit_price":              getattr(t, "exit_price", None),
                        "r_multiple":              getattr(t, "r_multiple", None),
                        "broker":                  getattr(t, "broker", "zerodha") or "zerodha",
                        "tick_size":               getattr(t, "tick_size", 0.05),
                        "iceberg_chunk_size":      getattr(t, "iceberg_chunk_size", None),
                        "iceberg_interval_secs":   getattr(t, "iceberg_interval_secs", None),
                        "tif_seconds":             getattr(t, "tif_seconds", None),
                        "tif_fallback":            getattr(t, "tif_fallback", None),
                        "cleared":                 getattr(t, "cleared", 0),
                        # Must mirror GET /api/trades exactly, or this push
                        # overwrites the REST data (e.g. wipes the EOD badge).
                        "day_close_sl_enabled":    bool(getattr(t, "day_close_sl_enabled", 0)),
                        "day_close_sl_time":       getattr(t, "day_close_sl_time", None),
                    })
                await broadcast_trades_update(result)
        except Exception as _exc:
            logger.debug(f"trades_push_loop error (non-fatal): {_exc}")
        await asyncio.sleep(2.0)



async def _premarket_alert_loop() -> None:
    """
    Daily at 09:00 IST: send a Telegram warning for open trades with no SL.
    """
    import telegram_alerts as _ta
    from database import get_all_monitor_trades as _gmt

    while not app_state.shutdown_requested:
        now = ist_now()
        # Next 09:00 today or tomorrow (IST wall-clock, TZ-safe)
        target = now.replace(hour=9, minute=0, second=0, microsecond=0)
        if now >= target:
            target += datetime.timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())

        if app_state.shutdown_requested:
            break
        try:
            unprotected = [
                t for t in _gmt()
                if t.status in OPEN_TRADE_STATUSES
                and not t.sl_price
                and not t.trailing_sl_price
            ]
            if unprotected:
                logger.info(
                    f"[PreMarket] {len(unprotected)} unprotected MONITORING trade(s) — alerting."
                )
                await _ta.alert_premarket_unprotected(unprotected)
                log_event(None, "PREMARKET_SL_ALERT", {
                    "count": len(unprotected),
                    "symbols": [t.tradingsymbol for t in unprotected],
                })
            else:
                logger.info("[PreMarket] All MONITORING trades have SL set — no alert needed.")
        except Exception as exc:
            logger.warning(f"[PreMarket] Alert loop error (non-fatal): {exc}")


def _alembic_bring_to_head(cfg) -> str:
    """Bring the database schema to Alembic head. Returns "stamped" or "upgraded".

    A database created fresh on this start (database.DB_CREATED_FRESH) already
    has the current schema from create_all, so it is only stamped at head;
    replaying historical migrations on it fails (e.g. dropping a column the
    current model never created). Existing databases are upgraded.
    """
    from alembic import command as _cmd
    import database as _database
    if getattr(_database, "DB_CREATED_FRESH", False):
        _cmd.stamp(cfg, "head")
        logger.info("Alembic: new database created at the current schema — stamped head.")
        return "stamped"
    _cmd.upgrade(cfg, "head")
    return "upgraded"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ── STARTUP ──────────────────────────────────────────────────────────────
    _init_rotating_log_file()   # must be first — ensures all subsequent logs persist
    app_state.init_lock()
    # Lets worker threads schedule coroutines onto the loop (see app_state.main_loop).
    app_state.main_loop = asyncio.get_running_loop()
    logger.info("Starting EAIR backend…")

    # ── Alembic schema migration ──────────────────────────────────────────────
    # Bring the schema to head on every start (idempotent).
    try:
        from alembic.config import Config as _AlembicConfig
        from alembic import command as _alembic_cmd
        _alembic_cfg = _AlembicConfig(
            str(Path(__file__).parent / "alembic.ini")
        )
        # Target the same DB the app uses at runtime.
        _alembic_cfg.set_main_option(
            "sqlalchemy.url", f"sqlite:///{settings.DATABASE_PATH}"
        )
        await asyncio.to_thread(_alembic_bring_to_head, _alembic_cfg)
        app_state.schema_migration_failed = False
        logger.info("Alembic: schema is up to date.")
    except Exception as _alembic_exc:
        # Ordinary exceptions only (KeyboardInterrupt/SystemExit propagate).
        # Flagged so /api/health reports the stale schema.
        app_state.schema_migration_failed = True
        logger.error(
            f"Alembic migration FAILED: {_alembic_exc}. Schema may be out of "
            "date — runtime column errors are likely. Run 'alembic upgrade head' "
            "manually and restart. Surfaced in GET /api/health.",
            exc_info=True,
        )

    _init_rotating_log_file()   # re-attach if the migration reset logging

    # ── Task tracker — store handles for graceful shutdown ───────────────────
    def _make_task(coro, name: str) -> asyncio.Task:
        """Create a named asyncio task and register it for shutdown cancellation."""
        task = asyncio.create_task(coro, name=name)
        app_state._background_tasks.append(task)
        return task

    _make_task(command_worker.run(),                      "command_worker")
    _make_task(synthetic_engine.run_tick_consumer(),      "tick_consumer")
    supervisor.restart()          # Zerodha KiteTicker WebSocket

    # ── Zerodha unattended auto-login (opt-in) ────────────────────────────────
    # If the stored Kite token is missing/expired, run the headless Playwright
    # login. Bounded and non-fatal: it can never block boot.
    async def _zerodha_startup_auto_login() -> bool:
        if not settings.ZERODHA_AUTO_LOGIN:
            return False
        from crypto import get_totp_key as _gtk
        if not (settings.ZERODHA_USER_ID and settings.ZERODHA_PASSWORD and _gtk(settings)
                and settings.KITE_API_KEY and settings.KITE_API_SECRET):
            logger.warning(
                "Zerodha auto-login is enabled but credentials are incomplete "
                "(need user id, password, TOTP seed, API key & secret) — skipping."
            )
            return False
        # Probe the stored token first — skip the browser entirely if still valid.
        if settings.KITE_ACCESS_TOKEN:
            try:
                _prof = await asyncio.wait_for(
                    asyncio.to_thread(kite_client.get_profile), timeout=8.0
                )
                if _prof:
                    logger.info("Zerodha session still valid — no auto-login needed.")
                    return True
            except Exception:
                logger.info("Zerodha stored token invalid/expired — attempting auto-login.")
        try:
            from routers.auth import perform_zerodha_auto_login as _z_auto
            await asyncio.wait_for(_z_auto(timeout=90.0), timeout=120.0)
            logger.info("Zerodha unattended auto-login succeeded at startup.")
            return True
        except asyncio.TimeoutError:
            logger.warning("Zerodha auto-login timed out at startup (browser slow/stuck).")
        except Exception as _z_exc:
            logger.warning(f"Zerodha auto-login at startup failed (non-fatal): {_z_exc}")
        return False

    # Must NOT run inline: the OAuth flow redirects the browser to our OWN
    # /api/auth/callback, which isn't listening until lifespan startup yields
    # (inline gives ERR_CONNECTION_REFUSED). See docs/ARCHITECTURE.md.
    async def _deferred_zerodha_startup_login() -> None:
        # Tasks start after startup yields; the cushion ensures the socket
        # is accepting before the browser hits the self-callback.
        await asyncio.sleep(3)
        try:
            await _zerodha_startup_auto_login()
        except Exception as _z_exc:
            logger.warning(f"Deferred Zerodha startup auto-login failed (non-fatal): {_z_exc}")

    if settings.ZERODHA_AUTO_LOGIN:
        _make_task(_deferred_zerodha_startup_login(), "zerodha_startup_login")

    # ── Dhan session auto-restore ─────────────────────────────────────────────
    # Dhan's "connected" state is a runtime flag only a login sets, so verify
    # the stored token once at startup and restore the flag if it is still
    # valid; otherwise fall back to auto-login (if enabled).
    async def _dhan_startup_auto_login() -> bool:
        """Mint a fresh Dhan token from the stored PIN + BASE32 TOTP seed when
        DHAN_AUTO_LOGIN is enabled.  Bounded and non-fatal — never raises, so a
        slow/unreachable Dhan API or a bad credential can never block boot."""
        if not settings.DHAN_AUTO_LOGIN:
            return False
        if not (settings.DHAN_CLIENT_ID and settings.DHAN_PIN and settings.DHAN_TOTP_SECRET):
            logger.warning(
                "Dhan auto-login is enabled but client-id / PIN / TOTP-seed are not all "
                "configured — skipping. Set them in Settings → Dhan."
            )
            return False
        try:
            from routers.auth import perform_dhan_auto_login as _dhan_auto
            await asyncio.wait_for(_dhan_auto(), timeout=20.0)
            logger.info("Dhan unattended auto-login succeeded at startup.")
            return True
        except asyncio.TimeoutError:
            logger.warning("Dhan auto-login timed out at startup (Dhan API slow/unreachable).")
        except Exception as _dhan_auto_exc:
            logger.warning(f"Dhan auto-login at startup failed (non-fatal): {_dhan_auto_exc}")
        return False

    if settings.DHAN_CLIENT_ID:
        # Bounded so a slow Dhan API can never delay boot.
        _dhan_ok = False
        if settings.DHAN_ACCESS_TOKEN:
            try:
                _dhan_ok = await asyncio.wait_for(
                    asyncio.to_thread(dhan_client.verify_session), timeout=8.0
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "Dhan token verification timed out at startup (Dhan API slow/unreachable)."
                )
            except Exception as _dhan_verify_exc:
                logger.warning(f"Dhan token verification error at startup (non-fatal): {_dhan_verify_exc}")
        if _dhan_ok:
            app_state.dhan_authenticated = True
            logger.info("Dhan session restored from stored token — no re-login needed.")
            await broadcast({"type": "DHAN_AUTH_SUCCESS"})
            log_event(None, "DHAN_SESSION_RESTORED", {"client_id": settings.DHAN_CLIENT_ID})
            # The Data-API plan is deliberately not checked automatically;
            # use check_data_plan() / GET /api/auth/dhan/diagnostics on demand.
        else:
            # No valid token: try auto-login if enabled, else stay disconnected
            # until a manual login. Auto-login broadcasts DHAN_AUTH_SUCCESS itself.
            if not await _dhan_startup_auto_login():
                # Make "flag is OFF but credentials exist" loud (log, event,
                # Telegram) — otherwise an accidentally reset DHAN_AUTO_LOGIN
                # silently costs a trading morning.
                _dhan_creds_present = bool(
                    settings.DHAN_CLIENT_ID and settings.DHAN_PIN and settings.DHAN_TOTP_SECRET
                )
                if _dhan_creds_present and not settings.DHAN_AUTO_LOGIN:
                    logger.warning(
                        "Dhan auto-login is DISABLED (DHAN_AUTO_LOGIN is off) but "
                        "credentials ARE configured — Dhan will NOT connect automatically. "
                        "Enable it in Settings → Dhan (or set DHAN_AUTO_LOGIN=True in .env "
                        "and restart) for hands-free morning login."
                    )
                    log_event(None, "DHAN_AUTOLOGIN_DISABLED", {
                        "client_id": settings.DHAN_CLIENT_ID,
                        "reason": "DHAN_AUTO_LOGIN flag is off but credentials are present",
                    })
                    try:
                        import telegram_alerts as _ta_dhan
                        await _ta_dhan.alert_dhan_autologin_disabled()
                    except Exception as _ta_exc:
                        logger.debug(f"Dhan disabled-flag alert failed: {_ta_exc}")
                else:
                    logger.warning(
                        "Dhan not connected at startup (no valid token; auto-login "
                        "failed or credentials incomplete) — log in via Settings → Dhan "
                        "to resume trading on this broker."
                    )

    dhan_supervisor.restart()     # Dhan MarketFeed WebSocket
    _make_task(_order_status_sync_loop(),                 "order_status_sync")
    _make_task(_ltp_poll_loop(),                          "ltp_poll_fallback")
    _make_task(_startup_reconciliation(),                 "startup_reconciliation")
    _make_task(_dhan_entry_rescue_loop(),                 "dhan_entry_rescue")
    _make_task(iceberg_executor.run_iceberg_loop(),       "iceberg_executor")
    _make_task(_health_monitor_loop(),                    "health_monitor")
    _make_task(_sl_recovery_loop(),                       "sl_recovery")
    _make_task(_drift_detection_loop(),                   "drift_detection")
    _make_task(run_positions_poll_loop(),                 "positions_poller")
    # Dhan-only REST safety net for WAITING_ENTRY triggers (always on): a Dhan
    # WS outage would otherwise stop a pending trigger from ever firing.
    _make_task(synthetic_engine.run_dhan_pending_poll_loop(), "dhan_pending_poll")

    # Load the Dhan instrument master (security_id lookups) in the background;
    # a download failure never blocks boot.
    async def _load_dhan_instruments_on_startup() -> None:
        try:
            ok = await dhan_instruments.async_load()
            if ok:
                logger.info("Dhan instrument master loaded on startup")
                # The feed may have started before the master loaded and
                # skipped unresolvable symbols; resubscribe to pick them up.
                dhan_supervisor.resubscribe()
                logger.info(
                    "Dhan feed: resubscribe triggered post-CSV-load "
                    "(fixes startup race for symbols skipped before master was ready)."
                )
            else:
                logger.warning(
                    "Dhan instrument master failed to load on startup "
                    "(see dhan_instruments log above). "
                    "Will retry automatically in 5 min, or trigger now via "
                    "POST /api/instruments/dhan/refresh."
                )
        except Exception as _dhan_exc:
            logger.warning(
                f"Dhan instrument master load raised an exception on startup "
                f"(non-fatal): {_dhan_exc}"
            )

    _make_task(_load_dhan_instruments_on_startup(),       "dhan_instruments_load")
    _make_task(_event_log_pruning_loop(),                 "event_log_pruner")
    _make_task(_trades_push_loop(),                       "trades_push")
    _make_task(_premarket_alert_loop(),                   "premarket_alert")
    _make_task(run_day_close_sl_loop(),                   "day_close_sl")
    # Daily Dhan token refresh so a long-running server never sits on an
    # expired token. Only active when DHAN_AUTO_LOGIN is on.
    _make_task(run_dhan_relogin_loop(),                  "dhan_relogin")
    # Heals a Dhan token that dies mid-session (the daily refresh can't).
    _make_task(run_dhan_auth_watchdog_loop(),            "dhan_auth_watchdog")
    # Daily Zerodha token refresh (post-startup so the OAuth self-callback is
    # reachable). Only active when ZERODHA_AUTO_LOGIN is on.
    _make_task(run_zerodha_relogin_loop(),               "zerodha_relogin")
    # Heals a Kite token that dies mid-session. Alerts on Telegram even with
    # ZERODHA_AUTO_LOGIN off — that is exactly when a human must intervene.
    _make_task(run_zerodha_auth_watchdog_loop(),         "zerodha_auth_watchdog")
    # Firstock login only (no trading): restore the saved session, verify every
    # 5 min, re-login only when dead. Shares one session with other apps on the
    # host via firstock_auth's token store. Never raises.
    if settings.FIRSTOCK_ENABLED:
        _make_task(firstock_session.run_firstock_session_loop(), "firstock_session")

    # Task-liveness supervisor: alerts on Telegram when a tracked task ends
    # outside shutdown. Started last so its first sweep (after a 30 s grace)
    # sees every task registered above.
    _make_task(run_task_supervisor_loop(),               "task_supervisor")

    _restore_tif_jobs()

    # ── Ghost order cleanup (runs at startup, no Kite API dependency) ─────────
    # PENDING/OPEN orders placed before today can never resolve (broker order
    # books cover the current day only), so mark them CANCELLED.
    try:
        ghost_orders = get_orders_needing_sync()
        today_date   = datetime.datetime.now().date()
        for _go in ghost_orders:
            try:
                _placed = datetime.datetime.fromisoformat(str(_go.placed_at)[:19])
                if _placed.date() < today_date:
                    update_order_status(
                        _go.id, "CANCELLED",
                        rejection_reason="Startup cleanup: ghost from previous session",
                    )
                    logger.info(
                        f"Startup: cancelled ghost order #{_go.id} "
                        f"(kite_id={_go.kite_order_id}, placed {_placed.date()})"
                    )
            except (ValueError, TypeError):
                pass   # unparseable placed_at — leave it alone
    except Exception as _gc_exc:
        logger.warning(f"Startup ghost order cleanup error (non-fatal): {_gc_exc}")

    # Auto-clear closed trades from previous trading days on every startup
    cleared_n = auto_clear_previous_day_trades()
    if cleared_n:
        logger.info(f"Auto-cleared {cleared_n} closed trade(s) from previous day(s).")

    # ── Bind-exposure guard (highest-severity hardening) ─────────────────────
    # Refuse to start on a non-loopback bind with no TERMINAL_PASSWORD: an
    # unauthenticated trading API must never be reachable off-host.
    _host = (settings.HOST or "").strip()
    _loopback = _host in ("127.0.0.1", "localhost", "::1", "")
    if not _loopback and not settings.TERMINAL_PASSWORD:
        logger.critical(
            f"REFUSING TO START: HOST={_host!r} is not loopback and no "
            "TERMINAL_PASSWORD is set. An unauthenticated trading API must never "
            "be exposed off-host. Set TERMINAL_PASSWORD in .env (or bind HOST to "
            "127.0.0.1), then restart."
        )
        raise RuntimeError(
            "Refusing to start: non-loopback HOST with no TERMINAL_PASSWORD set. "
            "Set a terminal password or bind to 127.0.0.1."
        )

    # ── First-start password ─────────────────────────────────────────────────
    # EAIR never runs without a login: a reverse proxy or tunnel in front of
    # 127.0.0.1 would otherwise put an open trading API on the internet.
    _ensure_terminal_password()

    # ── Security startup checks ───────────────────────────────────────────────
    from env_guard import protect_env_file, protect_secret_key_file
    protect_env_file()                 # chmod 600 / icacls owner-only on .env
    # .secret_key (the AES key for stored secrets) needs the same treatment:
    # crypto.py's chmod(0o600) is a no-op on Windows.
    from crypto import KEY_FILE_PATH
    protect_secret_key_file(KEY_FILE_PATH)
    _check_env_permissions()          # warn if .env is world-readable
    _ensure_jwt_secret()              # generate JWT secret if not yet set

    # ── TOTP key migration (runs once; no-op after first migration) ─────────
    # Encrypt a plaintext ZERODHA_TOTP_KEY in .env (AES-256-GCM) and clear it.
    try:
        from crypto import auto_migrate_totp_key as _migrate_totp
        from routers.auth import _save_to_env as _env_save
        if _migrate_totp(settings, _env_save):
            logger.info("TOTP key encrypted at rest — restart not required.")
    except Exception as _totp_exc:
        logger.warning(f"TOTP key migration check failed (non-fatal): {_totp_exc}")

    # ── Broker-secret migration (runs once; no-op after first migration) ─────
    # Encrypt remaining plaintext secrets at rest (AES-256-GCM); decryption is
    # transparent in config.Settings.model_post_init.
    try:
        from crypto import auto_migrate_secrets as _migrate_secrets
        from routers.auth import _save_to_env as _env_save2
        _n_sec = _migrate_secrets(settings, _env_save2)
        if _n_sec:
            logger.info(f"{_n_sec} broker secret(s) encrypted at rest — restart not required.")
    except Exception as _sec_exc:
        logger.warning(f"Broker-secret migration check failed (non-fatal): {_sec_exc}")

    log_event(None, "SERVER_START", {"version": "1.0"})
    logger.info(f"Ready → http://{settings.HOST}:{settings.PORT}")
    if settings.TERMINAL_PASSWORD:
        logger.info("Terminal password is set — open the URL above and log in to continue.")

    yield

    # ── SHUTDOWN ─────────────────────────────────────────────────────────────
    # 1. Signal all loops to stop cleanly on their next sleep() wake-up.
    app_state.shutdown_requested = True

    # 2. Stop both ticker supervisors first so no new ticks arrive.
    supervisor.stop()
    try:
        dhan_supervisor.stop()
    except Exception:
        pass

    # 3. Graceful drain ────────────────────────────────────────────────────────
    # a) Let synthetic_engine process buffered ticks (up to 2 s).
    if app_state.tick_queue is not None:
        try:
            await asyncio.wait_for(app_state.tick_queue.join(), timeout=2.0)
        except asyncio.TimeoutError:
            _q_remaining = app_state.tick_queue.qsize()
            logger.warning(
                f"Shutdown: tick_queue not fully drained in 2 s "
                f"({_q_remaining} tick(s) discarded)."
            )

    # b) One final order-status sync to catch last-minute fills.
    _open_before_sync = len([
        t for t in app_state._background_tasks if not t.done()
    ])
    try:
        _pending_orders = get_orders_needing_sync()
        if _pending_orders:
            logger.info(
                f"Shutdown: syncing {len(_pending_orders)} pending order(s) "
                "before exit…"
            )
            for _po in _pending_orders:
                try:
                    _raw = app_state.broker.get_orders()
                    for _ro in _raw:
                        if _ro.get("order_id") == _po.kite_order_id:
                            update_order_status(
                                _po.kite_order_id,
                                _ro.get("status", "UNKNOWN"),
                                _ro.get("average_price", 0.0),
                            )
                            break
                except Exception as _sync_exc:
                    logger.debug(f"Shutdown order-sync skipped: {_sync_exc}")
    except Exception as _pre_sync_exc:
        logger.debug(f"Shutdown pre-sync error: {_pre_sync_exc}")

    # c) Log TERMINAL_SHUTDOWN before task cancellation so the DB write succeeds.
    try:
        from database import get_active_trades as _get_at
        _open_trades   = len(_get_at())
        _pending_syncs = len(get_orders_needing_sync())
        log_event(None, "TERMINAL_SHUTDOWN", {
            "open_trades":    _open_trades,
            "pending_orders": _pending_syncs,
        })
        logger.info(
            f"Shutdown: TERMINAL_SHUTDOWN logged "
            f"(open_trades={_open_trades}, pending_orders={_pending_syncs})."
        )
    except Exception as _log_exc:
        logger.debug(f"Shutdown: could not log TERMINAL_SHUTDOWN: {_log_exc}")

    # 4. Cancel all tracked tasks and wait up to 8 s for them.
    _tasks = [t for t in app_state._background_tasks if not t.done()]
    if _tasks:
        for _t in _tasks:
            _t.cancel()
        try:
            await asyncio.wait_for(
                asyncio.gather(*_tasks, return_exceptions=True),
                timeout=8.0,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"Shutdown: {sum(1 for t in _tasks if not t.done())} task(s) "
                "did not finish within 8 s — forcing exit."
            )
        logger.info(f"Shutdown: {len(_tasks)} background task(s) cancelled.")

    log_event(None, "SERVER_STOP", {})
    logger.info("Server stopped.")


# ── App ───────────────────────────────────────────────────────────────────────

# The interactive API docs are off: their page loads scripts from a public CDN.
app = FastAPI(title="EAIR", version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None)


# ── Global exception handler ──────────────────────────────────────────────────
# Unhandled route exceptions are logged to the event log and broadcast as
# SYSTEM_ERROR so they appear in the UI Logs tab.

@app.exception_handler(Exception)
async def _global_exception_handler(request: Request, exc: Exception):
    tb_str    = _traceback.format_exc()
    error_str = str(exc)
    path      = request.url.path

    logger.error(f"Unhandled exception on {path}: {error_str}\n{tb_str}")

    # Persist to DB (non-blocking best-effort — don't raise on failure)
    try:
        log_event(None, "UNHANDLED_EXCEPTION", {
            "path":      path,
            "method":    request.method,
            "error":     error_str,
            "traceback": tb_str[-2000:],   # cap at 2 k chars to stay DB-friendly
        })
    except Exception:
        pass

    # Broadcast to frontend Logs tab
    try:
        await broadcast_log(
            "SYSTEM_ERROR",
            f"Unhandled error on {path}: {error_str}",
            level="ERROR",
        )
    except Exception:
        pass

    return JSONResponse(
        status_code=500,
        content={"detail": f"Internal server error: {error_str}"},
    )


# ── Middleware ────────────────────────────────────────────────────────────────

app.add_middleware(PasswordAuthMiddleware)


def _content_security_policy() -> str:
    """
    Tell the browser to load and contact nothing except this server.

    The inline script in index.html is allowed by its hash, so no other inline
    script can run. This is what enforces the README's "no third parties" promise.
    """
    hashes = ""
    try:
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        for body in _re.findall(r"<script>(.*?)</script>", html, _re.S):
            digest = base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode()
            hashes += f" 'sha256-{digest}'"
    except OSError as exc:
        logger.warning(f"Could not read index.html for the security policy: {exc}")
    return (
        "default-src 'self'; "
        f"script-src 'self'{hashes}; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "connect-src 'self'; object-src 'none'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'"
    )


_CSP = _content_security_policy()


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = _CSP
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


app.add_middleware(
    CORSMiddleware,
    # Never wildcard with credentials. Own origins only (the Vite dev proxy is
    # same-origin), plus ALLOWED_ORIGIN for an HTTPS reverse proxy.
    allow_origins=[
        o for o in [
            f"http://{settings.HOST}:{settings.PORT}",
            f"http://localhost:{settings.PORT}",
            f"http://127.0.0.1:{settings.PORT}",
            (settings.ALLOWED_ORIGIN or "").strip(),
        ] if o
    ],
    allow_credentials=True,
    allow_methods=["*"], allow_headers=["*"],
)


# ── Static files ──────────────────────────────────────────────────────────────

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ── Route registration ────────────────────────────────────────────────────────
# Order matters: system router registers "/" which must not shadow other routes.

app.include_router(system_router.router)
app.include_router(auth_router.router)
app.include_router(trades_router.router)
app.include_router(holdings_router.router)
if settings.FIRSTOCK_ENABLED:   # hidden by default; its UI hides itself on 404
    app.include_router(firstock_router.router)
app.include_router(risk_router.router)
app.include_router(webhook_router.router)
if charts_router is not None:
    app.include_router(charts_router.router)

# Prometheus metrics scrape endpoint
from metrics import router as _metrics_router
app.include_router(_metrics_router)


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=False,
        ws_ping_interval=20,   # send WS ping every 20 s
        ws_ping_timeout=60,    # close connection if pong missing after 60 s
    )
