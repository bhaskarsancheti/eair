"""
telegram_alerts.py — Trade event notifications via Telegram Bot API.

Setup:
  1. Message @BotFather on Telegram → /newbot → copy the token
  2. Start a chat with your bot (or add to a group) → get chat ID
     (easiest: message @userinfobot to get your personal chat ID)
  3. Add to backend/.env:
        TELEGRAM_BOT_TOKEN=123456:ABC-DEF...
        TELEGRAM_CHAT_ID=987654321
     OR set them via the Settings panel in the terminal UI.

Events sent:
  WAITING_ENTRY     Limit watch set (breakout or dip)
  ENTRY_TRIGGERED   Entry order placed at broker (trigger fired, awaiting fill)
  ENTRY_FILLED      Entry fill confirmed by Kite with actual execution price
  TARGET_TRIGGERED  Target hit, exit placed
  SL_TRIGGERED      Stop loss hit, exit placed
  MANUALLY_EXITED   Manual exit executed
  ENTRY_CANCELLED   Watch cancelled (user or TIF)
  RECONCILE_WARN    Position not found at startup
"""

import asyncio
import logging
from typing import Optional

import httpx
from metrics import telegram_alerts_failed_total

from config import settings

logger   = logging.getLogger("telegram")
_API_URL = "https://api.telegram.org/bot{token}/sendMessage"

# ── Retry configuration ───────────────────────────────────────────────────────
_MAX_RETRIES = 3
_BASE_DELAY  = 2.0   # seconds; doubles each attempt (2s → 4s → 8s)


async def _send_with_retry(message: str, parse_mode: str) -> bool:
    """
    Internal: attempt to send a Telegram message up to _MAX_RETRIES times.
    Uses exponential backoff between attempts.  Never raises — logs on final failure.
    """
    token   = settings.TELEGRAM_BOT_TOKEN
    chat_id = settings.TELEGRAM_CHAT_ID
    if not token or not chat_id:
        return False

    last_exc = None
    for attempt in range(_MAX_RETRIES):
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(
                    _API_URL.format(token=token),
                    json={"chat_id": chat_id, "text": message, "parse_mode": parse_mode},
                )
                if resp.status_code == 200:
                    return True
                last_exc = f"HTTP {resp.status_code}: {resp.text[:80]}"
        except Exception as exc:
            last_exc = str(exc)

        if attempt < _MAX_RETRIES - 1:
            delay = _BASE_DELAY * (2 ** attempt)
            logger.debug(f"Telegram send attempt {attempt + 1} failed ({last_exc}), retrying in {delay:.0f}s")
            await asyncio.sleep(delay)

    telegram_alerts_failed_total.inc()
    logger.error(
        f"Telegram alert permanently failed after {_MAX_RETRIES} attempts: {last_exc}. "
        "Check TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID and network connectivity."
    )
    return False


def _tag(broker: str) -> str:
    """Returns the short broker tag prefix: [Z] for Zerodha, [D] for Dhan."""
    b = (broker or "").lower()
    if b == "dhan":
        return "[D]"
    return "[Z]"


# ── Core send ─────────────────────────────────────────────────────────────────

async def send(message: str, parse_mode: str = "HTML") -> bool:
    """
    Send a message with automatic retry (up to 3 attempts, exponential backoff).
    Fire-and-forget — never raises, never blocks the engine.
    Returns True on success, False after all retries exhausted.
    """
    return await _send_with_retry(message, parse_mode)


async def test_connection(token: str, chat_id: str) -> bool:
    """Used by the Settings UI to verify credentials before saving."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                _API_URL.format(token=token),
                json={
                    "chat_id":    chat_id,
                    "text":       "✅ <b>Kite Terminal</b>\nTelegram alerts are working.",
                    "parse_mode": "HTML",
                },
            )
            return resp.status_code == 200
    except Exception:
        return False


# ── Typed event helpers ───────────────────────────────────────────────────────

async def alert_waiting_entry(
    symbol: str, direction: str, qty: int,
    trigger: float, trigger_dir: str,
    target: Optional[float] = None,
    sl: Optional[float]     = None,
    trade_ref: str          = "",
    broker: str             = "zerodha",
) -> None:
    arrow = "↑" if trigger_dir == "ABOVE" else "↓"
    cond  = "≥" if trigger_dir == "ABOVE" else "≤"
    lines = [
        f"{_tag(broker)} 🔔 <b>LIMIT WATCH SET</b>",
        f"<b>{symbol}</b>  {direction} {qty} shares",
        f"Trigger: {arrow} ₹{trigger:,.2f}   (fires when LTP {cond} ₹{trigger:,.2f})",
    ]
    if target:    lines.append(f"Target ₹{target:,.2f}")
    if sl:        lines.append(f"SL     ₹{sl:,.2f}")
    if trade_ref: lines.append(f"Ref: <code>{trade_ref}</code>")
    await send("\n".join(lines))


async def alert_entry_triggered(
    symbol: str, direction: str, qty: int,
    trigger: float, ltp: float,
    order_id: str  = "",
    trade_ref: str = "",
    broker: str    = "zerodha",
) -> None:
    """
    Fires at the moment the entry order is PLACED (trigger condition met).
    Does NOT claim the trade is filled — fill confirmation comes
    separately via alert_entry_filled once the order sync loop confirms it.
    """
    broker_name = "Dhan" if broker == "dhan" else "Zerodha"
    await send(
        f"{_tag(broker)} 🔔 <b>ENTRY ORDER PLACED</b>\n"
        f"<b>{symbol}</b>  {direction} {qty} shares\n"
        f"Trigger ₹{trigger:,.2f}  |  LTP at trigger ₹{ltp:,.2f}\n"
        f"Order sent to {broker_name} — awaiting fill confirmation…\n"
        f"Order: <code>{order_id}</code>  [{trade_ref}]"
    )


async def alert_entry_filled(
    symbol: str, direction: str, qty: int,
    fill_price: float,
    trigger_price: float = 0,
    trade_ref: str       = "",
    broker: str          = "zerodha",
) -> None:
    """
    Fires when the broker confirms the actual fill via the order sync loop.
    fill_price is the true average execution price — not the trigger LTP.
    """
    slip = ""
    if trigger_price:
        diff = round(fill_price - trigger_price, 2)
        slip = f"  (slip {diff:+.2f})" if diff != 0 else "  (no slippage)"
    await send(
        f"{_tag(broker)} ✅ <b>ENTRY FILLED</b>\n"
        f"<b>{symbol}</b>  {direction} {qty} shares\n"
        f"Fill price: <b>₹{fill_price:,.2f}</b>{slip}\n"
        f"[{trade_ref}]"
    )


async def alert_target_hit(
    symbol: str, qty: int,
    entry: float, ltp: float,
    pnl: Optional[float]      = None,
    trade_ref: str            = "",
    r_multiple: Optional[float] = None,
    broker: str               = "zerodha",
) -> None:
    pnl_str = f"\nP&L: <b>+₹{pnl:,.2f}</b>" if pnl is not None else ""
    r_str   = f"   <b>{r_multiple:+.2f}R</b>" if r_multiple is not None else ""
    await send(
        f"{_tag(broker)} 🎯 <b>TARGET HIT</b>\n"
        f"<b>{symbol}</b>  Exited {qty} @ ₹{ltp:,.2f}{pnl_str}{r_str}\n"
        f"Entry ₹{entry:,.2f}  [{trade_ref}]"
    )


async def alert_sl_hit(
    symbol: str, qty: int,
    entry: float, ltp: float,
    pnl: Optional[float]      = None,
    trade_ref: str            = "",
    r_multiple: Optional[float] = None,
    broker: str               = "zerodha",
) -> None:
    pnl_str = f"\nP&L: <b>₹{pnl:,.2f}</b>" if pnl is not None else ""
    r_str   = f"   <b>{r_multiple:+.2f}R</b>" if r_multiple is not None else ""
    await send(
        f"{_tag(broker)} 🛑 <b>STOP LOSS HIT</b>\n"
        f"<b>{symbol}</b>  Exited {qty} @ ₹{ltp:,.2f}{pnl_str}{r_str}\n"
        f"Entry ₹{entry:,.2f}  [{trade_ref}]"
    )


async def alert_manual_exit(
    symbol: str, qty: int, ltp: float,
    trade_ref: str              = "",
    r_multiple: Optional[float] = None,
    broker: str                 = "zerodha",
) -> None:
    price_str = f" @ ₹{ltp:,.2f}" if ltp else ""
    r_str     = f"   <b>{r_multiple:+.2f}R</b>" if r_multiple is not None else ""
    await send(
        f"{_tag(broker)} 📤 <b>MANUAL EXIT</b>\n"
        f"<b>{symbol}</b>  {qty} shares{price_str}{r_str}\n"
        f"[{trade_ref}]"
    )


async def alert_partial_exit(
    symbol: str, qty_exited: int, qty_remaining: int,
    ltp: float,
    trade_ref: str = "",
    broker: str    = "zerodha",
) -> None:
    price_str = f" @ ₹{ltp:,.2f}" if ltp else ""
    await send(
        f"{_tag(broker)} 📤 <b>PARTIAL EXIT</b>\n"
        f"<b>{symbol}</b>  Exited {qty_exited} shares{price_str}\n"
        f"Remaining: {qty_remaining} shares  [{trade_ref}]"
    )


async def alert_entry_cancelled(
    symbol: str, trigger: float,
    reason: str    = "user",
    trade_ref: str = "",
    broker: str    = "zerodha",
) -> None:
    await send(
        f"{_tag(broker)} ❌ <b>WATCH CANCELLED</b>\n"
        f"<b>{symbol}</b>  trigger @ ₹{trigger:,.2f}\n"
        f"Reason: {reason}  [{trade_ref}]"
    )


async def alert_reconcile_warning(symbol: str, trade_ref: str) -> None:
    await send(
        f"⚠️ <b>POSITION NOT FOUND</b>\n"
        f"<b>{symbol}</b> [{trade_ref}] is not in Zerodha positions or holdings.\n"
        f"It may have been closed externally. Please verify."
    )


async def alert_dhan_autologin_disabled() -> None:
    """Fires at startup when Dhan credentials are configured but DHAN_AUTO_LOGIN is
    OFF — the silent state that leaves Dhan un-connected every morning until a
    manual click. Makes a flipped flag loud instead of costing a trading day."""
    await send(
        "\U0001F7E1 <b>[D] Dhan auto-login is DISABLED</b>\n"
        "Credentials are set but DHAN_AUTO_LOGIN is off, so Dhan will NOT log in "
        "automatically. Turn it on in <b>Settings \u2192 Dhan</b> (or set "
        "DHAN_AUTO_LOGIN=True in .env and restart) for hands-free morning login."
    )


async def alert_dhan_login_failed(reason: str, context: str = "") -> None:
    """Fires when unattended Dhan login/refresh fails or the session is lost mid-day,
    so the operator learns immediately instead of discovering blank holdings later."""
    ctx = f"\n<i>{context}</i>" if context else ""
    await send(
        f"\U0001F534 <b>[D] DHAN LOGIN FAILED</b>\n"
        f"{reason}{ctx}\n"
        f"Dhan holdings/positions will be unavailable until this recovers. "
        f"Open <b>Settings \u2192 Dhan</b> and click auto-login if it does not self-heal."
    )


async def alert_dhan_login_recovered(context: str = "") -> None:
    """Fires when an automatic Dhan re-login succeeds after a prior failure."""
    ctx = f"\n<i>{context}</i>" if context else ""
    await send(f"\u2705 <b>[D] Dhan session recovered</b>{ctx}")


async def alert_zerodha_login_failed(reason: str, context: str = "") -> None:
    """Fires when the Kite token dies and unattended recovery fails or is capped.

    Until 2026-07-27 the Zerodha side had NO Telegram path at all: a mid-session
    403 produced a red badge and a log line and nothing else, so a token death
    at 11:00 was silent until noticed by eye. Dhan has had this since 07-23.
    """
    ctx = f"\n<i>{context}</i>" if context else ""
    await send(
        f"\U0001F534 <b>[Z] ZERODHA SESSION LOST</b>\n"
        f"{reason}{ctx}\n"
        f"Live feed and order placement are DOWN until this recovers. "
        f"Open <b>Settings \u2192 Zerodha</b> and click <b>Login Now</b> if it "
        f"does not self-heal."
    )


async def alert_zerodha_login_recovered(context: str = "") -> None:
    """Fires when an automatic Zerodha re-login succeeds after a 403 outage."""
    ctx = f"\n<i>{context}</i>" if context else ""
    await send(f"\u2705 <b>[Z] Zerodha session recovered</b>{ctx}")


async def alert_dhan_feed_dead(
    cycle_events: int,
    cooldown_s: int,
    code=None,
    meaning: str = "",
    infra_side: bool = False,
) -> None:
    """Fires while the Dhan WebSocket is in a persistent reconnect storm.

    Replaces the old fire-once-at-exactly-3-events behaviour: the supervisor now
    re-sends this every DHAN_FEED_REALERT_S while the storm continues, so a feed
    that stays dead for hours (2026-07-25: 12:37 \u2192 13:24+, one alert total)
    keeps nagging instead of going quiet. `code`/`meaning` carry Dhan's own
    server-disconnect reason when we managed to decode one (805 = too many
    connections, 807 = token expired, ...).

    [2026-09-04] `infra_side=True` means every failure so far has been total
    handshake silence (Dhan's server never sent an HTTP response at all) —
    the signature of an outage on Dhan's end, root-caused 2026-09-04
    (07:25-08:19 IST storm: two forced re-logins changed nothing, it cleared
    on its own). The automation deliberately does NOT spend a re-login mint
    on this case (see _maybe_force_relogin), so the message says so plainly
    instead of implying a fix is in flight — the feed being down is still
    real and still worth knowing about if you're carrying live risk, but
    there is nothing to action on the token side.
    """
    why = ""
    if code is not None:
        why = f"\nDhan reason code <b>{code}</b>: {meaning}"
    elif meaning:
        why = f"\n{meaning}"
    if infra_side:
        await send(
            f"\U0001F7E1 <b>[D] Dhan feed down \u2014 looks like their side</b>\n"
            f"{cycle_events} cycling event(s), no HTTP response from Dhan at all "
            f"(not a rejection \u2014 silence). Feed paused {cooldown_s}s.{why}\n"
            f"Live LTP / SL / Target monitoring for Dhan is DEGRADED. Re-login is "
            f"being SKIPPED \u2014 a fresh token can't fix a server that never answers "
            f"(2026-09-04 precedent). Nothing to action; it has self-recovered before. "
            f"Watch live Dhan positions manually if it runs long."
        )
        return
    await send(
        f"\U0001F534 <b>[D] DHAN FEED DEAD</b>\n"
        f"WebSocket reconnect storm \u2014 {cycle_events} cycling event(s) without a "
        f"single tick. Feed paused {cooldown_s}s.{why}\n"
        f"Live LTP / SL / Target monitoring for Dhan is DEGRADED. "
        f"Auto-recovery (forced re-login) is attempted Mon\u2013Fri 07:30\u201315:30 IST."
    )


async def alert_dhan_feed_recovered(after_events: int) -> None:
    """Fires on the first real tick after a reconnect storm \u2014 closes the loop so
    the operator knows the feed is live again without checking the terminal."""
    await send(
        f"\u2705 <b>[D] Dhan feed recovered</b>\n"
        f"Ticks flowing again after {after_events} cycling event(s)."
    )


async def alert_dhan_feed_stale(minutes: int) -> None:
    """Fires when the Dhan WebSocket is CONNECTED but has delivered no tick for
    `minutes` during market hours. Distinct from a reconnect storm: the socket
    looks healthy, so nothing else would notice. May legitimately mean a very
    illiquid subscribed instrument \u2014 treat as informational, not fatal."""
    await send(
        f"\U0001F7E1 <b>[D] Dhan feed silent</b>\n"
        f"Connected but no tick for {minutes} min during market hours.\n"
        f"If the subscribed instrument is illiquid this can be normal; otherwise the "
        f"feed is stalled and SL/Target evaluation is not being fed."
    )


async def alert_dhan_heal_circuit_open(mints_in_hour: int) -> None:
    """Fires ONCE when automated Dhan re-login is suspended.

    Minting a Dhan token invalidates the previous one, so a healer that keeps
    re-minting against a problem it cannot fix actively makes things worse — the
    2026-07-27 flap re-minted every 5\u20139 minutes and generated a
    failed/recovered Telegram pair each time. Past the threshold the system now
    stops and says so exactly once, which is the honest signal that a human is
    needed."""
    await send(
        f"\U0001F6D1 <b>[D] Dhan auto-recovery SUSPENDED</b>\n"
        f"{mints_in_hour} token re-mints in the last hour and the problem persists, "
        f"so automated re-login has stopped.\n"
        f"Each re-mint invalidates the previous token, so continuing would make it "
        f"worse rather than better.\n"
        f"Open <b>Settings \u2192 Dhan</b> and log in manually \u2014 that also re-arms "
        f"auto-recovery."
    )


async def alert_dhan_rest_degraded(consecutive: int, detail: str = "") -> None:
    """Fires ONCE when Dhan's REST API has refused us repeatedly and we have
    backed off. Distinct from a login problem: the WebSocket feed (and therefore
    live LTP / SL / Target monitoring) is usually still healthy — it is the
    positions/holdings reconciliation layer that is blind."""
    extra = f"\n<i>{detail}</i>" if detail else ""
    await send(
        f"\U0001F7E0 <b>[D] Dhan REST API degraded</b>\n"
        f"{consecutive} consecutive failures \u2014 backing off automatically.{extra}\n"
        f"Positions/holdings refresh is paused; the WebSocket feed and SL/Target "
        f"monitoring are unaffected. No action needed unless this persists."
    )


async def alert_dhan_sustained_rejection_healed(call: str, streak: int, seconds: int) -> None:
    """Fires after a re-mint recovers an endpoint that Dhan had rejected for minutes.

    Announced (unlike the ordinary reactive heal, which is deliberately silent)
    because this path only runs when something was genuinely broken for a long
    time: on 2026-07-28 /v2/positions was rejected for 16 minutes and only a
    manual login fixed it.
    """
    mins = seconds // 60
    await send(
        f"\u2705 <b>[D] Dhan recovered by re-login</b>\n"
        f"<code>{call}</code> was rejected (DH-906) {streak} times over ~{mins} min.\n"
        f"A fresh token was minted automatically and the endpoint is working again."
    )


async def alert_dhan_data_api_rejected(status: int, url: str = "") -> None:
    """Dhan refused a DATA API call (401/403) — an entitlement verdict.

    Deliberately worded to stop the operator chasing the token. Dhan's Data APIs
    are a paid add-on checked more strictly than the free Trading APIs, so this
    can be true while orders, positions and holdings all work perfectly. On
    2026-07-31 this condition surfaced only as "NSE:SAMPLESTK is unpriceable",
    because that was the sole Dhan instrument subscribed — an account-wide
    problem wearing an instrument's clothes for three sessions.
    """
    where = f"\n<i>{url}</i>" if url else ""
    await send(
        f"\U0001F4C9 <b>[D] DHAN MARKET DATA REJECTED</b>\n"
        f"Dhan returned <b>HTTP {status}</b> on a Data API call.{where}\n"
        f"LTP / quotes / live feed will not work. <b>Trading APIs are "
        f"unaffected</b> — orders and positions still function.\n"
        f"This is a <b>subscription / entitlement</b> condition, not a bad token: "
        f"re-logging in cannot fix it.\n"
        f"Check Dhan Web → DhanHQ Trading APIs → Data APIs, then "
        f"<code>/api/auth/dhan/diagnostics</code>."
    )


async def alert_dhan_data_plan_inactive(plan: str, validity: str = "") -> None:
    """The Data API subscription itself is reported inactive by /v2/profile."""
    when = f"\n<i>dataValidity: {validity}</i>" if validity else ""
    await send(
        f"\U0001F4C9 <b>[D] DHAN DATA PLAN INACTIVE</b>\n"
        f"<code>/v2/profile</code> reports <b>dataPlan = {plan or 'unknown'}</b>.{when}\n"
        f"Dhan market data (LTP, quotes, live feed) will be refused until the "
        f"Data API plan is renewed. Trading APIs keep working.\n"
        f"<i>No automated recovery exists for this — it needs a renewal on Dhan Web.</i>"
    )


async def alert_dhan_data_plan_expiring(days_left: int, validity: str = "") -> None:
    """The Data API subscription is still active but lapses within
    _DATA_PLAN_WARN_DAYS (dhan_quota.py). 2026-09-01: added alongside the fix
    for alert_dhan_data_plan_inactive never actually reaching Telegram — this
    warning had NO Telegram path at all before, only a log line, so a lapse
    was invisible until it presented as a live feed-dead storm."""
    when = f"\n<i>dataValidity: {validity}</i>" if validity else ""
    await send(
        f"\u23F3 <b>[D] DHAN DATA PLAN EXPIRING</b>\n"
        f"Dhan Data API subscription expires in <b>{days_left} day(s)</b>.{when}\n"
        f"Market data (LTP, quotes, live feed) stops the moment it lapses — "
        f"renew on Dhan Web before then to avoid an outage."
    )


async def alert_dhan_rate_limited(hits: int, call: str = "",
                                  family_label: str = "",
                                  consecutive_hits: int = 0,
                                  blocked_for_s: float = 0.0) -> None:
    """Fires when Dhan returns HTTP 429 / code 805 -- we are being rate limited.

    Distinct from alert_dhan_rest_degraded: a generic REST failure means a call
    did not work, whereas 805 is Dhan warning that continued volume can get the
    ACCOUNT blocked. On 2026-07-28 roughly 6,000 pre-market LTP calls were
    rejected this way with no alert of any kind, because get_ltp() never
    reported its failures into the backoff.

    [2026-09-07 FIX] Now re-nagged every _RATE_LIMIT_REALERT_S (dhan_quota.py)
    for as long as the block persists, instead of firing once and going silent
    -- see the 2026-09-04 incident where a well-behaved, hourly-spaced retry
    kept getting rejected for hours because a DIFFERENT app sharing this Dhan
    account was saturating the same quota. consecutive_hits/blocked_for_s let
    this message say how long, not just that.
    """
    where  = f"\n<i>endpoint: {call}</i>" if call else ""
    family = f" <b>{family_label}</b>" if family_label else ""
    other  = ("\n<i>The other quota family and the WebSocket feed are unaffected.</i>"
              if family_label else "\n<i>The WebSocket feed is unaffected.</i>")
    duration = ""
    if blocked_for_s and blocked_for_s >= 60:
        mins = blocked_for_s / 60.0
        streak = f" across {consecutive_hits} consecutive rejections" if consecutive_hits else ""
        duration = (
            f"\n<b>Blocked for {mins:.0f}m{streak}.</b> A lone, well-spaced retry "
            f"failing this long is rarely our own volume -- check "
            f"<code>/api/dhan/quota</code> and whether another app (other apps) "
            f"is also active on this Dhan account."
        )
    await send(
        f"\U0001F6D1 <b>[D] DHAN RATE LIMITING US</b>\n"
        f"Dhan returned <b>429</b> ({hits} hit(s) this session).{where}\n"
        f"Dhan{family} REST calls are paused to protect the account -- Dhan warns "
        f"that continued volume can lead to the account being <b>blocked</b>."
        f"{other}"
        f"{duration}"
    )


async def alert_dhan_quota_warning(bucket: str, used_hour: int, limit_hour: int,
                                   used_day: int, limit_day) -> None:
    """Fires at 70% of a Dhan quota ceiling — BEFORE the 429, not after.

    Added 2026-08-04. Eighteen debugging sessions read Dhan rate-limit
    rejections as token failures because nothing in the terminal ever counted
    what it was spending. Dhan meters the order bucket at 1,000/hour and
    7,000/day SERVER-SIDE against the client id: restarting uvicorn does not
    clear those counters, which is why 08-03 10:05:40 returned DH-904 four
    seconds after startup.
    """
    day = f"{used_day}/{limit_day}" if limit_day else str(used_day)
    await send(
        f"\u26A0\uFE0F <b>[D] Dhan {bucket} quota at "
        f"{100.0 * used_hour / limit_hour:.0f}%</b>\n"
        f"Hour: <b>{used_hour}/{limit_hour}</b> · Day: <b>{day}</b>\n"
        f"Throttle now. These counters are Dhan-side — a terminal restart will "
        f"<b>not</b> reset them."
    )


async def alert_dhan_quota_day_warning(bucket: str, used_day: int, limit_day: int) -> None:
    """Fires at 70% of a Dhan quota bucket's DAILY ceiling -- independent of
    alert_dhan_quota_warning's hourly check.

    Added 2026-09-07. On 2026-09-07 the order bucket sat at 90.5% of its
    7000/day ceiling by early afternoon while every individual hour stayed
    under 70% of the 1000/hour ceiling, so nothing warned until the day's
    diagnostics were pulled manually. A bucket can creep up on its daily cap
    through several individually-modest, well-spaced hours; this is the alert
    for that shape of problem, separate from a single hot hour.
    """
    pct = 100.0 * used_day / limit_day if limit_day else 0.0
    await send(
        f"\u26A0\uFE0F <b>[D] Dhan {bucket} quota at {pct:.0f}% of its DAILY limit</b>\n"
        f"Day: <b>{used_day}/{limit_day}</b>\n"
        f"Every hour today has stayed under its own hourly threshold, but the "
        f"cumulative day total is now close to Dhan's daily ceiling for this "
        f"bucket. If it breaches, calls on this bucket start failing outright "
        f"until Dhan's daily counter resets -- these counters are server-side "
        f"and a terminal restart will <b>not</b> reset them."
    )


async def alert_dhan_rest_recovered() -> None:
    """Fires only if a degraded alert was actually sent for this episode."""
    await send("\u2705 <b>[D] Dhan REST API recovered</b>\nPositions/holdings refreshing normally.")


async def alert_ticker_storm(reconnect_count: int, window_secs: int) -> None:
    """Fires when the ticker reconnects ≥3 times in a 60-second window."""
    await send(
        f"⚡ <b>TICKER STORM</b>\n"
        f"{reconnect_count} reconnects in {window_secs}s — possible auth or network issue.\n"
        f"Click <b>Login Now</b> if the market data feed stays offline."
    )


async def alert_health_critical(score: int, issues: list) -> None:
    """Fires when new critical health issues are detected."""
    issue_lines = "\n".join(f"  • {i}" for i in issues[:5])
    await send(
        f"🔴 <b>HEALTH ALERT</b>  (score: {score}/100)\n"
        f"{issue_lines}"
    )


async def alert_order_rejected(
    symbol: str, side: str, qty: int,
    reason: str    = "",
    trade_ref: str = "",
    broker: str    = "zerodha",
) -> None:
    """Fires when any broker order (entry or exit) is rejected."""
    await send(
        f"{_tag(broker)} ❌ <b>ORDER REJECTED</b>\n"
        f"<b>{symbol}</b>  {side} {qty} shares\n"
        f"Reason: {reason or 'unknown'}\n"
        f"[{trade_ref}]"
    )


async def alert_tif_conversion_failed(
    symbol: str, qty: int, order_id: str,
    reason: str    = "",
    trade_ref: str = "",
    broker: str    = "zerodha",
) -> None:
    """
    [2026-08-27, audit 2.1] Fires when a TIF CONVERT_TO_MARKET fallback
    cancels the stale limit order successfully but the replacement order is
    then rejected — the original order is gone and no replacement exists.
    Distinct from alert_order_rejected: that fires when a *new* order is
    rejected outright (nothing was cancelled). This fires when a *working*
    order has just been made to vanish. Needs a human to re-check the
    position/order book, not just note the rejection.
    """
    await send(
        f"{_tag(broker)} 🚨 <b>TIF CONVERSION FAILED — ORDER GONE</b>\n"
        f"<b>{symbol}</b>  {qty} shares (was order {order_id})\n"
        f"The stale limit order was cancelled but the market-protection "
        f"replacement was REJECTED:\n"
        f"Reason: {reason or 'unknown'}\n"
        f"No live order exists for this now — check the order book / "
        f"position and re-place manually if needed.\n"
        f"[{trade_ref}]"
    )


async def alert_order_bookkeeping_failed(
    symbol: str, qty: int, order_id: str,
    context: str    = "",
    reason: str      = "",
    trade_ref: str  = "",
    broker: str     = "zerodha",
) -> None:
    """
    [2026-08-27, audit 2.4] Fires when a broker order (entry, exit, or
    partial-buy) was placed successfully but the DB write that records it
    (create_order_record / transition_trade_status) then failed after
    retries. The order is real and live at the broker; the terminal's own
    state just doesn't reflect it yet. Distinct from alert_order_rejected
    (nothing was placed) and alert_tif_conversion_failed (the order was
    actively made to vanish) — here the order exists and needs the terminal's
    records reconciled to it, not a replacement placed.
    """
    await send(
        f"{_tag(broker)} 🚨 <b>ORDER PLACED, RECORD-KEEPING FAILED</b>\n"
        f"<b>{symbol}</b>  {qty} shares — {context or 'order'} {order_id}\n"
        f"The broker order went through, but the terminal failed to save it:\n"
        f"Reason: {reason or 'unknown'}\n"
        f"Re-fire on this trade is suppressed for now — verify the order/"
        f"position manually.\n"
        f"[{trade_ref}]"
    )


async def alert_sync_error(error: str) -> None:
    """Fires when the order-status sync loop logs a new error."""
    await send(
        f"⚠️ <b>SYNC LOOP ERROR</b>\n"
        f"Order status sync failed:\n"
        f"<code>{error[:200]}</code>\n"
        f"Check server logs for details."
    )


async def alert_daily_scorecard(
    trades_closed:  int,
    wins:           int,
    losses:         int,
    total_pnl:      float,
    trades_open:    int,
    open_pnl:       float,
    avg_slippage:   Optional[float] = None,
    avg_r:          Optional[float] = None,
    best_r:         Optional[float] = None,
    worst_r:        Optional[float] = None,
) -> None:
    """Sends the end-of-day trade summary after market close (15:35 IST)."""
    if trades_closed > 0:
        win_rate = f"{wins}W / {losses}L  ({wins / trades_closed * 100:.0f}% win rate)"
    else:
        win_rate = "No trades closed today"

    pnl_sign  = "+" if total_pnl >= 0 else ""
    open_sign = "+" if open_pnl  >= 0 else ""

    lines = [
        "📊 <b>DAILY SCORECARD</b>",
        f"<b>Closed today :</b> {trades_closed}   {win_rate}",
        f"<b>Realised P&amp;L:</b> ₹{pnl_sign}{total_pnl:,.2f}",
    ]
    if avg_r is not None:
        lines.append(
            f"<b>R-Multiple   :</b> avg {avg_r:+.2f}R  "
            f"| best {best_r:+.2f}R  | worst {worst_r:+.2f}R"
        )
    if avg_slippage is not None:
        slip_sign = "+" if avg_slippage >= 0 else ""
        lines.append(f"<b>Avg Slippage :</b> {slip_sign}{avg_slippage:.2f} pts")
    lines.append(
        f"<b>Open positions:</b> {trades_open}   "
        f"(Unrealised ₹{open_sign}{open_pnl:,.2f})"
    )
    await send("\n".join(lines))


async def alert_premarket_unprotected(trades: list) -> None:
    """
    Fires at 09:00 IST if any MONITORING trade has no stop-loss set.
    trades: list of Trade ORM objects with .tradingsymbol, .direction, .entry_price, .id
    """
    if not trades:
        return
    lines = ["⚠️ <b>Pre-market SL check — Unprotected positions</b>\n"]
    for t in trades:
        lines.append(
            f"• <b>{t.tradingsymbol}</b> #{t.id} | {t.direction} "
            f"@ ₹{t.entry_price:.2f} — <b>NO stop-loss set</b>"
        )
    lines.append("\nSet a stop-loss before the market opens (09:15 IST).")
    await send("\n".join(lines))


async def alert_background_task_died(task_name: str, severity_note: str, error: str = "") -> None:
    """
    [2026-09-02 FIX / Phase 4] Fires when the task-liveness supervisor
    (loops/task_supervisor.py) finds a tracked background asyncio.Task that
    has finished (crashed or returned) outside of a normal shutdown. Every
    loop already wraps its own body in try/except so ordinary runtime errors
    self-heal — this only fires for the narrower case that escapes that inner
    guard (an exception in the loop's own setup/sleep scaffolding, or an
    unhandled deadlock-adjacent failure), which otherwise silently kills the
    loop with zero detection for the rest of the process's life.
    """
    err_line = f"\n<code>{error[:300]}</code>" if error else ""
    await send(
        f"💀 <b>BACKGROUND TASK DIED</b>\n"
        f"<b>{task_name}</b>\n"
        f"{severity_note}{err_line}\n"
        f"This loop will NOT restart on its own — restart the terminal to recover it."
    )
