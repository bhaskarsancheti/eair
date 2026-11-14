import { describe, it, expect } from 'vitest';
import {
  sideTone, positionSide, brokerKey, tradeStatusTone, orderStatusTone, eventTone,
  eventNeedsAttention, parseInstrument, riskProximity, triggerDistance, marketSession, rupees,
} from './semantic';

describe('side + broker', () => {
  it('maps sides', () => {
    expect(sideTone('BUY')).toBe('buy');
    expect(sideTone('sell')).toBe('sell');
    expect(sideTone(undefined)).toBe('done');
    expect(positionSide(-150)).toBe('SELL');
    expect(positionSide(0)).toBe('FLAT');
  });
  it('normalises broker keys', () => {
    expect(brokerKey('Dhan')).toBe('dhan');
    expect(brokerKey(null)).toBe('zerodha');
    expect(brokerKey('firstock')).toBe('firstock');
  });
});

describe('status tones', () => {
  it('trade statuses', () => {
    expect(tradeStatusTone('MONITORING')).toBe('run');
    expect(tradeStatusTone('WAITING_ENTRY')).toBe('wait');
    expect(tradeStatusTone('SL_TRIGGERED')).toBe('bad');
    expect(tradeStatusTone('PARTIAL_EXIT')).toBe('hold');
    expect(tradeStatusTone('MANUALLY_EXITED')).toBe('done');
  });
  it('order statuses (Kite + Dhan spellings)', () => {
    expect(orderStatusTone('COMPLETE')).toBe('run');
    expect(orderStatusTone('TRADED')).toBe('run');
    expect(orderStatusTone('TRIGGER PENDING')).toBe('wait');
    expect(orderStatusTone('PART_TRADED')).toBe('hold');
    expect(orderStatusTone('REJECTED')).toBe('bad');
    expect(orderStatusTone('CANCELLED')).toBe('done');
  });
  it('event types', () => {
    expect(eventTone('SL_TRIGGERED')).toBe('bad');
    expect(eventTone('ORDER_REJECTED')).toBe('bad');
    expect(eventTone('DHAN_REST_DEGRADED')).toBe('wait');
    expect(eventTone('DHAN_RELOGIN_OK')).toBe('run');
    expect(eventTone('DHAN_AUTH_EXPIRY_FALSE_POSITIVE')).toBe('run');
    expect(eventTone('TRADE_CREATED')).toBe('buy');
    expect(eventTone('DHAN_FEED_CONNECTED')).toBe('run');
    expect(eventNeedsAttention('DHAN_RATE_LIMITED')).toBe(true);
    expect(eventNeedsAttention('ORDER_FILLED')).toBe(false);
  });
});

describe('parseInstrument', () => {
  it('Kite weekly option', () => {
    expect(parseInstrument('NIFTY25N0424800CE')).toMatchObject({ name: 'NIFTY', expiry: '04 Nov', strike: '24800', opt: 'CE' });
    expect(parseInstrument('BANKNIFTY2510951500PE')).toMatchObject({ name: 'BANKNIFTY', expiry: '09 Jan', strike: '51500', opt: 'PE' });
  });
  it('Kite monthly option + future', () => {
    expect(parseInstrument('NIFTY25NOV24800CE')).toMatchObject({ name: 'NIFTY', expiry: 'Nov', strike: '24800', opt: 'CE' });
    expect(parseInstrument('BANKNIFTY25NOVFUT')).toMatchObject({ name: 'BANKNIFTY', expiry: 'Nov', fut: true });
  });
  it('Dhan display form', () => {
    expect(parseInstrument('NIFTY-Sep2026-24800-CE')).toMatchObject({ name: 'NIFTY', expiry: 'Sep 2026', strike: '24800', opt: 'CE' });
  });
  it('equity and junk fall through unchanged', () => {
    expect(parseInstrument('RELIANCE')).toEqual({ raw: 'RELIANCE', name: 'RELIANCE' });
    expect(parseInstrument('M&M')).toEqual({ raw: 'M&M', name: 'M&M' });
    expect(parseInstrument('')).toEqual({ raw: '', name: '' });
  });
});

describe('riskProximity', () => {
  it('BUY moving toward SL', () => {
    const r = riskProximity({ direction: 'BUY', entry: 100, ltp: 92, sl: 90, target: 120 });
    expect(r.toStop).toBeCloseTo(0.8);
    expect(r.stopTone).toBe('wait');
    expect(r.toTarget).toBe(0);
  });
  it('SELL in profit toward target', () => {
    const r = riskProximity({ direction: 'SELL', entry: 118.4, ltp: 96.2, sl: 150, target: 60 });
    expect(r.toStop).toBe(0);
    expect(r.toTarget).toBeCloseTo(22.2 / 58.4, 3);
    expect(r.targetTone).toBe('done');
  });
  it('uses the tighter of SL and TSL', () => {
    expect(riskProximity({ direction: 'BUY', entry: 1314, ltp: 1322.4, sl: 1302, tsl: 1306 })).toMatchObject({ stop: 1306, stopKind: 'TSL', locked: false });
    expect(riskProximity({ direction: 'SELL', entry: 100, ltp: 95, sl: 110, tsl: 104 })).toMatchObject({ stop: 104, stopKind: 'TSL' });
  });
  it('locked-in stop shows cushion used', () => {
    const r = riskProximity({ direction: 'BUY', entry: 100, ltp: 105.5, tsl: 105 });
    expect(r.locked).toBe(true);
    expect(r.stopTone).toBe('bad');
  });
  it('red at ≥90%, missing data is safe', () => {
    expect(riskProximity({ direction: 'BUY', entry: 100, ltp: 91, sl: 90 }).stopTone).toBe('bad');
    expect(riskProximity({ direction: 'BUY', entry: null, ltp: 91, sl: 90 }).toStop).toBe(0);
  });
});

describe('triggerDistance mirrors synthetic_engine', () => {
  it('ABOVE fires at LTP ≥ trigger', () => {
    const r = triggerDistance({ direction: 'BUY', trigger: 1712, ltp: 1706.1, triggerDirection: 'ABOVE' });
    expect(r).toMatchObject({ rule: 'ABOVE', away: 5.9 });
    expect(r.label.startsWith('≥')).toBe(true);
    expect(r.pct).toBeCloseTo(0.35, 2);
  });
  it('BELOW fires at LTP ≤ trigger, already crossed = 0', () => {
    expect(triggerDistance({ direction: 'BUY', trigger: 1411, ltp: 1500, triggerDirection: 'BELOW' }).away).toBe(89);
    expect(triggerDistance({ direction: 'BUY', trigger: 1411, ltp: 1400, triggerDirection: 'BELOW' }).away).toBe(0);
  });
  it('legacy rows fall back by side', () => {
    expect(triggerDistance({ direction: 'BUY', trigger: 100, ltp: 105 }).rule).toBe('BELOW');
    expect(triggerDistance({ direction: 'SELL', trigger: 100, ltp: 95 }).rule).toBe('ABOVE');
  });
});

describe('session + money', () => {
  it('IST session windows', () => {
    // 2026-10-28 is a Wednesday. 06:12 UTC = 11:42 IST.
    expect(marketSession(new Date('2026-10-28T06:12:00Z'))).toBe('open');
    expect(marketSession(new Date('2026-10-28T03:35:00Z'))).toBe('pre-open'); // 09:05 IST
    expect(marketSession(new Date('2026-10-28T10:05:00Z'))).toBe('closed');   // 15:35 IST
    expect(marketSession(new Date('2026-10-31T06:00:00Z'))).toBe('weekend');  // Saturday
  });
  it('rupees', () => {
    expect(rupees(4590, { sign: true })).toBe('+₹4,590');
    expect(rupees(-420)).toBe('−₹420.00');
    expect(rupees(512400)).toBe('₹5,12,400');
    expect(rupees(null)).toBe('—');
  });
});
