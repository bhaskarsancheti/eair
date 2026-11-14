"""
models.py — Pydantic request/response schemas for the FastAPI layer.
"""
from typing import Optional, List, Literal
from pydantic import BaseModel, Field, model_validator


# ── Auth ──────────────────────────────────────────────────────────────────────

class SetTokenRequest(BaseModel):
    request_token: str
    api_secret: Optional[str] = None   # Falls back to settings.KITE_API_SECRET


class CredentialsRequest(BaseModel):
    api_key: str
    api_secret: str
    access_token: Optional[str] = None


class DhanCredentialsRequest(BaseModel):
    """
    Save Dhan app credentials to .env.
    client_id  : trading account / client ID
    app_id     : API Key  (from Dhan portal → your app)
    app_secret : API Secret (from Dhan portal → your app)
    """
    client_id:  str
    app_id:     str
    app_secret: str


# ── Holdings ──────────────────────────────────────────────────────────────────

class HoldingMonitorRequest(BaseModel):
    tradingsymbol: str
    exchange: str = "NSE"   # NSE | BSE | NFO | BFO | MCX | CDS — str to accept any broker format
    product: Literal["CNC", "NRML", "MIS", "MTF"] = "CNC"
    direction: Literal["BUY", "SELL"] = "BUY"   # BUY for long holdings/positions, SELL for shorts
    quantity: int = Field(gt=0)
    avg_price: float
    target_price: Optional[float] = None
    sl_price: Optional[float] = None
    broker: Optional[str] = None   # "zerodha" | "dhan" — defaults to active broker if None

    # Dhan: the securityId from Dhan's holdings API — AUTHORITATIVE, preferred
    # over a scrip-master lookup (which may be stale/mismatched).
    # Zerodha: the Kite instrument_token, if the frontend already knows it.
    instrument_token: Optional[int] = None


class HoldingExitRequest(BaseModel):
    tradingsymbol: str
    exchange: str = "NSE"   # NSE | BSE | NFO | BFO | MCX | CDS — str to accept any broker format
    product: str = "CNC"
    quantity: int = Field(gt=0)
    direction: Literal["BUY", "SELL"] = "SELL"
    order_type: Literal["MARKET", "LIMIT"] = "MARKET"
    price: Optional[float] = None   # required when order_type == "LIMIT"
    ltp: Optional[float] = None     # current LTP — used to compute market-protection price
    broker: Optional[str] = None    # "zerodha" | "dhan" — defaults to active broker if None


# ── Trade Execution ───────────────────────────────────────────────────────────

class ExecuteTradeRequest(BaseModel):
    tradingsymbol: str
    exchange: str = "NSE"   # NSE | BSE | NFO | BFO | MCX | CDS — str accepts all exchanges
    product: Literal["CNC", "NRML", "MIS", "MTF"] = "CNC"
    direction: Literal["BUY", "SELL"] = "BUY"
    quantity: int = Field(gt=0)
    order_type: Literal["MARKET", "MARKET_PROTECTION", "LIMIT"] = "MARKET_PROTECTION"
    price: Optional[float] = None              # Required if order_type = LIMIT

    # Synthetic exit legs
    target_price: Optional[float] = None
    sl_price: Optional[float] = None

    # Time-In-Force for limit entry orders
    tif_seconds: Optional[int] = None          # 0 / None = no TIF
    tif_fallback: Literal["CANCEL", "CONVERT_TO_MARKET"] = "CANCEL"

    # Iceberg (optional): split the entry into sequential chunks.
    # iceberg_interval_secs: min seconds between chunks (0 = next on fill).
    iceberg_chunk_size:    Optional[int] = None   # None = no iceberg, place single order
    iceberg_interval_secs: Optional[int] = None   # seconds delay between chunks

    # Broker LIMIT price for a LIMIT entry (used when the trigger fires, or
    # immediately when there is no trigger). If None, `price` is used.
    broker_limit_price: Optional[float] = None

    # Trigger direction, captured from the user's intent at creation time:
    #   ABOVE — fire when LTP ≥ trigger  (breakout)
    #   BELOW — fire when LTP ≤ trigger  (dip / pullback)
    #   EXACT — fire when LTP == trigger (within ±0.01)
    # If None, the server compares the trigger with the order broker's cached LTP.
    trigger_direction: Optional[Literal["ABOVE", "BELOW", "EXACT"]] = None

    # F&O lot size: if set, quantity must be a positive multiple of it.
    lot_size: Optional[int] = Field(default=None, gt=0)

    # "zerodha" | "dhan" | "both" (equity only: one order on each broker).
    # None = active broker.
    broker: Optional[str] = None

    # EOD SL: skip the intraday SL trigger; check SL once daily at day_close_sl_time IST.
    day_close_sl_enabled: bool          = False
    day_close_sl_time:    Optional[str] = None   # "HH:MM" 24-hour IST format

    @model_validator(mode="after")
    def _limit_needs_a_price(self):
        # A LIMIT needs a trigger price or a broker limit price; reject it
        # here for every caller rather than send a LIMIT with price=None.
        if self.order_type == "LIMIT":
            p = self.price or self.broker_limit_price
            if not p or p <= 0:
                raise ValueError(
                    "LIMIT order needs a limit price (broker_limit_price) or a trigger price"
                )
        return self


class ModifyTradeRequest(BaseModel):
    target_price: Optional[float] = None
    sl_price: Optional[float] = None


class TrailingSlRequest(BaseModel):
    offset_points: float = Field(gt=0, description="Trail SL by this many points below peak")


class PartialExitRequest(BaseModel):
    quantity:   int = Field(gt=0)
    order_type: Literal["MARKET_PROTECTION", "LIMIT"] = "MARKET_PROTECTION"
    price:      Optional[float] = None   # required when order_type == "LIMIT"


class PartialBuyRequest(BaseModel):
    quantity:   int = Field(gt=0)
    order_type: Literal["MARKET_PROTECTION", "LIMIT"] = "MARKET_PROTECTION"
    price:      Optional[float] = None   # required when order_type == "LIMIT"


# ── Response Shapes ───────────────────────────────────────────────────────────

class TradeResponse(BaseModel):
    id: int
    trade_ref: str
    instrument_token: int
    tradingsymbol: str
    exchange: str
    product: str
    direction: str
    quantity: int
    entry_price: float
    target_price: Optional[float]
    sl_price: Optional[float]
    trailing_sl_price: Optional[float]
    trailing_sl_offset: Optional[float]
    status: str
    created_at: str
    updated_at: str
    # Enriched at runtime
    ltp: Optional[float] = None
    pnl: Optional[float] = None

    model_config = {"from_attributes": True}


class OrderResponse(BaseModel):
    id: int
    trade_id: int
    kite_order_id: Optional[str]
    order_type: str
    direction: str
    quantity: int
    order_variety: str
    price: Optional[float]
    status: str
    rejection_reason: Optional[str]
    placed_at: str
    fill_price: Optional[float]

    model_config = {"from_attributes": True}


class LogResponse(BaseModel):
    id: int
    trade_id: Optional[int]
    event_type: str
    payload: Optional[str]
    logged_at: str

    model_config = {"from_attributes": True}


class HealthResponse(BaseModel):
    status: str
    ticker_connected: bool
    ticker_reconnect_count: int
    active_trades: int
    api_key_configured: bool
    access_token_configured: bool

class DhanLoginRequest(BaseModel):
    """
    Direct PIN + TOTP login for Dhan (no browser redirect).
    Calls POST https://auth.dhan.co/app/generateAccessToken
    pin  : 4-6 digit trading PIN
    totp : 6-digit TOTP from authenticator app
    """
    pin:  str
    totp: str
