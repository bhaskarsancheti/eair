"""
dhan_client.py — Thread-safe singleton wrapper around DhanHQ SDK.

2026-08-20: this module was split into four focused modules:
  - dhan_auth.py    — session/token lifecycle, verification, auth-failure
                      classification, and self-healing (re-mint / re-login).
  - dhan_quota.py   — REST backpressure, quota ledger, rate-limit detection,
                      data-plan/entitlement checks, HTTP diagnostics.
  - dhan_market_data.py — LTP/historical market data, security-id resolution.
  - dhan_orders.py  — orders/trades/positions/holdings/profile/funds and
                      order placement/cancel/modify.

dhan_client.py itself is now a thin re-export facade so every existing
caller (`import dhan_client; dhan_client.get_ltp(...)` or
`from dhan_client import get_ltp`) keeps working unchanged: every function
that used to live directly in this file is re-exported below, grouped by
the module it now actually lives in.

Compatibility note on internal ("_"-prefixed) module-level state: this
facade also exposes a module-level __getattr__ (PEP 562) that does a LIVE
lookup into the four submodules for any name not statically re-exported
below (quota counters, caches, token-lifecycle timestamps, etc). This keeps
direct reads of internal state (e.g. `dhan_client._rest_fail_streak`,
`dhan_client._ltp_miss`, as used by backend/tests/test_dhan_*.py) correct
and live, and keeps in-place mutation (`.clear()`, `.update()`, item
assignment) of the shared dict/set state fully working, because it returns
the SAME object the owning submodule uses internally.

KNOWN LIMITATION: a direct REASSIGNMENT of a scalar internal through this
facade — e.g. `dhan_client._rest_fail_streak = 0` or
`dhan_client._quota_loaded = True`, as several tests in backend/tests/ do —
does NOT propagate to the owning submodule. Python modules have no
`__setattr__` hook (only `__getattr__`/`__dir__`, per PEP 562), so such an
assignment only creates a local override on THIS module object; the real
`_rest_fail_streak` global that dhan_quota.py's own functions read and
write via `global` is untouched, and after that point `dhan_client.X`
reads will also return the stale local override instead of falling through
to the live submodule value. This affects only the handful of
backend/tests/test_dhan_*.py fixtures that poke private scalars through
the `dhan_client`/`dc` alias (see split notes) — no production caller
(main.py, routers/*.py, loops/*.py, dhan_ticker_supervisor.py,
dhan_broker.py, synthetic_engine.py) reassigns private internals through
this module; they only call the public functions re-exported below.
"""
import dhan_auth
import dhan_quota
import dhan_market_data
import dhan_orders

from dhan_auth import (
    DhanLogin_direct,
    _apply_token,
    _claim_forced_probe,
    _claim_relogin_slot,
    _confirm_and_heal,
    _emit_totp_diagnostic,
    _escalate_to_watchdog,
    _extract_access_token,
    _heal_attempt_roll_day,
    _heal_sustained,
    _is_benign_empty,
    _is_orderless_call,
    _log_auth_event,
    _log_sustained_rejection,
    _looks_like_auth_expiry,
    _looks_like_persistent_token_rejection,
    _maybe_heal_sustained_rejection,
    _note_auth_failure,
    _note_dh906,
    _note_not_confirmed,
    _prune_mints,
    _remarks_fields,
    _store_path_for_log,
    _strong_auth_evidence,
    _sustained_budget_left,
    adopt_from_store,
    auto_login,
    classify_failure,
    clear_access_token,
    dh906_corroboration,
    exchange_token,
    external_invalidation_suspected,
    generate_login_url,
    get_access_token,
    get_client_id,
    get_dhan,
    heal_allowed,
    heal_attempt_allowed,
    heal_attempts_today,
    heal_circuit_open,
    is_connected,
    last_token_expiry,
    mints_in_window,
    note_heal_attempt,
    note_heal_result,
    note_token_death,
    note_token_minted,
    reset_heal_circuit,
    set_access_token,
    token_age_s,
    token_fingerprint,
    verify_session,
    verify_session_state,
)

from dhan_quota import (
    _call_family,
    _clear_data_api_rejected,
    _install_http_diagnostics,
    _is_data_api_url,
    _is_rate_limited,
    _log_http_error,
    _maybe_alert_quota,
    _quota_bucket,
    _quota_load,
    _quota_persist,
    _quota_store_path,
    _rate_limit_active,
    _url_to_call,
    _warn_if_data_plan_expiring,
    call_fail_streak,
    call_failing_for,
    check_data_plan,
    data_api_reject_detail,
    data_api_rejected,
    data_plan,
    note_data_api_rejected,
    note_quota_call,
    note_rate_limited,
    note_rest_failure,
    note_rest_success,
    note_rest_suppressed,
    quota_report,
    quota_used,
    rate_limit_hits,
    rate_limited,
    reset_rest_backoff,
    rest_backoff_remaining,
    rest_gate_open,
)

from dhan_market_data import (
    _clear_ltp_miss,
    _ltp_key,
    _marketfeed_gate,
    _note_ltp_miss,
    _resolve_security_id,
    _zip_dhan_candles,
    get_historical,
    get_ltp,
    get_ltps,
    get_security_id_as_token,
    ltp_suppressed,
    unpriceable_instruments,
)

from dhan_orders import (
    _map_exchange,
    _map_product,
    _market_protection_price,
    _normalise_dhan_status,
    _normalize_dhan_holding,
    _positions_fallback,
    _unwrap_dhan_payload,
    cancel_order,
    get_fund_limits,
    get_holdings,
    get_orders,
    get_positions,
    get_profile,
    get_trade_book,
    invalidate_orders_cache,
    modify_order,
    modify_to_market,
    place_entry_order,
    place_exit_order,
)


_SUBMODULES = (dhan_auth, dhan_quota, dhan_market_data, dhan_orders)


def __getattr__(name):
    """PEP 562 fallback: live lookup for any name not statically re-exported
    above (module-level state such as quota counters, caches, and
    token-lifecycle timestamps that live in one of the four split modules).
    Resolved fresh on every access — never cached here — so this always
    reflects the owning submodule's current value/object, including after
    that submodule reassigns its own global (see split notes in the module
    docstring for the one-way limitation on writes made *through* this
    facade).
    """
    for mod in _SUBMODULES:
        if hasattr(mod, name):
            return getattr(mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    names = set(globals().keys())
    for mod in _SUBMODULES:
        names.update(n for n in dir(mod) if not n.startswith("__"))
    return sorted(names)
