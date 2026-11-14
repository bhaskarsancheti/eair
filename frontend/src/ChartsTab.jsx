import React, { useState, useEffect, useCallback } from 'react';
import { api } from './utils';
import { PositionChartCard } from './PositionChartCard';

/* ChartsTab — grid of customisable lightweight charts for every active EQUITY
   position (terminal trades + raw broker positions, NSE/BSE only).  Chart
   appearance is controlled by a shared settings popover (gear) and persisted
   to localStorage; the history source is Dhan-default with automatic Zerodha
   fallback handled server-side. */

const EQUITY_EXCH = new Set(['NSE', 'BSE']);
const TIMEFRAMES  = ['5m', '15m', '30m', '1h', '1D'];
const SETTINGS_KEY = 'arch-charts-settings';
const DEFAULT_SETTINGS = { type: 'candles', scale: 'linear', grid: true, size: 'small', lines: { entry: true, sl: true, target: true } };
// Card size → columns per row.  Fewer columns = wider, taller cards.
const SIZE_COLS = { small: 3, medium: 2, large: 1 };

function loadSettings() {
  try {
    const s = JSON.parse(localStorage.getItem(SETTINGS_KEY) || '{}');
    return { ...DEFAULT_SETTINGS, ...s, lines: { ...DEFAULT_SETTINGS.lines, ...(s.lines || {}) } };
  } catch (_) {
    return { ...DEFAULT_SETTINGS, lines: { ...DEFAULT_SETTINGS.lines } };
  }
}

export function ChartsTab() {
  const [positions, setPositions] = useState([]);
  const [tf, setTf]               = useState('1D');
  const [loading, setLoading]     = useState(true);
  const [settings, setSettings]   = useState(loadSettings);
  const [showSettings, setShow]   = useState(false);
  const brokerPref = 'dhan';

  useEffect(() => { localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); }, [settings]);

  useEffect(() => {
    if (!showSettings) return;
    const onDoc = () => setShow(false);
    const t = setTimeout(() => document.addEventListener('click', onDoc), 0);
    return () => { clearTimeout(t); document.removeEventListener('click', onDoc); };
  }, [showSettings]);

  const load = useCallback(async () => {
    try {
      const [trades, posns] = await Promise.all([
        api('GET', '/api/trades').catch(() => []),
        api('GET', '/api/positions').catch(() => []),
      ]);
      // [2026-08-27 FIX / audit 2.8] Both keys below used to be
      // `${exchange}:${tradingsymbol}` with no broker component — unlike the
      // already-fixed PositionsTab.jsx key collision (same class of bug,
      // caught there but not here). Holding the same symbol on both Zerodha
      // and Dhan collapsed to one map entry: for a trade, the second
      // broker's chart data silently overwrote the first's; for a position,
      // `if (map.has(key)) return` below caused the second broker's position
      // to be dropped entirely so its chart never rendered.
      const map = new Map();
      (Array.isArray(trades) ? trades : []).forEach(t => {
        if (!['MONITORING', 'PARTIAL_EXIT'].includes(t.status)) return;
        if (!EQUITY_EXCH.has((t.exchange || '').toUpperCase())) return;
        const tBroker = (t.broker || 'zerodha').toLowerCase();
        map.set(`${t.exchange}:${t.tradingsymbol}:${tBroker}`, {
          symbol: t.tradingsymbol, exchange: t.exchange,
          broker: tBroker,
          instrument_token: t.instrument_token,
          direction: t.direction, qty: t.quantity,
          entry: t.entry_price, sl: t.trailing_sl_price || t.sl_price, target: t.target_price,
          ltp: t.ltp, source: 'trade',
        });
      });
      (Array.isArray(posns) ? posns : []).forEach(p => {
        if (!EQUITY_EXCH.has((p.exchange || '').toUpperCase())) return;
        const qty = p.quantity || 0;
        if (!qty) return;
        const pBroker = (p.broker || 'zerodha').toLowerCase();
        const key = `${p.exchange}:${p.tradingsymbol}:${pBroker}`;
        if (map.has(key)) return;
        map.set(key, {
          symbol: p.tradingsymbol, exchange: p.exchange,
          broker: pBroker,
          instrument_token: p.instrument_token,
          // [2026-08-19] Carried through so PositionChartCard's live-tick lookup
          // (liveTickKey) can find a Dhan position's own WebSocket price. Dhan
          // positions no longer carry a Zerodha instrument_token (broker-isolation
          // fix, same date) — security_id is the only live-tick key they have.
          security_id: p.security_id,
          direction: qty > 0 ? 'BUY' : 'SELL', qty,
          entry: p.average_price, sl: null, target: null,
          ltp: p.last_price, source: 'position',
        });
      });
      setPositions(Array.from(map.values()));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    const h = () => load();
    window.addEventListener('positions_refresh', h);
    window.addEventListener('positions_update', h);
    return () => {
      window.removeEventListener('positions_refresh', h);
      window.removeEventListener('positions_update', h);
    };
  }, [load]);

  const set     = (patch) => setSettings(s => ({ ...s, ...patch }));
  const setLine = (k, v)  => setSettings(s => ({ ...s, lines: { ...s.lines, [k]: v } }));

  const segBtn = (active, onClick, label, key) => (
    <button key={key} className={`seg-btn ${active ? 'active-gen' : ''}`} onClick={onClick} style={{ padding:'5px 10px' }}>{label}</button>
  );

  return (
    <div className="rv-charts" style={{ display:'flex', flexDirection:'column', height:'100%', overflow:'hidden' }}>
      <div style={{ display:'flex', alignItems:'center', gap:12, flexWrap:'wrap', marginBottom:12 }}>
        <div style={{ display:'flex', alignItems:'baseline', gap:8 }}>
          <span style={{ fontWeight:700 }}>Charts</span>
          <span style={{ fontSize:'0.78em', color:'var(--muted)' }}>
            {positions.length} active equity position{positions.length === 1 ? '' : 's'}
          </span>
        </div>
        <div className="seg" style={{ marginLeft:'auto' }} title="Card size">
          {[['small','S'],['medium','M'],['large','L']].map(([v,l]) =>
            segBtn(settings.size === v, () => set({ size: v }), l, 's'+v))}
        </div>
        <div className="seg" title="Timeframe">
          {TIMEFRAMES.map(t => segBtn(tf === t, () => setTf(t), t, t))}
        </div>
        <div style={{ position:'relative' }}>
          <button className="btn btn-sm" title="Chart settings" style={{ minWidth:38 }}
                  onClick={(e) => { e.stopPropagation(); setShow(v => !v); }}>⚙</button>
          {showSettings && (
            <div onClick={e => e.stopPropagation()}
                 style={{ position:'absolute', right:0, top:'calc(100% + 4px)', zIndex:50,
                          background:'var(--surface)', border:'1px solid var(--border)', borderRadius:2,
                          padding:12, minWidth:230, boxShadow:'0 4px 12px rgba(0,0,0,0.35)' }}>
              <div style={{ fontSize:'0.7em', color:'var(--muted)', textTransform:'uppercase', letterSpacing:'0.06em', marginBottom:6 }}>Type</div>
              <div className="seg" style={{ marginBottom:12 }}>
                {segBtn(settings.type === 'candles', () => set({ type:'candles' }), 'Candles', 'c')}
                {segBtn(settings.type === 'line',    () => set({ type:'line' }),    'Line',    'l')}
              </div>
              <div style={{ fontSize:'0.7em', color:'var(--muted)', textTransform:'uppercase', letterSpacing:'0.06em', marginBottom:6 }}>Price scale</div>
              <div className="seg" style={{ marginBottom:12 }}>
                {segBtn(settings.scale === 'linear',  () => set({ scale:'linear' }),  'Linear', 'sl')}
                {segBtn(settings.scale === 'log',     () => set({ scale:'log' }),     'Log',    'sg')}
                {segBtn(settings.scale === 'percent', () => set({ scale:'percent' }), '%',      'sp')}
              </div>
              <label style={{ display:'flex', alignItems:'center', gap:8, marginBottom:10, cursor:'pointer', fontSize:'0.85em' }}>
                <input type="checkbox" checked={settings.grid} onChange={e => set({ grid: e.target.checked })} />
                Grid lines
              </label>
              <div style={{ fontSize:'0.7em', color:'var(--muted)', textTransform:'uppercase', letterSpacing:'0.06em', margin:'4px 0 6px' }}>Price lines</div>
              {[['entry','Entry','--blue'], ['sl','Stop-loss','--red'], ['target','Target','--green']].map(([k, lbl, col]) => (
                <label key={k} style={{ display:'flex', alignItems:'center', gap:8, marginBottom:6, cursor:'pointer', fontSize:'0.85em' }}>
                  <input type="checkbox" checked={!!settings.lines[k]} onChange={e => setLine(k, e.target.checked)} />
                  <span style={{ color:`var(${col})` }}>{lbl}</span>
                </label>
              ))}
            </div>
          )}
        </div>
      </div>
      <div style={{ flex:1, overflowY:'auto' }}>
        {loading ? (
          <div className="empty">Loading positions…</div>
        ) : positions.length === 0 ? (
          <div className="empty">No active equity positions to chart.</div>
        ) : (
          <div style={{ display:'grid', gridTemplateColumns:`repeat(${SIZE_COLS[settings.size] || 3}, minmax(0, 1fr))`, gap:12 }}>
            {positions.map(p => (
              <PositionChartCard key={`${p.exchange}:${p.symbol}:${p.broker}`}
                                 pos={p} timeframe={tf} brokerPref={brokerPref} settings={settings} />
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
