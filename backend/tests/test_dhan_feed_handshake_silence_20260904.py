"""
Regression tests — 2026-09-04 Dhan feed handshake-silence fix.

Root cause (see docs/ARCHITECTURE.md Fix history 2026-09-04 and project memory
dhan_feed_handshake_storm_2026-09-04.md): a 44-min storm where every connect
attempt failed with `InvalidMessage: "did not receive a valid HTTP response"`
(Dhan's server never returned a single byte, `reject_code: null` throughout).
The pre-fix `_maybe_force_relogin()` escalated on connection RATE alone and
was blind to *what kind* of error was cycling, so it spent both of that
day\'s two irreplaceable re-login mints on a problem no token change could
fix (proven: identical failures continued, unchanged, immediately after both
mints; the storm cleared 34 min later on its own).

The fix adds `_storm_is_handshake_silence_only()`: true only when every tick
failure since the last recovery was total handshake silence (an exception
type in `_HANDSHAKE_SILENCE_EXC_TYPES`, no decoded `reject_code`). When true,
`_maybe_force_relogin()` skips the mint (but NOT the cooldown/backoff) and
the Telegram alert says plainly that this looks like Dhan\'s side rather than
implying an auto-fix is in flight.

These tests exercise the classification and the mint-skip gate directly —
they do not spin up the real reconnect loop (that is `run_forever()`,
already covered structurally elsewhere; this fix only touches the
escalation decision inside `_maybe_force_relogin()`).
"""
import time

import pytest

import dhan_ticker_supervisor as sup
from config import settings


def _make_supervisor():
    """A fresh, isolated instance — the module also keeps a live singleton
    (`sup.dhan_supervisor`) used elsewhere; tests must not touch that one."""
    return sup.DhanTickerSupervisor()


class TestStormClassification:
    def test_no_failures_yet_is_not_handshake_silence(self):
        s = _make_supervisor()
        assert s._storm_is_handshake_silence_only() is False

    def test_pure_handshake_silence_is_classified_correctly(self):
        s = _make_supervisor()
        s._handshake_silence_count = 6
        s._non_handshake_fail_count = 0
        assert s._storm_is_handshake_silence_only() is True

    def test_any_non_handshake_failure_rules_it_out(self):
        """A single real signal (decoded reject_code, or a failure after the
        WS actually connected) means this is NOT a pure infra-silence storm,
        even alongside plenty of handshake-silence failures."""
        s = _make_supervisor()
        s._handshake_silence_count = 5
        s._non_handshake_fail_count = 1
        assert s._storm_is_handshake_silence_only() is False

    def test_only_non_handshake_failures_is_not_handshake_silence(self):
        s = _make_supervisor()
        s._handshake_silence_count = 0
        s._non_handshake_fail_count = 3
        assert s._storm_is_handshake_silence_only() is False


@pytest.fixture
def _relogin_ready(monkeypatch):
    """Satisfies every gate in _maybe_force_relogin() EXCEPT the new
    handshake-silence check and the thing each test varies, so a test that
    expects a mint attempt gets one, and a test that expects a skip can be
    sure the skip is caused by the new guard specifically."""
    monkeypatch.setattr(sup, "_in_recovery_window", lambda: True)
    monkeypatch.setattr(settings, "DHAN_AUTO_LOGIN", True, raising=False)
    monkeypatch.setattr(settings, "DHAN_CLIENT_ID", "test-client", raising=False)
    monkeypatch.setattr(settings, "DHAN_PIN", "1234", raising=False)
    monkeypatch.setattr(settings, "DHAN_TOTP_SECRET", "SECRET", raising=False)

    import dhan_client as _dc
    monkeypatch.setattr(_dc, "heal_attempt_allowed", lambda source: True, raising=False)
    monkeypatch.setattr(_dc, "heal_allowed", lambda source: True, raising=False)
    monkeypatch.setattr(_dc, "note_heal_attempt", lambda source: None, raising=False)
    monkeypatch.setattr(_dc, "note_heal_result", lambda source, ok: None, raising=False)


class TestMaybeForceReloginSkipsOnHandshakeSilence:
    @pytest.mark.asyncio
    async def test_skips_mint_when_storm_is_pure_handshake_silence(
        self, monkeypatch, _relogin_ready
    ):
        s = _make_supervisor()
        s._cycle_event_count = sup.FORCED_RELOGIN_AT  # threshold met
        s._handshake_silence_count = 8
        s._non_handshake_fail_count = 0

        called = {"mint": False}

        async def _fake_login(*a, **kw):
            called["mint"] = True

        monkeypatch.setattr("routers.auth.perform_dhan_auto_login", _fake_login)

        remedied = await s._maybe_force_relogin(cooldown=240)

        assert remedied is False
        assert called["mint"] is False
        # The debounce slot must NOT be spent either — a skip this cheap
        # should not block a genuine mint attempt 90s later if the failure
        # signature changes in the meantime.
        assert s._last_relogin_ts == 0.0

    @pytest.mark.asyncio
    async def test_mints_normally_when_a_real_signal_is_present(
        self, monkeypatch, _relogin_ready
    ):
        """Same cycle_event_count and handshake-silence count as the skip
        test above, but ONE failure carried a real signal (e.g. Dhan
        actually decoded a reject reason, or a connection got established
        before dying) — the mint must proceed exactly as it did before this
        fix existed."""
        s = _make_supervisor()
        s._cycle_event_count = sup.FORCED_RELOGIN_AT
        s._handshake_silence_count = 8
        s._non_handshake_fail_count = 1
        s._forced_relogin_date = time.strftime("%Y-%m-%d")
        s._forced_relogin_count = 0

        called = {"mint": False}

        async def _fake_login(*a, **kw):
            called["mint"] = True

        monkeypatch.setattr("routers.auth.perform_dhan_auto_login", _fake_login)

        remedied = await s._maybe_force_relogin(cooldown=240)

        assert remedied is True
        assert called["mint"] is True
        assert s._forced_relogin_count == 1

    @pytest.mark.asyncio
    async def test_below_threshold_still_returns_false_regardless(
        self, monkeypatch, _relogin_ready
    ):
        """Sanity check the fixture/gates themselves: below FORCED_RELOGIN_AT,
        no mint attempt regardless of the new classification — unchanged
        pre-existing behaviour."""
        s = _make_supervisor()
        s._cycle_event_count = sup.FORCED_RELOGIN_AT - 1
        s._handshake_silence_count = 0
        s._non_handshake_fail_count = 5

        called = {"mint": False}

        async def _fake_login(*a, **kw):
            called["mint"] = True

        monkeypatch.setattr("routers.auth.perform_dhan_auto_login", _fake_login)

        remedied = await s._maybe_force_relogin(cooldown=30)

        assert remedied is False
        assert called["mint"] is False


class TestTickErrorClassification:
    """_feed_thread_worker increments the two counters based on exc_type and
    whether Dhan decoded a reject_code — exercised directly against the
    constant rather than the full thread-worker (which requires a live
    MarketFeed instance)."""

    def test_invalid_message_with_no_reject_code_is_handshake_silence(self):
        assert "InvalidMessage" in sup._HANDSHAKE_SILENCE_EXC_TYPES

    def test_timeout_error_with_no_reject_code_is_handshake_silence(self):
        assert "TimeoutError" in sup._HANDSHAKE_SILENCE_EXC_TYPES

    def test_connection_closed_error_is_not_handshake_silence(self):
        """A ConnectionClosedError means the WS actually connected at some
        point — real information, must not be lumped in with silence."""
        assert "ConnectionClosedError" not in sup._HANDSHAKE_SILENCE_EXC_TYPES


class TestTelegramAlertReflectsClassification:
    @pytest.mark.asyncio
    async def test_infra_side_alert_does_not_claim_autofix(self, monkeypatch):
        import telegram_alerts as ta

        sent = {}

        async def _fake_send(msg):
            sent["msg"] = msg

        monkeypatch.setattr(ta, "send", _fake_send)

        await ta.alert_dhan_feed_dead(
            cycle_events=8, cooldown_s=480, code=None, meaning="",
            infra_side=True,
        )

        assert "msg" in sent
        assert "SKIPPED" in sent["msg"] or "skipped" in sent["msg"].lower()
        assert "DHAN FEED DEAD" not in sent["msg"]

    @pytest.mark.asyncio
    async def test_default_alert_unchanged_when_not_infra_side(self, monkeypatch):
        import telegram_alerts as ta

        sent = {}

        async def _fake_send(msg):
            sent["msg"] = msg

        monkeypatch.setattr(ta, "send", _fake_send)

        await ta.alert_dhan_feed_dead(
            cycle_events=3, cooldown_s=60, code=805, meaning="Too many connections",
        )

        assert "msg" in sent
        assert "DHAN FEED DEAD" in sent["msg"]
        assert "805" in sent["msg"]
