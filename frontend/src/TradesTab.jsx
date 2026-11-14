import { useState, useEffect, useRef, useCallback } from 'react';
import { fmt, inr, pnlEl, pill, dirPill, api, useLtpMap, usePrevCloseMap, liveDayPct, useShowBrokerTags, BrokerBadge, useBusyAction } from './utils';
import { ModifyModal, PartialExitModal, TslModal } from './TradeModals';
import { Chip, SideTag, BrokerTag, InstrumentName, RiskBar, TradeStatusTag, Card, FlashNum } from './ui';
import { triggerDistance, rupees } from './semantic';

const MONITOR_COLS = [
  { id: 'ref',      label: 'Ref' },
  { id: 'symbol',   label: 'Symbol' },
  { id: 'exch',     label: 'Exch' },
  { id: 'dir',      label: 'Dir' },
  { id: 'qty',      label: 'Qty' },
  { id: 'typ',      label: 'TYP' },
  { id: 'entry',    label: 'TRG ₹' },   // label overridden to "Avg ₹" in active/closed thead
  { id: 'exit',     label: 'Exit ₹' },
  { id: 'ltp',      label: 'LTP ₹' },
  { id: 'target',   label: 'Target ₹' },
  { id: 'sl',       label: 'SL ₹' },
  { id: 'tsl',      label: 'TSL ₹' },
  { id: 'risk',     label: 'Stop ← → Target' },   // 2026-10-29 revamp: one bar for SL/TSL/target
  { id: 'pnl',      label: 'P&L' },
  { id: 'r_mult',   label: 'R' },
  { id: 'net_pct',  label: 'Net %' },
  { id: 'day_pct',  label: 'Day %' },
  { id: 'status',   label: 'Status' },
  { id: 'closed_at', label: 'Closed At' },   // shown only in Closed section
  { id: 'actions',  label: 'Actions' },
];

// Derive the order type a WAITING_ENTRY trade will fire using the same
// logic as _fire_entry in synthetic_engine.py.
const _tradeOrderType = (t) => {
  if (t.broker_limit_price) return 'LMT';
  return 'MKT';
};

const _COL_STORAGE_KEY = 'kite-monitor-col-order-v3'; // bumped: added net_pct, day_pct columns
// [2026-10-29 revamp] Columns can be hidden via the Columns menu (per browser).
// Defaults hide what the Stop ← → Target bar already shows (Target/SL/TSL) plus
// Exch / Net % / Day %; every one of them is one click away in the menu.
const _HIDDEN_STORAGE_KEY = 'kite-monitor-hidden-cols-v1';
const _DEFAULT_HIDDEN = ['exch', 'target', 'sl', 'tsl', 'net_pct', 'day_pct'];
const _NEVER_HIDE = ['symbol', 'actions'];

function TradesTab() {
  const [showTags,] = useShowBrokerTags();
  const [trades,   setTrades]   = useState([]);
  const [modal, setModal]       = useState(null);
  // [2026-08-19 FIX / H8] trade_id -> action label. Guards exitAll/cancelEntry
  // against a second tap landing while the first request is still in flight
  // (OrdersTab.jsx already has this pattern for its own actions; copied here).
  const [busyIds, setBusyIds]   = useState({});
  // 'desc' = newest-first (default); 'asc' = oldest-first
  const [closedSort, setClosedSort] = useState('desc');
  // [2026-09-02 FIX / Phase 7] Reconcile and Clear-closed are both real
  // mutating calls (a broker/DB reconciliation sweep; a bulk delete) with no
  // guard against a double-click firing the request twice — the same gap
  // PositionsTab/OrderForm/SettingsModal already closed for their own
  // mutating buttons via useBusyAction().
  const [reconcileBusy, runReconcile]     = useBusyAction();
  const [clearClosedBusy, runClearClosed] = useBusyAction();
  // [2026-09-02 FIX / Phase 7] The main /api/trades fetch below silently
  // swallowed a failure -- the table just froze on whatever it last showed,
  // with nothing telling the user their pending/active/closed trades might
  // be stale. A lighter-weight cousin of PositionsTab/OrdersTab's degraded
  // banner: no per-broker breakdown (trades aren't fetched per-broker here),
  // just "the last refresh failed, you're looking at old data".
  const [loadErr, setLoadErr] = useState('');
  const [colOrder, setColOrder] = useState(() => {
    // Load persisted column order from localStorage, validated against current columns.
    const allIds = MONITOR_COLS.map(c => c.id);
    try {
      const saved = localStorage.getItem(_COL_STORAGE_KEY);
      if (saved) {
        const parsed = JSON.parse(saved);
        // Keep only IDs that still exist in MONITOR_COLS (handles column removals).
        const valid   = parsed.filter(id => allIds.includes(id));
        // Append any new columns not yet in the saved order (handles column additions).
        const missing = allIds.filter(id => !valid.includes(id));
        // New columns go just before Actions (not after it) — 2026-10-29.
        const ai = valid.indexOf('actions');
        if (ai >= 0 && missing.length) return [...valid.slice(0, ai), ...missing, ...valid.slice(ai)];
        return [...valid, ...missing];
      }
    } catch (_) {}
    return allIds;
  });
  const [hidden, setHidden] = useState(() => {
    try {
      const saved = localStorage.getItem(_HIDDEN_STORAGE_KEY);
      if (saved) return JSON.parse(saved).filter(id => !_NEVER_HIDE.includes(id));
    } catch (_) {}
    return _DEFAULT_HIDDEN;
  });
  useEffect(() => {
    try { localStorage.setItem(_HIDDEN_STORAGE_KEY, JSON.stringify(hidden)); } catch (_) {}
  }, [hidden]);
  const [colMenu, setColMenu] = useState(false);
  useEffect(() => {
    if (!colMenu) return;
    const close = () => setColMenu(false);
    const t = setTimeout(() => document.addEventListener('click', close), 0);
    return () => { clearTimeout(t); document.removeEventListener('click', close); };
  }, [colMenu]);
  // Toolbar filters (view only — nothing here changes what the engine watches)
  const [view, setView]       = useState('all');   // all | pending | active | closed
  const [brokerF, setBrokerF] = useState('');      // '' | zerodha | dhan
  const [query, setQuery]     = useState('');
  const [dragOver, setDragOver] = useState(null);
  const dragCol = useRef(null);
  const ltps  = useLtpMap();
  const pcMap = usePrevCloseMap(); // { token(str) → prevClose } — same hook as HoldingsTab

  // Persist column order whenever the user reorders columns.
  useEffect(() => {
    try { localStorage.setItem(_COL_STORAGE_KEY, JSON.stringify(colOrder)); } catch (_) {}
  }, [colOrder]);

  const load = useCallback(() => {
    api('GET', '/api/trades')
      .then(r => { setTrades(Array.isArray(r) ? r : []); setLoadErr(''); })
      .catch(() => setLoadErr('Could not refresh trades — showing last known data.'));
  }, []);

  const exportCsv = () => {
    // Build date range: last 30 days by default
    const to   = new Date().toISOString().slice(0, 10);
    const from = new Date(Date.now() - 30 * 86400 * 1000).toISOString().slice(0, 10);
    const url  = `/api/trades/export?format=csv&from=${from}&to=${to}`;
    const a    = document.createElement('a');
    a.href     = url;
    a.download = `trade_journal_${from}_to_${to}.csv`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
  };

  const clearClosed = () => runClearClosed(async () => {
    if (!window.confirm('Clear all closed trades from the monitor? (Active trades are unaffected)')) return;
    try {
      await api('DELETE', '/api/trades/closed');
      load();
    } catch(e) { alert('Clear closed trades error: ' + e.message); }
  });

  // WS-first: listen for server push; REST is a 30 s fallback only.
  useEffect(() => {
    load();
    const lastWsRef = { current: 0 };
    const onWs = (e) => {
      setTrades(Array.isArray(e.detail) ? e.detail : []);
      setLoadErr(''); // a live WS push means we're not actually stuck on stale data
      lastWsRef.current = Date.now();
    };
    window.addEventListener('trades_update', onWs);
    // Fallback REST poll — only fires when WS has been silent for > 20 s
    const id = setInterval(() => {
      if (Date.now() - lastWsRef.current > 20000) load();
    }, 30000);
    return () => { clearInterval(id); window.removeEventListener('trades_update', onWs); };
  }, [load]);

  const onDragStart = (e, id) => { dragCol.current = id; e.dataTransfer.effectAllowed = 'move'; };
  const onDragOver  = (e, id) => { e.preventDefault(); setDragOver(id); };
  const onDragLeave = ()      => setDragOver(null);
  const onDrop      = (e, id) => {
    e.preventDefault(); setDragOver(null);
    const from = dragCol.current;
    if (!from || from === id) return;
    setColOrder(prev => {
      const next = [...prev];
      const fi = next.indexOf(from), ti = next.indexOf(id);
      next.splice(fi, 1); next.splice(ti, 0, from);
      return next;
    });
  };

  const exitAll = async (t) => {
    if (busyIds[t.id]) return;
    if (!confirm(`Exit ALL ${t.quantity} qty of ${t.tradingsymbol}?`)) return;
    setBusyIds(prev => ({...prev, [t.id]: 'Exit'}));
    try { await api('POST', `/api/trade/${t.id}/exit`, {}); load(); }
    catch(e) { alert(e.message); }
    finally { setBusyIds(prev => { const n = {...prev}; delete n[t.id]; return n; }); }
  };
  const cancelEntry = async (t) => {
    if (busyIds[t.id]) return;
    if (!confirm(`Cancel WAITING entry for ${t.tradingsymbol}?`)) return;
    setBusyIds(prev => ({...prev, [t.id]: 'Cancel'}));
    try { await api('POST', `/api/trade/${t.id}/cancel-entry`, {}); load(); }
    catch(e) { alert(e.message); }
    finally { setBusyIds(prev => { const n = {...prev}; delete n[t.id]; return n; }); }
  };

  if (!trades.length) return <div className="empty">No monitored trades</div>;

  const visibleCols = colOrder.filter(id => !hidden.includes(id));
  const q = query.trim().toUpperCase();
  const match = (t) => (!brokerF || (t.broker || 'zerodha').toLowerCase() === brokerF)
                    && (!q || String(t.tradingsymbol || '').toUpperCase().includes(q) || String(t.trade_ref || '').toUpperCase().includes(q));
  const brokersPresent = [...new Set(trades.map(t => (t.broker || 'zerodha').toLowerCase()))];

  // ORDER_PLACED = trigger fired, LMT order live at broker but not yet filled.
  // Shown in Pending section (not Active) so the user knows the position isn't open.
  const pendingAll = trades.filter(t => ['WAITING_ENTRY','ORDER_PLACED'].includes(t.status));
  const activeAll  = trades.filter(t => ['MONITORING','PARTIAL_EXIT'].includes(t.status));
  const closedAll  = trades.filter(t => !['MONITORING','PARTIAL_EXIT','WAITING_ENTRY','ORDER_PLACED'].includes(t.status));
  const pending = pendingAll.filter(match);
  const active  = activeAll.filter(match);
  const closedRaw = closedAll.filter(match);
  // Sort closed trades by updated_at (exit time).  Default: newest-first.
  const closed = [...closedRaw].sort((a, b) => {
    const ta = a.updated_at || a.created_at || '';
    const tb = b.updated_at || b.created_at || '';
    return closedSort === 'desc' ? tb.localeCompare(ta) : ta.localeCompare(tb);
  });

  const renderCell = (t, colId, liveLtp, livePnl, isFilled) => {
    switch(colId) {
      case 'ref':     return <td key={colId} className="rv-muted rv-num" style={{fontSize:11}}>{t.trade_ref}</td>;
      case 'symbol':  return (
        <td key={colId}>
          <span style={{display:'inline-flex',alignItems:'center',gap:6}}>
            <InstrumentName symbol={t.tradingsymbol} />
            {showTags && <BrokerTag broker={t.broker} short={brokersPresent.length < 2 ? false : true} />}
          </span>
        </td>
      );
      case 'exch':    return <td key={colId} className="m">{t.exchange}</td>;
      case 'dir':     return <td key={colId}><SideTag side={t.direction} /></td>;
      case 'qty':     return <td key={colId} className="rv-num">{t.quantity}</td>;
      case 'typ': {
        // For pending trades: derive the order type from trigger logic (same as _fire_entry).
        // For filled/active/closed trades: show the type that was placed.
        if (t.status === 'WAITING_ENTRY' || t.status === 'ORDER_PLACED') {
          const ot = t.status === 'ORDER_PLACED' ? 'LMT' : _tradeOrderType(t);
          // Show the limit price beside the tag so the user can verify at a glance
          const limitPx = ot === 'LMT' ? (t.broker_limit_price || t.entry_price) : null;
          return (
            <td key={colId}>
              <span style={{display:'inline-flex',alignItems:'center',gap:5}}>
                <span className="rv-tag outline" title={ot === 'LMT' ? 'Limit order' : 'Market-protection order'}>{ot}</span>
                {limitPx && <span className="rv-num">₹{fmt(limitPx)}</span>}
              </span>
            </td>
          );
        }
        // Active / closed: iceberg uses LMT chunks; regular orders use MKT
        const hasIceberg = !!t.iceberg_chunk_size;
        const label = hasIceberg ? 'ICE' : (t.broker_limit_price ? 'LMT' : 'MKT');
        return (
          <td key={colId}>
            <span className={`rv-tag ${label === 'ICE' ? 'hold' : 'outline'}`}
                  title={label === 'ICE' ? `Iceberg · chunks of ${t.iceberg_chunk_size}` : label === 'LMT' ? 'Limit order' : 'Market-protection order'}>{label}</span>
          </td>
        );
      }
      case 'entry': {
        // ORDER_PLACED: trigger fired, LMT order live at broker, not yet filled.
        const isPendingFill = t.status === 'ORDER_PLACED';
        if (isPendingFill) return <td key={colId}><span className="rv-tag wait">PENDING FILL</span></td>;
        if (t.status === 'WAITING_ENTRY') {
          // Same firing rule as synthetic_engine._evaluate_entry_trade
          const d = triggerDistance({ direction: t.direction, trigger: t.entry_price, ltp: liveLtp, triggerDirection: t.entry_trigger_direction });
          return (
            <td key={colId} className="rv-num">
              <span title={`Fires when LTP ${d.label}`}>{d.label}</span>
              <div className="rv-sub" style={{color:'var(--wait)'}}>
                {d.away === null ? 'no LTP' : d.away === 0 ? 'at trigger' : `${fmt(d.away)} · ${d.pct}% away`}
              </div>
            </td>
          );
        }
        return <td key={colId} className="rv-num">{fmt(t.entry_price)}</td>;
      }
      case 'exit': {
        // Exit ₹ — only meaningful for closed trades; blank for active/pending
        const isClosed = !['MONITORING','PARTIAL_EXIT','WAITING_ENTRY','ORDER_PLACED'].includes(t.status);
        return <td key={colId} className="rv-num" style={{fontWeight: isClosed ? 600 : 'normal'}}>
          {isClosed && t.exit_price ? fmt(t.exit_price) : <span className="rv-muted">—</span>}
        </td>;
      }
      case 'ltp': {
        // Always shows live market LTP — use this to track price vs your exit/entry
        return <td key={colId} className="rv-num" style={{fontWeight:600}}>{liveLtp ? <FlashNum value={liveLtp}>{fmt(liveLtp)}</FlashNum> : <span className="rv-muted">—</span>}</td>;
      }
      case 'risk': {
        const isCl = !['MONITORING','PARTIAL_EXIT','WAITING_ENTRY','ORDER_PLACED'].includes(t.status);
        const eod = t.day_close_sl_enabled && t.day_close_sl_time
          ? <span className="rv-tag wait" title={`EOD Check active — SL evaluated at ${t.day_close_sl_time} IST daily, not intraday`}>EOD {t.day_close_sl_time}</span> : null;
        const trail = t.trailing_sl_offset
          ? <span className="rv-tag hold" title={`Trailing stop, offset ${t.trailing_sl_offset}`}>TRAIL {t.trailing_sl_offset}</span> : null;
        if (isCl || !isFilled) {
          // Pending / closed: levels as text (no live distance yet / any more)
          return (
            <td key={colId} className="rv-num" style={{fontSize:11}}>
              <span className="rv-muted">SL </span>{t.sl_price ? fmt(t.sl_price) : '—'}
              <span className="rv-muted"> · TGT </span>{t.target_price ? fmt(t.target_price) : '—'}
              {eod && <> {eod}</>}
            </td>
          );
        }
        return (
          <td key={colId}>
            <RiskBar direction={t.direction} entry={t.entry_price} ltp={liveLtp}
                     sl={t.sl_price} tsl={t.trailing_sl_price} target={t.target_price} />
            {(trail || eod) && <div style={{display:'flex',gap:4,marginTop:4}}>{trail}{eod}</div>}
          </td>
        );
      }
      case 'target':  return <td key={colId} className="rv-num">{t.target_price ? fmt(t.target_price) : <span className="rv-muted">—</span>}</td>;
      case 'sl':
        return (
          <td key={colId}>
            {t.sl_price ? inr(t.sl_price) : <span className="m">—</span>}
            {t.day_close_sl_enabled && t.day_close_sl_time && (
              <span title={`EOD Check active — SL evaluated at ${t.day_close_sl_time} IST daily, not intraday`}
                style={{display:'inline-flex',alignItems:'center',gap:2,
                  marginLeft:5,padding:'1px 5px',fontSize:'0.72em',fontWeight:600,
                  background:'var(--yellow-bg,rgba(234,179,8,.12))',
                  color:'var(--yellow,#b45309)',
                  border:'1px solid var(--yellow-border,rgba(180,83,9,.3))',
                  borderRadius:3,verticalAlign:'middle',cursor:'default'}}>
                <svg width="9" height="9" viewBox="0 0 12 12" fill="none"
                  stroke="currentColor" strokeWidth="1.5" strokeLinecap="round"
                  aria-hidden="true">
                  <circle cx="6" cy="6" r="5"/>
                  <line x1="6" y1="3" x2="6" y2="6"/>
                  <line x1="6" y1="6" x2="8.5" y2="7.5"/>
                </svg>
                {t.day_close_sl_time}
              </span>
            )}
          </td>
        );
      case 'tsl':     return <td key={colId} className="rv-num">{t.trailing_sl_price ? fmt(t.trailing_sl_price) : <span className="rv-muted">—</span>}</td>;
      case 'pnl':     return <td key={colId} className="rv-num">{livePnl !== null
        ? <b className={livePnl >= 0 ? 'rv-pos' : 'rv-neg'}>{livePnl >= 0 ? '+' : ''}{fmt(livePnl)}</b>
        : <span className="rv-muted">—</span>}</td>;
      case 'r_mult': {
        const isClosed = !['MONITORING','PARTIAL_EXIT','WAITING_ENTRY','ORDER_PLACED'].includes(t.status);
        if (isClosed) {
          // Closed trade: show stored r_multiple (computed at exit time)
          const r = t.r_multiple;
          if (r === null || r === undefined) return <td key={colId}><span className="m">—</span></td>;
          const rColor = r >= 0 ? 'var(--green)' : 'var(--red)';
          return <td key={colId} className="rv-num" style={{fontWeight:600, color:rColor}}>{r >= 0 ? '+' : ''}{r.toFixed(2)}R</td>;
        }
        // Active trade: compute live R from current LTP
        // BUY:  R = (LTP − entry) / (entry − SL)
        // SELL: R = (entry − LTP) / (SL − entry)
        const entry = t.entry_price;
        const sl    = t.sl_price;
        if (!isFilled || !liveLtp || !entry || !sl) {
          // Not yet filled or missing data — fall back to stored value
          const r = t.r_multiple;
          if (r === null || r === undefined) return <td key={colId}><span className="m">—</span></td>;
          const rColor = r >= 0 ? 'var(--green)' : 'var(--red)';
          return <td key={colId} className="rv-num" style={{fontWeight:600, color:rColor}}>{r >= 0 ? '+' : ''}{r.toFixed(2)}R</td>;
        }
        const riskPts = t.direction === 'BUY' ? (entry - sl) : (sl - entry);
        if (riskPts <= 0) return <td key={colId}><span className="m">—</span></td>;
        const gainPts = t.direction === 'BUY' ? (liveLtp - entry) : (entry - liveLtp);
        const liveR   = gainPts / riskPts;
        const rColor  = liveR >= 0 ? 'var(--green)' : 'var(--red)';
        return <td key={colId} className="rv-num" style={{fontWeight:600, color:rColor}}>{liveR >= 0 ? '+' : ''}{liveR.toFixed(2)}R</td>;
      }
      case 'net_pct': {
        // Net % = (LTP − entry) / entry × 100  — same formula as Holdings "Net %"
        // Shows — for unfilled/pending trades
        if (!isFilled || !liveLtp || !t.entry_price)
          return <td key={colId}><span className="m">—</span></td>;
        const np = (liveLtp - t.entry_price) / t.entry_price * 100;
        return (
          <td key={colId}>
            <span className={np >= 0 ? 'g' : 'r'} style={{fontWeight:600}}>
              {np >= 0 ? '+' : ''}{fmt(np, 2)}%
            </span>
          </td>
        );
      }
      case 'day_pct': {
        // Day % = (LTP − prev_close) / prev_close × 100 — same formula as Holdings "Day %"
        // Driven by the same usePrevCloseMap() / prev_close_update WebSocket event
        if (!isFilled || !liveLtp) return <td key={colId}><span className="m">—</span></td>;
        const tok = String(t.instrument_token);
        const pc  = pcMap[tok];
        const dp  = liveDayPct(liveLtp, pc);
        if (dp === null) return <td key={colId}><span className="m">—</span></td>;
        return (
          <td key={colId}>
            <span className={dp >= 0 ? 'g' : 'r'}>{dp >= 0 ? '+' : ''}{fmt(dp, 2)}%</span>
          </td>
        );
      }
      case 'status':  return <td key={colId}><TradeStatusTag status={t.status} /></td>;
      case 'closed_at': {
        // Only show for closed trades; blank for active/pending rows
        const isCl = !['MONITORING','PARTIAL_EXIT','WAITING_ENTRY','ORDER_PLACED'].includes(t.status);
        if (!isCl) return <td key={colId} />;
        const ts = t.updated_at || t.created_at || '';
        if (!ts) return <td key={colId}><span className="m">—</span></td>;
        // Format: "12 May 14:32"
        try {
          const d = new Date(ts);
          const day = d.getDate();
          const mon = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][d.getMonth()];
          const hh  = String(d.getHours()).padStart(2,'0');
          const mm  = String(d.getMinutes()).padStart(2,'0');
          return <td key={colId} style={{fontSize:'0.82em',color:'var(--muted)',whiteSpace:'nowrap'}}>{day} {mon} {hh}:{mm}</td>;
        } catch(_) {
          return <td key={colId}><span className="m" style={{fontSize:'0.78em'}}>{ts.slice(0,16)}</span></td>;
        }
      }
      case 'actions': return (
        <td key={colId}>
          <div className="actions">
            {t.status === 'WAITING_ENTRY' && <>
              <button className="rv-btn" onClick={()=>setModal({type:'modify',trade:t})}>Modify</button>
              <button className="rv-btn exit" disabled={!!busyIds[t.id]} onClick={()=>cancelEntry(t)}>{busyIds[t.id] === 'Cancel' ? 'Cancel…' : 'Cancel'}</button>
            </>}
            {t.status === 'ORDER_PLACED' && <>
              <span className="rv-muted" style={{fontSize:11,marginRight:4}}>awaiting fill</span>
              <button className="rv-btn exit" disabled={!!busyIds[t.id]} onClick={()=>cancelEntry(t)}>{busyIds[t.id] === 'Cancel' ? 'Cancel…' : 'Cancel Order'}</button>
            </>}
            {['MONITORING','PARTIAL_EXIT'].includes(t.status) && <>
              <button className="rv-btn" onClick={()=>setModal({type:'modify',trade:t})}>T/SL</button>
              {t.entry_price ? <>
                <button className="rv-btn" onClick={()=>setModal({type:'tsl',trade:t})}>TSL</button>
                <button className="rv-btn" onClick={()=>setModal({type:'partial',trade:t})}>Partial</button>
                <button className="rv-btn exit" disabled={!!busyIds[t.id]} onClick={()=>exitAll(t)}>{busyIds[t.id] === 'Exit' ? 'Exit…' : 'Exit'}</button>
              </> : <span className="rv-muted" style={{fontSize:11,marginLeft:4}}>awaiting fill</span>}
            </>}
          </div>
        </td>
      );
      default: return <td key={colId} />;
    }
  };

  const renderRow = (t) => {
    const isClosed = !['MONITORING','PARTIAL_EXIT','WAITING_ENTRY','ORDER_PLACED'].includes(t.status);
    const liveLtp  = ltps[String(t.instrument_token)] ?? t.ltp;
    // Only statuses with a confirmed broker fill show live metrics (NET%, P&L, R).
    // CANCELLED and ORDER_ERROR were never filled — entry_price is intent, not a fill.
    const isFilled = ['MONITORING','PARTIAL_EXIT','TARGET_TRIGGERED',
                      'SL_TRIGGERED','MANUALLY_EXITED'].includes(t.status);

    let livePnl = null;
    if (isClosed) {
      // Closed trade: P&L must use the actual exit fill price, not live LTP.
      // Using live LTP would give a drifting hypothetical number that has nothing
      // to do with what was actually realised.
      if (t.exit_price && t.entry_price && t.quantity) {
        const mult = t.direction === 'BUY' ? 1 : -1;
        livePnl = Math.round(mult * (t.exit_price - t.entry_price) * t.quantity * 100) / 100;
      } else {
        livePnl = t.pnl ?? null;
      }
    } else if (isFilled && liveLtp && t.entry_price && t.quantity) {
      // Active trade: use live LTP for real-time unrealised P&L
      livePnl = (t.direction === 'BUY' ? (liveLtp - t.entry_price) : (t.entry_price - liveLtp)) * t.quantity;
    } else if (isFilled) {
      livePnl = t.pnl ?? null;
    }

    return (
      <tr key={t.id} className={isClosed ? 'rv-flat-soft' : (t.direction === 'SELL' ? 'rv-edge-sell' : 'rv-edge-buy')}>
        {/* [2026-10-13 FIX] makeThead() drops 'closed_at' outside the Closed
            section, but rows still rendered an (empty) cell for it — one cell
            more than the header, so Actions sat one column right of its
            "ACTIONS" heading in Pending/Active. Skip it here the same way. */}
        {visibleCols
          .filter(id => (id !== 'closed_at' && id !== 'exit') || isClosed)
          .map(id => renderCell(t, id, liveLtp, livePnl, isFilled))}
      </tr>
    );
  };

  // section = 'pending' | 'active' | 'closed'
  // The 'entry' column means different things per section:
  //   pending  → TRG ₹  (trigger price the user set — not yet filled)
  //   active   → Avg ₹  (actual fill average updated by order sync)
  //   closed   → Avg ₹  (same)
  const makeThead = (section) => (
    <thead><tr>
      {visibleCols.map(id => {
        // 'closed_at' is only meaningful in the closed section; hide it elsewhere
        if (id === 'closed_at' && section !== 'closed') return null;
        // [2026-10-29] Exit ₹ is always blank outside Closed — same treatment as Closed At
        if (id === 'exit' && section !== 'closed') return null;
        const col = MONITOR_COLS.find(c => c.id === id);
        const label = (id === 'entry' && section === 'pending') ? 'TRG ₹'
                    : (id === 'entry')                           ? 'Avg ₹'
                    : col.label;
        return (
          <th key={id}
            draggable={id !== 'actions' && id !== 'closed_at'}
            onDragStart={e => onDragStart(e, id)}
            onDragOver={e => onDragOver(e, id)}
            onDragLeave={onDragLeave}
            onDrop={e => onDrop(e, id)}
            style={{
              cursor: (id !== 'actions' && id !== 'closed_at') ? 'grab' : 'default',
              userSelect: 'none',
              background: dragOver === id ? 'var(--faint)' : undefined,
              boxShadow: dragOver === id ? 'inset 2px 0 0 var(--buy)' : undefined,
              transition: 'background 0.1s',
            }}
          >
            {label}
          </th>
        );
      })}
    </tr></thead>
  );

  // Closed-section summary (realised, from the same per-row P&L the table shows)
  const closedPnl = closed.reduce((a, t) => {
    if (t.exit_price && t.entry_price && t.quantity) return a + (t.direction === 'BUY' ? 1 : -1) * (t.exit_price - t.entry_price) * t.quantity;
    return a + (Number(t.pnl) || 0);
  }, 0);
  const rs = closed.map(t => t.r_multiple).filter(r => r !== null && r !== undefined);
  const avgR = rs.length ? rs.reduce((a, b) => a + b, 0) / rs.length : null;
  const show = (sec) => view === 'all' || view === sec;
  const reconcileBtn = (
    <button className="rv-btn" disabled={reconcileBusy}
      title="Ask both brokers for their positions and repair any drift with the monitor"
      onClick={() => runReconcile(async () => {
        try {
          await api('POST', '/api/reconcile');
          setTimeout(load, 3000); // reload after reconciliation settles
        } catch(e) { alert('Reconcile error: ' + e.message); }
      })}>
      {reconcileBusy ? '⟳ Reconciling…' : '⟳ Reconcile'}
    </button>
  );
  const table = (section, rows) => (
    <div className="tbl-wrap rv-mtable">
      <table>{makeThead(section)}<tbody>{rows.map(renderRow)}</tbody></table>
    </div>
  );
  const none = <div className="rv-muted" style={{padding:'14px',fontSize:12}}>Nothing here{(q || brokerF) ? ' for this filter' : ''}.</div>;

  return (
    <div className="rv-monitor">
      {loadErr && (
        <div style={{
          padding:'6px 12px', borderRadius:6, fontSize:'12.5px',
          border:'1px solid var(--wait)', background:'var(--wait-bg)', color:'var(--text)',
        }}>
          ⚠ {loadErr}
        </div>
      )}

      <div className="rv-toolbar">
        <div className="rv-chips">
          <Chip on={view === 'all'} count={pendingAll.length + activeAll.length + closedAll.length} onClick={() => setView('all')}>All</Chip>
          <Chip on={view === 'pending'} count={pendingAll.length} dot="wait" onClick={() => setView('pending')}>Pending</Chip>
          <Chip on={view === 'active'} count={activeAll.length} dot="run" onClick={() => setView('active')}>Active</Chip>
          <Chip on={view === 'closed'} count={closedAll.length} dot="done" onClick={() => setView('closed')}>Closed</Chip>
        </div>
        {brokersPresent.length > 1 && <span className="rv-vsep" />}
        {brokersPresent.length > 1 && (
          <div className="rv-chips">
            {brokersPresent.map(b => (
              <Chip key={b} on={brokerF === b} onClick={() => setBrokerF(brokerF === b ? '' : b)}>{b === 'dhan' ? 'Dhan' : b === 'zerodha' ? 'Zerodha' : b}</Chip>
            ))}
          </div>
        )}
        <input className="rv-input rv-search" placeholder="Search symbol or ref…" value={query} onChange={e => setQuery(e.target.value)} aria-label="Search trades" />
        <span style={{flex:1}} />
        <div style={{position:'relative'}}>
          <button className="rv-btn" onClick={(e) => { e.stopPropagation(); setColMenu(v => !v); }} aria-expanded={colMenu}
                  title="Show or hide columns. Drag a column header to reorder.">☰ Columns</button>
          {colMenu && (
            <div className="rv-menu" onClick={e => e.stopPropagation()} style={{minWidth:210}}>
              {colOrder.map(id => {
                const col = MONITOR_COLS.find(c => c.id === id);
                const locked = _NEVER_HIDE.includes(id);
                const on = !hidden.includes(id);
                return (
                  <button key={id} type="button" disabled={locked}
                          onClick={() => setHidden(h => on ? [...h, id] : h.filter(x => x !== id))}>
                    <span style={{width:14}}>{on ? '✓' : ''}</span>
                    <span style={{flex:1}}>{id === 'entry' ? 'Entry / Trigger ₹' : col.label}</span>
                    {locked && <span className="rv-muted" style={{fontSize:10.5}}>always</span>}
                  </button>
                );
              })}
              <hr />
              <button type="button" className="muted" onClick={() => { setHidden(_DEFAULT_HIDDEN); setColOrder(MONITOR_COLS.map(c => c.id)); }}>
                ↺ Reset columns
              </button>
            </div>
          )}
        </div>
        {reconcileBtn}
      </div>

      {show('active') && (
        <Card title="Active" acc="run" bodyClass={false}
              sub={`${active.length} · SL / target watched tick-by-tick`}>
          {active.length ? table('active', active) : none}
        </Card>
      )}

      {show('pending') && (pending.length > 0 || view === 'pending') && (
        <Card title="Pending" acc="wait" bodyClass={false}
              sub={`${pending.length} · waiting for trigger — no order placed yet`}>
          {pending.length ? table('pending', pending) : none}
        </Card>
      )}

      {show('closed') && (closed.length > 0 || view === 'closed') && (
        <Card title="Closed" acc="done" bodyClass={false}
              sub={<>{closed.length}{closed.length ? <> · net <b className={closedPnl >= 0 ? 'rv-pos' : 'rv-neg'}>{rupees(closedPnl, { sign: true, decimals: 0 })}</b>{avgR !== null ? <> · avg <b className={avgR >= 0 ? 'rv-pos' : 'rv-neg'}>{avgR >= 0 ? '+' : ''}{avgR.toFixed(2)}R</b></> : null}</> : null}</>}
              right={<>
                {/* Date sort toggle — flips between newest-first and oldest-first */}
                <button className="rv-btn"
                  title={closedSort === 'desc' ? 'Sorted: newest first — click for oldest first' : 'Sorted: oldest first — click for newest first'}
                  onClick={() => setClosedSort(s => s === 'desc' ? 'asc' : 'desc')}>
                  {closedSort === 'desc' ? '↓ Newest' : '↑ Oldest'}
                </button>
                <button className="rv-btn" onClick={exportCsv}
                  title="Download closed trades as CSV (last 30 days) — for tax / CA handoff">⬇ CSV</button>
                <button className="rv-btn" onClick={clearClosed} disabled={clearClosedBusy}
                  title="Remove closed trades from this list (active trades are unaffected)">
                  {clearClosedBusy ? 'Clearing…' : 'Clear'}
                </button>
              </>}>
          {closed.length ? table('closed', closed) : none}
        </Card>
      )}

      <div className="rv-muted" style={{fontSize:11}}>Drag a column header to reorder · ☰ Columns to show or hide</div>

      {/* Iceberg Orders sub-section removed — icebergs are now native to Trade rows in the monitor table above */}

      {modal?.type === 'modify'  && <ModifyModal  trade={modal.trade} onClose={()=>setModal(null)} onDone={()=>{setModal(null);load();}} />}
      {modal?.type === 'partial' && <PartialExitModal trade={modal.trade} onClose={()=>setModal(null)} onDone={()=>{setModal(null);load();}} />}
      {modal?.type === 'tsl'     && <TslModal     trade={modal.trade} onClose={()=>setModal(null)} onDone={()=>{setModal(null);load();}} />}
    </div>
  );
}

/* ─────────────────── Holdings Tab ─────────────────── */

export { TradesTab };
