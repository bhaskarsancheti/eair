# Security policy

## Reporting a vulnerability
Please **do not open a public issue** for security problems. Use GitHub's
**"Report a vulnerability"** button (Security tab → Advisories) so the report stays private
until a fix is released.

## What we will never do
- Ask for your broker API key, API secret, password, PIN, TOTP seed or access token — in issues,
  DMs, email or anywhere else.
- Run a hosted copy of EAIR for you or ask you to log in to one.

If someone claiming to be from this project asks for any of the above, it is a scam.

## Running EAIR safely
- Keep `HOST=127.0.0.1` and put HTTPS in front (Caddy, nginx, or a Cloudflare Tunnel).
- Set a long, unique `TERMINAL_PASSWORD`.
- Restrict `backend/.env` to your user (`chmod 600 backend/.env`).
- Keep your server patched and back up `backend/trading.db` somewhere only you can read.

## Known, accepted dependency advisories
`kiteconnect` (Zerodha's official SDK, latest 5.2.2) pins `autobahn==19.11.2` exactly, so
autobahn cannot be upgraded on its own. Its advisories (PYSEC-2020-25, PYSEC-2026-4027) are
ignored by name in CI; every other advisory fails the build. EAIR uses autobahn only as the
client for Zerodha's market-data WebSocket. This will be revisited when Zerodha relaxes the pin.
