"""
config.py — Application settings loaded from .env
"""
import os
from pydantic_settings import BaseSettings, SettingsConfigDict

# Persistent data directory lives OUTSIDE the project folder so that
# updating project files (index.html, main.py, etc.) never touches the DB.
_DEFAULT_DB = os.path.join(os.path.expanduser("~"), ".kite-terminal", "trading.db")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    KITE_API_KEY:    str = ""
    KITE_API_SECRET: str = ""
    KITE_ACCESS_TOKEN: str = ""

    HOST: str = "127.0.0.1"
    PORT: int = 8000

    # Defaults to ~/.kite-terminal/trading.db. Override with DATABASE_PATH in .env.
    DATABASE_PATH: str = _DEFAULT_DB

    # Telegram alerts (optional). Token from @BotFather, chat_id from @userinfobot.
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_CHAT_ID:   str = ""

    # Terminal UI login (created on first start if blank). Set in Settings ›
    # Security or .env. Both are plaintext; if USERNAME is empty only the
    # password is checked (compat with password-only installs).
    TERMINAL_USERNAME: str = ""
    TERMINAL_PASSWORD: str = ""
    # With no password set, EAIR creates one on first start. True skips that and
    # leaves the app open to anyone who can reach it. Demo mode only.
    ALLOW_NO_PASSWORD: bool = False

    # Zerodha one-click auto-login credentials (/api/auth/auto-login).
    # ZERODHA_TOTP_KEY is the BASE32 authenticator seed, NOT a 6-digit code.
    ZERODHA_USER_ID:   str = ""
    ZERODHA_PASSWORD:  str = ""
    ZERODHA_TOTP_KEY:  str = ""   # legacy plaintext — auto-migrated to _ENC on startup
    # AES-256-GCM encrypted TOTP seed; read via crypto.get_totp_key(settings), never directly.
    ZERODHA_TOTP_KEY_ENC: str = ""
    # Set true to use Playwright browser fallback instead of direct API login
    USE_PLAYWRIGHT_LOGIN: bool = False

    # When True and the Kite token is missing/expired, run the headless
    # Playwright login (auto_login.py) at startup and daily. Needs
    # ZERODHA_USER_ID/PASSWORD, the TOTP seed, KITE_API_KEY/SECRET and
    # Playwright + Chromium on the host. Non-fatal on failure.
    ZERODHA_AUTO_LOGIN: bool = False

    # Daily Zerodha re-login time (IST, HH:MM 24h), used by
    # loops/zerodha_relogin.py when ZERODHA_AUTO_LOGIN is on. Kite tokens
    # expire daily; 08:45 is before the 09:15 open.
    ZERODHA_RELOGIN_TIME: str = "08:45"

    # ── Dhan (multi-broker) ───────────────────────────────────────────────────
    # OAuth flow:
    #   DHAN_CLIENT_ID  : Dhan trading account / client ID
    #   DHAN_APP_ID     : API key    (Dhan portal → create app)
    #   DHAN_APP_SECRET : API secret (Dhan portal → create app)
    # "Login with Dhan" → Dhan redirects to /api/auth/dhan/callback?tokenId=...
    # and the terminal exchanges it for DHAN_ACCESS_TOKEN. Register this
    # redirect URL in the Dhan portal: http://<HOST>:<PORT>/api/auth/dhan/callback
    DHAN_CLIENT_ID:    str = ""
    DHAN_APP_ID:       str = ""
    DHAN_APP_SECRET:   str = ""
    DHAN_ACCESS_TOKEN: str = ""

    # ── Dhan unattended auto-login ────────────────────────────────────────────
    # Dhan has a direct PIN+TOTP token endpoint (generateAccessToken), so no
    # browser is needed. When DHAN_AUTO_LOGIN is True and the token is
    # missing/expired, a fresh one is minted from:
    #   DHAN_PIN         : Dhan trading PIN
    #   DHAN_TOTP_SECRET : BASE32 TOTP seed (Dhan Web → DhanHQ Trading APIs →
    #                      Setup TOTP), NOT a live 6-digit code
    # Both are stored encrypted as *_ENC and decrypted by model_post_init; read
    # the plaintext fields, never the _ENC ones.
    DHAN_PIN:          str = ""   # legacy plaintext — auto-migrated to _ENC on startup
    DHAN_TOTP_SECRET:  str = ""   # legacy plaintext — auto-migrated to _ENC on startup
    DHAN_AUTO_LOGIN:   bool = False

    # Daily Dhan token refresh time (IST, HH:MM 24h), used by
    # loops/dhan_relogin.py when DHAN_AUTO_LOGIN is on. Without it a
    # long-running server keeps a token that silently expires. A Dhan token
    # lives 24 h from mint, so minting at 07:45 (pre-market) anchors expiry
    # outside trading hours.
    DHAN_RELOGIN_TIME: str = "07:45"

    # ── Firstock (login only) ─────────────────────────────────────────────────
    # Automated login via firstock_session.py / firstock_auth.py; no orders or
    # LTP are routed to Firstock. Secrets are encrypted at rest (*_ENC). Only
    # the password's SHA-256 is stored — that is all /V1/login needs.
    #   FIRSTOCK_USER_ID / FIRSTOCK_VENDOR_CODE / FIRSTOCK_API_KEY: firstock.in/api
    #   FIRSTOCK_TOTP_SECRET: base32 seed shown when enabling TOTP
    # Firstock requires IP whitelisting (SEBI, from 2026-04-01): add the
    # server's IP on firstock.in/api or every login is refused.
    # Off by default: the login loop, API routes, header chip and Settings
    # section are hidden unless FIRSTOCK_ENABLED=True.
    FIRSTOCK_ENABLED:         bool = False
    FIRSTOCK_USER_ID:         str = ""
    FIRSTOCK_VENDOR_CODE:     str = ""
    FIRSTOCK_API_KEY:         str = ""
    FIRSTOCK_PASSWORD_SHA256: str = ""
    FIRSTOCK_TOTP_SECRET:     str = ""
    FIRSTOCK_SESSION_TOKEN:   str = ""
    FIRSTOCK_AUTO_LOGIN:      bool = False
    FIRSTOCK_RELOGIN_TIME:    str = "08:45"   # weekday pre-market freshness check, IST

    # Active broker: "zerodha" or "dhan". Persisted; switch at runtime via POST /api/broker/switch.
    ACTIVE_BROKER: str = "zerodha"

    # Market-protection band, in percent. "Market" orders are sent as LIMIT at
    # LTP ± this % so they fill immediately (plain MARKET is blocked for API
    # orders). Zerodha typically accepts 0.5–2%. Editable in Settings.
    MARKET_PROTECTION_PCT: float = 1.0

    # ── Security ──────────────────────────────────────────────────────────────
    # JWT signing secret for session tokens. Auto-generated into .env if blank;
    # changing it logs everyone out.
    TERMINAL_JWT_SECRET: str = ""

    # Token required in the X-Metrics-Token header for GET /metrics. Blank =
    # endpoint returns 403. Generate with:
    #   python3 -c "import secrets; print(secrets.token_hex(32))"
    METRICS_TOKEN: str = ""

    # Extra CORS origin (e.g. https://your-host.example.com behind nginx).
    # Localhost origins are always allowed.
    ALLOWED_ORIGIN: str = ""

    # Failed logins per IP before a 10-minute lockout. 0 disables (not recommended).
    LOGIN_MAX_ATTEMPTS: int = 5

    # ── Risk management ───────────────────────────────────────────────────────
    # Daily loss circuit breaker, in ₹ (negative, e.g. -5000). When today's
    # realized P&L is at or below it, all new entries are blocked. SL, target
    # and manual exits are NEVER blocked. 0.0 = disabled. Runtime:
    # POST /api/risk/circuit-breaker/set or Settings.
    DAILY_LOSS_LIMIT: float = 0.0

    # NOT ENFORCED. Order entry deliberately has no concurrent-trade cap (see
    # routers/trades.py::execute_trade). Kept so existing .env files parse; a
    # real cap would need wiring into execute_trade() before the broker call.
    MAX_CONCURRENT_TRADES: int = 0

    # ── Execution alerts ──────────────────────────────────────────────────────
    # Slippage alert threshold, in percent of the expected (SL/target) price.
    # Above it, a SLIPPAGE_ALERT event is logged and broadcast. 0.0 = disabled.
    SLIPPAGE_ALERT_PCT: float = 0.0

    # When True, new MARKET/LIMIT entries outside 09:15–15:30 IST Mon–Fri are
    # rejected (override per order with "force": true). Pending triggers and
    # all exits are never affected. Default off.
    MARKET_HOURS_GUARD: bool = False

    # Ignored (kept for .env compatibility). Partial-fill recovery — an ENTRY
    # reported CANCELLED/REJECTED with filled_quantity > 0 becomes MONITORING
    # with quantity = filled_quantity — is unconditional in loops/order_sync.py,
    # because gating it left real filled shares with no SL/target coverage.
    PARTIAL_FILL_REFIRE_ENABLED: bool = True

    # ── Order-size safety cap ─────────────────────────────────────────────────
    # Per-order fat-finger guard (not a strategy limit), so a mistyped
    # quantity or malformed webhook can't place a far-too-large order.
    # 0 = disabled.
    # MAX_ORDER_QUANTITY: hard cap on quantity for any single new entry.
    MAX_ORDER_QUANTITY: int = 0
    # MAX_ORDER_VALUE: hard cap in ₹ on quantity × reference price (given
    # price, else live LTP). With no resolvable price the value check is
    # skipped rather than blocking a legitimate order.
    MAX_ORDER_VALUE: float = 0.0
    # Master switch for features that place orders without a click at that
    # moment: price-triggered entries, iceberg, time-in-force, end-of-day SL and
    # the TradingView webhook. OFF by default; turn on in Settings → Risk limits.
    # Stop-loss / target protection on open trades is NOT affected by this switch.
    AUTOMATION_ENABLED: bool = False
    # NSE/BSE cash equities only: new orders on NFO/BFO/MCX/CDS or with product
    # NRML are refused (risk_checks.check_equity_only).
    EQUITY_ONLY: bool = True

    # ── Exit supervisor ───────────────────────────────────────────────────────
    # An exit is not done until it FILLS. A REJECTED/CANCELLED exit with shares
    # still open re-arms the trade (MONITORING / PARTIAL_EXIT) for the engine
    # to re-decide. After EXIT_REARM_MAX re-arms per trade per IST day it goes
    # to ORDER_ERROR with an alert (a healer must be able to stop).
    EXIT_REARM_MAX: int = 3
    # A protected-market exit still OPEN after EXIT_CHASE_AFTER_S seconds is
    # modified in place to fresh LTP ∓ (n × EXIT_CHASE_BAND_STEP_PCT)%, up to
    # EXIT_CHASE_MAX times; then it is left working and an alert fires.
    EXIT_CHASE_AFTER_S: float = 10.0
    EXIT_CHASE_MAX: int = 3
    EXIT_CHASE_BAND_STEP_PCT: float = 1.0

    # ── Webhook receiver ──────────────────────────────────────────────────────
    # Required in the X-Webhook-Token header of POST /api/webhook/signal.
    # Blank disables the endpoint.
    WEBHOOK_SECRET: str = ""
    # TradingView alerts cannot send custom headers. When True, a "secret"
    # field in the JSON body is accepted instead (same constant-time compare).
    WEBHOOK_ALLOW_BODY_SECRET: bool = False

    # Per-IP sliding-window rate limit: max requests per window (seconds).
    # Guards against a runaway signal source. 0 disables.
    WEBHOOK_RATE_LIMIT: int = 30
    WEBHOOK_RATE_WINDOW_SECS: int = 60

    # Idempotency window, seconds. An identical body within it is treated as
    # a sender retry (TradingView retries timeouts/5xx with the same body) and
    # gets the first call's response, not a second trade. 0 disables.
    WEBHOOK_IDEMPOTENCY_TTL_SECS: int = 30

    # ── Encrypted-at-rest companions (AES-256-GCM via crypto.py) ──────────────
    # Secrets live on disk only as *_ENC; model_post_init() decrypts each into
    # its plaintext sibling. Never read the *_ENC fields directly.
    KITE_API_SECRET_ENC:    str = ""
    KITE_ACCESS_TOKEN_ENC:  str = ""
    DHAN_APP_SECRET_ENC:    str = ""
    DHAN_ACCESS_TOKEN_ENC:  str = ""
    DHAN_PIN_ENC:           str = ""
    DHAN_TOTP_SECRET_ENC:   str = ""
    ZERODHA_PASSWORD_ENC:   str = ""
    TELEGRAM_BOT_TOKEN_ENC: str = ""
    FIRSTOCK_API_KEY_ENC:         str = ""
    FIRSTOCK_PASSWORD_SHA256_ENC: str = ""
    FIRSTOCK_TOTP_SECRET_ENC:     str = ""
    FIRSTOCK_SESSION_TOKEN_ENC:   str = ""

    def model_post_init(self, __context) -> None:
        """Transparently decrypt any *_ENC secret into its plaintext sibling.

        Runs once when Settings() is constructed.  A decryption failure (e.g.
        a missing/changed .secret_key) is logged and the plaintext field is
        left as-is rather than crashing startup.
        """
        try:
            from crypto import decrypt as _decrypt, SECRET_ENV_KEYS as _SK
        except Exception:
            return
        for _key in _SK:
            _enc = getattr(self, f"{_key}_ENC", "") or ""
            if not _enc:
                continue
            try:
                object.__setattr__(self, _key, _decrypt(_enc))
            except Exception as _exc:
                import logging as _l
                _l.getLogger("config").error(
                    f"Could not decrypt {_key}_ENC ({_exc}); "
                    "check ~/.kite-terminal/.secret_key. Using plaintext fallback if present."
                )


settings = Settings()
