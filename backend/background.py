"""
background.py — Thin coordinator: imports and re-exports all background loops.

The actual loop implementations live in the loops/ package:
  loops/order_sync.py      — _order_status_sync_loop, _cancel_waiting_entry
  loops/ltp_poll.py        — _ltp_poll_loop
  loops/reconciliation.py  — _startup_reconciliation, _sl_recovery_loop
  loops/drift.py           — _drift_detection_loop
  loops/health.py          — _health_monitor_loop, _compute_health_findings

External callers (main.py, routers/) continue to import from ``background``
unchanged — this file is purely a re-export shim.
"""
from loops.order_sync import (       # noqa: F401
    _KITE_STATUS_MAP,
    _cancel_waiting_entry,
    _order_status_sync_loop,
)
from loops.ltp_poll import (         # noqa: F401
    _ltp_poll_loop,
)
from loops.reconciliation import (   # noqa: F401
    _startup_reconciliation,
    _sl_recovery_loop,
    _dhan_entry_rescue_loop,
    rescue_stuck_dhan_entries,
)
from loops.drift import (            # noqa: F401
    _drift_detection_loop,
)
from loops.health import (           # noqa: F401
    _compute_health_findings,
    _health_monitor_loop,
)
from loops.day_close_sl import (     # noqa: F401
    run_day_close_sl_loop,
)
from loops.dhan_relogin import (    # noqa: F401
    run_dhan_relogin_loop,
    run_dhan_auth_watchdog_loop,
)
from loops.zerodha_relogin import (  # noqa: F401
    run_zerodha_relogin_loop,
    run_zerodha_auth_watchdog_loop,
)

__all__ = [
    "_KITE_STATUS_MAP",
    "_cancel_waiting_entry",
    "_order_status_sync_loop",
    "_ltp_poll_loop",
    "_startup_reconciliation",
    "_sl_recovery_loop",
    "_dhan_entry_rescue_loop",
    "rescue_stuck_dhan_entries",
    "_drift_detection_loop",
    "_compute_health_findings",
    "_health_monitor_loop",
    "run_day_close_sl_loop",
    "run_dhan_relogin_loop",
    "run_dhan_auth_watchdog_loop",
    "run_zerodha_relogin_loop",
    "run_zerodha_auth_watchdog_loop",
]
