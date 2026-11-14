"""
loops/task_supervisor.py — Task-liveness supervisor.

[2026-09-02 FIX / Phase 4] Every one of the ~14+ background loops launched in
main.py already wraps its own body in try/except, so an ordinary runtime
error inside a loop iteration self-heals (logged, loop keeps going). The gap
this closes is narrower but real: an exception OUTSIDE that inner guard (in
the loop function's own setup code, or between its try/except and the next
sleep) kills the asyncio.Task permanently, with zero detection — main.py's
app_state._background_tasks list still holds the (now-finished) Task object,
but nothing ever looks at task.done() again. Confirmed absent in three prior
audits (08-19, 08-23, 09-02).

This loop periodically sweeps app_state._background_tasks and fires an alert
the first time it finds a tracked task that has finished outside of a
recognized shutdown. It does NOT restart the dead task — see the module
docstring note in the alert itself: restarting a half-dead asyncio task
safely (without duplicating broker subscriptions, DB connections, etc.) is a
larger structural change than this pass is scoped for. Detection first;
auto-restart can follow once this has run in production for a while.

[2026-09-02 FIX, same day] Two real bugs found from the first production run
of this loop (task_supervisor.py had never run in prod until this deploy):

1. A handful of tasks are ONE-SHOT startup jobs by design — they run once,
   do their work (catching their own exceptions internally), and return.
   That's success, not death. The original sweep only checked task.done(),
   which is True for both a clean return and a crash, so every one-shot task
   was guaranteed to be reported "dead" on the very first sweep after every
   single restart — see _ONE_SHOT_TASKS below. Now only alerts on a one-shot
   task if it actually raised or was cancelled.

2. The alert level/paging was hardcoded to the loudest tier for every dead
   task regardless of the _SEVERITY_NOTES table already attached to it, so
   e.g. `trades_push` (LOW) and `tick_consumer` (CRITICAL) dying looked
   identical to Telegram and the event log. Now maps each task's severity
   tier to the codebase's actual log-level taxonomy (INFO/WARNING/ERROR —
   "CRITICAL" was never used anywhere else in this codebase) and only pages
   Telegram for the HIGH/CRITICAL tier: those are the tasks whose silent
   death is an unmonitored live-money risk (SL/Target watching, order
   confirmation, entry rescue, iceberg advancement, EOD forced exits, queued
   command processing). Everything else still logs (visible in the app,
   persisted to the DB event log) but does not interrupt the phone — a dead
   `event_log_pruner` is not worth breaking focus over mid-session, and
   paging for it either way trains the loudest channel to be ignored, which
   is the one failure mode this supervisor exists to prevent.
"""
import asyncio
import logging

import app_state
import telegram_alerts
from broadcaster import broadcast_log

logger = logging.getLogger("background.task_supervisor")

# How often to sweep. Short enough that a Tier-1 loop dying (e.g. the SL/
# Target tick consumer) is caught within a couple of minutes, long enough
# that the sweep itself is negligible overhead.
_SWEEP_INTERVAL_SECS = 90

# Human-readable consequence-if-dead, ranked by the 2026-09-02 audit
# (worst first). Falls back to a generic note for any task name not listed
# here, so a future loop added to main.py is still covered even before this
# dict is updated for it. The leading word ("CRITICAL"/"HIGH"/"MEDIUM"/"LOW")
# is parsed by _severity_tier() below to decide log level and Telegram
# paging — keep it as the first token before " — " if you add an entry.
_SEVERITY_NOTES = {
    "tick_consumer":          "CRITICAL — SL/Target exits are no longer monitored for ANY open position.",
    "order_status_sync":      "CRITICAL — order fills/cancels will never be confirmed from the broker.",
    "sl_recovery":            "CRITICAL — recovery sweep for missed SL/Target fires is offline.",
    "dhan_entry_rescue":      "HIGH — stuck Dhan entry orders will no longer be rescued.",
    "iceberg_executor":       "HIGH — iceberg orders in progress will stop advancing to their next chunk.",
    "day_close_sl":           "HIGH — end-of-day forced SL exits will not fire.",
    "positions_poller":       "MEDIUM — position/price data may go stale.",
    "ltp_poll_fallback":      "MEDIUM — LTP fallback polling is offline (WebSocket-only pricing until restart).",
    "drift_detection":        "MEDIUM — DB vs broker drift will no longer be auto-detected.",
    "dhan_pending_poll":      "MEDIUM — Dhan pending-order status polling is offline.",
    "dhan_relogin":           "MEDIUM — Dhan will not auto-recover from a dead session.",
    "dhan_auth_watchdog":     "MEDIUM — Dhan auth/feed health is no longer watched; degrades to manual re-login only.",
    "zerodha_relogin":        "MEDIUM — Zerodha will not auto-recover from a dead session.",
    "zerodha_auth_watchdog":  "MEDIUM — Zerodha auth/feed health is no longer watched; degrades to manual re-login only.",
    "zerodha_startup_login":  "MEDIUM — one-shot startup login attempt; a failure here means Zerodha needs a "
                               "manual login this session — zerodha_relogin/zerodha_auth_watchdog may recover it "
                               "automatically once running.",
    "health_monitor":         "LOW — /api/health snapshots and health-critical alerts stop updating.",
    "trades_push":            "LOW — the frontend's periodic trades push (2s) stops; WebSocket updates still work.",
    "event_log_pruner":       "LOW — the event log will grow unbounded until restart.",
    "premarket_alert":        "LOW — the 09:00 IST unprotected-position alert will not fire today.",
    "dhan_instruments_load":  "LOW — one-shot startup task; a failure here does not affect steady-state trading.",
    "startup_reconciliation": "LOW — one-shot startup task; a failure here does not affect steady-state trading.",
    "command_worker":         "HIGH — queued terminal commands will no longer be processed.",
}
_DEFAULT_NOTE = "Severity unlisted — check what this loop does before deciding urgency."

# Tasks that are EXPECTED to complete and exit under normal operation — a
# clean return (no exception, not cancelled) is success, not death. Every
# other tracked task is a `while True`-style loop that should never finish
# on its own, so task.done() on those always means something actually broke.
_ONE_SHOT_TASKS = {"dhan_instruments_load", "startup_reconciliation", "zerodha_startup_login"}

# Severity tier -> (broadcast_log level, page Telegram?). HIGH/CRITICAL are
# the tasks whose silent death is an unmonitored live-money risk; everything
# else logs (visible in-app, persisted) without interrupting the phone.
_TIER_TREATMENT = {
    "CRITICAL": ("ERROR", True),
    "HIGH":     ("ERROR", True),
    "MEDIUM":   ("WARNING", False),
    "LOW":      ("WARNING", False),
}
_DEFAULT_TREATMENT = ("WARNING", False)  # unlisted severity: log it, don't page on an unknown quantity


def _severity_tier(severity_note: str) -> tuple:
    """Map a _SEVERITY_NOTES value's leading word to (log_level, page_telegram)."""
    tier = severity_note.split(" — ", 1)[0].strip()
    return _TIER_TREATMENT.get(tier, _DEFAULT_TREATMENT)


# Task names already alerted on, so a repeat sweep doesn't re-fire every
# _SWEEP_INTERVAL_SECS for the same dead task. Bounded by the fixed, small
# number of named background tasks (~20) — no unbounded-growth concern.
_alerted_dead_tasks: set = set()


async def _handle_finished_task(task: asyncio.Task) -> None:
    """Evaluate one finished, not-yet-alerted task and alert if it actually died.

    Split out from the sweep loop so it's directly unit-testable (construct a
    finished Task, monkeypatch broadcast_log/telegram_alerts, call this once)
    without needing to drive the infinite sweep loop itself.
    """
    name = task.get_name()
    _alerted_dead_tasks.add(name)

    cancelled = task.cancelled()
    exc = None if cancelled else task.exception()

    if name in _ONE_SHOT_TASKS and not cancelled and exc is None:
        # Expected: the one-shot task ran to completion. Not a failure — no
        # alert, just a quiet confirmation in the log.
        logger.info(f"Task supervisor: one-shot task '{name}' completed normally.")
        return

    error = ""
    if cancelled:
        # Cancelled outside a recognized shutdown (e.g. an external
        # supervisor process sent it a signal we didn't route through
        # shutdown_requested) — still worth a (lower-key) note, not silence.
        error = "Task was cancelled (not via a recognized terminal shutdown)."
    elif exc is not None:
        error = f"{type(exc).__name__}: {exc}"

    severity_note = _SEVERITY_NOTES.get(name, _DEFAULT_NOTE)
    log_level, page_telegram = _severity_tier(severity_note)
    logger.error(
        f"Task supervisor: background task '{name}' has died. "
        f"{severity_note} {error}"
    )
    try:
        await broadcast_log(
            "BACKGROUND_TASK_DIED",
            f"Background task '{name}' has died — {severity_note}",
            level=log_level,
        )
    except Exception as _bcast_exc:
        logger.debug(f"Task supervisor: broadcast_log failed: {_bcast_exc}")
    if page_telegram:
        try:
            await telegram_alerts.alert_background_task_died(name, severity_note, error)
        except Exception as _alert_exc:
            logger.debug(f"Task supervisor: Telegram alert failed: {_alert_exc}")


async def _sweep_once() -> None:
    """One pass over app_state._background_tasks. Split out for testability."""
    if app_state.shutdown_requested:
        return
    for task in list(app_state._background_tasks):
        name = task.get_name()
        if not task.done() or name in _alerted_dead_tasks:
            continue
        await _handle_finished_task(task)


async def run_task_supervisor_loop() -> None:
    logger.info(f"Task supervisor: started (sweep every {_SWEEP_INTERVAL_SECS}s).")
    # Let startup finish creating every _make_task() call before the first sweep.
    await asyncio.sleep(30)
    while True:
        try:
            await _sweep_once()
        except Exception as exc:
            # The supervisor's own sweep must never die silently — but unlike
            # the tasks it watches, there's no meta-supervisor for this one,
            # so just log and keep going.
            logger.warning(f"Task supervisor sweep error (non-fatal): {exc}")

        await asyncio.sleep(_SWEEP_INTERVAL_SECS)
