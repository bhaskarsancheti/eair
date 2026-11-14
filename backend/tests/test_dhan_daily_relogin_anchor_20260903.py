"""
Regression tests for the 2026-09-03 fix to the daily Dhan re-login loop.

Background (see docs/ARCHITECTURE.md Fix history 2026-09-03 and the kitelogs20260903
investigation): the loop's skip condition used to be "is the current token
still valid" (app_state.dhan_authenticated and verify_session()). Dhan tokens
carry a flat 24h TTL from mint (confirmed empirically: a token minted
2026-09-02 09:35:24 expired 2026-09-03 09:35:24, to the millisecond). A token
minted by a mid-morning reactive/watchdog heal is still comfortably "valid"
~22h later at DHAN_RELOGIN_TIME (07:45), so the old check skipped the daily
refresh every single day, the mint anchor never moved off the heal's clock
time, and the token kept expiring mid-session — self-healed in ~9s by the
reactive DH-901 path, but a recurring, avoidable live-trading-hours event.

These tests freeze the new behaviour:
  1. A shared-store token younger than RECENT_MINT_WINDOW_S is today's refresh
     — no mint fired.
  2. A shared-store token OLDER than RECENT_MINT_WINDOW_S forces a fresh mint
     via perform_dhan_auto_login(force=True), even if app_state.dhan_authenticated
     is True (i.e. even though the current token still verifies) — this is
     the exact case the old code got wrong.
  3. note_token_death() tags a death with near_24h_ttl / market_hours so a
     recurrence like this is visible in the event log at a glance, without
     needing another multi-session investigation.
"""
import asyncio
import datetime

import pytest

import app_state
import dhan_auth
import dhan_client
import dhan_token_store
import loops.dhan_relogin as relogin
import routers.auth as auth_router

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


@pytest.fixture(autouse=True)
def _isolate():
    saved_shutdown = app_state.shutdown_requested
    saved_dhan_auth = app_state.dhan_authenticated
    saved_loop_state = {
        k: getattr(relogin, k) for k in (
            "_last_success_date", "_fail_date", "_fail_count",
            "_next_attempt_ts", "_alerted_date",
        )
    }
    app_state.shutdown_requested = False
    yield
    app_state.shutdown_requested = saved_shutdown
    app_state.dhan_authenticated = saved_dhan_auth
    for k, v in saved_loop_state.items():
        setattr(relogin, k, v)


async def _drive_one_decision(monkeypatch, shared_age_s):
    """Run run_dhan_relogin_loop() through exactly one fire_dt decision, then
    stop it — by making the loop's own asyncio.sleep(30) flip shutdown."""
    fixed_now = datetime.datetime(2026, 9, 4, 7, 50, 0, tzinfo=IST)
    monkeypatch.setattr(relogin, "ist_now", lambda: fixed_now)
    monkeypatch.setattr(relogin, "_credentials_ready", lambda: True)
    monkeypatch.setattr(relogin, "_parse_relogin_time", lambda: (7, 45))
    monkeypatch.setattr(dhan_token_store, "age_s", lambda *a, **k: shared_age_s)
    monkeypatch.setattr(dhan_client, "adopt_from_store", lambda: False)

    async def _fast_sleep(_secs):
        app_state.shutdown_requested = True

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)
    await asyncio.wait_for(relogin.run_dhan_relogin_loop(), timeout=5.0)


@pytest.mark.asyncio
async def test_skips_mint_when_shared_token_was_minted_recently(monkeypatch):
    async def _fail_if_called(*a, **k):
        raise AssertionError("perform_dhan_auto_login must not be called")
    monkeypatch.setattr(auth_router, "perform_dhan_auto_login", _fail_if_called)

    await _drive_one_decision(monkeypatch, shared_age_s=120.0)

    assert relogin._last_success_date == "2026-09-04"


@pytest.mark.asyncio
async def test_forces_mint_when_shared_token_is_old_even_if_still_valid(monkeypatch):
    calls = []

    async def _record(*a, **k):
        calls.append(k.get("force", a[0] if a else None))
        return {"status": "ok"}

    monkeypatch.setattr(auth_router, "perform_dhan_auto_login", _record)
    # The old bug: this flag being True (token "still verifies") used to be
    # exactly what caused the daily loop to skip. It must NOT matter now.
    app_state.dhan_authenticated = True

    await _drive_one_decision(monkeypatch, shared_age_s=22 * 3600.0)

    assert calls == [True], "expected exactly one forced mint"
    assert relogin._last_success_date == "2026-09-04"


@pytest.mark.asyncio
async def test_forces_mint_when_no_shared_token_record_exists(monkeypatch):
    """dhan_token_store.age_s() returns inf when the store is empty/unreadable
    — must be treated as 'not recent', not crash the comparison."""
    calls = []

    async def _record(*a, **k):
        calls.append(k.get("force"))
        return {"status": "ok"}

    monkeypatch.setattr(auth_router, "perform_dhan_auto_login", _record)

    await _drive_one_decision(monkeypatch, shared_age_s=float("inf"))

    assert calls == [True]
    assert relogin._last_success_date == "2026-09-04"


def test_note_token_death_flags_ordinary_24h_expiry_during_market_hours(monkeypatch):
    logged = {}

    def _capture_log_event(_conn, event, payload):
        if event == "DHAN_TOKEN_LIFETIME":
            logged.update(payload)

    import database
    monkeypatch.setattr(database, "log_event", _capture_log_event)
    monkeypatch.setattr(dhan_auth, "token_age_s", lambda: 86403.5)
    monkeypatch.setattr(dhan_auth, "_token_fp", "", raising=False)
    monkeypatch.setattr(dhan_auth, "token_fingerprint", lambda *a, **k: "deadbeef")

    fixed_now = datetime.datetime(2026, 9, 3, 9, 35, 27, tzinfo=IST)
    import utils
    monkeypatch.setattr(utils, "ist_now", lambda: fixed_now)

    saved_counted = set(dhan_auth._counted_death_fps)
    saved_short = list(dhan_auth._short_life_fps)
    try:
        dhan_auth._counted_death_fps.discard("deadbeef")
        dhan_auth.note_token_death("positions fetch")
    finally:
        dhan_auth._counted_death_fps.clear()
        dhan_auth._counted_death_fps.update(saved_counted)
        dhan_auth._short_life_fps[:] = saved_short

    assert logged.get("near_24h_ttl") is True
    assert logged.get("market_hours") is True


def test_note_token_death_does_not_flag_a_safe_premarket_expiry(monkeypatch):
    logged = {}

    def _capture_log_event(_conn, event, payload):
        if event == "DHAN_TOKEN_LIFETIME":
            logged.update(payload)

    import database
    monkeypatch.setattr(database, "log_event", _capture_log_event)
    monkeypatch.setattr(dhan_auth, "token_age_s", lambda: 86402.0)
    monkeypatch.setattr(dhan_auth, "_token_fp", "", raising=False)
    monkeypatch.setattr(dhan_auth, "token_fingerprint", lambda *a, **k: "cafef00d")

    fixed_now = datetime.datetime(2026, 9, 4, 7, 45, 30, tzinfo=IST)
    import utils
    monkeypatch.setattr(utils, "ist_now", lambda: fixed_now)

    saved_counted = set(dhan_auth._counted_death_fps)
    saved_short = list(dhan_auth._short_life_fps)
    try:
        dhan_auth._counted_death_fps.discard("cafef00d")
        dhan_auth.note_token_death("auth_watchdog")
    finally:
        dhan_auth._counted_death_fps.clear()
        dhan_auth._counted_death_fps.update(saved_counted)
        dhan_auth._short_life_fps[:] = saved_short

    assert logged.get("near_24h_ttl") is True
    assert logged.get("market_hours") is False
