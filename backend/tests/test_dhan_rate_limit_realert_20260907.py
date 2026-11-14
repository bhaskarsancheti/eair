"""
Regression tests for the 2026-09-07 fix: sustained Dhan rate-limit blocks and
DAILY quota approaches were both silent between the first alert and either a
genuine recovery or (for quota) forever.

Background: on 2026-09-07 the marketfeed_ltp/data family was rejected with
HTTP 429 five times in a row, exactly an hour apart, from 09:15 to 13:15 IST
-- a well-behaved, well-spaced retry that Dhan kept refusing for hours. The
old note_rate_limited() alerted ONCE per process lifetime (a bare
_rate_limit_alerted bool), and worse, ANY Dhan token mint -- including the
routine daily 07:45 relogin -- unconditionally re-armed that flag even while
the block from before the mint was still fully in force. Separately, the
live /api/dhan/quota diagnostics that same day showed the `order` bucket at
90.5% of its 7000/day ceiling while every individual hour stayed under 70%
of the 1000/hour ceiling -- the existing _maybe_alert_quota() only ever
checked the hourly ceiling, so a bucket could creep up on a genuine daily
breach with zero warning.

  1. note_rate_limited() must re-alert roughly every _RATE_LIMIT_REALERT_S
     while a family stays blocked, not just once ever.
  2. A token mint (reset_rest_backoff()) must not affect the re-alert
     cadence in either direction -- it no longer touches it at all.
  3. A genuine recovery (note_rest_success() while the rate-limit floor has
     actually lifted) must reset the per-family re-alert bookkeeping, so the
     NEXT storm gets its own fresh cadence rather than inheriting stale
     timing from the one that just ended.
  4. _maybe_alert_quota_day() must fire once a bucket crosses
     _QUOTA_ALERT_AT of its DAILY ceiling, independent of the hourly check,
     reproducing the exact 2026-09-07 order-bucket shape (many individually
     compliant hours, one alarming day total).
"""
import asyncio
import sys
import time

import pytest

import dhan_quota


@pytest.fixture(autouse=True)
def _isolate():
    saved_rl     = dict(dhan_quota._rate_limited_until)
    saved_blk    = dict(dhan_quota._rest_blocked_until)
    saved_consec = dict(dhan_quota._consecutive_rate_limit_hits)
    saved_hits   = dhan_quota._rate_limit_hits
    saved_alert_ts  = dict(dhan_quota._last_rate_limit_alert_ts)
    saved_streak_ts = dict(dhan_quota._rate_limit_streak_started_ts)
    saved_quota_alerted     = dict(dhan_quota._quota_alerted)
    saved_quota_day_alerted = dict(dhan_quota._quota_day_alerted)
    saved_quota_minutes = {k: dict(v) for k, v in dhan_quota._quota_minutes.items()}
    saved_telegram = sys.modules.get("telegram_alerts")

    for f in dhan_quota._FAMILIES:
        dhan_quota._rate_limited_until[f] = 0.0
        dhan_quota._rest_blocked_until[f] = 0.0
        dhan_quota._consecutive_rate_limit_hits[f] = 0
    dhan_quota._rate_limit_hits = 0
    dhan_quota._last_rate_limit_alert_ts.clear()
    dhan_quota._rate_limit_streak_started_ts.clear()
    dhan_quota._quota_alerted.clear()
    dhan_quota._quota_day_alerted.clear()
    dhan_quota._quota_minutes.clear()

    yield

    dhan_quota._rate_limited_until.clear(); dhan_quota._rate_limited_until.update(saved_rl)
    dhan_quota._rest_blocked_until.clear(); dhan_quota._rest_blocked_until.update(saved_blk)
    dhan_quota._consecutive_rate_limit_hits.clear(); dhan_quota._consecutive_rate_limit_hits.update(saved_consec)
    dhan_quota._rate_limit_hits = saved_hits
    dhan_quota._last_rate_limit_alert_ts.clear();     dhan_quota._last_rate_limit_alert_ts.update(saved_alert_ts)
    dhan_quota._rate_limit_streak_started_ts.clear(); dhan_quota._rate_limit_streak_started_ts.update(saved_streak_ts)
    dhan_quota._quota_alerted.clear();     dhan_quota._quota_alerted.update(saved_quota_alerted)
    dhan_quota._quota_day_alerted.clear(); dhan_quota._quota_day_alerted.update(saved_quota_day_alerted)
    dhan_quota._quota_minutes.clear()
    for k, v in saved_quota_minutes.items():
        dhan_quota._quota_minutes[k] = v
    if saved_telegram is not None:
        sys.modules["telegram_alerts"] = saved_telegram


class _AlertRecorder:
    """Stands in for the real telegram_alerts module. note_rate_limited() and
    _maybe_alert_quota_day() both do a LOCAL `import telegram_alerts as _ta`
    inside the function body -- with this object pre-seeded into
    sys.modules["telegram_alerts"], that import returns this recorder
    instead of re-executing the real module."""

    def __init__(self):
        self.rate_limited_calls = []
        self.quota_day_calls = []

    async def alert_dhan_rate_limited(self, hits, call, family,
                                       consecutive_hits=0, blocked_for_s=0.0):
        self.rate_limited_calls.append((hits, call, family, consecutive_hits, blocked_for_s))

    async def alert_dhan_quota_day_warning(self, bucket, used_day, limit_day):
        self.quota_day_calls.append((bucket, used_day, limit_day))

    async def alert_dhan_quota_warning(self, *a, **k):
        pass

    async def alert_dhan_rest_recovered(self):
        pass


async def _drain():
    """Let scheduled create_task() coroutines actually run before asserting."""
    await asyncio.sleep(0)
    await asyncio.sleep(0)


def test_note_rate_limited_realerts_every_window(monkeypatch):
    recorder = _AlertRecorder()
    monkeypatch.setitem(sys.modules, "telegram_alerts", recorder)
    fake_now = [1_000_000.0]
    monkeypatch.setattr(dhan_quota.time, "monotonic", lambda: fake_now[0])

    async def run():
        dhan_quota.note_rate_limited("marketfeed_ltp", {"status_code": 429})
        await _drain()
        assert len(recorder.rate_limited_calls) == 1

        # A second 429 five minutes later (the ordinary escalation-ladder
        # cadence, not yet a multi-hour sustained block) must NOT re-alert.
        fake_now[0] += 300.0
        dhan_quota.note_rate_limited("marketfeed_ltp", {"status_code": 429})
        await _drain()
        assert len(recorder.rate_limited_calls) == 1, \
            "must not re-alert before the re-alert window elapses"

        # Advance past the 1800s re-alert window with the family still being
        # rejected -- exactly the 2026-09-07 shape (hourly retries, still
        # 429'd hours later). Must re-alert with elapsed-time context.
        fake_now[0] += 1800.0
        dhan_quota.note_rate_limited("marketfeed_ltp", {"status_code": 429})
        await _drain()
        assert len(recorder.rate_limited_calls) == 2, \
            "must re-alert once the sustained block has run past the re-alert window"
        hits, call, fam, consecutive_hits, blocked_for_s = recorder.rate_limited_calls[-1]
        assert fam == "data"
        assert consecutive_hits == 3
        assert blocked_for_s >= 2100.0

    asyncio.run(run())


def test_token_mint_does_not_affect_realert_cadence(monkeypatch):
    recorder = _AlertRecorder()
    monkeypatch.setitem(sys.modules, "telegram_alerts", recorder)
    fake_now = [2_000_000.0]
    monkeypatch.setattr(dhan_quota.time, "monotonic", lambda: fake_now[0])

    async def run():
        dhan_quota.note_rate_limited("marketfeed_ltp", {"status_code": 429})
        await _drain()
        assert len(recorder.rate_limited_calls) == 1

        # A token mint (e.g. the daily 07:45 relogin) while the block from
        # before it is still fully in force must not touch the alert timer.
        fake_now[0] += 60.0
        dhan_quota.reset_rest_backoff(reason="test mint")

        fake_now[0] += 60.0
        dhan_quota.note_rate_limited("marketfeed_ltp", {"status_code": 429})
        await _drain()
        assert len(recorder.rate_limited_calls) == 1, \
            "a token mint must not affect the re-alert cadence"

    asyncio.run(run())


def test_genuine_recovery_resets_realert_state_for_the_next_storm(monkeypatch):
    recorder = _AlertRecorder()
    monkeypatch.setitem(sys.modules, "telegram_alerts", recorder)
    fake_now = [3_000_000.0]
    monkeypatch.setattr(dhan_quota.time, "monotonic", lambda: fake_now[0])

    async def run():
        dhan_quota.note_rate_limited("marketfeed_ltp", {"status_code": 429})
        await _drain()
        assert len(recorder.rate_limited_calls) == 1

        # The rate-limit floor genuinely lifts and a real success lands.
        fake_now[0] += dhan_quota._RATE_LIMIT_BACKOFF_S + 1.0
        dhan_quota.note_rest_success("marketfeed_ltp")
        assert dhan_quota._last_rate_limit_alert_ts.get("data") is None
        assert dhan_quota._rate_limit_streak_started_ts.get("data") is None

        # A brand-new storm minutes later -- well inside what would have
        # been the old re-alert window -- must alert immediately: it is a
        # new streak, not a continuation of the one that just recovered.
        fake_now[0] += 60.0
        dhan_quota.note_rate_limited("marketfeed_ltp", {"status_code": 429})
        await _drain()
        assert len(recorder.rate_limited_calls) == 2, \
            "a fresh storm after a genuine recovery must alert immediately"

    asyncio.run(run())


def test_quota_day_ceiling_alerts_independently_of_hourly_ceiling(monkeypatch):
    recorder = _AlertRecorder()
    monkeypatch.setitem(sys.modules, "telegram_alerts", recorder)

    bucket = "order"
    ceiling_day  = dhan_quota._QUOTA_LIMITS[bucket]["day"]
    ceiling_hour = dhan_quota._QUOTA_LIMITS[bucket]["hour"]
    target_used  = int(ceiling_day * 0.90)
    per_hour     = int(ceiling_hour * 0.5)
    assert per_hour < ceiling_hour * dhan_quota._QUOTA_ALERT_AT

    now_minute = int(time.time() // 60)
    mins = dhan_quota._quota_minutes.setdefault(bucket, {})
    remaining, hour_offset = target_used, 0
    while remaining > 0:
        this_hour = min(per_hour, remaining)
        minute = now_minute - hour_offset * 60
        mins[minute] = mins.get(minute, 0) + this_hour
        remaining -= this_hour
        hour_offset += 1

    async def run():
        used = dhan_quota.quota_used(bucket, "day")
        assert used >= ceiling_day * dhan_quota._QUOTA_ALERT_AT, \
            "test setup must actually approach the daily ceiling"
        assert dhan_quota.quota_used(bucket, "hour") < ceiling_hour * dhan_quota._QUOTA_ALERT_AT, \
            "test setup must NOT cross the hourly threshold -- that's the whole point"

        dhan_quota._maybe_alert_quota(bucket, now_minute)
        await _drain()
        assert recorder.quota_day_calls == [], "sanity: the hourly check must not fire here"

        dhan_quota._maybe_alert_quota_day(bucket, now_minute // 1440)
        await _drain()
        assert len(recorder.quota_day_calls) == 1
        alerted_bucket, alerted_used, alerted_limit = recorder.quota_day_calls[0]
        assert alerted_bucket == bucket
        assert alerted_limit == ceiling_day
        assert alerted_used == used

        # Must not double-fire for the same (bucket, day) on a repeat call.
        dhan_quota._maybe_alert_quota_day(bucket, now_minute // 1440)
        await _drain()
        assert len(recorder.quota_day_calls) == 1, \
            "must alert once per bucket per day, not on every call"

    asyncio.run(run())
