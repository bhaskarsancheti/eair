/**
 * semantic.ts — pure display rules for the 2026-10-28 UI revamp.
 *
 * No I/O, no React: every function here is unit-tested in semantic.test.ts.
 * Tones map to the rv- CSS classes in revamp.css:
 *   buy · sell · run (green) · wait (amber) · hold (violet) · bad (red) · done (grey)
 */

export type Tone = 'buy' | 'sell' | 'run' | 'wait' | 'hold' | 'bad' | 'done';
export type BrokerKey = 'zerodha' | 'dhan' | 'firstock';

/* ── Side ──────────────────────────────────────────────────────────────── */
export function sideTone(direction?: string | null): Tone {
  const d = String(direction || '').toUpperCase();
  if (d === 'BUY' || d === 'B') return 'buy';
  if (d === 'SELL' || d === 'S') return 'sell';
  return 'done';
}

/** Side of an open position from its signed quantity. 0 → flat. */
export function positionSide(qty?: number | null): 'BUY' | 'SELL' | 'FLAT' {
  const q = Number(qty) || 0;
  return q > 0 ? 'BUY' : q < 0 ? 'SELL' : 'FLAT';
}

/* ── Broker ────────────────────────────────────────────────────────────── */
export function brokerKey(broker?: string | null): BrokerKey {
  const b = String(broker || 'zerodha').toLowerCase();
  if (b.startsWith('dhan')) return 'dhan';
  if (b.startsWith('first')) return 'firstock';
  return 'zerodha';
}
export const BROKER_LABEL: Record<BrokerKey, string> = { zerodha: 'Zerodha', dhan: 'Dhan', firstock: 'Firstock' };
export const BROKER_SHORT: Record<BrokerKey, string> = { zerodha: 'Z', dhan: 'D', firstock: 'F' };
export const BROKER_CLASS: Record<BrokerKey, string> = { zerodha: 'z', dhan: 'd', firstock: 'f' };

/* ── Trade (Monitor) status ────────────────────────────────────────────── */
const TRADE_TONES: Record<string, Tone> = {
  WAITING_ENTRY: 'wait',
  ORDER_PLACED: 'wait',
  MONITORING: 'run',
  PARTIAL_EXIT: 'hold',
  SL_TRIGGERED: 'bad',
  ORDER_ERROR: 'bad',
  TARGET_TRIGGERED: 'run',
  MANUALLY_EXITED: 'done',
  CANCELLED: 'done',
};
export function tradeStatusTone(status?: string | null): Tone {
  return TRADE_TONES[String(status || '').toUpperCase()] || 'done';
}
export function tradeStatusLabel(status?: string | null): string {
  const s = String(status || '').toUpperCase();
  const map: Record<string, string> = {
    WAITING_ENTRY: 'Waiting',
    ORDER_PLACED: 'Order placed',
    MONITORING: 'Monitoring',
    PARTIAL_EXIT: 'Partial exit',
    SL_TRIGGERED: 'SL hit',
    TARGET_TRIGGERED: 'Target hit',
    MANUALLY_EXITED: 'Exited',
    CANCELLED: 'Cancelled',
    ORDER_ERROR: 'Order error',
  };
  return map[s] || s.replace(/_/g, ' ').toLowerCase();
}

/* ── Broker order status ───────────────────────────────────────────────── */
export function orderStatusTone(status?: string | null): Tone {
  const s = String(status || '').toUpperCase().replace(/[_-]/g, ' ').trim();
  if (!s) return 'done';
  if (s === 'COMPLETE' || s === 'TRADED' || s === 'FILLED') return 'run';
  if (s.startsWith('REJECT') || s === 'ERROR' || s === 'FAILED') return 'bad';
  if (s.startsWith('CANCEL') || s === 'EXPIRED' || s === 'LAPSED') return 'done';
  if (s === 'PART TRADED' || s === 'PARTIALLY FILLED') return 'hold';
  // OPEN, PENDING, TRIGGER PENDING, TRANSIT, AMO REQ RECEIVED, VALIDATION PENDING, MODIFIED …
  return 'wait';
}

/* ── Event log ─────────────────────────────────────────────────────────── */
export function eventTone(type?: string | null): Tone {
  const t = String(type || '').toUpperCase();
  if (!t) return 'done';
  if (/(FALSE_POSITIVE|RESTORED|RECOVERED|_OK$|SUCCESS|RESET$|UNSTALE)/.test(t)) return 'run';
  if (/(REJECT|ERROR|FAIL|SL_TRIGGERED|TOKEN_LOST|CIRCUIT_OPEN|EXHAUSTED|DEAD|UNPRICEABLE|BOOKKEEPING|EXTERNALLY|TRIPPED|BLOCKED)/.test(t)) return 'bad';
  if (/(WARN|RATE_LIMIT|STALE|CYCLING|DEGRADED|BACKOFF|QUOTA|EXPIR|SKIPPED|DISCONNECT|SUSPICIOUS|UNKNOWN|REARM|CHASE)/.test(t)) return 'wait';
  if (/(TARGET_TRIGGERED|FILLED|CONNECTED|MINTED|ADOPTED|AUTH_SUCCESS)/.test(t)) return 'run';
  if (/(TRADE_CREATED|ENTRY|ORDER_PLACED)/.test(t)) return 'buy';
  if (/(EXIT|PARTIAL)/.test(t)) return 'hold';
  return 'done';
}
/** True when an event deserves the "Needs attention" filter. */
export function eventNeedsAttention(type?: string | null): boolean {
  const tone = eventTone(type);
  return tone === 'bad' || tone === 'wait';
}

/* ── Instrument names ──────────────────────────────────────────────────── */
export interface InstrumentParts {
  raw: string;
  name: string;           // underlying or the plain symbol
  expiry?: string;        // "04 Nov" / "Nov" / "Sep 2026"
  strike?: string;        // "24800"
  opt?: 'CE' | 'PE';
  fut?: boolean;
}
const MONTHS = ['JAN','FEB','MAR','APR','MAY','JUN','JUL','AUG','SEP','OCT','NOV','DEC'];
const WEEKLY_MONTH: Record<string, number> = { '1':0,'2':1,'3':2,'4':3,'5':4,'6':5,'7':6,'8':7,'9':8,'O':9,'N':10,'D':11 };
const cap = (m: string) => m.charAt(0) + m.slice(1).toLowerCase();

/**
 * Splits broker symbols into readable parts. Never throws; unknown shapes
 * come back as { raw, name: raw } so the caller can always render something.
 *   NIFTY25N0424800CE      → NIFTY · 04 Nov · 24800 · CE   (Kite weekly)
 *   NIFTY25NOV24800CE      → NIFTY · Nov · 24800 · CE      (Kite monthly)
 *   BANKNIFTY25NOVFUT      → BANKNIFTY · Nov · FUT
 *   NIFTY-Sep2026-24800-CE → NIFTY · Sep 2026 · 24800 · CE (Dhan)
 */
export function parseInstrument(symbol?: string | null): InstrumentParts {
  const raw = String(symbol || '').trim();
  const up = raw.toUpperCase();
  if (!up) return { raw, name: raw };

  // Dhan display form: NAME-Mon[YYYY]-STRIKE-CE|PE  (also allows spaces)
  let m = up.match(/^([A-Z0-9&]+)[-\s]+([A-Z]{3})(\d{4})?[-\s]+(\d+(?:\.\d+)?)[-\s]+(CE|PE|CALL|PUT)$/);
  if (m && MONTHS.includes(m[2])) {
    const opt = (m[5] === 'CALL' ? 'CE' : m[5] === 'PUT' ? 'PE' : m[5]) as 'CE' | 'PE';
    return { raw, name: m[1], expiry: cap(m[2]) + (m[3] ? ' ' + m[3] : ''), strike: m[4], opt };
  }
  m = up.match(/^([A-Z0-9&]+)[-\s]+([A-Z]{3})(\d{4})?[-\s]+FUT$/);
  if (m && MONTHS.includes(m[2])) return { raw, name: m[1], expiry: cap(m[2]) + (m[3] ? ' ' + m[3] : ''), fut: true };

  // Kite monthly option: NAME YY MON STRIKE CE|PE
  m = up.match(/^([A-Z&-]+?)(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d+(?:\.\d+)?)(CE|PE)$/);
  if (m) return { raw, name: m[1], expiry: cap(m[3]), strike: m[4], opt: m[5] as 'CE' | 'PE' };
  // Kite monthly future
  m = up.match(/^([A-Z&-]+?)(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)FUT$/);
  if (m) return { raw, name: m[1], expiry: cap(m[3]), fut: true };
  // Kite weekly option: NAME YY M DD STRIKE CE|PE  (M = 1-9, O, N, D)
  m = up.match(/^([A-Z&-]+?)(\d{2})([1-9OND])(\d{2})(\d+(?:\.\d+)?)(CE|PE)$/);
  if (m) {
    const day = Number(m[4]);
    if (day >= 1 && day <= 31) {
      return { raw, name: m[1], expiry: `${m[4]} ${cap(MONTHS[WEEKLY_MONTH[m[3]]])}`, strike: m[5], opt: m[6] as 'CE' | 'PE' };
    }
  }
  return { raw, name: raw };
}

/* ── Risk proximity (stop ← entry → target) ────────────────────────────── */
export interface RiskInput {
  direction: string;
  entry: number | null | undefined;
  ltp: number | null | undefined;
  sl?: number | null;
  tsl?: number | null;      // trailing stop, when set
  target?: number | null;
}
export interface RiskResult {
  stop: number | null;      // the stop actually in force (tighter of SL / TSL)
  stopKind: 'SL' | 'TSL' | null;
  locked: boolean;          // stop sits on the profit side of entry
  toStop: number;           // 0..1, share of the way from entry to the stop (0 when in profit or locked)
  toTarget: number;         // 0..1, share of the way from entry to target
  stopTone: Tone;           // done < 70% · wait ≥ 70% · bad ≥ 90%
  targetTone: Tone;         // done < 70% · run ≥ 70%
}
const clamp01 = (x: number) => (Number.isFinite(x) ? Math.max(0, Math.min(1, x)) : 0);
const num = (x: unknown): number | null => {
  if (x === null || x === undefined || x === '') return null;
  const n = Number(x);
  return Number.isFinite(n) && n > 0 ? n : null;
};

export function riskProximity(r: RiskInput): RiskResult {
  const buy = sideTone(r.direction) !== 'sell';
  const entry = num(r.entry), ltp = num(r.ltp), sl = num(r.sl), tsl = num(r.tsl), tgt = num(r.target);

  // The stop in force: for a BUY the higher of SL/TSL, for a SELL the lower.
  let stop: number | null = null, stopKind: 'SL' | 'TSL' | null = null;
  if (sl !== null) { stop = sl; stopKind = 'SL'; }
  if (tsl !== null && (stop === null || (buy ? tsl > stop : tsl < stop))) { stop = tsl; stopKind = 'TSL'; }

  const out: RiskResult = { stop, stopKind, locked: false, toStop: 0, toTarget: 0, stopTone: 'done', targetTone: 'done' };
  if (entry === null || ltp === null) return out;

  const move = buy ? ltp - entry : entry - ltp;               // + = in profit
  if (stop !== null) {
    const stopDist = buy ? entry - stop : stop - entry;       // + = stop on loss side
    if (stopDist <= 0) {
      out.locked = true;                                      // stop already locks profit
      // How much of the cushion between LTP and the locked stop is used up,
      // measured against the cushion at entry-plus-stop distance.
      const cushion = buy ? ltp - stop : stop - ltp;
      const span = Math.abs(stopDist) + Math.max(move, 0);
      out.toStop = span > 0 ? clamp01(1 - cushion / span) : 1;
    } else if (move < 0) {
      out.toStop = clamp01(-move / stopDist);
    }
  }
  if (tgt !== null) {
    const tDist = buy ? tgt - entry : entry - tgt;
    if (tDist > 0 && move > 0) out.toTarget = clamp01(move / tDist);
  }
  out.stopTone = out.toStop >= 0.9 ? 'bad' : out.toStop >= 0.7 ? 'wait' : 'done';
  out.targetTone = out.toTarget >= 0.7 ? 'run' : 'done';
  return out;
}

/* ── Pending entry: distance to trigger (mirrors synthetic_engine) ─────── */
export interface TriggerInput {
  direction: string;
  trigger: number | null | undefined;          // trade.entry_price
  ltp: number | null | undefined;
  triggerDirection?: string | null;            // trade.entry_trigger_direction
}
export interface TriggerResult {
  rule: 'ABOVE' | 'BELOW' | 'EXACT';
  away: number | null;     // ₹ still to travel (0 = would fire on this price)
  pct: number | null;      // away as % of LTP
  label: string;           // "≥ 1,712.00" style comparator for the UI
}
/**
 * Same rule as synthetic_engine._evaluate_entry_trade:
 *   ABOVE → fires when LTP ≥ trigger, BELOW → LTP ≤ trigger, EXACT → |LTP−trigger| ≤ 0.01,
 *   no stored direction (legacy rows) → BUY fires on LTP ≤ trigger, SELL on LTP ≥ trigger.
 */
export function triggerDistance(t: TriggerInput): TriggerResult {
  const dir = String(t.triggerDirection || '').toUpperCase();
  let rule: 'ABOVE' | 'BELOW' | 'EXACT';
  if (dir === 'ABOVE' || dir === 'BELOW' || dir === 'EXACT') rule = dir;
  else rule = sideTone(t.direction) === 'buy' ? 'BELOW' : 'ABOVE';
  const trig = num(t.trigger), ltp = num(t.ltp);
  const comparator = rule === 'ABOVE' ? '≥' : rule === 'BELOW' ? '≤' : '=';
  const label = trig === null ? '—' : `${comparator} ${trig.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  if (trig === null || ltp === null) return { rule, away: null, pct: null, label };
  let away: number;
  if (rule === 'ABOVE') away = Math.max(0, trig - ltp);
  else if (rule === 'BELOW') away = Math.max(0, ltp - trig);
  else away = Math.abs(ltp - trig) <= 0.01 ? 0 : Math.abs(ltp - trig);
  return { rule, away: Math.round(away * 100) / 100, pct: Math.round((away / ltp) * 10000) / 100, label };
}

/* ── Market session (IST clock only — holidays are not checked) ────────── */
export type Session = 'pre-open' | 'open' | 'closed' | 'weekend';
export function istParts(now: Date = new Date()): { day: number; minutes: number; hhmmss: string } {
  const ist = new Date(now.getTime() + (330 + now.getTimezoneOffset()) * 60000);
  const pad = (n: number) => String(n).padStart(2, '0');
  return {
    day: ist.getDay(),
    minutes: ist.getHours() * 60 + ist.getMinutes(),
    hhmmss: `${pad(ist.getHours())}:${pad(ist.getMinutes())}:${pad(ist.getSeconds())}`,
  };
}
export function marketSession(now: Date = new Date()): Session {
  const { day, minutes } = istParts(now);
  if (day === 0 || day === 6) return 'weekend';
  if (minutes >= 9 * 60 && minutes < 9 * 60 + 15) return 'pre-open';
  if (minutes >= 9 * 60 + 15 && minutes < 15 * 60 + 30) return 'open';
  return 'closed';
}

/* ── Money ─────────────────────────────────────────────────────────────── */
/** ₹ with Indian grouping, no decimals when |x| ≥ 1000. Sign optional. */
export function rupees(x: number | null | undefined, opts: { sign?: boolean; decimals?: number } = {}): string {
  if (x === null || x === undefined || !Number.isFinite(Number(x))) return '—';
  const n = Number(x);
  const d = opts.decimals ?? (Math.abs(n) >= 1000 ? 0 : 2);
  const body = Math.abs(n).toLocaleString('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d });
  const sign = n < 0 ? '−' : opts.sign && n > 0 ? '+' : '';
  return `${sign}₹${body}`;
}
