import { useState } from 'react';
import { fmt, inr, api, useLtpMap, liveTickKey } from './utils';

function ModifyModal({ trade, onClose, onDone }) {
  const isWaiting = trade.status === 'WAITING_ENTRY';
  // Reference price for % / points SL & target math.
  // Use entry_price (the AVERAGE BUY PRICE / cost basis) first so targets and
  // stops are relative to what you actually paid — not the live LTP. Falls back
  // to LTP only if entry_price is somehow unset. For WAITING_ENTRY trades,
  // entry_price holds the trigger price (and resolvePrice prefers the editable
  // trigger field), so this is correct there too.
  const refPrice  = trade.entry_price || trade.ltp || 0;

  const [mode,      setMode]      = useState('price'); // 'price' | 'points' | 'pct'
  const [target,    setTarget]    = useState('');
  const [sl,        setSl]        = useState('');
  const [triggerPx, setTriggerPx] = useState(isWaiting ? String(trade.entry_price ?? '') : '');
  const [qty,       setQty]       = useState(String(trade.quantity ?? ''));
  const [err,       setErr]       = useState('');
  // Busy guard — blocks a second Fire Now / Update click while one is in flight.
  // [2026-08-23 FIX] TradeModals.jsx had no busy/disabled guard on any action
  // button, so a double-click could fire duplicate live orders. Mirrors the
  // busyIds pattern already used in TradesTab.jsx.
  const [busy,      setBusy]      = useState(false);
  // Entry order type — applies to both UPDATE (saves broker_limit_price) and Fire Now.
  // Initialise from the trade's stored broker_limit_price so the modal reflects reality.
  const [fireOrderType, setFireOrderType] = useState(
    trade.broker_limit_price ? 'LIMIT' : 'MARKET_PROTECTION'
  );
  const [firePrice, setFirePrice] = useState(
    trade.broker_limit_price ? String(trade.broker_limit_price) : ''
  );
  const isFireLimit = fireOrderType === 'LIMIT';

  // EOD Check SL — persisted from trade record; user can toggle per-modify
  const [eodEnabled, setEodEnabled] = useState(!!trade.day_close_sl_enabled);
  const [eodTime,    setEodTime]    = useState(trade.day_close_sl_time || '');  // F6b: no default fallback

  // When switching to price mode, prefill current saved values
  const switchMode = (m) => {
    setMode(m);
    if (m === 'price') {
      setTarget(trade.target_price != null ? String(trade.target_price) : '');
      setSl(trade.sl_price != null ? String(trade.sl_price) : '');
    } else { setTarget(''); setSl(''); }
  };

  const resolvePrice = (val, isTarget) => {
    if (!val) return null;
    const v = parseFloat(val);
    if (!v || isNaN(v)) return null;
    if (mode === 'price') return v;
    const base = isWaiting ? (parseFloat(triggerPx) || refPrice) : refPrice;
    if (!base) return null;
    const isBuy = trade.direction === 'BUY';
    if (mode === 'points') return isTarget
      ? (isBuy ? base + v : base - v)
      : (isBuy ? base - v : base + v);
    // pct
    return isTarget
      ? (isBuy ? base * (1 + v/100) : base * (1 - v/100))
      : (isBuy ? base * (1 - v/100) : base * (1 + v/100));
  };

  const submit = async (convertToMarket = false) => {
    if (busy) return;
    setErr('');
    if (isFireLimit && (!firePrice || parseFloat(firePrice) <= 0)) {
      setErr('Enter a limit price for the Limit order.'); return;
    }
    // F6b: EOD enabled without a time set is a misconfiguration — block silently saving wrong value
    if (eodEnabled && !eodTime) { setErr('Set an EOD check time (HH:MM) before saving.'); return; }
    const tgtResolved = resolvePrice(target, true);
    const slResolved  = resolvePrice(sl, false);
    // broker_limit_price: persist the limit price on every UPDATE so the TYP
    // column reflects the current setting even without firing the order.
    // When MARKET_PROTECTION is selected, send null to clear any previous limit.
    const brokerLimitToSave = isWaiting
      ? (isFireLimit && firePrice && parseFloat(firePrice) > 0
          ? parseFloat(firePrice)
          : null)   // null clears an existing broker_limit_price → reverts to MKT
      : undefined;  // MONITORING trades: not applicable
    setBusy(true);
    try {
      await api('PUT', `/api/trade/${trade.id}`, {
        target_price:          tgtResolved != null ? parseFloat(tgtResolved.toFixed(2)) : undefined,
        sl_price:              slResolved  != null ? parseFloat(slResolved.toFixed(2))  : undefined,
        entry_price:           isWaiting && triggerPx ? parseFloat(triggerPx) : undefined,
        quantity:              qty ? parseInt(qty) : undefined,
        broker_limit_price:    brokerLimitToSave,
        convert_to_market:     convertToMarket,
        fire_order_type:       convertToMarket ? fireOrderType : undefined,
        fire_price:            convertToMarket && isFireLimit ? parseFloat(firePrice) : undefined,
        day_close_sl_enabled:  eodEnabled,
        day_close_sl_time:     eodEnabled ? eodTime : null,
      });
      onDone();
    } catch(e) { setErr(e.message); }
    finally { setBusy(false); }
  };

  const tgtCalc = resolvePrice(target, true);
  const slCalc  = resolvePrice(sl, false);

  return (
    <div className="overlay" onClick={e => e.target === e.currentTarget && onClose()}>
      <div className="modal" style={{width:440,maxWidth:'95vw'}}>
        <h3>Modify — {trade.tradingsymbol}
          <span className="m" style={{fontWeight:400,fontSize:'0.75em',marginLeft:8}}>
            {trade.status}
          </span>
        </h3>
        <div style={{fontSize:'0.85em',color:'var(--muted)',marginBottom:14}}>
          {trade.direction} · Qty {trade.quantity}
          {trade.entry_price ? ` · Entry ₹${fmt(trade.entry_price)}` : ''}
          {trade.ltp ? ` · LTP ₹${fmt(trade.ltp)}` : ''}
        </div>

        {/* Trigger price + Qty — WAITING_ENTRY only */}
        {isWaiting && (
          <div className="form-row" style={{marginBottom:12}}>
            <div className="field" style={{marginBottom:0}}>
              <label>Trigger Price ₹</label>
              <input type="number" step="0.05" value={triggerPx}
                onChange={e=>setTriggerPx(e.target.value)} />
            </div>
            <div className="field" style={{marginBottom:0}}>
              <label>Quantity</label>
              <input type="number" min="1" value={qty}
                onChange={e=>setQty(e.target.value)} />
            </div>
          </div>
        )}

        {/* T/SL mode toggle */}
        <div className="field" style={{marginBottom:8}}>
          <label>Target &amp; SL — Input Mode</label>
          <div className="seg">
            {[['price','Price ₹'],['points','Points'],['pct','%']].map(([v,l]) => (
              <button key={v} className={`seg-btn ${mode===v?'active-gen':''}`}
                onClick={()=>switchMode(v)}>{l}</button>
            ))}
          </div>
        </div>

        {/* EOD Check SL mode switcher */}
        <div className="field" style={{marginBottom:8}}>
          <label style={{display:'flex',alignItems:'center',gap:6}}>
            <svg width="13" height="13" viewBox="0 0 12 12" fill="none"
              stroke="currentColor" strokeWidth="1.5" strokeLinecap="round"
              aria-hidden="true">
              <circle cx="6" cy="6" r="5"/>
              <line x1="6" y1="2.5" x2="6" y2="6"/>
              <line x1="6" y1="6" x2="9" y2="7.5"/>
            </svg>
            SL Check Mode
          </label>
          <div className="seg">
            <button className={`seg-btn ${!eodEnabled?'active-gen':''}`}
              onClick={()=>setEodEnabled(false)}>
              Intraday (live)
            </button>
            <button className={`seg-btn ${eodEnabled?'active-gen':''}`}
              onClick={()=>setEodEnabled(true)}
              title="SL will not trigger intraday. Checked once at the configured time every trading day.">
              EOD check
            </button>
          </div>
        </div>

        {/* EOD time input — visible only when EOD check mode is active */}
        {eodEnabled && (
          <div className="field" style={{marginBottom:8}}>
            <label style={{display:'flex',alignItems:'center',gap:6}}>
              Check at (IST) — repeats daily
            </label>
            <input type="time" value={eodTime} onChange={e=>setEodTime(e.target.value)}
              style={{fontFamily:'var(--font-mono,monospace)'}} />
            <div style={{fontSize:'0.72em',color:'var(--muted)',marginTop:3}}>
              Target still triggers intraday — only SL is suspended until this time.
            </div>
          </div>
        )}

        <div className="form-row" style={{marginBottom:4}}>
          <div className="field" style={{marginBottom:0}}>
            <label>Target {mode==='price'?'₹':mode==='pct'?'%':'(pts)'}</label>
            <input type="number" step={mode==='pct'?'0.1':'0.05'} min="0"
              value={target} onChange={e=>setTarget(e.target.value)}
              placeholder={mode==='price'
                ? (trade.target_price ? `current: ${fmt(trade.target_price)}` : 'none')
                : mode==='pct' ? 'e.g. 3' : 'e.g. 50'} />
          </div>
          <div className="field" style={{marginBottom:0}}>
            <label>Stop Loss {mode==='price'?'₹':mode==='pct'?'%':'(pts)'}</label>
            <input type="number" step={mode==='pct'?'0.1':'0.05'} min="0"
              value={sl} onChange={e=>setSl(e.target.value)}
              placeholder={mode==='price'
                ? (trade.sl_price ? `current: ${fmt(trade.sl_price)}` : 'none')
                : mode==='pct' ? 'e.g. 1.5' : 'e.g. 25'} />
          </div>
        </div>

        {/* Resolved price preview for points/% mode */}
        {(tgtCalc || slCalc) && mode !== 'price' && (
          <div style={{display:'flex',gap:16,marginBottom:10,fontSize:'12px',color:'var(--muted)'}}>
            {tgtCalc && <span>Target → <span style={{color:'var(--green)',fontWeight:600}}>₹{fmt(tgtCalc)}</span></span>}
            {slCalc  && <span>SL → <span style={{color:'var(--red)',fontWeight:600}}>₹{fmt(slCalc)}</span></span>}
            <span style={{flexBasis:'100%',opacity:0.8}}>
              {mode==='pct'?'%':'points'} of {isWaiting ? 'trigger' : 'avg buy'} ₹{fmt(isWaiting ? (parseFloat(triggerPx)||refPrice) : refPrice)}
            </span>
          </div>
        )}

        {/* Entry order type — WAITING_ENTRY only. Saved on UPDATE; used by Fire Now too. */}
        {isWaiting && (
          <div style={{borderTop:'1px solid var(--border)',paddingTop:12,marginTop:4}}>
            <div style={{fontSize:'0.78em',color:'var(--muted)',marginBottom:8,fontWeight:600,textTransform:'uppercase',letterSpacing:'0.05em'}}>
              Entry Order Type
            </div>
            <div style={{fontSize:'0.75em',color:'var(--muted)',marginBottom:8,marginTop:-4}}>
              Applies on auto-trigger and Fire Now. UPDATE saves this to the pending trade.
            </div>
            <div className="seg" style={{marginBottom:isFireLimit?10:0}}>
              {[['MARKET_PROTECTION','Market Protection'],['LIMIT','Limit']].map(([v,l])=>(
                <button key={v} className={`seg-btn ${fireOrderType===v?'active-gen':''}`}
                  onClick={()=>setFireOrderType(v)}>{l}</button>
              ))}
            </div>
            {isFireLimit && (
              <div className="field" style={{marginBottom:0,marginTop:8}}>
                <label>Limit Price ₹</label>
                <input type="number" step="0.05" value={firePrice}
                  onChange={e=>setFirePrice(e.target.value)}
                  placeholder={triggerPx ? `default: ${triggerPx}` : 'e.g. 1193.00'} />
              </div>
            )}
          </div>
        )}

        {err && <div className="error-msg">{err}</div>}

        <div className="modal-actions">
          <button className="btn btn-sm" onClick={onClose} disabled={busy}>Cancel</button>
          {isWaiting && (
            <button className="btn btn-sm btn-sell" disabled={busy}
              onClick={()=>{ if(confirm(`Fire ${trade.tradingsymbol} entry order now as ${fireOrderType.replace('_',' ')}?`)) submit(true); }}>
              {busy ? '⚡ Firing…' : '⚡ Fire Now'}
            </button>
          )}
          <button className="btn btn-sm btn-primary" disabled={busy} onClick={()=>submit(false)}>{busy ? 'Updating…' : 'Update'}</button>
        </div>
      </div>
    </div>
  );
}

/* ─────────────────── Partial Order Modal (Buy / Sell) ─────────────────── */
function PartialExitModal({ trade, onClose, onDone }) {
  const [direction, setDirection] = useState('exit');   // 'exit' | 'buy'
  const [orderType, setOrderType] = useState('MARKET_PROTECTION');
  const [qty,  setQty]  = useState('');
  const [price, setPrice] = useState('');
  const [err,  setErr]  = useState('');
  // [2026-08-23 FIX] busy guard against double-submission (see ModifyModal comment).
  const [busy, setBusy] = useState(false);

  const isBuy   = direction === 'buy';
  const isLimit = orderType === 'LIMIT';

  const submit = async () => {
    if (busy) return;
    setErr('');
    const q = parseInt(qty);
    if (!q || q <= 0) { setErr('Enter a valid quantity.'); return; }
    if (isLimit && (!price || parseFloat(price) <= 0)) { setErr('Enter a limit price.'); return; }
    setBusy(true);
    try {
      const body = {
        quantity:   q,
        order_type: orderType,
        price:      isLimit ? parseFloat(price) : undefined,
      };
      if (isBuy) {
        await api('POST', `/api/trade/${trade.id}/partial-buy`, body);
      } else {
        await api('POST', `/api/trade/${trade.id}/partial-exit`, body);
      }
      onDone();
    } catch(e) { setErr(e.message); }
    finally { setBusy(false); }
  };

  const tabStyle = (active) => ({
    flex: 1, padding: '7px 0', border: 'none', borderRadius: 6, cursor: 'pointer', fontWeight: 600,
    background: active ? (isBuy ? 'var(--green)' : 'var(--red)') : 'var(--bg2)',
    color: active ? '#fff' : 'var(--muted)',
  });

  return (
    <div className="overlay" onClick={e => e.target === e.currentTarget && onClose()}>
      <div className="modal">
        <h3>Partial Order — {trade.tradingsymbol}</h3>
        <div style={{fontSize:'0.85em',color:'var(--muted)',marginBottom:12}}>
          Current qty: <strong>{trade.quantity}</strong> · Direction: <strong>{trade.direction}</strong>
        </div>

        {/* Direction toggle */}
        <div style={{display:'flex',gap:6,marginBottom:14}}>
          <button style={tabStyle(direction==='exit')} onClick={()=>setDirection('exit')}>
            {/* [2026-10-29] side follows the trade — a short is exited with a BUY (execute_manual_exit) */}
            ▼ Partial Exit ({trade.direction === 'SELL' ? 'Buy' : 'Sell'})
          </button>
          <button style={tabStyle(direction==='buy')} onClick={()=>setDirection('buy')}>
            ▲ Add to Position ({trade.direction === 'SELL' ? 'Sell' : 'Buy'})
          </button>
        </div>

        {/* Order type */}
        <div className="field">
          <label>Order Type</label>
          <select value={orderType} onChange={e=>setOrderType(e.target.value)}>
            <option value="MARKET_PROTECTION">Market (with Protection)</option>
            <option value="LIMIT">Limit</option>
          </select>
        </div>

        {/* Qty */}
        <div className="field">
          <label>{isBuy ? 'Add Quantity' : 'Exit Quantity'}</label>
          <input type="number" min="1" max={isBuy ? undefined : trade.quantity}
            value={qty} onChange={e=>setQty(e.target.value)}
            placeholder={isBuy ? 'e.g. 10' : `1 – ${trade.quantity}`} />
        </div>

        {/* Limit price */}
        {isLimit && (
          <div className="field">
            <label>Limit Price ₹</label>
            <input type="number" step="0.05" value={price} onChange={e=>setPrice(e.target.value)} placeholder="e.g. 258.50" />
          </div>
        )}

        {err && <div className="error-msg">{err}</div>}
        <div className="modal-actions">
          <button className="btn btn-sm" onClick={onClose} disabled={busy}>Cancel</button>
          <button
            className={`btn btn-sm ${isBuy ? 'btn-primary' : 'btn-sell'}`}
            onClick={submit}
            disabled={busy}
          >
            {busy ? 'Placing…' : (isBuy ? `Add ${qty||'—'} Qty` : `Exit ${qty||'—'} Qty`)}
          </button>
        </div>
      </div>
    </div>
  );
}

/* ─────────────────── TSL Modal ─────────────────── */
function TslModal({ trade, onClose, onDone }) {
  const [offset, setOffset] = useState(trade.trailing_sl_offset != null ? String(trade.trailing_sl_offset) : '');
  const [err, setErr] = useState('');
  // [2026-08-23 FIX] busy guard against double-submission (see ModifyModal comment).
  const [busy, setBusy] = useState(false);
  const submit = async () => {
    if (busy) return;
    setErr('');
    setBusy(true);
    try {
      await api('POST', `/api/trade/${trade.id}/trailing-sl`, { offset: parseFloat(offset) });
      onDone();
    } catch(e) { setErr(e.message); }
    finally { setBusy(false); }
  };
  return (
    <div className="overlay" onClick={e => e.target === e.currentTarget && onClose()}>
      <div className="modal">
        <h3>Trailing SL — {trade.tradingsymbol}</h3>
        <div style={{fontSize:'0.85em',color:'var(--muted)',marginBottom:14}}>
          Current TSL: {trade.trailing_sl_price != null ? inr(trade.trailing_sl_price) : '—'} · Offset: {trade.trailing_sl_offset != null ? inr(trade.trailing_sl_offset) : '—'}
        </div>
        <div className="field"><label>Trail Offset ₹</label><input type="number" step="0.05" value={offset} onChange={e=>setOffset(e.target.value)} placeholder="e.g. 5.00" /></div>
        {err && <div className="error-msg">{err}</div>}
        <div className="modal-actions">
          <button className="btn btn-sm" onClick={onClose} disabled={busy}>Cancel</button>
          <button className="btn btn-sm btn-primary" onClick={submit} disabled={busy}>{busy ? 'Setting…' : 'Set TSL'}</button>
        </div>
      </div>
    </div>
  );
}

/* ─────────────────── Holdings Track Modal ─────────────────── */
function TrackModal({ holding, onClose, onDone }) {
  const avg = holding.avg_price || 0;
  // Live LTP from WebSocket — falls back to the REST snapshot in the holding prop.
  // The instrument token is already subscribed at this point (either via the Holdings
  // tab load or via the startup reconciliation token-seeding block).
  const ltps    = useLtpMap();
  const liveLtp = (liveTickKey(holding) && ltps[String(liveTickKey(holding))]) ?? holding.ltp;

  const [mode,   setMode]   = useState('price'); // 'price' | 'points' | 'pct'
  const [target, setTarget] = useState('');
  const [sl,     setSl]     = useState('');
  // Exit-now section
  const [exitDir,   setExitDir]   = useState('SELL');
  const [exitType,  setExitType]  = useState('MARKET');
  const totalSellable = (holding.total_quantity || 0) || ((holding.quantity||0) + (holding.t1_quantity||0));
  const [exitQty,   setExitQty]   = useState(String(totalSellable));
  const [exitPrice, setExitPrice] = useState('');
  const [err, setErr] = useState('');
  // [2026-08-23 FIX] busy guard against double-submission — separate per action
  // ('monitor' | 'exit') since Start Monitoring and the Exit-now order are
  // independent operations, but each still needs to block its own re-click.
  const [busyAction, setBusyAction] = useState(null);
  const busy = busyAction !== null;

  const resolvePrice = (val, isTarget) => {
    if (!val) return null;
    const v = parseFloat(val);
    if (!v || isNaN(v)) return null;
    if (mode === 'price') return v;
    if (!avg) return null;
    // For holdings, avg_price is the reference (cost basis)
    if (mode === 'points') return isTarget ? avg + v : avg - v;
    return isTarget ? avg * (1 + v/100) : avg * (1 - v/100);
  };

  const tgtCalc = resolvePrice(target, true);
  const slCalc  = resolvePrice(sl, false);

  const monitor = async () => {
    if (busy) return;
    setErr('');
    setBusyAction('monitor');
    try {
      await api('POST', '/api/holdings/monitor', {
        tradingsymbol:    holding.tradingsymbol,
        exchange:         holding.exchange,
        // MTF holdings come back from Zerodha as product="CNC" — but orders must use "MTF"
        product:          holding.mtf_quantity > 0 ? 'MTF' : (holding.product || 'CNC'),
        quantity:         holding.total_quantity || holding.quantity || 1, // include T1
        avg_price:        avg,
        target_price:     tgtCalc,
        sl_price:         slCalc,
        broker:           holding.broker || null,
        // Pass the API-supplied security_id directly for Dhan holdings.
        // Dhan's holdings endpoint returns the authoritative securityId (e.g. 1510401
        // for AXISBANK). This avoids the scrip master CSV lookup which may return a
        // stale/mismatched value (e.g. 5900) causing the wrong instrument to be
        // subscribed on the Dhan MarketFeed → broken SL/target monitoring.
        instrument_token: holding.security_id ? parseInt(holding.security_id) : (holding.instrument_token || null),
      });
      onDone();
    } catch(e) { setErr(e.message); }
    finally { setBusyAction(null); }
  };

  const exitNow = async () => {
    if (busy) return;
    setErr('');
    const q = parseInt(exitQty);
    if (!q || q <= 0) { setErr('Enter a valid quantity.'); return; }
    if (exitDir === 'SELL' && q > totalSellable) {
      setErr(`Max sellable: ${totalSellable} (${holding.quantity||0} settled + ${holding.t1_quantity||0} T1)`); return;
    }
    if (exitType === 'LIMIT' && !exitPrice) { setErr('Enter a limit price.'); return; }
    setBusyAction('exit');
    try {
      await api('POST', '/api/holdings/exit', {
        tradingsymbol: holding.tradingsymbol,
        exchange:      holding.exchange,
        product:       holding.mtf_quantity > 0 ? 'MTF' : (holding.product || 'CNC'),
        quantity:      q,
        direction:     exitDir,
        order_type:    exitType,
        price:         exitType === 'LIMIT' ? parseFloat(exitPrice) : null,
        ltp:           liveLtp || null,   // market-protection reference price
        broker:        holding.broker || null,
      });
      onDone();
    } catch(e) { setErr(e.message); }
    finally { setBusyAction(null); }
  };

  return (
    <div className="overlay" onClick={e => e.target === e.currentTarget && onClose()}>
      <div className="modal" style={{width:460,maxWidth:'95vw'}}>
        <h3>Track — {holding.tradingsymbol}</h3>
        <div style={{fontSize:'0.85em',color:'var(--muted)',marginBottom:14}}>
          Settled {holding.quantity} · Avg ₹{fmt(avg)} · LTP ₹{fmt(liveLtp)}
          {holding.t1_quantity > 0 && <span style={{color:'var(--yellow)',marginLeft:6}}>+{holding.t1_quantity} T1</span>}
        </div>

        {/* ── T/SL section ── */}
        <div style={{fontWeight:600,fontSize:'0.8em',color:'var(--muted)',textTransform:'uppercase',letterSpacing:'0.06em',marginBottom:8}}>
          Monitor — Target &amp; Stop Loss
        </div>
        <div className="field" style={{marginBottom:8}}>
          <label>Input Mode</label>
          <div className="seg">
            {[['price','Price ₹'],['points','Points'],['pct','%']].map(([v,l]) => (
              <button key={v} className={`seg-btn ${mode===v?'active-gen':''}`}
                onClick={()=>{ setMode(v); setTarget(''); setSl(''); }}>{l}</button>
            ))}
          </div>
        </div>
        <div className="form-row" style={{marginBottom:4}}>
          <div className="field" style={{marginBottom:0}}>
            <label>Target {mode==='price'?'₹':mode==='pct'?'%':'(pts from avg)'}</label>
            <input type="number" step={mode==='pct'?'0.1':'0.05'} min="0" value={target}
              onChange={e=>setTarget(e.target.value)}
              placeholder={mode==='price'?'e.g. 2500':mode==='pct'?'e.g. 10':'e.g. 50'} />
          </div>
          <div className="field" style={{marginBottom:0}}>
            <label>Stop Loss {mode==='price'?'₹':mode==='pct'?'%':'(pts from avg)'}</label>
            <input type="number" step={mode==='pct'?'0.1':'0.05'} min="0" value={sl}
              onChange={e=>setSl(e.target.value)}
              placeholder={mode==='price'?'e.g. 2200':mode==='pct'?'e.g. 5':'e.g. 30'} />
          </div>
        </div>
        {(tgtCalc || slCalc) && mode !== 'price' && (
          <div style={{display:'flex',gap:16,marginBottom:10,fontSize:'12px',color:'var(--muted)'}}>
            {tgtCalc && <span>Target → <span style={{color:'var(--green)',fontWeight:600}}>₹{fmt(tgtCalc)}</span></span>}
            {slCalc  && <span>SL → <span style={{color:'var(--red)',fontWeight:600}}>₹{fmt(slCalc)}</span></span>}
          </div>
        )}
        <div style={{marginBottom:16}}>
          <button className="btn btn-sm btn-primary" style={{width:'100%'}} onClick={monitor} disabled={busy}>
            {busyAction === 'monitor' ? 'Starting…' : 'Start Monitoring'}
          </button>
        </div>

        {/* ── Exit / Add section ── */}
        <div style={{borderTop:'1px solid var(--border)',paddingTop:14,marginBottom:8}}>
          <div style={{fontWeight:600,fontSize:'0.8em',color:'var(--muted)',textTransform:'uppercase',letterSpacing:'0.06em',marginBottom:8}}>
            Place Order Now
          </div>
          <div className="form-row" style={{marginBottom:10}}>
            <div className="field" style={{marginBottom:0}}>
              <label>Direction</label>
              <div className="seg">
                <button className={`seg-btn ${exitDir==='BUY'?'active-buy':''}`} onClick={()=>setExitDir('BUY')}>BUY</button>
                <button className={`seg-btn ${exitDir==='SELL'?'active-sell':''}`} onClick={()=>setExitDir('SELL')}>SELL</button>
              </div>
            </div>
            <div className="field" style={{marginBottom:0}}>
              <label>Order Type</label>
              <div className="seg">
                <button className={`seg-btn ${exitType==='MARKET'?'active-gen':''}`} onClick={()=>setExitType('MARKET')}>MKT</button>
                <button className={`seg-btn ${exitType==='LIMIT'?'active-gen':''}`} onClick={()=>setExitType('LIMIT')}>LMT</button>
              </div>
            </div>
          </div>
          <div className="form-row" style={{marginBottom:8}}>
            <div className="field" style={{marginBottom:0}}>
              <label>Qty</label>
              <input type="number" min="1" value={exitQty} onChange={e=>setExitQty(e.target.value)} />
            </div>
            {exitType === 'LIMIT' && (
              <div className="field" style={{marginBottom:0}}>
                <label>Limit Price ₹</label>
                <input type="number" step="0.05" value={exitPrice} onChange={e=>setExitPrice(e.target.value)} placeholder={fmt(liveLtp)} />
              </div>
            )}
          </div>
        </div>

        {err && <div className="error-msg">{err}</div>}
        <div className="modal-actions">
          <button className="btn btn-sm" onClick={onClose} disabled={busy}>Close</button>
          <button className={`btn btn-sm ${exitDir==='SELL'?'btn-sell':'btn-buy'}`} onClick={exitNow} disabled={busy}>
            {busyAction === 'exit' ? 'Placing…' : `${exitDir} ${exitQty||'—'} ${exitType==='LIMIT'&&exitPrice?`@ ₹${exitPrice}`:'Market'}`}
          </button>
        </div>
      </div>
    </div>
  );
}

/* ─────────────────── Holdings Order Modal (BUY or SELL, supports T1/BTST) ─────────────────── */
function HoldingOrderModal({ holding, onClose, onDone }) {
  const [direction,  setDirection]  = useState('SELL');
  const [orderType,  setOrderType]  = useState('MARKET');
  const [qty,        setQty]        = useState('');
  const [price,      setPrice]      = useState('');
  const [err,        setErr]        = useState('');
  // [2026-08-23 FIX] busy guard against double-submission (see ModifyModal comment).
  const [busy,       setBusy]       = useState(false);
  // Live LTP for market-protection price reference and limit placeholder
  const ltps    = useLtpMap();
  const liveLtp = (liveTickKey(holding) && ltps[String(liveTickKey(holding))]) ?? holding.ltp;

  const settledQty = holding.quantity      || 0;
  const t1Qty      = holding.t1_quantity   || 0;
  const maxSell    = holding.total_quantity || (settledQty + t1Qty); // settled + T1 both sellable

  // How much of entered qty comes from T1 (BTST)
  const q          = parseInt(qty) || 0;
  const btst       = direction === 'SELL' ? Math.max(0, q - settledQty) : 0;

  const submit = async () => {
    if (busy) return;
    setErr('');
    if (!q || q <= 0) { setErr('Enter a valid quantity.'); return; }
    if (direction === 'SELL' && q > maxSell) {
      setErr(`Max sellable: ${maxSell} (${settledQty} settled + ${t1Qty} T1)`); return;
    }
    if (orderType === 'LIMIT' && !price) { setErr('Enter a limit price.'); return; }
    setBusy(true);
    try {
      await api('POST', '/api/holdings/exit', {
        tradingsymbol: holding.tradingsymbol,
        exchange:      holding.exchange,
        // MTF holdings: Zerodha returns product="CNC" but exit must use "MTF"
        product:       holding.mtf_quantity > 0 ? 'MTF' : (holding.product || 'CNC'),
        quantity:      q,
        direction,
        order_type:    orderType,
        price:         orderType === 'LIMIT' ? parseFloat(price) : null,
        ltp:           liveLtp || null,   // market-protection reference price
        broker:        holding.broker || null,
      });
      onDone();
    } catch(e) { setErr(e.message); }
    finally { setBusy(false); }
  };

  return (
    <div className="overlay" onClick={e => e.target === e.currentTarget && onClose()}>
      <div className="modal">
        <h3>Order — {holding.tradingsymbol}</h3>
        <div style={{fontSize:'0.85em',color:'var(--muted)',marginBottom:14}}>
          Settled {settledQty}
          {t1Qty > 0 && <span style={{color:'var(--yellow)',marginLeft:6}}>+{t1Qty} T1</span>}
          {' · '}Avg ₹{fmt(holding.avg_price)} · LTP ₹{fmt(holding.ltp)}
        </div>

        <div className="form-row" style={{marginBottom:12}}>
          <div className="field" style={{marginBottom:0}}>
            <label>Direction</label>
            <div className="seg">
              <button className={`seg-btn ${direction==='BUY'?'active-buy':''}`} onClick={()=>setDirection('BUY')}>BUY</button>
              <button className={`seg-btn ${direction==='SELL'?'active-sell':''}`} onClick={()=>setDirection('SELL')}>SELL</button>
            </div>
          </div>
          <div className="field" style={{marginBottom:0}}>
            <label>Order Type</label>
            <div className="seg">
              <button className={`seg-btn ${orderType==='MARKET'?'active-gen':''}`} onClick={()=>setOrderType('MARKET')}>MKT</button>
              <button className={`seg-btn ${orderType==='LIMIT'?'active-gen':''}`} onClick={()=>setOrderType('LIMIT')}>LMT</button>
            </div>
          </div>
        </div>

        <div className="form-row" style={{marginBottom:8}}>
          <div className="field" style={{marginBottom:0}}>
            <label>
              {direction === 'SELL'
                ? `Quantity (max ${maxSell}: ${settledQty} settled${t1Qty>0?` + ${t1Qty} T1`:''})`
                : 'Quantity'}
            </label>
            <input type="number" min="1" max={direction==='SELL'?maxSell:undefined}
              value={qty} onChange={e=>setQty(e.target.value)}
              placeholder={direction==='SELL'?`1–${maxSell}`:'e.g. 10'} />
          </div>
          {orderType === 'LIMIT' && (
            <div className="field" style={{marginBottom:0}}>
              <label>Limit Price ₹</label>
              <input type="number" step="0.05" value={price}
                onChange={e=>setPrice(e.target.value)} placeholder={fmt(liveLtp)} />
            </div>
          )}
        </div>

        {direction === 'SELL' && btst > 0 && (
          <div style={{fontSize:'12px',color:'var(--yellow)',marginBottom:8,padding:'6px 8px',background:'var(--yellow-bg)',borderRadius:2}}>
            ⚠ BTST: {btst} of {q} shares from T1 (not yet settled). Zerodha may charge higher brokerage.
          </div>
        )}
        {direction === 'BUY' && (
          <div style={{fontSize:'12px',color:'var(--muted)',marginBottom:8}}>
            Adding to existing position (CNC).
          </div>
        )}

        {err && <div className="error-msg">{err}</div>}
        <div className="modal-actions">
          <button className="btn btn-sm" onClick={onClose} disabled={busy}>Cancel</button>
          <button className={`btn btn-sm ${direction==='SELL'?'btn-sell':'btn-buy'}`} onClick={submit} disabled={busy}>
            {busy ? 'Placing…' : `${direction} ${qty||'—'} ${orderType==='LIMIT'&&price?`@ ₹${price}`:'Market'}`}
          </button>
        </div>
      </div>
    </div>
  );
}

/* ─────────────────── Order Entry Tab ─────────────────── */
/* ─────────────────── Order Context (shared state for Form + Ticket panels) ── */

export { ModifyModal, PartialExitModal, TslModal, TrackModal, HoldingOrderModal };
