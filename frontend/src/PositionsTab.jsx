import { useState, useEffect, useRef, useCallback } from 'react';
import { fmt, inr, pnlEl, api, useLtpMap, usePrevCloseMap, useShowBrokerTags, BrokerBadge, liveTickKey } from './utils';
import { publishDesk } from './desk';
import { Chip, SideTag, BrokerTag, InstrumentName, RiskBar, FlashNum } from './ui';

/** Amber strip shown when a broker's positions fetch failed (2026-08-03).
 *  Two distinct messages, because the two states need different reactions:
 *    rows_dropped  → we are showing NOTHING for this broker. Do not trade off
 *                    this screen; check the broker terminal.
 *    stale rows    → we are showing the last known book, N seconds old. */
function DegradedBanner({ degraded }) {
  const label = (b) => (b === 'dhan' ? 'Dhan' : b === 'zerodha' ? 'Zerodha' : b);
  return (
    <div style={{
      display:'flex', flexDirection:'column', gap:4,
      padding:'8px 12px', borderRadius:6,
      border:'1px solid #b8860b', background:'rgba(184,134,11,0.12)',
      color:'var(--fg)', fontSize:'13px', lineHeight:1.45,
    }}>
      {degraded.map(d => (
        <div key={d.broker}>
          <strong>⚠ {label(d.broker)} positions unavailable</strong>
          {d.rows_dropped
            ? <> — nothing is being shown for this broker. This is <em>not</em> a
                flat book; check your broker terminal before acting.</>
            : <> — showing the last known book
                {d.stale_age_s != null ? ` (${Math.round(d.stale_age_s)}s old)` : ''}.
                Live changes may be missing.</>}
          {d.degraded_for_s > 0 && (
            <span style={{color:'var(--muted)'}}> Failing for {Math.round(d.degraded_for_s)}s.</span>
          )}
        </div>
      ))}
    </div>
  );
}

function PositionsTab() {
  const [positions, setPositions] = useState([]);
  // Brokers whose positions fetch failed on the last poll (2026-08-03). Empty
  // = every broker answered. Without this an empty table is ambiguous, and on
  // 08-03 it silently read "no positions" over a live RELIANCE position for
  // ~3 minutes while Dhan REST was gated by a marketfeed rate-limit.
  const [degraded, setDegraded] = useState([]);
  const [tradeMap,  setTradeMap]  = useState({}); // "symbol:broker" → MONITORING trade
  const [modal,     setModal]     = useState(null);
  const [funds,     setFunds]     = useState(null); // /api/funds response: { total, brokers }
  const [posFilter, setPosFilter] = useState('all'); // all | open | zerodha | dhan
  const [showTags,] = useShowBrokerTags();
  const ltps  = useLtpMap();
  const pcMap = usePrevCloseMap(); // { token(str) → prevClose } for accurate day %

  const load = useCallback(() => {
    api('GET', '/api/positions').then(r => setPositions(Array.isArray(r) ? r : [])).catch(() => {});
    // The WS push carries `degraded` inline; this covers the 15 s REST fallback
    // path, which is exactly the path in use when the backend is struggling.
    api('GET', '/api/positions/status')
      .then(r => setDegraded(Array.isArray(r?.degraded) ? r.degraded : []))
      .catch(() => {});
    api('GET', '/api/trades').then(r => {
      publishDesk({ trades: Array.isArray(r) ? r : [] });
      const map = {};
      // Key by "symbol:broker" so [Z] and [D] positions each find their own Monitor entry.
      (Array.isArray(r) ? r : []).forEach(t => {
        if (['MONITORING','PARTIAL_EXIT'].includes(t.status)) {
          const key = `${t.tradingsymbol}:${(t.broker || 'zerodha').toLowerCase()}`;
          map[key] = t;
        }
      });
      setTradeMap(map);
    }).catch(() => {});
    // Phase 4A: fetch from /api/funds for per-broker breakdown; fall back to /api/margins
    api('GET', '/api/funds').then(r => setFunds(r)).catch(() => {
      api('GET', '/api/margins').then(r => {
        // Normalise legacy margins shape into funds shape
        setFunds({ total: { available_cash: r.available_cash, used_margin: r.used_margin, total_net: r.available_margin }, brokers: {} });
      }).catch(() => {});
    });
  }, []);

  // Tracks epoch-ms of the last POSITIONS_UPDATE push; used by the REST poll
  // guard below to avoid redundant HTTP calls while the WebSocket is healthy.
  const lastWsPushRef = useRef(0);

  // Positions arrive via WebSocket POSITIONS_UPDATE — listen and update state directly.
  useEffect(() => {
    const handler = (e) => {
      if (Array.isArray(e.detail)) {
        setPositions(e.detail);
        lastWsPushRef.current = Date.now(); // record liveness
      }
    };
    window.addEventListener('positions_update', handler);
    return () => window.removeEventListener('positions_update', handler);
  }, []);

  // Companion to POSITIONS_UPDATE — see main.tsx.
  useEffect(() => {
    const handler = (e) => { if (Array.isArray(e.detail)) setDegraded(e.detail); };
    window.addEventListener('positions_degraded', handler);
    return () => window.removeEventListener('positions_degraded', handler);
  }, []);

  // When an entry fills and the trade transitions to MONITORING, the backend
  // broadcasts POSITIONS_REFRESH.  main.tsx routes that to this custom event.
  // Re-running load() here re-fetches /api/trades and rebuilds tradeMap so
  // Target and SL appear immediately in the positions table — without needing
  // a manual page reload or waiting for the 15 s REST fallback poll.
  useEffect(() => {
    const handler = () => load();
    window.addEventListener('positions_refresh', handler);
    return () => window.removeEventListener('positions_refresh', handler);
  }, [load]);
  // REST poll kept as 15 s fallback; fires only when WS has been silent > 20 s
  // to avoid doubling API traffic while live pushes are flowing.
  useEffect(() => {
    load();
    const id = setInterval(() => {
      if (Date.now() - lastWsPushRef.current > 20_000) load();
    }, 15000);
    return () => clearInterval(id);
  }, [load]);

  // Compute realised P&L for a squared-off position.
  // Primary: sell_value − buy_value (always accurate, uses actual transaction prices).
  // Fallback: p.realised || p.pnl (Zerodha may return 0 for these on some position types).
  const squaredOffPnl = (p) => {
    const bq = p.buy_quantity  || 0;
    const sq = p.sell_quantity || 0;
    if (bq > 0 && sq > 0) {
      return (p.sell_price * sq) - (p.buy_price * bq);
    }
    return p.realised || p.pnl || 0;
  };

  // One P&L number per row, used by the row cell, the totals, the per-broker
  // subtotals and the KPI strip (2026-10-28). Before, the total summed raw
  // p.pnl while the rows used squaredOffPnl() for squared-off positions (the
  // 2026-08-19 fix), so the total could disagree with its own rows.
  const rowPnl = (p) => {
    if (p.is_squared_off) return squaredOffPnl(p);
    const liveLtp = (liveTickKey(p) && ltps[String(liveTickKey(p))]) ?? p.last_price;
    // Use the broker's p.pnl as the base — it accounts for the FULL transaction history
    // (sell_price×sell_qty − buy_price×buy_qty ± remaining open at snapshot LTP).
    // Manual avg_price×qty recalculation is WRONG for partially-closed positions because
    // it ignores the realised portion of already-closed lots within the same position.
    // Only add a real-time delta for the tick movement since the last API snapshot.
    const delta = (liveLtp && p.last_price && p.quantity)
      ? (p.quantity > 0 ? (liveLtp - p.last_price) : (p.last_price - liveLtp)) * Math.abs(p.quantity)
      : 0;
    return (p.pnl || 0) + delta;
  };
  const totalPnl    = positions.reduce((s, p) => s + rowPnl(p), 0);
  const realisedPnl = positions.reduce((s, p) => s + (p.is_squared_off || !p.quantity ? rowPnl(p) : 0), 0);

  useEffect(() => {
    publishDesk({ positions, funds, degraded, totalPnl, realisedPnl, openPnl: totalPnl - realisedPnl });
  }, [positions, funds, degraded, totalPnl, realisedPnl]);

  const banner = degraded.length ? <DegradedBanner degraded={degraded} /> : null;

  // Never render the plain "No open positions" copy while a broker is degraded —
  // that sentence is a factual claim about the book, and when we could not reach
  // the broker we are not entitled to make it.
  if (!positions.length) return (
    <div style={{display:'flex',flexDirection:'column',gap:10,padding:'10px 0'}}>
      {banner}
      {!degraded.length && (
        <div className="empty">
          No open positions.<br/>
          <span style={{color:'var(--muted)',fontSize:'13px'}}>Buy or sell something intraday/carry and it will appear here.</span>
        </div>
      )}
    </div>
  );

  // ── Revamp Phase 2 (2026-10-28): grouped by broker, side edge, risk bar ──
  const brokersPresent = [...new Set(positions.map(p => (p.broker || 'zerodha').toLowerCase()))];
  const isOpen = (p) => !p.is_squared_off && !!p.quantity;
  const visible = positions.filter(p =>
    (posFilter === 'all' || (posFilter === 'open' && isOpen(p)) || (p.broker || 'zerodha').toLowerCase() === posFilter));
  const groups = ['zerodha', 'dhan', ...brokersPresent.filter(b => b !== 'zerodha' && b !== 'dhan')]
    .map(bk => ({ bk, rows: visible.filter(p => (p.broker || 'zerodha').toLowerCase() === bk) }))
    .filter(g => g.rows.length);
  const openCount = positions.filter(isOpen).length;

  const rowView = (p) => {
    const isSquaredOff = !!p.is_squared_off;
    const liveLtp = (liveTickKey(p) && ltps[String(liveTickKey(p))]) ?? p.last_price;
    const displayPnl = rowPnl(p);
    // Chg. % = (LTP - avg_price) / avg_price * 100 — position return %, as Zerodha's "Chg." column.
    const chgPct = (liveLtp && p.average_price > 0) ? (liveLtp - p.average_price) / p.average_price * 100 : null;
    const mon = tradeMap[`${p.tradingsymbol}:${(p.broker || 'zerodha').toLowerCase()}`];
    const side = p.quantity > 0 ? 'BUY' : p.quantity < 0 ? 'SELL' : 'FLAT';
    return { isSquaredOff, liveLtp, displayPnl, chgPct, mon, side };
  };

  return (
    <div className="rv-positions">
      {banner}
      <section className="rv-card" style={{flex:'1 1 auto',minHeight:0}}>
        <header className="rv-card-h">
          <span className="rv-card-acc" />
          <h3 className="rv-card-title">Positions</h3>
          <span className="rv-card-sub">{positions.length} · {openCount} open</span>
          <div className="rv-card-right">
            <div className="rv-chips">
              <Chip on={posFilter === 'all'} count={positions.length} onClick={() => setPosFilter('all')}>All</Chip>
              <Chip on={posFilter === 'open'} count={openCount} onClick={() => setPosFilter('open')}>Open</Chip>
              {brokersPresent.length > 1 && brokersPresent.map(bk => (
                <Chip key={bk} on={posFilter === bk} onClick={() => setPosFilter(posFilter === bk ? 'all' : bk)}>{bk === 'dhan' ? 'Dhan' : bk === 'zerodha' ? 'Zerodha' : bk}</Chip>
              ))}
            </div>
            <span className="rv-num" style={{fontSize:13}} title="Same number as the KPI strip">
              <span className="rv-muted" style={{fontFamily:'var(--font)'}}>Total </span>
              <b className={totalPnl >= 0 ? 'rv-pos' : 'rv-neg'}>{totalPnl >= 0 ? '+' : ''}₹{fmt(totalPnl)}</b>
            </span>
          </div>
        </header>

      {/* ── Desktop / laptop table (hidden on mobile — replaced by cards below) ── */}
      <div className="tbl-wrap positions-tbl-wrap rv-ptable">
        <table>
          <thead><tr>
            <th>Instrument</th><th className="r-al">Qty</th>
            <th className="hide-mobile r-al col-avg">Avg</th><th className="r-al">LTP</th><th className="r-al">P&amp;L</th>
            <th className="hide-mobile">Stop ← → Target</th><th></th>
          </tr></thead>
          {groups.map(g => {
            const sub = positions.filter(p => (p.broker || 'zerodha').toLowerCase() === g.bk).reduce((a, p) => a + rowPnl(p), 0);
            return (
              <tbody key={g.bk}>
                {(groups.length > 1 || brokersPresent.length > 1) && (
                  <tr className="rv-grp">
                    <td colSpan={7}>
                      <b className={`rv-brk-name ${g.bk === 'dhan' ? 'd' : 'z'}`}>{g.bk === 'dhan' ? 'Dhan' : g.bk === 'zerodha' ? 'Zerodha' : g.bk}</b>
                      <span> · {g.rows.length} position{g.rows.length !== 1 ? 's' : ''} · </span>
                      <b className={`rv-num ${sub >= 0 ? 'rv-pos' : 'rv-neg'}`}>{sub >= 0 ? '+' : ''}₹{fmt(sub)}</b>
                    </td>
                  </tr>
                )}
                {g.rows.map(p => {
                  const v = rowView(p);
                  return (
                    <tr key={`${p.tradingsymbol}-${p.product}-${p.broker}`}
                        className={`${v.isSquaredOff ? 'rv-flat' : v.side === 'SELL' ? 'rv-edge-sell' : 'rv-edge-buy'}`}>
                      <td>
                        <span style={{display:'inline-flex',alignItems:'center',gap:6}}>
                          {v.isSquaredOff ? <span className="rv-tag done" title="Squared off today">FLAT</span> : <SideTag side={v.side} />}
                          <InstrumentName symbol={p.tradingsymbol} />
                          <span className="rv-tag outline col-prod">{p.product}</span>
                          {showTags && brokersPresent.length < 2 && <BrokerTag broker={p.broker} short />}
                        </span>
                      </td>
                      <td className="r-al rv-num">
                        {v.isSquaredOff
                          ? <span className="rv-muted">{p.sell_quantity > 0 ? `sold ${p.sell_quantity}` : '—'}</span>
                          : Math.abs(p.quantity)}
                      </td>
                      <td className="hide-mobile r-al rv-num col-avg">{fmt(p.average_price)}</td>
                      <td className="r-al rv-num">{v.isSquaredOff ? <span className="rv-muted">—</span> : <FlashNum value={v.liveLtp}><b>{fmt(v.liveLtp)}</b></FlashNum>}</td>
                      <td className="r-al rv-num">
                        <b className={v.displayPnl >= 0 ? 'rv-pos' : 'rv-neg'}>{v.displayPnl >= 0 ? '+' : ''}{fmt(v.displayPnl)}</b>
                        {!v.isSquaredOff && v.chgPct !== null && (
                          <div className={`rv-sub ${v.displayPnl >= 0 ? 'rv-pos' : 'rv-neg'}`}>{v.chgPct >= 0 ? '+' : ''}{fmt(v.chgPct, 2)}%</div>
                        )}
                      </td>
                      <td className="hide-mobile">
                        {v.isSquaredOff ? <span className="rv-muted" style={{fontSize:11}}>closed</span>
                          : v.mon ? <RiskBar direction={v.mon.direction || v.side} entry={v.mon.entry_price ?? p.average_price} ltp={v.liveLtp}
                                             sl={v.mon.sl_price} tsl={v.mon.trailing_sl_price} target={v.mon.target_price} />
                          : <span className="rv-tag wait" title="This position has no terminal SL/target — use Monitor to add one">NOT MONITORED</span>}
                      </td>
                      <td>
                        {!v.isSquaredOff && (
                          <div className="actions">
                            <button className="rv-btn" onClick={()=>setModal({type:'monitor',pos:p,mon:v.mon})}>{v.mon?'T/SL':'Monitor'}</button>
                            <button className="rv-btn" onClick={()=>setModal({type:'order',pos:p})}>Order</button>
                          </div>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            );
          })}
        </table>
        {groups.length === 0 && <div className="rv-muted" style={{padding:16,fontSize:12}}>No positions match this filter.</div>}
      </div>
      </section>

      {/* ── Mobile card view (shown at ≤768px, hidden otherwise via CSS) ── */}
      <div className="pos-cards-mobile">
        {visible.map(p => {
          const v = rowView(p);
          return (
            <div key={`card-${p.tradingsymbol}-${p.product}-${p.broker}`}
              className={`pos-card-mobile rv-pcard ${v.isSquaredOff ? 'rv-flat' : v.side === 'SELL' ? 'rv-edge-sell' : 'rv-edge-buy'}`}>
              <div style={{display:'flex',justifyContent:'space-between',alignItems:'center',marginBottom:8,gap:8}}>
                <div style={{display:'flex',alignItems:'center',gap:6,flexWrap:'wrap',minWidth:0}}>
                  {v.isSquaredOff ? <span className="rv-tag done">FLAT</span> : <SideTag side={v.side} />}
                  <InstrumentName symbol={p.tradingsymbol} />
                  {showTags && <BrokerTag broker={p.broker} short />}
                </div>
                <b className={`rv-num ${v.displayPnl >= 0 ? 'rv-pos' : 'rv-neg'}`}>{v.displayPnl >= 0 ? '+' : ''}₹{fmt(v.displayPnl)}</b>
              </div>
              <div style={{display:'grid',gridTemplateColumns:'1fr 1fr 1fr',gap:'6px 4px',marginBottom:8}}>
                <div><div className="card-field-label">Qty</div>
                  <div className="card-field-value rv-num">{v.isSquaredOff ? (p.sell_quantity > 0 ? `sold ${p.sell_quantity}` : '—') : Math.abs(p.quantity)}</div></div>
                <div><div className="card-field-label">Avg</div><div className="card-field-value rv-num">{fmt(p.average_price)}</div></div>
                <div><div className="card-field-label">LTP</div><div className="card-field-value rv-num">{v.isSquaredOff ? '—' : fmt(v.liveLtp)}</div></div>
              </div>
              {!v.isSquaredOff && (
                <>
                  <div style={{marginBottom:8}}>
                    {v.mon ? <RiskBar direction={v.mon.direction || v.side} entry={v.mon.entry_price ?? p.average_price} ltp={v.liveLtp}
                                      sl={v.mon.sl_price} tsl={v.mon.trailing_sl_price} target={v.mon.target_price} width="100%" />
                           : <span className="rv-tag wait">NOT MONITORED</span>}
                  </div>
                  <div className="actions">
                    <button className="rv-btn" onClick={()=>setModal({type:'monitor',pos:p,mon:v.mon})}>{v.mon?'T/SL':'Monitor'}</button>
                    <button className="rv-btn" onClick={()=>setModal({type:'order',pos:p})}>Order</button>
                  </div>
                </>
              )}
            </div>
          );
        })}
      </div>

      {modal?.type === 'monitor' && (
        <PositionMonitorModal pos={modal.pos} existingTrade={modal.mon}
          onClose={()=>setModal(null)} onDone={()=>{setModal(null);load();}} />
      )}
      {modal?.type === 'order' && (
        <PositionOrderModal pos={modal.pos}
          onClose={()=>setModal(null)} onDone={()=>{setModal(null);load();}} />
      )}
    </div>
  );
}

/* ── Position Monitor Modal (set / update T & SL for a position) ── */
function PositionMonitorModal({ pos, existingTrade, onClose, onDone }) {
  const [tgt, setTgt] = useState(existingTrade?.target_price ?? '');
  const [sl,  setSl]  = useState(existingTrade?.sl_price    ?? '');
  const [busy, setBusy] = useState(false);

  const submit = async () => {
    setBusy(true);
    try {
      if (existingTrade) {
        // Update existing monitor
        await api('PUT', `/api/trade/${existingTrade.id}`, {
          target_price: tgt ? parseFloat(tgt) : null,
          sl_price:     sl  ? parseFloat(sl)  : null,
        });
      } else {
        // Register position in local monitor — NO broker order placed.
        // Uses /api/holdings/monitor which is a pure DB write (no broker order).
        // broker is passed so the Monitor entry is correctly tagged [Z] or [D].
        await api('POST', '/api/holdings/monitor', {
          tradingsymbol:    pos.tradingsymbol,
          exchange:         pos.exchange,
          product:          pos.product,
          direction:        pos.quantity > 0 ? 'BUY' : 'SELL',
          quantity:         Math.abs(pos.quantity),
          avg_price:        pos.average_price,
          target_price:     tgt ? parseFloat(tgt) : null,
          sl_price:         sl  ? parseFloat(sl)  : null,
          broker:           pos.broker || null,
          // Same as holdings: pass the API-sourced security_id for Dhan positions
          // to avoid a stale CSV lookup returning the wrong instrument token.
          instrument_token: pos.security_id ? parseInt(pos.security_id) : (pos.instrument_token || null),
        });
      }
      onDone();
    } catch(e) { alert(e.message); setBusy(false); }
  };

  return (
    <div className="modal-overlay" onClick={onClose}>
      <div className="modal" onClick={e=>e.stopPropagation()} style={{width:360}}>
        <div className="modal-header">
          <span>{existingTrade ? 'Update Monitor' : 'Start Monitoring'} — {pos.tradingsymbol}</span>
          <button className="modal-close" onClick={onClose}>✕</button>
        </div>
        <div style={{padding:16,display:'flex',flexDirection:'column',gap:12}}>
          <div style={{background:'var(--bg)',borderRadius:6,padding:'8px 12px',fontSize:'13px',color:'var(--muted)'}}>
            {pos.quantity > 0 ? '▲ LONG' : '▼ SHORT'} {Math.abs(pos.quantity)} × {pos.tradingsymbol}
            &nbsp;·&nbsp;avg {inr(pos.average_price)}&nbsp;·&nbsp;{pos.product}
          </div>
          <label>
            <span style={{fontSize:'12px',color:'var(--muted)'}}>Target Price ₹</span>
            <input className="input" type="number" value={tgt} onChange={e=>setTgt(e.target.value)}
              placeholder="Optional" step="0.05" />
          </label>
          <label>
            <span style={{fontSize:'12px',color:'var(--muted)'}}>Stop-Loss Price ₹</span>
            <input className="input" type="number" value={sl} onChange={e=>setSl(e.target.value)}
              placeholder="Optional" step="0.05" />
          </label>
          <button className="btn" disabled={busy} onClick={submit} style={{marginTop:4}}>
            {busy ? 'Saving…' : (existingTrade ? 'Update' : 'Start Monitoring')}
          </button>
        </div>
      </div>
    </div>
  );
}

/* ── Position Order Modal (quick BUY/SELL from Positions tab) ── */
function PositionOrderModal({ pos, onClose, onDone }) {
  const isLong  = pos.quantity > 0;
  const [dir,  setDir]  = useState(isLong ? 'SELL' : 'BUY');
  const [qty,  setQty]  = useState(String(Math.abs(pos.quantity)));
  const [otype,setOtype]= useState('MARKET');
  const [price,setPrice]= useState('');
  const [busy, setBusy] = useState(false);

  const submit = async () => {
    if (!qty || parseInt(qty) < 1) return alert('Enter a valid quantity');
    if (otype === 'LIMIT' && !price) return alert('Enter a limit price');
    setBusy(true);
    try {
      await api('POST', '/api/holdings/exit', {
        tradingsymbol: pos.tradingsymbol,
        exchange:      pos.exchange,
        product:       pos.mtf_quantity > 0 ? 'MTF' : (pos.product || 'CNC'),
        quantity:      parseInt(qty),
        direction:     dir,
        order_type:    otype,
        price:         otype === 'LIMIT' ? parseFloat(price) : null,
        broker:        pos.broker || null,
      });
      onDone();
    } catch(e) { alert(e.message); setBusy(false); }
  };

  return (
    <div className="modal-overlay" onClick={onClose}>
      <div className="modal" onClick={e=>e.stopPropagation()} style={{width:340}}>
        <div className="modal-header">
          <span>Order — {pos.tradingsymbol}</span>
          <button className="modal-close" onClick={onClose}>✕</button>
        </div>
        <div style={{padding:16,display:'flex',flexDirection:'column',gap:10}}>
          <div style={{display:'flex',gap:8}}>
            {['BUY','SELL'].map(d => (
              <button key={d} className={`btn ${dir===d ? (d==='BUY'?'btn-buy':'btn-sell') : ''}`}
                style={{flex:1,opacity:dir===d?1:0.45}} onClick={()=>setDir(d)}>{d}</button>
            ))}
          </div>
          <div style={{display:'flex',gap:8}}>
            {['MARKET','LIMIT'].map(t => (
              <button key={t} className={`btn ${otype===t?'btn-active':''}`}
                style={{flex:1,opacity:otype===t?1:0.45,fontSize:'13px'}} onClick={()=>setOtype(t)}>{t}</button>
            ))}
          </div>
          <label>
            <span style={{fontSize:'12px',color:'var(--muted)'}}>Quantity</span>
            <input className="input" type="number" value={qty} onChange={e=>setQty(e.target.value)} min="1" />
          </label>
          {otype === 'LIMIT' && (
            <label>
              <span style={{fontSize:'12px',color:'var(--muted)'}}>Limit Price ₹</span>
              <input className="input" type="number" value={price} onChange={e=>setPrice(e.target.value)} step="0.05" />
            </label>
          )}
          <button className={`btn ${dir==='BUY'?'btn-buy':'btn-sell'}`} disabled={busy} onClick={submit} style={{marginTop:4}}>
            {busy ? 'Placing…' : `Place ${dir} Order`}
          </button>
        </div>
      </div>
    </div>
  );
}

/* ─────────────────── Trades Tab (Monitored positions) ─────────────────── */

export { PositionsTab };
