"""
dhan_broker.py — Dhan broker adapter implementing BaseBroker.

Thin delegation wrapper around dhan_client.py, exactly mirroring the
pattern of kite_broker.py for Zerodha.  dhan_client.py remains the
single place that holds all Dhan-specific HTTP/SDK logic.

Product / exchange mapping is handled inside dhan_client.py so this
class stays intentionally minimal — each method is one line.

LTP strategy (implemented):
  get_ltp() uses a two-tier approach:
    1. Cache-first: checks app_state.dhan_ltp_by_sid (written by WebSocket
       ticks) for a fresh entry — sub-millisecond, no network I/O.
    2. REST fallback: calls dhan_client.get_ltp() which POSTs to
       /v2/marketfeed/ltp, parses the response, and returns the price.
       Raises RuntimeError if both tiers fail.
  get_ltps_batch() resolves every key from the tick cache first, then makes
  ONE batched /v2/marketfeed/ltp call for the remainder (the endpoint takes
  up to 1000 instruments and is capped at 1 request/second).
"""
import logging
import time
from typing import Optional

import app_state
import dhan_client
import dhan_instruments
from broker_interface import BaseBroker, FundInfo, Token

logger = logging.getLogger("dhan_broker")


class DhanBroker(BaseBroker):
    """
    BaseBroker adapter for Dhan (DhanHQ API v2).

    All async methods offload blocking SDK calls via asyncio.to_thread()
    inside dhan_client — this class adds zero blocking calls of its own.

    Exchange mapping (Zerodha → Dhan):
      NSE  → NSE_EQ    |  BSE  → BSE_EQ
      NFO  → NSE_FNO   |  BFO  → BSE_FNO
      CDS  → NSE_CURRENCY  |  MCX → MCX_COMM

    Product mapping (Zerodha → Dhan):
      CNC  → CNC       |  MIS  → INTRADAY  |  NRML → MARGIN
    """

    # ── Identity ──────────────────────────────────────────────────────────────

    @property
    def broker_name(self) -> str:
        return "Dhan"

    def is_connected(self) -> bool:
        """True when a valid Dhan access token is loaded in memory."""
        return dhan_client.is_connected()

    def get_funds(self) -> FundInfo:
        """
        Maps Dhan get_fund_limits() response to FundInfo.
        Dhan fields: availabelBalance (typo in Dhan API), withdrawableBalance,
                     utilizedAmount, blockedPayoutAmount
        """
        try:
            raw = dhan_client.get_fund_limits()
            # Dhan API field semantics:
            #   availabelBalance (Dhan's typo for availableBalance):
            #       Total balance available for new trades — cash + the trading
            #       power granted by pledged collateral.  This is what Dhan's
            #       own UI labels "Available Margin".  NOT pure liquid cash.
            #   withdrawableBalance:
            #       Strictly liquid cash that can be withdrawn or used for
            #       equity delivery.  This is what should be shown as "Cash".
            #   utilizedAmount:
            #       Margin already committed to open positions.
            #   collateralAmount:
            #       Haircut-adjusted value of pledged securities.  Already
            #       factored into availabelBalance — do NOT add it again.
            available_margin   = float(raw.get("availabelBalance", 0) or
                                       raw.get("availableBalance", 0) or 0)
            available_cash     = float(raw.get("withdrawableBalance", 0) or 0)
            used_margin        = float(raw.get("utilizedAmount", 0) or 0)
            collateral         = float(raw.get("collateralAmount", 0) or 0)
            total_net          = available_margin + used_margin
            return FundInfo(
                available_cash=available_cash,
                used_margin=used_margin,
                total_net=total_net,
                available_margin=available_margin,
                withdrawal_balance=available_cash,   # same field; kept for compat
                raw=raw,
            )
        except Exception as exc:
            logger.warning(f"get_funds failed: {exc}")
            return FundInfo(available_cash=0, used_margin=0, total_net=0)

    # ── Order placement ───────────────────────────────────────────────────────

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
        return await dhan_client.place_entry_order(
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
        return await dhan_client.place_exit_order(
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
        # `variety` is Zerodha-specific — Dhan ignores it
        return await dhan_client.cancel_order(order_id)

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
        return await dhan_client.modify_to_market(
            order_id=order_id,
            exchange=exchange,
            tradingsymbol=tradingsymbol,
            transaction_type=transaction_type,
            quantity=quantity,
            product=product,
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
        # `variety` is Zerodha-specific — Dhan ignores it
        return await dhan_client.modify_order(
            order_id,
            price=price,
            quantity=quantity,
            trigger_price=trigger_price,
            order_type=order_type,
            validity=validity,
        )

    # ── Market data ───────────────────────────────────────────────────────────

    def get_orders(self) -> list:
        """Returns normalised order list (Dhan statuses mapped to Kite-style)."""
        return dhan_client.get_orders()

    def get_positions(self) -> list:
        return dhan_client.get_positions()

    def get_holdings(self) -> list:
        return dhan_client.get_holdings()

    def get_ltp(self, exchange: str, tradingsymbol: str) -> float:
        """
        Returns the Last Traded Price for the symbol.

        Two-tier lookup:
          1. Cache-first — checks app_state.dhan_ltp_by_sid (populated by
             the Dhan WebSocket feed).  Returns immediately if the entry
             exists and is fresher than _DHAN_LTP_STALE_SECS (60 s).
          2. REST fallback — calls dhan_client.get_ltp() which POSTs to
             /v2/marketfeed/ltp.  Raises RuntimeError if this also fails.

        This makes get_ltps_batch() zero-cost for active watched symbols
        and resilient when the WebSocket is momentarily disconnected.
        """
        # ── Tier 1: WebSocket tick cache ────────────────────────────────────
        try:
            seg = dhan_instruments.exchange_to_segment(exchange)
            sid_str = dhan_instruments.get_security_id(seg, tradingsymbol)
            if sid_str:
                sid_int = int(sid_str)
                cached_ltp = app_state.dhan_ltp_by_sid.get(sid_int)
                cached_ts  = app_state.dhan_ltp_ts.get(sid_int, 0.0)
                if cached_ltp and (time.monotonic() - cached_ts) < app_state._DHAN_LTP_STALE_SECS:
                    return cached_ltp
        except Exception:
            pass  # instrument master miss or malformed — fall through to REST

        # ── Tier 2: REST via dhan_client ────────────────────────────────────
        return dhan_client.get_ltp(exchange, tradingsymbol)  # raises RuntimeError on failure

    def get_ltps_batch(self, exchange_symbol_keys: list) -> dict:
        """
        Batch LTP: WebSocket cache first, then ONE REST call for the misses.

        Returns {"EXCHANGE:SYMBOL": ltp} for successful lookups.

        2026-07-30 rewrite. The previous version's docstring claimed "Dhan has
        no batch LTP REST endpoint" and looped get_ltp() per symbol. That claim
        is false: /v2/marketfeed/ltp accepts up to 1000 instruments per request
        and is rate-limited to 1 request per second. So the old code turned an
        N-symbol poll into N requests in a burst against a 1/sec quota — a
        guaranteed 429 for any N > 3, every 3 seconds, all session. Network
        cost is now 1 call per poll regardless of N.
        """
        result: dict = {}
        misses: list = []

        for key in exchange_symbol_keys or []:
            try:
                exch, sym = key.split(":", 1)
            except Exception:
                continue
            # ── Tier 1: WebSocket tick cache (free) ─────────────────────────
            sid = None
            try:
                seg = dhan_instruments.exchange_to_segment(exch)
                sid_str = dhan_instruments.get_security_id(seg, sym)
                if sid_str:
                    sid = sid_str
                    sid_int    = int(sid_str)
                    cached_ltp = app_state.dhan_ltp_by_sid.get(sid_int)
                    cached_ts  = app_state.dhan_ltp_ts.get(sid_int, 0.0)
                    if cached_ltp and (time.monotonic() - cached_ts) < app_state._DHAN_LTP_STALE_SECS:
                        result[key] = cached_ltp
                        continue
            except Exception:
                pass
            misses.append((exch, sym, sid))

        # ── Tier 2: ONE batch REST call for everything still missing ────────
        if misses:
            try:
                result.update(dhan_client.get_ltps(misses))
            except Exception as exc:
                logger.debug(f"Dhan get_ltps_batch: batch fetch failed — {exc}")

        return {k: v for k, v in result.items() if v and v > 0}

    def get_ohlc(self, exchange, tradingsymbol, interval, from_dt, to_dt) -> list:
        return dhan_client.get_historical(exchange, tradingsymbol, interval, from_dt, to_dt)

    def get_instrument_token(self, exchange: str, tradingsymbol: str) -> Optional[Token]:
        """
        Dhan uses a numeric security_id rather than a Kite instrument_token.
        Resolve it from the loaded Dhan instrument master and return it wrapped
        as Token(value=security_id, broker="dhan") (2026-08-21 broker-isolation
        fix — see broker_interface.Token). execute_trade() unwraps `.value` at
        its DB-write choke point (db_trades.create_trade) and stores the bare
        security_id as Trade.instrument_token; the Dhan tick feed keys ticks by
        that same security_id, so SL/target monitoring lines up.
        Returns None if the symbol is not in the Dhan master (caller raises a
        clear "not found" error).
        """
        sid = dhan_client.get_security_id_as_token(exchange, tradingsymbol)
        if sid is None:
            logger.warning(
                f"Dhan: no security_id for {exchange}:{tradingsymbol} — symbol not "
                "in Dhan instrument master (refresh via Settings if unexpected)."
            )
            return None
        return Token(value=sid, broker="dhan")

    def get_profile(self) -> dict:
        return dhan_client.get_profile()
