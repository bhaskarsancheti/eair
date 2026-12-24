# ☀ EAIR — a self-hosted equity trading terminal for NSE and BSE

EAIR is a web trading terminal for **Indian cash equities (NSE / BSE)** that you run **on your own server**, connected to **your own** broker account
(Zerodha Kite Connect and Dhan today). It adds things the broker apps don't have: price-triggered entries,
stop-loss and target watched tick-by-tick, trailing stops, icebergs, a daily loss limit, auto-login, Telegram alerts and
one screen across both brokers.

> **Nobody else is in the loop.** There is no EAIR server, account, telemetry or "phone home". Your API keys,
> passwords, TOTP seed and trade history stay on the machine you install it on. Once installed, EAIR contacts only
> your broker, and Telegram if you turn alerts on. [See every address it contacts, and check it yourself](#your-data-and-privacy).

**Start here:** [Try the demo](#step-1-try-the-demo-no-account-needed) · [Set it up](#step-by-step-guide) · [Privacy](#your-data-and-privacy) · [Rules for traders in India](#rules-for-traders-in-india)

![Trade desk](docs/screenshots/01_trade_desk.png)

*All screenshots use made-up demo data — see [the demo](#step-1-try-the-demo-no-account-needed).*

---

## ⚠️ Read this first

- **Not investment advice. No warranty.** This is free software provided as-is (MIT licence). It places real
  orders with real money. Bugs, broker outages and network failures can and do happen. You are fully responsible
  for every order it places.
- **Check that you are allowed to use it.** SEBI's retail-algo rules apply to orders sent through a broker's API.
  See [Rules for traders in India](#rules-for-traders-in-india).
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
- Always behind a login. If you don't set a password, EAIR creates a strong one on first start. Repeated wrong
  passwords are blocked for a while.
- Broker secrets are encrypted on your server's disk ([what is and isn't encrypted](#what-is-stored-and-what-is-encrypted)).
- The browser is told to load and contact nothing except your own EAIR server.

## Step-by-step guide

### Step 1: Try the demo (no account needed)

This runs the full app with made-up prices on your own computer. Orders you place go nowhere.
You need [Python 3.11+](https://www.python.org/downloads/) and [Git](https://git-scm.com/downloads).

```bash
git clone https://github.com/bhaskarsancheti/eair && cd eair/backend
python3 -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python ../demo/demo_server.py
```

Open <http://127.0.0.1:8010>. Press `Ctrl+C` in the terminal to stop. If you like it, carry on.

### Step 2: Ask your broker

Read [Rules for traders in India](#rules-for-traders-in-india), then ask your broker whether you may use a
self-hosted tool like this one on your account.

### Step 3: Get a server

Rent a small Linux server **in India** with a **static IP** (one that never changes), and install
[Docker](https://docs.docker.com/engine/install/) on it. Register that IP with your broker for API orders.

### Step 4: Create your own API key

Use your own key and never share it with anyone, including the people who make EAIR.

| Broker | Where | Redirect URL to enter |
|---|---|---|
| Zerodha | [developers.kite.trade](https://developers.kite.trade) | `http://127.0.0.1:8000/auth/callback` |
| Dhan | Dhan web → DhanHQ Trading APIs | `http://127.0.0.1:8000/api/auth/dhan/callback` |

These URLs match Step 6. If you later put EAIR on your own HTTPS address, change them to that address.

### Step 5: Install it on the server

```bash
git clone https://github.com/bhaskarsancheti/eair && cd eair
docker compose up -d --build
docker compose logs eair | grep "password is"
```

The last command shows your EAIR password. Save it in a password manager.

### Step 6: Open it privately

Run this on **your own computer** and leave it open. It is a private, encrypted link to your server:

```bash
ssh -L 8000:127.0.0.1:8000 you@your-server
```

Then open <http://127.0.0.1:8000>, leave the username empty and enter the password.
**Never open port 8000 to the internet.** To use EAIR from a phone, see [DOCKER.md](DOCKER.md#network-and-security).

### Step 7: Connect your broker

Go to **Settings → Brokers**, enter your key and secret, save, then log in to the broker.

### Step 8: Set your safety limits

Go to **Settings → Risk limits** and set the **daily loss limit**, **max quantity** and **max order value**.
They are off until you set them.

### Step 9: Place one tiny order

Buy **one share** of a low-priced stock with a stop-loss. Check the order in your broker's own app, then exit it from EAIR
and check again. Do this before you trust it with a real position. Always keep the broker's own app ready as a backup.

### Step 10: Automated features, only if you need them

They stay off until you turn on **Settings → Risk limits → Automated order features**. Learn them in the demo first.

**To update:** `git pull && docker compose up -d --build`, outside market hours. Your settings and trades are kept.

**To remove everything:** run `docker compose down`, delete the `eair` folder, then delete the API key at your broker.

<details>
<summary>Installing without Docker</summary>

You need Python 3.11+ and, only to rebuild the interface, Node 20+.

```bash
git clone https://github.com/bhaskarsancheti/eair && cd eair
./start.sh
```

The password is printed on first start and saved in `backend/.env`. Zerodha auto-login needs this kind of install,
because it uses a headless browser that the Docker image doesn't include.
</details>

## Your data and privacy

### Every address EAIR contacts

| When | Address | Why |
|---|---|---|
| You use Zerodha | `*.kite.trade`, `kite.zerodha.com` | Login, prices, orders |
| You use Dhan | `*.dhan.co` | Login, prices, orders, stock list |
| You turn on alerts | `api.telegram.org` | Sends alerts to **your** bot |
| You turn on Firstock (hidden by default) | `api.firstock.in` | Login |
| You install or update | GitHub, PyPI, npm, Docker Hub, Debian | Downloads the software |

Your browser contacts only your own EAIR server. Telegram alerts contain trade details such as the stock, quantity and
price, so leave them off if you don't want those on Telegram. Your broker and server provider have their own privacy policies.

### What is stored, and what is encrypted

Everything is on **your** server: with Docker in `data/` (logs stay inside the container), otherwise in `backend/.env`, `backend/trading.db`,
`backend/logs/` and `~/.kite-terminal/`.

| Encrypted on disk | Not encrypted |
|---|---|
| Broker API secrets and access tokens, Zerodha password, Dhan PIN, TOTP seeds, Telegram bot token | Your EAIR login password, session and webhook secrets, broker user and client IDs, API key IDs, trade history, logs |

The encryption key is on the same server. It protects you if `.env` leaks by itself, **not** if someone takes over the
whole server. So keep the server updated and don't share access to it.

### Check it yourself

You don't have to trust us:

- **Browser:** open the demo, press `F12`, choose **Network** and click around. Every request goes to `127.0.0.1`.
- **Code:** list every web address in the code:
  ```bash
  grep -rnoE "(https?|wss?)://[A-Za-z0-9./_-]+" backend --include=*.py --exclude-dir=.venv
  ```
- **Automatic test:** [this test](backend/tests/test_public_release_20261224.py) fails if the page ever loads anything
  from another site.
- **Ask someone you trust** who can read code to review it before you connect a real account.

**We will never ask for your API key, password, PIN or TOTP, and never message you first.** Anyone who does is a scammer.

## Rules for traders in India

This is a plain summary, not legal advice. Rules change, so check with your broker.

- Under SEBI's retail-algo framework, API orders must come from a **static IP registered with your broker**.
- The self-hosted route is meant for traders who build their own tools, for themselves and their immediate family.
- An NSE circular of 20 November 2026 (NSE/INSP/77559) tightened who may have static-IP access. Your broker may ask you to
  sign an undertaking. We have not seen it say whether running **downloaded open-source software** qualifies, so
  **ask your broker before you connect a real account.**
- EAIR is not approved or endorsed by SEBI, NSE, BSE, Zerodha, Dhan or Firstock, and is not connected with them.
- EAIR gives no tips, signals or strategies. It is free, and nobody involved manages money or offers paid setup.

## Contributing / security
See [SECURITY.md](SECURITY.md) to report a vulnerability privately, and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
for the rules any change must keep.

## Licence
MIT — see [LICENSE](LICENSE). Charts use [TradingView Lightweight Charts](https://github.com/tradingview/lightweight-charts)
(Apache 2.0), included in this repository.
