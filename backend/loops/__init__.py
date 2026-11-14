"""
loops/ — Background-loop modules extracted from background.py.

Re-exports everything that external callers (main.py, routers/) expect to find
on the ``background`` module.  Import from here or from background.py — both work.
"""
from loops.order_sync     import _KITE_STATUS_MAP, _cancel_waiting_entry, _order_status_sync_loop
from loops.ltp_poll       import _ltp_poll_loop
from loops.reconciliation import _startup_reconciliation, _sl_recovery_loop
from loops.drift          import _drift_detection_loop
from loops.health         import _compute_health_findings, _health_monitor_loop
from loops.day_close_sl   import run_day_close_sl_loop

__all__ = [
    "_KITE_STATUS_MAP",
    "_cancel_waiting_entry",
    "_order_status_sync_loop",
    "_ltp_poll_loop",
    "_startup_reconciliation",
    "_sl_recovery_loop",
    "_drift_detection_loop",
    "_compute_health_findings",
    "_health_monitor_loop",
    "run_day_close_sl_loop",
]
