/**
 * types.ts — Typed interfaces for every API response shape used by the terminal.
 *
 * These interfaces are the compile-time source of truth for what the FastAPI
 * backend returns.  Any mismatch (e.g. reading r.tags when the API returns
 * r.symbols) becomes a TypeScript error instead of a silent runtime bug.
 *
 * Rule: every component that calls api() should import the relevant type here
 * and annotate its useState / response variables.
 */

// ── Auth ──────────────────────────────────────────────────────────────────────

export interface LoginResponse {
  access_token: string;
  token_type:   string;
}

// ── Health ────────────────────────────────────────────────────────────────────

export interface HealthResponse {
  status:           string;
  ticker_connected: boolean;
  score?:           number;
  findings?:        HealthFinding[];
}

export interface HealthFinding {
  level:   'CRITICAL' | 'WARNING' | 'INFO';
  code:    string;
  message: string;
}

// ── Broker ────────────────────────────────────────────────────────────────────

export interface BrokerStatus {
  active:  string;
  brokers: Record<string, BrokerDetail>;
}

export interface BrokerDetail {
  connected:    boolean;
  display_name: string;
  error?:       string;
}

// ── Trades ────────────────────────────────────────────────────────────────────

export type TradeStatus =
  | 'WAITING_ENTRY'
  | 'ORDER_PLACED'
  | 'MONITORING'
  | 'PARTIAL_EXIT'
  | 'SL_TRIGGERED'
  | 'TARGET_TRIGGERED'
  | 'MANUALLY_EXITED'
  | 'CANCELLED'
  | 'ORDER_ERROR';

export interface Trade {
  id:                      number;
  trade_ref:               string;
  instrument_token:        number;
  tradingsymbol:           string;
  exchange:                string;
  product:                 string;
  direction:               'BUY' | 'SELL';
  quantity:                number;
  entry_price:             number;
  target_price:            number | null;
  sl_price:                number | null;
  trailing_sl_price:       number | null;
  trailing_sl_offset:      number | null;
  status:                  TradeStatus;
  cleared:                 number;
  exit_price:              number | null;
  r_multiple:              number | null;
  broker:                  string;
  tick_size:               number;
  created_at:              string;
  updated_at:              string;
  // Computed by API
  ltp?:                    number | null;
  pnl?:                    number | null;
  iceberg_chunk_size?:     number | null;
  iceberg_interval_secs?:  number | null;
  broker_limit_price?:     number | null;
  tif_seconds?:            number | null;
  tif_fallback?:           string | null;
}

export type TradesResponse = Trade[];

// ── Orders ────────────────────────────────────────────────────────────────────

export interface Order {
  id:               number;
  trade_id:         number;
  kite_order_id:    string | null;
  order_type:       string;
  direction:        'BUY' | 'SELL';
  quantity:         number;
  order_variety:    string;
  price:            number | null;
  trigger_price:    number | null;
  status:           string;
  rejection_reason: string | null;
  placed_at:        string;
  filled_at:        string | null;
  fill_price:       number | null;
}

export type OrdersResponse = Order[];

// ── Holdings ──────────────────────────────────────────────────────────────────

export interface Holding {
  tradingsymbol:    string;
  exchange:         string;
  quantity:         number;
  average_price:    number;
  last_price:       number;
  pnl:              number;
  product:          string;
  broker:           string;
  day_change?:      number | null;
  day_change_pct?:  number | null;
}

export interface ExternallyManagedSymbol {
  id:            number;
  tradingsymbol: string;
  broker:        string;
  source:        string;
  marked_at:     string;
  note?:         string | null;
}

/**
 * GET /api/holdings — returns holdings list
 * GET /api/externally-managed — NOTE: returns { symbols: [...] }, NOT { tags: [...] }
 * This is the exact shape that caused bug B1.
 */
export interface HoldingsResponse {
  holdings: Holding[];
}

export interface ExternallyManagedResponse {
  /** Array of externally-managed symbol records. Key is "symbols", NOT "tags". */
  symbols: ExternallyManagedSymbol[];
}

// ── Positions ─────────────────────────────────────────────────────────────────

export interface Position {
  tradingsymbol:  string;
  exchange:       string;
  product:        string;
  quantity:       number;
  average_price:  number;
  last_price:     number;
  pnl:            number;
  buy_quantity:   number;
  sell_quantity:  number;
  broker:         string;
}

export type PositionsResponse = Position[];

// ── Logs ──────────────────────────────────────────────────────────────────────

export interface EventLogEntry {
  id:         number;
  trade_id:   number | null;
  event_type: string;
  payload:    string | null;
  logged_at:  string;
}

export type LogsResponse = EventLogEntry[];

// ── Position Sizer ────────────────────────────────────────────────────────────

export interface PositionSizeResponse {
  recommended_qty:    number;
  lots:               number;
  lot_size:           number;
  risk_per_unit:      number;
  total_risk_inr:     number;
  target_risk_inr:    number;
  position_value_inr: number;
  reward_per_unit:    number | null;
  total_reward_inr:   number | null;
  reward_risk_ratio:  number | null;
  capped_by_capital:  boolean;
  entry_price:        number;
  sl_price:           number;
  target_price:       number | null;
  direction:          string;
  note:               string;
}

// ── System / Debug ────────────────────────────────────────────────────────────

export interface SystemInfoResponse {
  version:         string;
  uptime_seconds:  number;
  db_path:         string;
  log_path:        string;
  active_trades:   number;
  active_icebergs: number;
  ws_clients:      number;
}

// ── WebSocket message union ───────────────────────────────────────────────────

export type WsMessage =
  | { type: 'TRADE_TRIGGERED';    data: { reason: string; trade_ref: string } }
  | { type: 'ENTRY_TRIGGERED';    data: { trade_ref: string } }
  | { type: 'SYSTEM';             data: { ticker_connected: boolean } }
  | { type: 'AUTH_SUCCESS' }
  | { type: 'AUTH_LOGOUT' }
  | { type: 'BROKER_SWITCHED';    data: BrokerStatus }
  | { type: 'DHAN_AUTH_SUCCESS';  data: BrokerStatus }
  | { type: 'LTP_UPDATE';         data: Record<number, number>; prev_close?: Record<number, number> }
  | { type: 'POSITIONS_UPDATE';   data: Position[]; degraded?: PositionsDegraded[] }
  | { type: 'ICEBERG_UPDATE';     data: unknown }
  | { type: 'TRADES_UPDATE';      data: Trade[] }
  | { type: 'HOLDINGS_UPDATE';    data: Holding[]; tags: ExternallyManagedSymbol[] }
  | { type: 'LOG';                data: EventLogEntry }
  | { type: 'POSITIONS_REFRESH' };


/** A broker whose positions fetch failed on the most recent poll (2026-08-03).
 *  Sent on POSITIONS_UPDATE and served by GET /api/positions/status. */
export interface PositionsDegraded {
  broker: string;
  degraded_for_s: number;
  stale_age_s: number | null;
  rows_shown: number;
  rows_dropped: boolean;
  error: string;
}
