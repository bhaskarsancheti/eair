"""
tests/test_task_supervisor_20260902.py

Coverage for loops/task_supervisor.py, added 2026-09-02 the same day the
loop first ran in production and immediately mis-fired: three one-shot
startup tasks (dhan_instruments_load, startup_reconciliation,
zerodha_startup_login) completed normally right after boot, but the sweep
treated task.done() alone as "died" and paged Telegram with level="CRITICAL"
for all three — every single restart, unconditionally. This file locks in
the fix: one-shot tasks that complete cleanly are not alerted on, and the
alert's log level / Telegram paging now follow each task's actual severity
tier (_SEVERITY_NOTES) instead of a hardcoded "CRITICAL" that paged for
everything regardless of real urgency.

No prior test coverage existed for this module at all (confirmed via `ls
tests/ | grep -i supervisor` before writing this).
"""
import asyncio

import pytest
from unittest.mock import AsyncMock, patch

import app_state
from loops import task_supervisor


@pytest.fixture(autouse=True)
def _isolate_supervisor_state():
    """task_supervisor._alerted_dead_tasks and app_state's task-tracking
    fields are module-level mutable state, not reset by the DB-isolation
    fixture in conftest.py (this loop touches no DB). Save/restore around
    each test so tests in this file can't leak into each other or into
    other test modules that also read app_state._background_tasks."""
    saved_alerted = set(task_supervisor._alerted_dead_tasks)
    saved_tasks = list(app_state._background_tasks)
    saved_shutdown = app_state.shutdown_requested
    task_supervisor._alerted_dead_tasks.clear()
    app_state._background_tasks = []
    app_state.shutdown_requested = False
    yield
    task_supervisor._alerted_dead_tasks.clear()
    task_supervisor._alerted_dead_tasks.update(saved_alerted)
    app_state._background_tasks = saved_tasks
    app_state.shutdown_requested = saved_shutdown


async def _finished_task(name: str, *, raises: Exception = None, cancel: bool = False) -> asyncio.Task:
    """Build a real, already-finished asyncio.Task with a chosen outcome."""
    async def _body():
        if raises is not None:
            raise raises
        return "ok"

    t = asyncio.create_task(_body(), name=name)
    if cancel:
        t.cancel()
    try:
        await t
    except (Exception, asyncio.CancelledError):
        pass
    assert t.done()
    return t


# ── _severity_tier() — pure parsing logic ──────────────────────────────────

@pytest.mark.parametrize("note,expected", [
    ("CRITICAL — SL/Target exits are no longer monitored.", ("ERROR", True)),
    ("HIGH — stuck Dhan entry orders will no longer be rescued.", ("ERROR", True)),
    ("MEDIUM — position/price data may go stale.", ("WARNING", False)),
    ("LOW — the event log will grow unbounded until restart.", ("WARNING", False)),
    ("Severity unlisted — check what this loop does before deciding urgency.", ("WARNING", False)),
])
def test_severity_tier_parsing(note, expected):
    assert task_supervisor._severity_tier(note) == expected


# ── One-shot tasks: clean completion is success, not death ────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(task_supervisor._ONE_SHOT_TASKS))
async def test_one_shot_task_clean_completion_does_not_alert(name):
    task = await _finished_task(name)
    app_state._background_tasks = [task]

    with patch("loops.task_supervisor.broadcast_log", new_callable=AsyncMock) as mock_bcast, \
         patch("loops.task_supervisor.telegram_alerts") as mock_tg:
        mock_tg.alert_background_task_died = AsyncMock()
        await task_supervisor._sweep_once()

    mock_bcast.assert_not_called()
    mock_tg.alert_background_task_died.assert_not_called()
    assert name in task_supervisor._alerted_dead_tasks  # still marked seen, no repeat re-check


@pytest.mark.asyncio
async def test_one_shot_task_real_exception_still_alerts_at_its_own_tier():
    # startup_reconciliation is LOW -> (WARNING, no page). A genuine
    # exception escaping it (defense-in-depth; its body is not fully
    # exception-proofed the way the other two one-shot tasks are) must
    # still surface, just without paging Telegram.
    task = await _finished_task("startup_reconciliation", raises=RuntimeError("boom"))
    app_state._background_tasks = [task]

    with patch("loops.task_supervisor.broadcast_log", new_callable=AsyncMock) as mock_bcast, \
         patch("loops.task_supervisor.telegram_alerts") as mock_tg:
        mock_tg.alert_background_task_died = AsyncMock()
        await task_supervisor._sweep_once()

    mock_bcast.assert_awaited_once()
    _, kwargs = mock_bcast.call_args
    assert mock_bcast.call_args.args[0] == "BACKGROUND_TASK_DIED"
    assert kwargs.get("level") == "WARNING"
    mock_tg.alert_background_task_died.assert_not_called()


# ── Long-running loops: task.done() always means it actually died ─────────

@pytest.mark.asyncio
async def test_critical_task_dying_pages_telegram_and_logs_error():
    task = await _finished_task("tick_consumer", raises=RuntimeError("setup crashed"))
    app_state._background_tasks = [task]

    with patch("loops.task_supervisor.broadcast_log", new_callable=AsyncMock) as mock_bcast, \
         patch("loops.task_supervisor.telegram_alerts") as mock_tg:
        mock_tg.alert_background_task_died = AsyncMock()
        await task_supervisor._sweep_once()

    mock_bcast.assert_awaited_once()
    assert mock_bcast.call_args.kwargs.get("level") == "ERROR"
    mock_tg.alert_background_task_died.assert_awaited_once()
    call_name = mock_tg.alert_background_task_died.call_args.args[0]
    assert call_name == "tick_consumer"


@pytest.mark.asyncio
async def test_medium_severity_task_dying_logs_but_does_not_page():
    task = await _finished_task("positions_poller", raises=RuntimeError("setup crashed"))
    app_state._background_tasks = [task]

    with patch("loops.task_supervisor.broadcast_log", new_callable=AsyncMock) as mock_bcast, \
         patch("loops.task_supervisor.telegram_alerts") as mock_tg:
        mock_tg.alert_background_task_died = AsyncMock()
        await task_supervisor._sweep_once()

    mock_bcast.assert_awaited_once()
    assert mock_bcast.call_args.kwargs.get("level") == "WARNING"
    mock_tg.alert_background_task_died.assert_not_called()


@pytest.mark.asyncio
async def test_unlisted_task_defaults_to_warning_no_page():
    task = await _finished_task("some_future_loop_not_yet_in_severity_table", raises=RuntimeError("x"))
    app_state._background_tasks = [task]

    with patch("loops.task_supervisor.broadcast_log", new_callable=AsyncMock) as mock_bcast, \
         patch("loops.task_supervisor.telegram_alerts") as mock_tg:
        mock_tg.alert_background_task_died = AsyncMock()
        await task_supervisor._sweep_once()

    mock_bcast.assert_awaited_once()
    assert mock_bcast.call_args.kwargs.get("level") == "WARNING"
    assert "Severity unlisted" in mock_bcast.call_args.args[1]
    mock_tg.alert_background_task_died.assert_not_called()


@pytest.mark.asyncio
async def test_cancelled_task_alerts_with_cancellation_reason():
    task = await _finished_task("dhan_relogin", cancel=True)  # MEDIUM tier
    app_state._background_tasks = [task]

    with patch("loops.task_supervisor.broadcast_log", new_callable=AsyncMock) as mock_bcast, \
         patch("loops.task_supervisor.telegram_alerts") as mock_tg:
        mock_tg.alert_background_task_died = AsyncMock()
        await task_supervisor._sweep_once()

    mock_bcast.assert_awaited_once()
    assert mock_bcast.call_args.kwargs.get("level") == "WARNING"
    mock_tg.alert_background_task_died.assert_not_called()


# ── Sweep-level behavior ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_already_alerted_task_is_not_rechecked():
    task = await _finished_task("tick_consumer", raises=RuntimeError("boom"))
    app_state._background_tasks = [task]
    task_supervisor._alerted_dead_tasks.add("tick_consumer")  # pretend a prior sweep already handled it

    with patch("loops.task_supervisor.broadcast_log", new_callable=AsyncMock) as mock_bcast, \
         patch("loops.task_supervisor.telegram_alerts") as mock_tg:
        mock_tg.alert_background_task_died = AsyncMock()
        await task_supervisor._sweep_once()

    mock_bcast.assert_not_called()
    mock_tg.alert_background_task_died.assert_not_called()


@pytest.mark.asyncio
async def test_sweep_skips_entirely_during_shutdown():
    task = await _finished_task("tick_consumer", raises=RuntimeError("boom"))
    app_state._background_tasks = [task]
    app_state.shutdown_requested = True

    with patch("loops.task_supervisor.broadcast_log", new_callable=AsyncMock) as mock_bcast, \
         patch("loops.task_supervisor.telegram_alerts") as mock_tg:
        mock_tg.alert_background_task_died = AsyncMock()
        await task_supervisor._sweep_once()

    mock_bcast.assert_not_called()
    mock_tg.alert_background_task_died.assert_not_called()
    # Not marked alerted either — a real restart-triggered shutdown should
    # re-evaluate cleanly rather than have pre-marked a task during the
    # shutdown window it then never gets to check again.
    assert "tick_consumer" not in task_supervisor._alerted_dead_tasks


@pytest.mark.asyncio
async def test_still_running_task_is_ignored():
    async def _forever():
        await asyncio.sleep(10)

    task = asyncio.create_task(_forever(), name="tick_consumer")
    app_state._background_tasks = [task]

    with patch("loops.task_supervisor.broadcast_log", new_callable=AsyncMock) as mock_bcast, \
         patch("loops.task_supervisor.telegram_alerts") as mock_tg:
        mock_tg.alert_background_task_died = AsyncMock()
        await task_supervisor._sweep_once()

    mock_bcast.assert_not_called()
    mock_tg.alert_background_task_died.assert_not_called()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


# ── Regression guard: zerodha_startup_login must be both one-shot AND covered ──

def test_zerodha_startup_login_is_one_shot_with_a_severity_note():
    # Row 3 of the 2026-09-02 log this was diagnosed from showed
    # "Severity unlisted" for this task because it was missing from
    # _SEVERITY_NOTES entirely. Lock in that it's covered and correctly
    # classified as one-shot.
    assert "zerodha_startup_login" in task_supervisor._ONE_SHOT_TASKS
    assert "zerodha_startup_login" in task_supervisor._SEVERITY_NOTES
    note = task_supervisor._SEVERITY_NOTES["zerodha_startup_login"]
    assert note.split(" — ", 1)[0].strip() in task_supervisor._TIER_TREATMENT
