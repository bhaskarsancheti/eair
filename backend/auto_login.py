"""
auto_login.py — One-click automated Zerodha login via Playwright.

Drives the KiteConnect OAuth flow headlessly on the server:
  1. Open the KiteConnect login URL in a headless Chromium browser
  2. Fill ZERODHA_USER_ID + ZERODHA_PASSWORD
  3. Generate a live TOTP from ZERODHA_TOTP_KEY using pyotp
  4. Fill the TOTP → Zerodha redirects to /auth/callback?request_token=xxx
  5. Let the redirect reach the server's /auth/callback endpoint (NO interception)
     — the server exchanges the request_token for an access_token there.
  6. Return None — the caller polls settings.KITE_ACCESS_TOKEN for the new value.

Design rationale:
  Previous versions intercepted and aborted the /auth/callback redirect so that
  auto_login.py could call generate_session() itself. This caused a race where
  the server's /auth/callback ALSO processed the token, and one of the two calls
  would receive "Token is invalid" (tokens are single-use). By letting the server
  own token exchange entirely, the race is eliminated.

The caller (main.py auto_login_endpoint) is responsible for:
  - Polling settings.KITE_ACCESS_TOKEN until it changes (set by /auth/callback)
  - Restarting the ticker supervisor
  - Broadcasting AUTH_SUCCESS (already done by /auth/callback)

Dependencies:
  pip install playwright pyotp
  playwright install chromium

Configuration (backend/.env):
  ZERODHA_USER_ID   = your Zerodha client ID (e.g. AB1234)
  ZERODHA_PASSWORD  = your Zerodha login password
  ZERODHA_TOTP_KEY  = the BASE32 seed from your authenticator app setup
                      (NOT a live 6-digit code — the permanent secret shown
                       when you first set up TOTP in Zerodha settings)
  KITE_API_KEY      = your KiteConnect API key
  KITE_API_SECRET   = your KiteConnect API secret
"""
import asyncio
import logging

from config import settings

logger = logging.getLogger("auto_login")

# Per-step browser action timeout (milliseconds)
_TIMEOUT_MS = 30_000


async def auto_login() -> None:
    """
    Executes the full Zerodha KiteConnect automated login flow.

    Navigates the headless browser through credentials + TOTP and lets
    the resulting OAuth redirect reach the server's /auth/callback endpoint,
    which performs token exchange and persists the access_token.

    Returns:
        None — token is set by the server's /auth/callback handler.

    Raises:
        RuntimeError — descriptive message for any failure:
                       missing credentials, wrong password, TOTP mismatch,
                       timeout waiting for redirect, etc.
    """
    # ── Validate credentials are configured ───────────────────────────────────
    user_id  = settings.ZERODHA_USER_ID
    password = settings.ZERODHA_PASSWORD
    api_key  = settings.KITE_API_KEY
    # Always use crypto.get_totp_key() — returns the decrypted seed from
    # ZERODHA_TOTP_KEY_ENC, or the legacy plaintext ZERODHA_TOTP_KEY as fallback.
    # Never read settings.ZERODHA_TOTP_KEY directly (may be "" after migration).
    from crypto import get_totp_key as _get_totp
    totp_key = _get_totp(settings)

    missing = [
        name for name, val in {
            "ZERODHA_USER_ID":  user_id,
            "ZERODHA_PASSWORD": password,
            "ZERODHA_TOTP_KEY": totp_key,
            "KITE_API_KEY":     api_key,
            "KITE_API_SECRET":  settings.KITE_API_SECRET,
        }.items()
        if not val or val.startswith("YOUR_")
    ]
    if missing:
        raise RuntimeError(
            f"Cannot auto-login — missing or placeholder values in .env: {', '.join(missing)}. "
            f"Please fill in these fields in backend/.env and restart the server."
        )

    # ── Build the KiteConnect login URL ───────────────────────────────────────
    try:
        from kiteconnect import KiteConnect
    except ImportError as exc:
        raise RuntimeError("kiteconnect package not installed.") from exc

    kite = KiteConnect(api_key=api_key)
    login_url = kite.login_url()
    logger.info(f"[AutoLogin] Starting headless login for user '{user_id}'")

    # ── Generate TOTP ─────────────────────────────────────────────────────────
    try:
        import pyotp
    except ImportError as exc:
        raise RuntimeError(
            "pyotp package not installed. Run: pip install pyotp"
        ) from exc

    # ── Playwright browser automation ─────────────────────────────────────────
    try:
        from playwright.async_api import async_playwright, TimeoutError as PWTimeout
    except ImportError as exc:
        raise RuntimeError(
            "playwright package not installed. "
            "Run: pip install playwright && playwright install chromium"
        ) from exc

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        page = await browser.new_page()

        try:
            # ── Step 1: Load login page ────────────────────────────────────────
            logger.info("[AutoLogin] Navigating to KiteConnect login URL…")
            await page.goto(login_url, timeout=_TIMEOUT_MS)

            # ── Step 2: Fill User ID ───────────────────────────────────────────
            await page.wait_for_selector("#userid", timeout=_TIMEOUT_MS)
            await page.fill("#userid", user_id)
            logger.info("[AutoLogin] User ID filled")

            # ── Step 3: Fill Password ─────────────────────────────────────────
            await page.fill("#password", password)
            logger.info("[AutoLogin] Password filled")

            # ── Step 4: Submit credentials ────────────────────────────────────
            await page.click('button[type="submit"]')
            logger.info("[AutoLogin] Credentials submitted — waiting for 2FA page…")

            # ── Step 5: Wait for TOTP input to appear ─────────────────────────
            totp_selector = None
            for sel in ['input[type="number"]', "#pin", 'input[autocomplete="one-time-code"]']:
                try:
                    await page.wait_for_selector(sel, timeout=8_000)
                    totp_selector = sel
                    break
                except PWTimeout:
                    continue

            if not totp_selector:
                error_el = page.locator(".error-message, .error, [class*='error']")
                err_count = await error_el.count()
                if err_count > 0:
                    err_text = await error_el.first.inner_text()
                    raise RuntimeError(f"Login rejected by Zerodha: {err_text.strip()}")
                raise RuntimeError(
                    "TOTP input field not found after submitting credentials. "
                    "Check ZERODHA_USER_ID and ZERODHA_PASSWORD in .env."
                )

            # ── Step 6: Fill TOTP ─────────────────────────────────────────────
            # Regenerate just before fill to avoid a stale 30 s window
            totp_code = pyotp.TOTP(totp_key).now()
            await page.fill(totp_selector, totp_code)
            logger.info("[AutoLogin] TOTP filled — waiting for callback redirect…")

            # ── Step 7: Wait for the redirect to /auth/callback ───────────────
            # We do NOT intercept this request. Let it reach the server's
            # /auth/callback endpoint which performs generate_session() and
            # persists the access_token. We simply wait for the navigation
            # to complete so we know the server has finished processing it.
            try:
                await page.wait_for_url(
                    lambda url: "auth/callback" in url or "request_token=" in url,
                    timeout=_TIMEOUT_MS,
                )
                logger.info("[AutoLogin] Callback URL reached — waiting for server to process…")
                # Wait for the server's response to fully load (token exchange complete)
                await page.wait_for_load_state("networkidle", timeout=10_000)
                logger.info("[AutoLogin] Server callback processed successfully")
            except PWTimeout:
                raise RuntimeError(
                    "Timed out waiting for Zerodha to redirect to /auth/callback. "
                    "Check ZERODHA_TOTP_KEY in .env — must be the permanent BASE32 seed, "
                    "not a live 6-digit code. Also verify the Kite Connect app's redirect "
                    "URL contains 'auth/callback'."
                )

            # ── Step 8: Verify redirect succeeded ────────────────────────────
            current_url = page.url
            if "kite.zerodha.com" in current_url and "auth/callback" not in current_url:
                # Still on Zerodha — TOTP was rejected
                error_el = page.locator(".error-message, .error, [class*='error']")
                err_count = await error_el.count()
                if err_count > 0:
                    err_text = await error_el.first.inner_text()
                    raise RuntimeError(
                        f"TOTP rejected by Zerodha: {err_text.strip()}. "
                        "Check ZERODHA_TOTP_KEY in .env — must be the permanent "
                        "BASE32 seed, not a live 6-digit code."
                    )
                raise RuntimeError(
                    "Login did not redirect to /auth/callback. "
                    f"Current URL: {current_url}. "
                    "Verify ZERODHA_TOTP_KEY is the BASE32 seed (not a live code) "
                    "and the Kite Connect redirect URL is correct."
                )

        finally:
            await browser.close()

    # Token exchange was handled by the server's /auth/callback endpoint.
    # The caller (auto_login_endpoint) should poll settings.KITE_ACCESS_TOKEN.
    logger.info("[AutoLogin] Browser flow complete — server handled token exchange")
    return None
