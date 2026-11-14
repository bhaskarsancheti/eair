"""
kite_broker.py — Zerodha / KiteConnect broker adapter.

Implements BaseBroker by delegating 100 % to kite_client.py.

kite_client.py is NOT modified — this is a pure delegation layer.

Auth helpers (set_access_token, exchange_token, get_login_url, …) remain
directly on kite_client and are called by main.py's auth routes.  They are
Zerodha-specific and do not belong on the broker interface.

Rate limiting: every order-execution method is called by callers that
already hold app_state.rate_limiter.  This adapter does not acquire
the limiter itself — it just delegates to kite_client which is async.

Product / exchange mapping (Zerodha uses its own names, matching our internal
conventions 1-to-1, so no translation is needed here):
    Internal  →  Zerodha
    "CNC"         CNC
    "MIS"         MIS
    "NRML"        NRML
    "MTF"         MTF
    "NSE"         NSE
    "BSE"         BSE
    "NFO"         NFO
    "MCX"         MCX

Dhan adapter (kite_broker.py counterpart) will translate:
    "MIS"   → "INTRADAY"
    "NRML"  → "MARGIN"
    "NSE"   → "NSE_EQ"
    "NFO"   → "NSE_FO"
    … etc.
"""
import logging
from typing import Optional

import kite_client
from broker_interface import BaseBroker, FundInfo, Token

logger = logging.getLogger("kite_broker")


class KiteBroker(BaseBroker):
    """
    Zerodha KiteConnect adapter.

    All methods delegate to the existing kite_client module so that no
    business logic is duplicated.  Changing kite_client behaviour
    automatically propagates through this adapter.
    """

    # ── Identity ──────────────────────────────────────────────────────────────

    @property
    def broker_name(self) -> str:
        return "Zerodha"

    # ── Async order execution ─────────────────────────────────────────────────

    async def place_entry_order(
        self,
        tradingsymbol: str,
        exchange: str,
        transaction_type: str,
        quantity: int,
        product: str,
        order_type: str = "MARKET_PROTECTION",
        price: float = None,
        ltp: float = None,
    ) -> str:
        return await kite_client.place_entry_order(
            tradingsymbol=tradingsymbol,
            exchange=exchange,
            transaction_type=transaction_type,
            quantity=quantity,
            product=product,
            order_type=order_type,
            price=price,
            ltp=ltp,
        )

    async def place_exit_order(
        self,
        tradingsymbol: str,
        exchange: str,
        transaction_type: str,
        quantity: int,
        product: str,
        order_type: str = "MARKET_PROTECTION",
        price: float = None,
        ltp: float = None,
        tick_size: float = None,
    ) -> str:
        return await kite_client.place_exit_order(
            tradingsymbol=tradingsymbol,
            exchange=exchange,
            transaction_type=transaction_type,
            quantity=quantity,
            product=product,
            order_type=order_type,
            price=price,
            ltp=ltp,
            tick_size=tick_size,
        )

    async def cancel_order(self, order_id: str, variety: str = "regular") -> bool:
        return await kite_client.cancel_order(order_id, variety=variety)

    async def modify_to_market(
        self,
        order_id: str,
        exchange: str,
        tradingsymbol: str,
        transaction_type: str,
        quantity: int,
        product: str,
        ltp: float = None,
    ) -> str:
        return await kite_client.modify_to_market(
            order_id,
            exchange,
            tradingsymbol,
            transaction_type,
            quantity,
            product,
            ltp=ltp,
        )

    async def modify_order(
        self,
        order_id: str,
        *,
        price: Optional[float] = None,
        quantity: Optional[int] = None,
        trigger_price: Optional[float] = None,
        order_type: Optional[str] = None,
        validity: Optional[str] = None,
        variety: str = "regular",
    ) -> str:
        return await kite_client.modify_order(
            order_id,
            price=price,
            quantity=quantity,
            trigger_price=trigger_price,
            order_type=order_type,
            validity=validity,
            variety=variety,
        )

    # ── Sync read-only helpers ─────────────────────────────────────────────────

    def get_orders(self) -> list:
        """
        Returns Kite order book and normalises to the BaseBroker schema.

        Kite field → BaseBroker field
          order_id         → order_id         (same)
          status           → status           (same: COMPLETE/OPEN/REJECTED…)
          average_price    → average_price    (same)
          filled_quantity  → filled_quantity  (same)
          tradingsymbol    → tradingsymbol    (same)
          transaction_type → transaction_type (same)
          status_message   → status_message   (same)

        Kite's field names already match the contract, so raw rows pass through.
        The Dhan adapter will need to remap field names.
        """
        return kite_client.get_orders()

    def get_positions(self) -> list:
        return kite_client.get_positions()

    def get_holdings(self) -> list:
        return kite_client.get_holdings()

    def get_ltp(self, exchange: str, tradingsymbol: str) -> float:
        return kite_client.get_ltp(exchange, tradingsymbol)

    def get_ltps_batch(self, exchange_symbol_keys: list) -> dict:
        """Single batch REST call via kite_client.get_ltps_by_symbol()."""
        try:
            return kite_client.get_ltps_by_symbol(exchange_symbol_keys)
        except Exception as exc:
            logger.warning(f"get_ltps_batch failed: {exc}")
            return {}

    def get_instrument_token(self, exchange: str, tradingsymbol: str) -> Optional[Token]:
        # kite_client.get_instrument_token() already returns a broker-tagged
        # Token(broker="zerodha") as of 2026-08-21 — pure delegation, nothing
        # to wrap here.
        return kite_client.get_instrument_token(exchange, tradingsymbol)

    def get_ohlc(self, exchange, tradingsymbol, interval, from_dt, to_dt) -> list:
        # Same-broker internal call: get_historical() is a raw Kite SDK call
        # that needs a bare int, not a Token, so this uses kite_client's
        # unwrapped raw lookup directly rather than unwrapping .value off the
        # Token that get_instrument_token() above would now return.
        token = kite_client.get_instrument_token_raw(exchange, tradingsymbol)
        if not token:
            return []
        return kite_client.get_historical(token, interval, from_dt, to_dt)

    def get_profile(self) -> dict:
        return kite_client.get_profile()

    def get_funds(self) -> FundInfo:
        """
        Maps Kite margins() equity segment to FundInfo.
        Kite returns: { "equity": { "net": float, "available": {...}, "utilised": {...} } }
        """
        try:
            raw = kite_client.get_margins()
            eq  = raw.get("equity", {})
            avail        = eq.get("available", {})
            utilised     = eq.get("utilised",  {})
            # live_balance = cash + collateral = total available margin.
            # "cash" is the cash-only subset — much smaller and wrong for display.
            # Mirror /api/margins which already reads this correctly.
            available_cash = float(avail.get("live_balance") or avail.get("cash") or eq.get("net") or 0)
            used_margin    = float(utilised.get("debits", 0) or 0)
            total_net      = float(eq.get("net", 0) or 0)
            # Available margin = headroom for new trades.  For Kite this is
            # equity.net (already nets out utilised debits).  available_cash is
            # the spendable cash bucket — usually equal to net for cash-only
            # accounts, smaller for margin/collateral users.
            available_margin = total_net
            return FundInfo(
                available_cash=available_cash,
                used_margin=used_margin,
                total_net=total_net,
                available_margin=available_margin,
                withdrawal_balance=None,
                raw=raw,
            )
        except Exception as exc:
            logger.warning(f"get_funds failed: {exc}")
            return FundInfo(available_cash=0, used_margin=0, total_net=0)

    def is_connected(self) -> bool:
        """
        True only when credentials are configured AND the KiteTicker WebSocket
        is actively connected in the current server session.

        Checking ticker_connected prevents the header badge from showing green
        on server restart when a stale access token exists in .env but no
        live session has been established yet.
        """
        from config import settings
        import app_state
        return bool(
            settings.KITE_API_KEY
            and settings.KITE_ACCESS_TOKEN
            and app_state.ticker_connected
        )
