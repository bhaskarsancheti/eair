"""
broker_interface.py — Abstract base class for all broker adapters.

Every broker integration (Zerodha, Dhan, …) must subclass BaseBroker and
implement every abstract method.  The rest of the terminal — synthetic_engine,
iceberg_executor, tif_runner, command_worker — imports ONLY this interface
and calls through app_state.broker.  No broker-specific module is ever
imported outside its own adapter file.

Design rules
────────────
1. Order-execution methods are async — they do network I/O and must not
   block the asyncio event loop.  All callers must `await` them.

2. Read-only helpers are sync — they are not on the critical order path
   and are not guarded by the rate limiter.

3. No KiteConnect types, constants, or field names appear here.
   All parameter values use plain Python strings / ints / floats so
   every adapter can translate them into its own broker's vocabulary.

4. `variety` in cancel_order is a Zerodha concept (regular / amo / co …).
   Non-Zerodha adapters must accept the kwarg and silently ignore it
   so callers don't need to branch on broker type.

5. get_orders() must normalise the raw broker response into the common
   dict schema documented on that method.  iceberg_executor and
   reconciliation code depend on this contract.

Parameter conventions (broker-neutral)
───────────────────────────────────────
  transaction_type : "BUY" | "SELL"
  product          : "CNC" | "MIS" | "NRML" | "MTF"
                     Each adapter maps these to its own product codes.
                     Dhan: CNC→CNC, MIS→INTRADAY, NRML→MARGIN
  order_type       : "MARKET" | "MARKET_PROTECTION" | "LIMIT"
  exchange         : "NSE" | "BSE" | "NFO" | "MCX" | "BFO"
                     Adapters map to broker-specific segment codes.
                     Dhan: NSE→NSE_EQ, NFO→NSE_FO, BSE→BSE_EQ, etc.
"""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Literal, Optional, Union

logger = logging.getLogger("broker_interface")


# ── Broker-tagged instrument token (2026-08-21 broker-isolation fix) ──────────
#
# Zerodha and Dhan broker data must never cross-reference each other (see the
# module docstring above). Prior to this, get_instrument_token() returned a
# bare int/str, and every downstream consumer — the shared price cache
# (app_state.latest_ticks), DB columns, order-execution readers — had to
# remember on its own which broker that number belonged to. Nothing enforced
# it. A Dhan security_id that happened to numerically collide with a live
# Kite instrument_token would silently overwrite that instrument's cached
# price (or vice versa), corrupting the price used to size a real exit order.
#
# Token makes the broker an inseparable part of the value: every adapter's
# get_instrument_token() now returns a Token (or None), every price-cache
# read goes through a function that branches on Token.broker before touching
# any cache, and every DB write unwraps `.value` at a single, deliberate
# choke point instead of leaking a raw int into `Trade.instrument_token`
# semantics implicitly. A mismatch either fails a type/attribute check loudly
# or — in the consolidated price lookup — raises BrokerIsolationError instead
# of silently returning the wrong instrument's price.
@dataclass(frozen=True)
class Token:
    """A broker-tagged instrument identifier.

    `value` is the raw ID in that broker's own numbering — a Kite
    instrument_token (int) for "zerodha", a Dhan security_id (int, though
    Dhan's API sometimes hands these back as strings — kept as Union[int, str]
    so callers are never forced through a lossy int() cast) for "dhan".
    Two Tokens with the same `value` but a different `broker` are NOT
    interchangeable and must never be used to look up the same cache.
    """
    value: Union[int, str]
    broker: Literal["zerodha", "dhan"]

    def __str__(self) -> str:
        return f"{self.broker}:{self.value}"


class BrokerIsolationError(Exception):
    """Raised when a broker-tagged Token is used against the wrong broker's
    data — e.g. a Dhan Token handed to a Zerodha-only price lookup, or a
    lookup called with something that isn't a Token at all. This is a hard
    failure by design: the whole point of Token is that a broker mismatch
    must be impossible to silently paper over with the wrong instrument's
    price."""
    pass


def token_for(value, broker: str) -> Token:
    """Construct a Token from a raw value and a broker name string.

    Small convenience for the many call sites that hold a bare
    `trade.instrument_token` (int) and a `trade.broker` string (as stored,
    case may vary — e.g. "Zerodha", "dhan") and need to build the Token the
    consolidated price lookup requires. Normalises `broker` to lowercase and
    validates it is one of the two known brokers, raising BrokerIsolationError
    (rather than silently constructing a Token nothing will recognise) if not.
    """
    normalised = (broker or "").strip().lower()
    if normalised not in ("zerodha", "dhan"):
        raise BrokerIsolationError(
            f"token_for: unknown broker {broker!r} — expected 'zerodha' or 'dhan'"
        )
    return Token(value=value, broker=normalised)


@dataclass
class FundInfo:
    """
    Normalised funds/margin summary returned by every broker adapter.

    Fields common to all brokers:
      available_cash   : spendable cash (Zerodha: equity.available.live_balance; Dhan: availabelBalance)
      used_margin      : total margin utilised (Zerodha: equity.utilised.debits; Dhan: utilizedAmount)
      available_margin : margin headroom for new trades  (Zerodha: equity.net;
                         Dhan: availabelBalance + collateralAmount)
      total_net        : available + used (approximate portfolio margin)
      withdrawal_balance: cash available to withdraw (Dhan only; None for Zerodha)
      raw              : broker's original response dict for debugging / additional fields
    """
    available_cash:      float
    used_margin:         float
    total_net:           float
    available_margin:    float = 0.0
    withdrawal_balance:  Optional[float] = None
    raw:                 dict = field(default_factory=dict)


class BaseBroker(ABC):
    """
    Minimal contract every broker adapter must satisfy.

    Instantiate the concrete subclass once (e.g. KiteBroker()) and assign it
    to app_state.broker during lifespan startup.  All order paths then call:

        await app_state.broker.place_entry_order(...)
        await app_state.broker.cancel_order(...)
        etc.
    """

    # ── Identity ──────────────────────────────────────────────────────────────

    @property
    @abstractmethod
    def broker_name(self) -> str:
        """Human-readable name used in logs and UI.  e.g. 'Zerodha', 'Dhan'."""
        ...

    # ── Async order execution  (critical path — must be awaited) ─────────────

    @abstractmethod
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
        """
        Place a new entry order.

        When order_type is "MARKET_PROTECTION" and ltp is provided, the adapter
        should convert to a limit order with a protection band (Zerodha requires
        this; Dhan supports plain MARKET so no conversion needed there).

        Returns the broker's order-ID string.  Raises on hard failure.
        """
        ...

    @abstractmethod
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
        """
        Place a closing / exit order (SL hit, target hit, or manual exit).
        Same semantics as place_entry_order.

        tick_size [2026-10-06]: the instrument's exchange tick. When given, the
        market-protection LIMIT price is rounded away from the market onto a
        valid tick. Optional; omitted means legacy 1-decimal rounding.

        Returns the broker's order-ID string.  Raises on hard failure.
        """
        ...

    @abstractmethod
    async def cancel_order(self, order_id: str, variety: str = "regular") -> bool:
        """
        Cancel a pending broker order.

        `variety` is Zerodha-specific (regular / amo / co / iceberg / auction).
        Non-Zerodha adapters must accept and silently ignore it.

        Returns True on success, False on soft failure (already filled / not
        found).  Raises on hard / unexpected errors.
        """
        ...

    @abstractmethod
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
        """
        TIF fallback: cancel the pending limit order then re-send as a
        market / market-protection order.

        Returns the new broker order-ID string.  Raises on hard failure.
        """
        ...

    @abstractmethod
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
        """
        Modify a working (unfilled or partially filled) broker order in place.

        Every parameter is optional: `None` means "leave this field as the
        broker currently has it".  Adapters whose API requires a full payload
        (Dhan) must read the current order back from the order book and fill
        the gaps themselves — callers must never be forced to restate fields
        they are not changing.

        `variety` is Zerodha-specific (regular / amo / co / iceberg / auction).
        Non-Zerodha adapters must accept and silently ignore it.

        IMPORTANT — partially filled orders: brokers reject a modify that takes
        `quantity` below the already-filled quantity.  `quantity` here is the
        order's TOTAL size (filled + working), not the residual.  Callers that
        want to shrink the working portion must pass
        `filled_quantity + desired_residual`.

        Returns the broker order-ID string (some brokers issue a new ID on
        modify; callers must use the returned value).  Raises on hard failure.
        """
        ...

    # ── Sync read-only helpers (not on critical path) ─────────────────────────

    @abstractmethod
    def get_orders(self) -> list:
        """
        Return today's order book as a list of normalised dicts.

        Each dict MUST include at minimum:

            order_id         : str   — broker order ID
            status           : str   — "COMPLETE" | "OPEN" | "PENDING" |
                                       "REJECTED" | "CANCELLED" | "TRIGGER PENDING"
            average_price    : float — fill price (0.0 if not yet filled)
            filled_quantity  : int   — shares filled so far
            tradingsymbol    : str
            transaction_type : str   — "BUY" | "SELL"
            status_message   : str   — rejection reason, empty string if none

        iceberg_executor and reconciliation code rely on this contract.
        Adapters must map their raw broker response to this schema.
        """
        ...

    @abstractmethod
    def get_positions(self) -> list:
        """Return net positions (intraday + overnight) as a list of dicts."""
        ...

    @abstractmethod
    def get_holdings(self) -> list:
        """Return long-term CNC / NRML holdings as a list of dicts."""
        ...

    @abstractmethod
    def get_ltp(self, exchange: str, tradingsymbol: str) -> float:
        """
        Return the last traded price for a single instrument via REST.
        Used in the MARKET/MARKET_PROTECTION entry path and SL recovery loop.
        Not a WebSocket call — a one-off blocking HTTP fetch.
        """
        ...

    @abstractmethod
    def get_ltps_batch(self, exchange_symbol_keys: list) -> dict:
        """
        Fetch last traded prices for multiple instruments in one call.

        keys format : ["NSE:RELIANCE", "NFO:NIFTY25MAY25000CE", ...]
        Returns     : { "NSE:RELIANCE": 1450.5, ... }

        Used by loops/ltp_poll.py as the REST fallback when the WebSocket
        ticker is disconnected.  Must never raise — return {} on any error
        so the poll loop degrades gracefully.

        Zerodha: wraps kite_client.get_ltps_by_symbol() (single batch call).
        Dhan   : ONE POST /v2/marketfeed/ltp for all keys (up to 1000
                 instruments per request, capped at 1 request/second).
        """
        ...

    @abstractmethod
    def get_instrument_token(self, exchange: str, tradingsymbol: str) -> Optional[Token]:
        """
        Return the broker-tagged WebSocket subscription token for this
        instrument, or None if it is not found.

        Zerodha: Token(value=<kiteconnect instrument_token: int>, broker="zerodha").
        Dhan   : Token(value=<Dhan securityId>, broker="dhan") — the
                 ticker_supervisor for Dhan uses `.value` as the feed
                 subscription key.

        Callers that need the raw broker-native ID (e.g. to store in a plain
        Integer DB column) must unwrap `.value` explicitly — see db_trades.py
        create_trade() / db_iceberg.py create_iceberg() for the sanctioned
        choke points that do this. Do not let a Token flow unwrapped into a
        DB column or a raw broker SDK call.
        """
        ...

    @abstractmethod
    def get_profile(self) -> dict:
        """Return the authenticated user's profile dict."""
        ...

    @abstractmethod
    def get_funds(self) -> FundInfo:
        """
        Return normalised fund / margin summary.

        Zerodha: calls kite.margins() — equity segment fields.
        Dhan   : calls dhan.get_fund_limits() — maps available/used fields.

        Never raises — returns a zeroed FundInfo on any error so the UI
        can display 0 / N/A rather than crashing.
        """
        ...

    def get_ohlc(
        self,
        exchange: str,
        tradingsymbol: str,
        interval: str,
        from_dt,
        to_dt,
    ) -> list:
        """
        Return historical OHLC candles for charting.

        interval : neutral timeframe token — one of "5m","15m","30m","1h","1D".
        from_dt / to_dt : datetime range.

        Returns a list of dicts:
            { "time": <epoch_seconds:int>, "open","high","low","close": float,
              "volume": int }
        (`time` in epoch seconds = TradingView Lightweight-Charts' native format.)

        Default implementation returns [] (charting unsupported) so the chart
        orchestrator transparently falls back to another broker.  Never raises.
        """
        return []

    def is_connected(self) -> bool:
        """
        Returns True when this broker has a valid access token ready to use.
        Default implementation returns True (override in adapters that can
        be disconnected, e.g. Dhan which requires OAuth each session).
        """
        return True

    # ── Shared utility: market-protection price ───────────────────────────────

    def market_protection_price(
        self,
        ltp: float,
        transaction_type: str,
        pct: float = 1.0,
    ) -> float:
        """
        Default 1 % protection band used by adapters that require a limit
        order to mimic a market order (Zerodha).

        Brokers that support plain MARKET orders (Dhan) override this method
        or simply ignore it — their place_entry_order / place_exit_order
        implementations will pass the order as MARKET directly.

        BUY  → round up   by pct %  (pay slightly more to ensure fill)
        SELL → round down by pct %  (accept slightly less to ensure fill)
        """
        if transaction_type.upper() in ("BUY", "B"):
            return round(ltp * (1 + pct / 100), 1)
        return round(ltp * (1 - pct / 100), 1)
