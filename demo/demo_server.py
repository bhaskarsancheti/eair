"""
demo_server.py — run EAIR with made-up sample data and NO broker accounts.

Every broker call (Zerodha / Dhan) is replaced by an in-memory fake, so no
network call to a broker is ever made and no API key is needed. Orders you
place in demo mode go nowhere. Use it to look around the UI, take
screenshots, or try the app before connecting a real account.

    cd backend
    python ../demo/demo_server.py          # then open http://127.0.0.1:8010

The demo database lives in a temp folder and is thrown away on restart.
"""
import os
import sys
import random
import tempfile
import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.join(os.path.dirname(HERE), "backend")
sys.path.insert(0, BACKEND)
os.chdir(BACKEND)

_tmp = tempfile.mkdtemp(prefix="eair-demo-")
os.environ.update({
    "TERMINAL_PASSWORD": "", "ALLOW_NO_PASSWORD": "True",
    "DATABASE_PATH": os.path.join(_tmp, "demo.db"),
    "ZERODHA_AUTO_LOGIN": "False",
    "DHAN_AUTO_LOGIN": "False",
    "KITE_API_KEY": "demo", "KITE_API_SECRET": "demo", "KITE_ACCESS_TOKEN": "",
    "DHAN_CLIENT_ID": "", "DHAN_ACCESS_TOKEN": "",
    "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": "",
})

import utils                # noqa: E402
from pathlib import Path    # noqa: E402
# Anything the app would normally save to backend/.env goes to the temp folder,
# so running the demo can never touch a real installation's .env.
utils.ENV_PATH = Path(_tmp) / ".env"

import app_state            # noqa: E402
import kite_client          # noqa: E402
import dhan_client          # noqa: E402
import kite_broker          # noqa: E402
import dhan_broker          # noqa: E402
from broker_interface import FundInfo  # noqa: E402

# ── Sample market (made-up prices) ────────────────────────────────────────────
NOW = datetime.datetime.now().replace(microsecond=0)
def _ts(mins_ago):
    return (NOW - datetime.timedelta(minutes=mins_ago)).strftime("%Y-%m-%d %H:%M:%S")

KITE_POSITIONS = [
    dict(tradingsymbol="RELIANCE", exchange="NSE", product="MIS", quantity=50,
         average_price=1312.40, last_price=1326.85, pnl=722.50, buy_quantity=50,
         sell_quantity=0, instrument_token=738561),
    dict(tradingsymbol="BAJFINANCE", exchange="NSE", product="MIS", quantity=30,
         average_price=7120.50, last_price=7164.20, pnl=1311.00, buy_quantity=30,
         sell_quantity=0, instrument_token=81153),
    dict(tradingsymbol="HDFCBANK", exchange="NSE", product="MIS", quantity=0,
         average_price=0, last_price=1741.20, pnl=-310.00, buy_quantity=40,
         sell_quantity=40, instrument_token=341249),
]
DHAN_POSITIONS = [
    dict(tradingsymbol="TATAMOTORS", exchange="NSE", product="INTRADAY", quantity=120,
         average_price=712.15, last_price=706.40, pnl=-690.00, buy_quantity=120,
         sell_quantity=0, broker="dhan", security_id=3456),
    dict(tradingsymbol="TATASTEEL", exchange="NSE", product="INTRADAY", quantity=400,
         average_price=151.20, last_price=153.85, pnl=1060.00, buy_quantity=400,
         sell_quantity=0, broker="dhan", security_id=3499),
]
KITE_HOLDINGS = [
    dict(tradingsymbol=s, exchange="NSE", product="CNC", instrument_token=t, quantity=q,
         t1_quantity=0, average_price=a, last_price=l, pnl=round((l - a) * q, 2),
         day_change=d, day_change_percentage=round(d / (l - d) * 100, 2))
    for s, t, q, a, l, d in [
        ("INFY", 408065, 40, 1480.0, 1612.35, 12.4),
        ("ITC", 424961, 300, 402.5, 431.10, -2.15),
        ("LT", 2939649, 15, 3380.0, 3712.80, 41.0),
        ("SBIN", 779521, 120, 742.0, 815.55, 6.9),
        ("BHARTIARTL", 2714625, 25, 1210.0, 1588.40, -8.3),
    ]
]
DHAN_HOLDINGS = [
    dict(tradingsymbol=s, exchange="NSE", product="CNC", instrument_token=None, quantity=q,
         t1_quantity=0, mtf_quantity=0, collateral_quantity=0, is_pledged=False,
         total_quantity=q, avg_price=a, ltp=l, pnl=round((l - a) * q, 2),
         day_change=0, day_change_pct=0, invested_value=round(a * q, 2),
         current_value=round(l * q, 2), broker="dhan")
    for s, q, a, l in [("ASIANPAINT", 20, 2890.0, 2754.20), ("TITAN", 18, 3120.0, 3488.75)]
]
KITE_ORDERS = [
    dict(order_id="2511140001", status="COMPLETE", tradingsymbol="RELIANCE", exchange="NSE",
         transaction_type="BUY", quantity=50, price=0, average_price=1312.40,
         filled_quantity=50, order_type="LIMIT", product="MIS", trigger_price=0,
         order_timestamp=_ts(95), status_message=None),
    dict(order_id="2511140002", status="OPEN", tradingsymbol="RELIANCE", exchange="NSE",
         transaction_type="SELL", quantity=50, price=1360.00, average_price=0,
         filled_quantity=0, order_type="LIMIT", product="MIS", trigger_price=0,
         order_timestamp=_ts(94), status_message=None),
    dict(order_id="2511140003", status="REJECTED", tradingsymbol="ADANIENT", exchange="NSE",
         transaction_type="BUY", quantity=10, price=2410.00, average_price=0,
         filled_quantity=0, order_type="LIMIT", product="MIS", trigger_price=0,
         order_timestamp=_ts(60), status_message="Insufficient funds (demo)"),
]
DHAN_ORDERS = [
    dict(order_id="D-77001", status="COMPLETE", tradingsymbol="TATAMOTORS", exchange="NSE",
         transaction_type="BUY", quantity=120, price=0, average_price=712.15,
         filled_quantity=120, order_type="MARKET", product="INTRADAY", trigger_price=0,
         order_timestamp=_ts(80), status_message=None, broker="dhan",
         fills=[{"fill_price": 712.15, "quantity": 120, "time": _ts(80)}]),
    dict(order_id="D-77002", status="PENDING", tradingsymbol="TATAMOTORS", exchange="NSE",
         transaction_type="SELL", quantity=120, price=0, average_price=0,
         filled_quantity=0, order_type="STOP_LOSS_MARKET", product="INTRADAY",
         trigger_price=698.00, order_timestamp=_ts(79), status_message=None, broker="dhan",
         fills=[]),
]

LTP_BY_SYMBOL = {p["tradingsymbol"]: p["last_price"] for p in KITE_POSITIONS + DHAN_POSITIONS}
LTP_BY_SYMBOL.update({h["tradingsymbol"]: h["last_price"] for h in KITE_HOLDINGS})

# ── Patch every broker touch-point ────────────────────────────────────────────
kite_client.get_positions = lambda *a, **k: [dict(p) for p in KITE_POSITIONS]
kite_client.get_holdings  = lambda *a, **k: [dict(h) for h in KITE_HOLDINGS]
kite_client.get_orders    = lambda *a, **k: [dict(o) for o in KITE_ORDERS]
kite_client.get_trades    = lambda *a, **k: []
dhan_client.get_positions = lambda *a, **k: [dict(p) for p in DHAN_POSITIONS]
dhan_client.get_holdings  = lambda *a, **k: [dict(h) for h in DHAN_HOLDINGS]
dhan_client.get_orders    = lambda *a, **k: [dict(o) for o in DHAN_ORDERS]
dhan_client.get_trade_book = lambda *a, **k: []
dhan_client.is_connected  = lambda *a, **k: True
kite_broker.KiteBroker.is_connected = lambda self: True
kite_broker.KiteBroker.get_funds = lambda self: FundInfo(available_cash=412_500.0, used_margin=187_300.0, available_margin=412_500.0, total_net=599_800.0)
dhan_broker.DhanBroker.get_funds = lambda self: FundInfo(available_cash=238_900.0, used_margin=96_400.0, available_margin=238_900.0, total_net=335_300.0)

import chart_data  # noqa: E402


async def _demo_candles(exchange, symbol, timeframe, broker_pref="dhan", **_):
    """Random-walk 15-minute candles, seeded per symbol so they look stable."""
    rnd = random.Random(symbol)
    last = LTP_BY_SYMBOL.get(symbol, 500.0 + rnd.random() * 1500)
    base = last
    start = int((NOW - datetime.timedelta(days=4)).timestamp()) // 900 * 900
    rows, px = [], base * 0.97
    for i in range(160):
        o = px
        c = max(1.0, o + rnd.gauss(0.0004, 0.004) * o)
        h = max(o, c) * (1 + abs(rnd.gauss(0, 0.0015)))
        lo = min(o, c) * (1 - abs(rnd.gauss(0, 0.0015)))
        rows.append(dict(time=start + i * 900, open=round(o, 2), high=round(h, 2),
                         low=round(lo, 2), close=round(c, 2), volume=rnd.randint(1000, 90000)))
        px = c
    k = last / rows[-1]["close"]          # rescale so the last candle ends at the demo LTP
    for r in rows:
        for f in ("open", "high", "low", "close"):
            r[f] = round(r[f] * k, 2)
    return {"symbol": symbol, "exchange": exchange, "timeframe": timeframe,
            "source": "demo", "cached": False, "candles": rows}


chart_data.get_candles = _demo_candles

import main  # noqa: E402  (import AFTER patching so routers bind the fakes)

_orig_lifespan = main.app.router.lifespan_context


def _seed():
    from db_trades import create_trade, update_trade_status
    from db_events import log_event
    from database import SessionLocal
    import db_models as m

    def mk(sym, broker, status, entry, tgt, sl, direction="BUY", qty=10, token=0, exit_px=None, r=None):
        t = create_trade(tradingsymbol=sym, exchange="NSE", product="MIS", direction=direction,
                         quantity=qty, entry_price=entry, instrument_token=token,
                         target_price=tgt, sl_price=sl, status="ORDER_PLACED",
                         entry_trigger_direction="BELOW" if direction == "BUY" else "ABOVE",
                         broker=broker, tick_size=0.05)
        with SessionLocal() as s:
            row = s.get(m.Trade, t.id)
            row.status = status
            if exit_px is not None:
                row.exit_price = exit_px
                row.r_multiple = r
            s.commit()
        return t.id

    a = mk("RELIANCE", "zerodha", "MONITORING", 1312.40, 1360.0, 1295.0, qty=50, token=738561)
    b = mk("TATAMOTORS", "dhan", "MONITORING", 712.15, 745.0, 698.0, qty=120, token=3456)
    mk("BAJFINANCE", "zerodha", "MONITORING", 7120.50, 7280.0, 7060.0, qty=30, token=81153)
    mk("TATASTEEL", "dhan", "MONITORING", 151.20, 158.0, 148.5, qty=400, token=3499)
    mk("HDFCBANK", "zerodha", "WAITING_ENTRY", 1728.0, 1790.0, 1705.0, qty=40, token=341249)
    mk("ICICIBANK", "dhan", "WAITING_ENTRY", 1268.0, 1310.0, 1250.0, qty=60, token=4963)
    mk("WIPRO", "zerodha", "TARGET_TRIGGERED", 248.0, 262.0, 242.0, qty=200, token=969473, exit_px=262.0, r=2.33)
    mk("AXISBANK", "dhan", "SL_TRIGGERED", 1140.0, 1185.0, 1128.0, qty=50, token=5900, exit_px=1128.0, r=-1.0)
    mk("MARUTI", "zerodha", "MANUALLY_EXITED", 12450.0, 12800.0, 12300.0, qty=5, token=2815745, exit_px=12588.0, r=0.92)
    for tid, ev, p in [
        (a, "ENTRY_TRIGGERED", {"symbol": "RELIANCE", "price": 1312.40}),
        (a, "ORDER_FILLED", {"symbol": "RELIANCE", "qty": 50}),
        (b, "ORDER_FILLED", {"symbol": "TATAMOTORS", "qty": 120}),
        (None, "DHAN_FEED_CONNECTED", {"instruments": 4}),
        (None, "TICKER_CONNECTED", {"tokens": 6}),
        (None, "RECONCILE_OK", {"checked": 5, "mismatches": 0}),
        (None, "TARGET_TRIGGERED", {"symbol": "WIPRO", "price": 262.0}),
        (None, "SL_TRIGGERED", {"symbol": "AXISBANK", "price": 1128.0}),
    ]:
        log_event(tid, ev, p)


from contextlib import asynccontextmanager  # noqa: E402
import asyncio  # noqa: E402
import time  # noqa: E402

KITE_TICKS = {738561: 1326.85, 81153: 7164.20, 341249: 1741.20}
DHAN_TICKS = {3456: 706.40, 4963: 1279.30, 3499: 153.85}


async def _demo_ticks():
    """Keep the fake price caches fresh (and wiggling slightly) so LTPs show."""
    while True:
        for tok, px in KITE_TICKS.items():
            app_state.latest_ticks[tok] = round(px * (1 + random.uniform(-0.0008, 0.0008)), 2)
        for sid, px in DHAN_TICKS.items():
            app_state.dhan_ltp_by_sid[sid] = round(px * (1 + random.uniform(-0.0008, 0.0008)), 2)
            app_state.dhan_ltp_ts[sid] = time.monotonic()
        await asyncio.sleep(2)


@asynccontextmanager
async def _demo_lifespan(app):
    async with _orig_lifespan(app):
        app_state.ticker_connected = True
        app_state.dhan_authenticated = True
        try:
            _seed()
        except Exception as exc:  # demo seeding must never stop the app
            print("demo seed failed:", exc)
        asyncio.get_running_loop().create_task(_demo_ticks())
        print("\n  EAIR demo running → http://127.0.0.1:8010  (sample data, no broker)\n")
        yield


main.app.router.lifespan_context = _demo_lifespan

if __name__ == "__main__":
    import uvicorn
    random.seed(1)
    uvicorn.run(main.app, host="127.0.0.1", port=8010, log_level="warning")
