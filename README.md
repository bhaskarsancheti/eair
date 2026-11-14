# ☀ EAIR — a self-hosted equity trading terminal for NSE and BSE

EAIR is a web trading terminal for **Indian cash equities (NSE / BSE)** that you run **on your own server**, connected to **your own** broker account
(Zerodha Kite Connect and Dhan today). It adds things the broker apps don't have: price-triggered entries,
stop-loss and target watched tick-by-tick, trailing stops, icebergs, a daily loss limit, auto-login, Telegram alerts and
one screen across both brokers.

> **Nobody else is in the loop.** There is no EAIR server, account, telemetry or "phone home". Your API keys,
> passwords, TOTP seed and trade history stay on the machine you install it on. The only outbound connections
> are to your broker's own API (and to Telegram, if you turn alerts on).

![Trade desk](docs/screenshots/01_trade_desk.png)

*All screenshots use made-up demo data — see [Demo mode](#try-it-first-demo-mode).*

---

## ⚠️ Read this first

- **Not investment advice. No warranty.** This is free software provided as-is (MIT licence). It places real
  orders with real money. Bugs, broker outages and network failures can and do happen. You are fully responsible
  for every order it places.
- **SEBI retail-algo rules (in force from 1 April 2026) apply to you.** Broker APIs only accept orders from a
  **static IP registered to your own account**, servers must be in India, and self-built tools are for you and
  your immediate family only. Check your broker's current API terms before using automated features.
- **Automated order features are OFF by default.** Price-triggered entries, iceberg, time-in-force,
  end-of-day SL and the TradingView webhook place orders without a click at that moment, so they stay off
  until you turn on **Settings → Risk limits → Automated order features**. Learn them in demo mode first.
  Stop-loss and target protection on open trades works either way.

## Features

### One desk, two brokers
- Zerodha (Kite Connect) and Dhan, both live. (Firstock login exists but is hidden until it can trade;
  set `FIRSTOCK_ENABLED=True` to try it.)
- **Equity only:** NSE and BSE cash stocks (intraday and delivery). Futures and options are not supported.
- Route each order to the active broker, a specific broker, or **both at once**.
- Header chips show each broker's connection state; the active one is the routing switch.
- Strict broker isolation: one broker's prices, positions and orders are never used for the other.

### Order ticket
- Market (sent as a protected limit inside a % band), Limit, and **price-triggered entries** that wait for the
  price and then fire.
- Target and stop-loss in ₹, points or %, with live risk / reward / R:R and a wrong-side warning.
- **Advanced:** iceberg orders (chunk size + interval, pause/resume/cancel), time-in-force (cancel or convert to
  market after N seconds), end-of-day stop-loss, and a risk-based **position sizer** (risk-per-trade and capital aware).
- Double-click protection on every button that sends an order.

### Trade management
- Stop-loss and target **watched tick-by-tick** over the broker WebSocket; trailing stop-loss.
- Partial exit, add to position, manual exit, modify T/SL.
- Exit supervision: an unfilled exit is chased toward the market (up to 3 steps); a rejected exit re-arms protection.
- Put stops/targets on existing positions and holdings ("Monitor" / "Track").

### Screens
| | |
|---|---|
| **Monitor** — active / pending / closed trades, R-multiple, distance to trigger, customisable columns, CSV export, reconcile | ![Monitor](docs/screenshots/02_monitor.png) |
| **Orders** — working / executed / rejected / trade history across both brokers; modify, cancel, convert to market; rejection reasons shown | ![Orders](docs/screenshots/03_orders.png) |
| **Holdings** — invested, current, total and today's P&L, portfolio share, filters, track or mark as investment | ![Holdings](docs/screenshots/04_holdings.png) |
| **Charts** — candles for every open position with entry, stop and target lines, 5m–1D | ![Charts](docs/screenshots/05_charts.png) |
| **Logs** — every event, filterable (needs attention, trades, orders, broker feed, auth), full-day TSV export | ![Logs](docs/screenshots/06_logs.png) |
| **System** — health score, active issues, trigger latency, error patterns, debug report | ![System](docs/screenshots/07_system.png) |
| **Settings** — brokers, risk limits, alerts, display, security, in one drawer | ![Settings](docs/screenshots/08_settings.png) |
| **Order safety** — daily loss limit, order caps and the automated-features switch (off by default) | ![Order safety](docs/screenshots/12_order_safety.png) |
| **Command palette** (Ctrl/⌘ + K) and keyboard shortcuts — they never place an order | ![Palette](docs/screenshots/09_command_palette.png) |
| **Phone layout** with bottom navigation | <img src="docs/screenshots/11_mobile.png" width="260"> |

Five themes are built in: light (shown), dark, indigo, silver and mono.

### Risk controls
- **Daily loss limit** (circuit breaker) computed from actual fills, reset at IST midnight.
- Max quantity and max order value per order. Every path that adds exposure goes through the same checks.

### Reliability and automation
- Daily auto-login: Dhan via PIN + TOTP, Zerodha via a headless browser (optional).
- Token watchdogs, rate-limit back-off, a Dhan API quota ledger, broker reconciliation and drift detection.
- Telegram alerts for stop/target hits, failed logins and feed problems.
- TradingView webhook signals (rate-limited, de-duplicated, secret-protected).

### Security
- Password-protected UI (session cookie / JWT), login rate limiting.
- Broker secrets encrypted at rest on your server.

## Try it first: demo mode

Runs the full app with fake prices and **no broker account**. Nothing is sent anywhere.

```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python ../demo/demo_server.py      # open http://127.0.0.1:8010
```

## Install for real

You need: an Indian VPS with a **static IP** (register it with your broker), Python 3.11+, Node 20+ (only to
rebuild the UI), and your own Kite Connect and/or Dhan API credentials.

```bash
git clone <this repo> && cd eair
cp .env.example backend/.env       # then edit backend/.env
./start.sh                         # or: docker compose up -d --build (see DOCKER.md)
```

Then open the app, set a strong `TERMINAL_PASSWORD`, add broker credentials under **Settings → Brokers**,
and set the daily loss limit and order caps under **Settings → Risk limits** before your first trade.
Keep the app on `127.0.0.1` behind HTTPS (e.g. Caddy or a Cloudflare Tunnel) — never expose port 8000 directly.

## Your data and privacy
- Everything lives in `backend/.env` and `backend/trading.db` on **your** server. Neither is in this repository.
- No analytics, no update checks, no third-party calls except your broker's API and (optionally) Telegram.
- **The maintainers will never ask for your API key, password, PIN or TOTP.** Anyone who does is a scammer.

## Contributing / security
See [SECURITY.md](SECURITY.md) to report a vulnerability privately, and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
for the rules any change must keep.

## Licence
MIT — see [LICENSE](LICENSE).
