"""
Regression tests — 2026-09-08 Dhan quota IST-calendar-day fix.

Background: the [2026-09-07 FIX] daily-quota alert (_maybe_alert_quota_day())
dedupes its "once per bucket per day" alert on a `day_epoch` key that used to
be computed as `minute // 1440` -- i.e. a raw UTC calendar day, since
time.time() is a naive UTC epoch and Python's integer floor division of it
by (60 * 1440) seconds-per-day just counts UTC midnights.

Dhan's own trading day, and every human reading these alerts, thinks in IST
(UTC+5:30). IST midnight falls at 18:30 UTC of the *previous* UTC calendar
date -- so the pre-fix UTC-day bucket did not roll over to a "new day" until
05:30 IST, hours after the real IST trading day had already begun. In the
window between IST midnight and 05:30 IST, the old key still pointed at
YESTERDAY's UTC day even though a brand-new IST trading day (and therefore,
in Dhan's own accounting, a brand-new daily quota window) had already
started -- letting the "once per day" dedup either withhold a legitimate
fresh alert for that new trading day, or (symmetrically) let a late-evening
alert and an early-next-morning alert collapse onto what look like two
different "UTC days" when they are still the same IST trading day's tail
end, depending on exact timing.

The fix adds _ist_day_epoch(), and note_quota_call() now passes its result
to _maybe_alert_quota_day() instead of the raw UTC epoch day. Nothing about
quota_used()'s own trailing-24h accounting changes -- this only fixes which
"day" the alert-dedup bookkeeping thinks it is in.
"""
import datetime

import pytest

import dhan_quota


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("DHAN_QUOTA_STORE_PATH", str(tmp_path / "quota.json"))
    dhan_quota._quota_loaded = True          # don't read/write the real store
    dhan_quota._quota_last_persist = 0.0
    saved_minutes = {k: dict(v) for k, v in dhan_quota._quota_minutes.items()}
    saved_recent  = {k: list(v) for k, v in dhan_quota._quota_recent.items()}
    saved_alerted     = dict(dhan_quota._quota_alerted)
    saved_day_alerted = dict(dhan_quota._quota_day_alerted)
    dhan_quota._quota_minutes.clear()
    dhan_quota._quota_recent.clear()
    dhan_quota._quota_alerted.clear()
    dhan_quota._quota_day_alerted.clear()

    yield

    dhan_quota._quota_minutes.clear();  dhan_quota._quota_minutes.update(saved_minutes)
    dhan_quota._quota_recent.clear();   dhan_quota._quota_recent.update(saved_recent)
    dhan_quota._quota_alerted.clear();  dhan_quota._quota_alerted.update(saved_alerted)
    dhan_quota._quota_day_alerted.clear(); dhan_quota._quota_day_alerted.update(saved_day_alerted)


def _utc_ts(y, m, d, hh, mm, ss=0):
    return datetime.datetime(y, m, d, hh, mm, ss, tzinfo=datetime.timezone.utc).timestamp()


class TestIstDayEpoch:
    def test_matches_naive_utc_day_during_ist_daytime_hours(self):
        """At, say, noon IST (06:30 UTC) there's no ambiguity — both the old
        UTC-epoch-day key and the new IST one point at the same calendar
        date, so this fix is invisible during ordinary trading hours."""
        ts = _utc_ts(2026, 9, 8, 6, 30)   # 2026-09-08 12:00 IST
        old_utc_day = int(ts // 86400)
        assert dhan_quota._ist_day_epoch(ts) == old_utc_day

    def test_rolls_over_at_ist_midnight_not_utc_midnight(self):
        """2026-09-07 20:30 UTC == 2026-09-08 02:00 IST -- already a new IST
        trading day, but the OLD (UTC) day-epoch would still call this
        2026-09-07. The new key must have already advanced by one."""
        ts = _utc_ts(2026, 9, 7, 20, 30)
        old_utc_day = int(ts // 86400)
        assert dhan_quota._ist_day_epoch(ts) == old_utc_day + 1

    def test_just_before_ist_midnight_still_reads_as_the_old_day(self):
        """One second before the IST rollover (18:29:59 UTC == 23:59:59 IST)
        must NOT have advanced yet -- confirms the boundary is exact, not
        off by a wide margin."""
        ts = _utc_ts(2026, 9, 7, 18, 29, 59)
        old_utc_day = int(ts // 86400)
        assert dhan_quota._ist_day_epoch(ts) == old_utc_day

    def test_exactly_at_ist_midnight_has_already_advanced(self):
        ts = _utc_ts(2026, 9, 7, 18, 30, 0)
        old_utc_day = int(ts // 86400)
        assert dhan_quota._ist_day_epoch(ts) == old_utc_day + 1

    def test_defaults_to_time_time_when_no_argument_given(self, monkeypatch):
        fixed_ts = _utc_ts(2026, 9, 8, 3, 0)
        monkeypatch.setattr(dhan_quota.time, "time", lambda: fixed_ts)
        assert dhan_quota._ist_day_epoch() == dhan_quota._ist_day_epoch(fixed_ts)


class TestNoteQuotaCallUsesIstDayForAlertDedup:
    def test_early_ist_morning_call_is_bucketed_under_the_new_ist_day(self, monkeypatch):
        """The exact discrepancy window: 2026-09-07 20:30 UTC is already
        2026-09-08 02:00 IST. note_quota_call() must key its daily-alert
        dedup off the IST day (2026-09-08's epoch), not the stale UTC one
        (2026-09-07's), so a fresh alert for the new trading day is not
        silently swallowed by yesterday's dedup entry."""
        ts = _utc_ts(2026, 9, 7, 20, 30)
        monkeypatch.setattr(dhan_quota.time, "time", lambda: ts)

        captured = {}

        def _fake_alert_day(bucket, day_epoch):
            captured["day_epoch"] = day_epoch

        monkeypatch.setattr(dhan_quota, "_maybe_alert_quota_day", _fake_alert_day)
        monkeypatch.setattr(dhan_quota, "_maybe_alert_quota", lambda *a, **k: None)
        monkeypatch.setattr(dhan_quota, "_quota_persist", lambda: None)

        dhan_quota.note_quota_call("orders")

        assert captured["day_epoch"] == dhan_quota._ist_day_epoch(ts)
        assert captured["day_epoch"] == int(ts // 86400) + 1, (
            "must use the already-rolled-over IST day, not the stale UTC one"
        )

    def test_daytime_ist_call_is_unaffected(self, monkeypatch):
        """Sanity check: during ordinary IST trading hours the new key equals
        what the old code would have produced -- this fix changes nothing
        about the vast majority of the trading day."""
        ts = _utc_ts(2026, 9, 8, 6, 30)  # 12:00 IST
        monkeypatch.setattr(dhan_quota.time, "time", lambda: ts)

        captured = {}
        monkeypatch.setattr(
            dhan_quota, "_maybe_alert_quota_day",
            lambda bucket, day_epoch: captured.__setitem__("day_epoch", day_epoch),
        )
        monkeypatch.setattr(dhan_quota, "_maybe_alert_quota", lambda *a, **k: None)
        monkeypatch.setattr(dhan_quota, "_quota_persist", lambda: None)

        dhan_quota.note_quota_call("orders")

        old_style_epoch = int(ts // 60) // 1440
        assert captured["day_epoch"] == old_style_epoch

    def test_quota_day_alert_actually_fires_for_the_new_ist_trading_day(self, monkeypatch):
        """End-to-end: pre-seed the order bucket at 91% of its 7000/day
        ceiling as of the tail end of 2026-09-07's IST trading day, mark
        that (bucket, day_epoch) as already-alerted for 2026-09-07, then
        make ONE more call at 02:00 IST on 2026-09-08 (still the same UTC
        calendar day) -- this must be recognised as a NEW trading day and
        alert again, not be suppressed by 09-07's already-fired dedup."""
        bucket = "order"
        ceiling_day = dhan_quota._QUOTA_LIMITS[bucket]["day"]

        late_09_07 = _utc_ts(2026, 9, 7, 15, 0)   # 20:30 IST on 09-07
        early_09_08 = _utc_ts(2026, 9, 7, 20, 30)  # 02:00 IST on 09-08

        old_day_epoch_09_07 = dhan_quota._ist_day_epoch(late_09_07)
        new_day_epoch_09_08 = dhan_quota._ist_day_epoch(early_09_08)
        assert new_day_epoch_09_08 == old_day_epoch_09_07 + 1

        # Seed the ledger so quota_used(bucket, "day") already sits above
        # the alert threshold, and simulate 09-07's alert having fired.
        minute = int(late_09_07 // 60)
        dhan_quota._quota_minutes[bucket] = {minute: int(ceiling_day * 0.91)}
        dhan_quota._quota_day_alerted[(bucket, old_day_epoch_09_07)] = True

        fired = []
        monkeypatch.setattr(
            dhan_quota, "_maybe_alert_quota_day",
            lambda b, day_epoch: fired.append(day_epoch),
        )
        monkeypatch.setattr(dhan_quota, "_maybe_alert_quota", lambda *a, **k: None)
        monkeypatch.setattr(dhan_quota, "_quota_persist", lambda: None)
        monkeypatch.setattr(dhan_quota.time, "time", lambda: early_09_08)

        dhan_quota.note_quota_call("orders")

        assert fired == [new_day_epoch_09_08], (
            "the new IST trading day must get its own alert opportunity, "
            "not inherit 09-07's already-fired dedup entry"
        )
