"""
mock_broker.py — In-process MockBroker for integration tests and dry-run mode.

MockBroker implements every method of BaseBroker using configurable in-memory
state so that tests can exercise the full trade lifecycle without touching a
real broker API.

Usage
─────
    from mock_broker import MockBroker

    broker = MockBroker()
    broker.configure_entry_result("RELIANCE", order_id="MOCK_001", fill_price=2800.0)

    order_id = await broker.place_entry_order(
        tradingsymbol="RELIANCE",
        exchange="NSE",
        transaction_type="BUY",
        quantity=10,
        product="CNC",
    )
    assert order_id == "MOCK_001"

Design
──────
• Every order method records a call in self.call_log for assertion in tests.
• Configurable per-symbol responses via configure_* methods.
• Default behaviour: entry/exit returns "MOCK_<uuid4_hex8>" and succeeds.
• Configurable failure modes: raise_on_entry, raise_on_exit, raise_on_cancel.
• get_orders() returns the in-memory order book (mimics the BaseBroker contract).
"""
from __future__ import annotations

import asyncio
import uuid
import datetime
import logging
from dataclasses import dataclass, field
from typing import Optional, Dict, List, Any

from broker_interface import BaseBroker, FundInfo, Token

logger = logging.getLogger("mock_broker")


# ── Order record (internal) ───────────────────────────────────────────────────

@dataclass
class _MockOrder:
    order_id:         str
    tradingsymbol:    str
    exchange:         str
    transaction_type: str
    quantity:         int
    product:          str
    order_type:       str
    price:            Optional[float]
    status:           str = "COMPLETE"          # COMPLETE | REJECTED | CANCELLED
    fill_price:       float = 0.0
    filled_quantity:  int = 0
    rejection_reason: str = ""
    placed_at:        str = field(default_factory=lambda: datetime.datetime.now().isoformat())

    def to_dict(self) -> dict:
        """Return normalised dict matching the BaseBroker.get_orders() contract."""
        return {
            "order_id":        self.order_id,
            "status":          self.status,
            "average_price":   self.fill_price,
            "filled_quantity": self.filled_quantity if self.status == "COMPLETE" else 0,
            "tradingsymbol":   self.tradingsymbol,
            "transaction_type": self.transaction_type,
            "status_message":  self.rejection_reason,
        }


# ── Response config per symbol ────────────────────────────────────────────────

@dataclass
class _SymbolConfig:
    order_id:         Optional[str]  = None   # None → auto-generate
    fill_price:       float          = 0.0    # 0.0 → use ltp
    filled_quantity:  Optional[int]  = None   # None → full quantity
    status:           str            = "COMPLETE"
    rejection_reason: str            = ""
    delay_secs:       float          = 0.0    # simulate network latency


class MockBroker(BaseBroker):
    """
    Fully configurable in-process broker for testing.

    Attributes
    ──────────
    call_log      : list of every method call with args + kwargs
    orders        : dict of order_id → _MockOrder (the mock order book)
    raise_on_entry: if set, place_entry_order raises this exception
    raise_on_exit : if set, place_exit_order raises this exception
    raise_on_cancel: if set, cancel_order raises this exception
    connected     : controls is_connected() return value
    ltp_map       : { "EXCHANGE:SYMBOL": float } — overrides for get_ltp()
    positions_data: list returned by get_positions()
    holdings_data : list returned by get_holdings()
    funds_data    : FundInfo returned by get_funds()
    """

    def __init__(self):
        self._call_log:      List[dict]           = []
        self._orders:        Dict[str, _MockOrder] = {}
        self._symbol_config: Dict[str, _SymbolConfig] = {}   # key: "EXCHANGE:SYMBOL"

        # Global failure overrides (set per-test)
        self.raise_on_entry:  Optional[Exception] = None
        self.raise_on_exit:   Optional[Exception] = None
        self.raise_on_cancel: Optional[Exception] = None

        # State controls
        self.connected:       bool = True
        self.ltp_map:         Dict[str, float] = {}
        self.positions_data:  List[dict] = []
        self.holdings_data:   List[dict] = []
        self.funds_data:      FundInfo = FundInfo(
            available_cash=1_00_000.0,
            used_margin=0.0,
            total_net=1_00_000.0,
        )

        # Which broker this mock instance's get_instrument_token() Tokens are
        # tagged as (2026-08-21 broker-isolation fix). Defaults to "zerodha"
        # since MockBroker is conventionally registered under app_state's
        # "zerodha" slot in most existing tests; set to "dhan" for tests that
        # register it as the Dhan adapter instead, so Tokens it produces stay
        # contract-compatible with the real brokers (BaseBroker.get_instrument_token
        # returns Optional[Token]).
        self.broker_key: str = "zerodha"

    # ── Identity ──────────────────────────────────────────────────────────────

    @property
    def broker_name(self) -> str:
        return "MockBroker"

    # ── Configuration helpers ─────────────────────────────────────────────────

    def configure_entry_result(
        self,
        tradingsymbol: str,
        exchange: str = "NSE",
        *,
        order_id: Optional[str] = None,
        fill_price: float = 0.0,
        filled_quantity: Optional[int] = None,
        status: str = "COMPLETE",
        rejection_reason: str = "",
        delay_secs: float = 0.0,
    ) -> None:
        """Pre-configure the response for the next entry order on this symbol."""
        key = f"{exchange}:{tradingsymbol}"
        self._symbol_config[key] = _SymbolConfig(
            order_id=order_id,
            fill_price=fill_price,
            filled_quantity=filled_quantity,
            status=status,
            rejection_reason=rejection_reason,
            delay_secs=delay_secs,
        )

    def reset(self) -> None:
        """Clear all recorded calls, orders, and configuration."""
        self._call_log.clear()
        self._orders.clear()
        self._symbol_config.clear()
        self.raise_on_entry  = None
        self.raise_on_exit   = None
        self.raise_on_cancel = None

    @property
    def call_log(self) -> List[dict]:
        return self._call_log

    @property
    def orders(self) -> Dict[str, _MockOrder]:
        return self._orders

    def _log(self, method: str, **kwargs) -> None:
        self._call_log.append({"method": method, "args": kwargs})

    def _gen_order_id(self, prefix: str = "MOCK") -> str:
        return f"{prefix}_{uuid.uuid4().hex[:8].upper()}"

    def _pop_config(self, exchange: str, tradingsymbol: str) -> _SymbolConfig:
        key = f"{exchange}:{tradingsymbol}"
        return self._symbol_config.pop(key, _SymbolConfig())

    # ── Async order methods ───────────────────────────────────────────────────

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
        self._log(
            "place_entry_order",
            tradingsymbol=tradingsymbol, exchange=exchange,
            transaction_type=transaction_type, quantity=quantity,
            product=product, order_type=order_type, price=price, ltp=ltp,
        )

        if self.raise_on_entry:
            raise self.raise_on_entry

        cfg = self._pop_config(exchange, tradingsymbol)
        if cfg.delay_secs:
            await asyncio.sleep(cfg.delay_secs)

        oid = cfg.order_id or self._gen_order_id()
        fill = cfg.fill_price or (ltp or price or 0.0)
        filled_qty = cfg.filled_quantity if cfg.filled_quantity is not None else quantity

        order = _MockOrder(
            order_id=oid,
            tradingsymbol=tradingsymbol, exchange=exchange,
            transaction_type=transaction_type, quantity=quantity,
            product=product, order_type=order_type, price=price,
            status=cfg.status,
            fill_price=fill if cfg.status == "COMPLETE" else 0.0,
            filled_quantity=filled_qty if cfg.status == "COMPLETE" else 0,
            rejection_reason=cfg.rejection_reason,
        )
        self._orders[oid] = order

        if cfg.status == "REJECTED":
            raise RuntimeError(f"MockBroker: order rejected — {cfg.rejection_reason}")

        return oid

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
        self._log(
            "place_exit_order",
            tradingsymbol=tradingsymbol, exchange=exchange,
            transaction_type=transaction_type, quantity=quantity,
            product=product, order_type=order_type, price=price, ltp=ltp,
        )

        if self.raise_on_exit:
            raise self.raise_on_exit

        cfg = self._pop_config(exchange, tradingsymbol)
        if cfg.delay_secs:
            await asyncio.sleep(cfg.delay_secs)

        oid = cfg.order_id or self._gen_order_id("EXIT")
        fill = cfg.fill_price or (ltp or price or 0.0)
        filled_qty = cfg.filled_quantity if cfg.filled_quantity is not None else quantity

        order = _MockOrder(
            order_id=oid,
            tradingsymbol=tradingsymbol, exchange=exchange,
            transaction_type=transaction_type, quantity=quantity,
            product=product, order_type=order_type, price=price,
            status=cfg.status,
            fill_price=fill if cfg.status == "COMPLETE" else 0.0,
            filled_quantity=filled_qty if cfg.status == "COMPLETE" else 0,
            rejection_reason=cfg.rejection_reason,
        )
        self._orders[oid] = order

        if cfg.status == "REJECTED":
            raise RuntimeError(f"MockBroker: exit rejected — {cfg.rejection_reason}")

        return oid

    async def cancel_order(self, order_id: str, variety: str = "regular") -> bool:
        self._log("cancel_order", order_id=order_id, variety=variety)

        if self.raise_on_cancel:
            raise self.raise_on_cancel

        order = self._orders.get(order_id)
        if not order:
            return False
        order.status = "CANCELLED"
        return True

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
        self._log(
            "modify_to_market",
            order_id=order_id, exchange=exchange, tradingsymbol=tradingsymbol,
            transaction_type=transaction_type, quantity=quantity,
            product=product, ltp=ltp,
        )

        # Cancel old, place new market order
        await self.cancel_order(order_id)
        new_oid = self._gen_order_id("MKT")
        order = _MockOrder(
            order_id=new_oid,
            tradingsymbol=tradingsymbol, exchange=exchange,
            transaction_type=transaction_type, quantity=quantity,
            product=product, order_type="MARKET_PROTECTION",
            price=None,
            status="COMPLETE",
            fill_price=ltp or 0.0,
            filled_quantity=quantity,
        )
        self._orders[new_oid] = order
        return new_oid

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
        self._log(
            "modify_order",
            order_id=order_id, price=price, quantity=quantity,
            trigger_price=trigger_price, order_type=order_type,
            validity=validity, variety=variety,
        )
        order = self._orders.get(order_id)
        if not order:
            raise RuntimeError(f"MockBroker: order {order_id} not found")
        if price is not None:
            order.price = price
        if quantity is not None:
            order.quantity = quantity
        if order_type is not None:
            order.order_type = order_type
        return order_id

    # ── Sync read-only helpers ────────────────────────────────────────────────

    def get_orders(self) -> list:
        return [o.to_dict() for o in self._orders.values()]

    def get_positions(self) -> list:
        return list(self.positions_data)

    def get_holdings(self) -> list:
        return list(self.holdings_data)

    def get_ltp(self, exchange: str, tradingsymbol: str) -> float:
        self._log("get_ltp", exchange=exchange, tradingsymbol=tradingsymbol)
        key = f"{exchange}:{tradingsymbol}"
        return self.ltp_map.get(key, 0.0)

    def get_ltps_batch(self, exchange_symbol_keys: list) -> dict:
        """Return {key: ltp} for each key in exchange_symbol_keys using ltp_map."""
        self._log("get_ltps_batch", keys=exchange_symbol_keys)
        return {k: self.ltp_map[k] for k in exchange_symbol_keys if k in self.ltp_map}

    def get_instrument_token(self, exchange: str, tradingsymbol: str) -> Optional[Token]:
        # Return a deterministic fake token derived from the tradingsymbol,
        # wrapped as a Token tagged with self.broker_key so this mock stays
        # contract-compatible with the real broker adapters (both of which now
        # return Optional[Token], never a bare int — see broker_interface.Token).
        value = abs(hash(f"{exchange}:{tradingsymbol}")) % 1_000_000
        return Token(value=value, broker=self.broker_key)

    def get_profile(self) -> dict:
        return {"user_id": "MOCK_USER", "user_name": "Mock Trader", "email": "mock@test.local"}

    def get_funds(self) -> FundInfo:
        return self.funds_data

    def is_connected(self) -> bool:
        return self.connected
