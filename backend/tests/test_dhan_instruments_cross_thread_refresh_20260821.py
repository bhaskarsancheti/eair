"""
Regression test for the 2026-08-21 dhan_instruments.py cross-thread
auto-refresh incident.

Background: an uncommitted local edit replaced the working
_schedule_refresh() (which bridges onto the captured main event loop via
asyncio.run_coroutine_threadsafe(), the same pattern ticker_supervisor.py /
dhan_ticker_supervisor.py use for their _bridge() helpers) with a simpler
version using asyncio.get_event_loop(). That call raises RuntimeError when
made from a thread with no running loop of its own -- which is exactly the
situation get_security_id() (and therefore _maybe_auto_refresh()) is in
every time it's called from synthetic_engine.py, routers/trades.py, or
order_actions.py, all of which invoke broker.get_ltp() via
asyncio.to_thread(). The exception was silently swallowed (bare
`except RuntimeError: pass`, no log line), so the instrument-table
auto-refresh silently stopped firing from the call sites that actually
trigger it in practice -- no error, no alert, just a table that quietly
stops updating.

This was caught and reverted back to the working _schedule_refresh()
pattern on 2026-08-21, before it was ever deployed. These tests exist so
it can't silently regress again: test_cross_thread_refresh_actually_fires
would fail against the broken version (it uses asyncio.get_event_loop()
internally and either raises or silently no-ops depending on thread
context) and passes against the fixed one.
"""
import asyncio
import datetime
import threading

import pytest

import dhan_instruments as di


# ── Isolation ─────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate():
    """Snapshot and restore every module global these tests touch."""
    saved = {
        k: getattr(di, k)
        for k in ("_last_loaded", "_load_error", "_load_failed_at",
                   "_main_loop", "_async_load", "_lookup", "_reverse", "_sync_load")
    }
    # The real async_load() is still called to capture the main loop, but the
    # CSV download it wraps is stubbed: these tests are about cross-thread
    # scheduling, and a live download of Dhan's instrument master (tens of MB)
    # made them time out on CI runners and offline machines.
    di._sync_load = lambda: True
    yield
    for k, v in saved.items():
        setattr(di, k, v)


def _run_main_loop_in_thread():
    """
    Starts a real asyncio event loop running in its own dedicated thread --
    standing in for the app's actual main loop (started once at process
    startup by main.py's lifespan, same as _main_loop is captured there
    for real via dhan_instruments.async_load()).

    Returns (loop, thread). Caller is responsible for stopping it:
        loop.call_soon_threadsafe(loop.stop); thread.join()
    """
    ready = threading.Event()
    holder = {}

    def _target():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        holder["loop"] = loop
        ready.set()
        loop.run_forever()

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    ready.wait(timeout=5)
    return holder["loop"], t


# ── Tests ──────────────────────────────────────────────────────────────────────

def test_get_event_loop_raises_from_a_plain_background_thread():
    """
    Documents *why* the regression was silent: confirms that
    asyncio.get_event_loop() genuinely raises RuntimeError when called from
    a thread with no running loop of its own -- the exact situation
    get_security_id() is in when called via asyncio.to_thread() from
    synthetic_engine.py / routers/trades.py / order_actions.py. If this
    assumption ever stops holding (a future Python version changes the
    behaviour), this test breaks loudly and calls attention to it, instead
    of the fix silently relying on undocumented behaviour.
    """
    result = {}

    def worker():
        try:
            result["loop"] = asyncio.get_event_loop()
        except RuntimeError as exc:
            result["error"] = exc

    t = threading.Thread(target=worker)
    t.start()
    t.join(timeout=5)

    assert "error" in result, (
        "asyncio.get_event_loop() did not raise from a plain background "
        "thread -- the assumption this fix relies on no longer holds, "
        "re-check the scheduling logic in _maybe_auto_refresh()."
    )
    assert isinstance(result["error"], RuntimeError)


def test_cross_thread_refresh_actually_fires_on_stale_cache():
    """
    The core regression test. Simulates the real call shape end to end:
      1. The main loop captures itself via async_load() at "startup"
         (mirrors main.py's lifespan call).
      2. The cache is marked stale.
      3. _maybe_auto_refresh() is invoked from a plain background thread
         with NO running loop of its own -- exactly like get_security_id()
         is when called from inside asyncio.to_thread() broker code.
      4. Assert the refresh coroutine actually ran, proven by a
         threading.Event it sets, not just that scheduling didn't raise.
    """
    refreshed = threading.Event()

    async def fake_async_load():
        await asyncio.sleep(0)
        refreshed.set()
        return True

    di._async_load = fake_async_load

    main_loop, main_thread = _run_main_loop_in_thread()
    try:
        # Mirrors main.py's startup call, which captures _main_loop as a
        # side effect of the real async_load().
        fut = asyncio.run_coroutine_threadsafe(di.async_load(), main_loop)
        fut.result(timeout=5)
        assert di._main_loop is main_loop

        refreshed.clear()  # the startup call above already set it once
        di._last_loaded = datetime.datetime.now() - datetime.timedelta(hours=999)

        def worker_thread_call():
            di._maybe_auto_refresh()

        t = threading.Thread(target=worker_thread_call)
        t.start()
        t.join(timeout=5)

        assert refreshed.wait(timeout=5), (
            "Refresh did not fire across the thread boundary -- "
            "_schedule_refresh() / run_coroutine_threadsafe() bridging is broken."
        )
    finally:
        main_loop.call_soon_threadsafe(main_loop.stop)
        main_thread.join(timeout=5)


def test_cross_thread_refresh_fires_on_startup_retry_path():
    """Same as above but for the OTHER trigger: a failed startup load retrying."""
    refreshed = threading.Event()

    async def fake_async_load():
        await asyncio.sleep(0)
        refreshed.set()
        return True

    di._async_load = fake_async_load

    main_loop, main_thread = _run_main_loop_in_thread()
    try:
        fut = asyncio.run_coroutine_threadsafe(di.async_load(), main_loop)
        fut.result(timeout=5)
        refreshed.clear()

        # Simulate: startup load failed, retry window has elapsed.
        di._last_loaded = None
        di._load_failed_at = datetime.datetime.now() - datetime.timedelta(
            minutes=di.RETRY_AFTER_FAILURE_MINS + 1
        )

        def worker_thread_call():
            di._maybe_auto_refresh()

        t = threading.Thread(target=worker_thread_call)
        t.start()
        t.join(timeout=5)

        assert refreshed.wait(timeout=5), (
            "Startup-failure retry did not fire across the thread boundary."
        )
    finally:
        main_loop.call_soon_threadsafe(main_loop.stop)
        main_thread.join(timeout=5)
