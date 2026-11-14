# Running EAIR with Docker

## Requirements
- Docker Engine 24+ with the Compose plugin (`docker compose version`)
- A Linux server in India with a static IP registered with your broker

## First start

```bash
git clone <this repo> eair && cd eair
docker compose up -d --build
docker compose logs eair | grep -A3 "first start"     # shows your terminal password once
```

On the first start the container:
- creates `data/.env` from `.env.example`;
- generates a random `TERMINAL_PASSWORD`, saves it in `data/.env` and prints it **once** in the logs;
- creates the database at `data/trading.db`.

Open the app through an SSH tunnel from your own computer:

```bash
ssh -L 8000:127.0.0.1:8000 you@your-server     # then open http://127.0.0.1:8000
```

Log in, add your broker credentials under **Settings → Brokers**, and set the risk limits under
**Settings → Risk limits**.

## Where your data lives

Everything that must survive a rebuild is in the `data/` folder next to `docker-compose.yml`:

| File | What it is |
|---|---|
| `data/.env` | Settings and broker secrets (secrets are stored encrypted). The app edits this file. |
| `data/.kite-terminal/` | The key that encrypts those secrets. **Back it up together with `.env`** — without it the encrypted secrets can't be read. |
| `data/trading.db` | Trades, orders and the event log. |

`data/` is never part of the image and is excluded from git. Keep it readable only by you.

## Network and security
- `docker-compose.yml` publishes port 8000 on **127.0.0.1 only**. Keep it that way.
- To reach EAIR from your phone or another place, put HTTPS in front (Caddy, nginx or a Cloudflare
  Tunnel with Cloudflare Access) instead of opening the port.
- Inside the container the app listens on `0.0.0.0` (so Docker can forward the port). EAIR refuses to
  start that way without a terminal password, which is why one is generated on the first start.
- The app runs as an unprivileged user (uid 999); the entrypoint only uses root to fix the ownership
  of `data/`.
- Broker API orders must come from your registered static IP: run the container on that server.

## Everyday commands

```bash
docker compose logs -f eair        # follow the logs
docker compose up -d --build       # update after `git pull`
docker compose restart eair        # restart
docker compose down                # stop (data/ is kept)
```

## Changing the password
Edit `TERMINAL_PASSWORD=` in `data/.env`, then `docker compose restart eair`.
