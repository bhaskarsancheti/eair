import { useState, useEffect, useCallback } from 'react';
import { fmt, inr, pnlEl, api, useLtpMap, usePrevCloseMap, liveDayPct, BrokerBadge, liveTickKey } from './utils';
import { TrackModal, HoldingOrderModal } from './TradeModals';
import { Chip, BrokerTag, RiskBar, Kpi, Tag } from './ui';
import { rupees } from './semantic';

function HoldingsTab() {
  const [holdings, setHoldings] = useState([]);
  const [tradeMap, setTradeMap] = useState({}); // "symbol:broker" → MONITORING trade
  const [modal, setModal]       = useState(null); // {type, holding}
  const [investTags, setInvestTags] = useState({}); // "SYMBOL:broker" → true
  // [2026-08-27 FIX / audit 2.10] toggleInvestment had no busy guard and no
  // error handling at all — a failed call was an unhandled promise rejection,
  // invisible to the user, and the checkbox just silently reverted to its
  // stale server-derived state. busyKeys tracks in-flight toggles per-holding
  // (not a single global flag, so toggling one holding doesn't block another).
  const [busyKeys, setBusyKeys] = useState(new Set());
  const [toggleErr, setToggleErr] = useState('');
  // [2026-09-02 FIX / Phase 7] The primary /api/holdings fetch below silently
  // swallowed a failure -- same "table freezes on stale data, nothing tells
  // the user" gap PositionsTab/OrdersTab/TradesTab had. The two secondary
  // lookups (externally-managed tags, trade map for the Monitor badge) stay
  // silent on purpose -- their rows still render correctly from a successful
  // /api/holdings fetch, they just lose some annotation, which is a much
  // milder failure than the holdings list itself going stale.
  const [loadErr, setLoadErr] = useState('');
  // View-only filters / sort (2026-10-29 revamp)
  const [hf, setHf]       = useState('all');      // all | monitored | investment | zerodha | dhan
  const [sortBy, setSort] = useState('default');  // default | value | pnl | day
  const [query, setQuery] = useState('');
  const ltps  = useLtpMap();       // real-time LTP keyed by instrument_token string
  const pcMap = usePrevCloseMap(); // { token(str) → prevClose } for accurate day %

  const load = useCallback(() => {
    api('GET', '/api/holdings')
      .then(r => { setHoldings(Array.isArray(r) ? r : []); setLoadErr(''); })
      .catch(() => setLoadErr('Could not refresh holdings — showing last known data.'));
    // Build "symbol:broker" → trade map for MONITORING trades (Zerodha + Dhan).
    api('GET', '/api/externally-managed').then(r => {
      const tags = {};
      // Include ALL externally-managed sources so we know the source when user clicks.
      // r.symbols is the correct API key — r.tags would be a compile error (B1 type guard)
      (Array.isArray(r) ? r : (r?.symbols || [])).forEach(t => {
        const key = `${(t.tradingsymbol||t.symbol||'').toUpperCase()}:${(t.broker||'zerodha').toLowerCase()}`;
        tags[key] = t.source || 'INVESTMENT';
      });
      setInvestTags(tags);
    }).catch(() => {});
    api('GET', '/api/trades').then(r => {
      const map = {};
      (Array.isArray(r) ? r : []).forEach(t => {
        if (t.status === 'MONITORING') {
          const key = `${t.tradingsymbol}:${(t.broker || 'zerodha').toLowerCase()}`;
          map[key] = t;
        }
      });
      setTradeMap(map);
    }).catch(() => {});
  }, []);

  // WS-first: listen for HOLDINGS_UPDATE push; REST is a 30 s fallback only.
  useEffect(() => {
    load();
    const lastWsRef = { current: 0 };
    const onWs = (e) => {
      const { data: h, tags: t } = e.detail || {};
      if (Array.isArray(h)) { setHoldings(h); setLoadErr(''); }
      if (Array.isArray(t)) {
        const tags = {};
        t.forEach(tag => {
          const key = `${(tag.tradingsymbol||tag.symbol||'').toUpperCase()}:${(tag.broker||'zerodha').toLowerCase()}`;
          tags[key] = tag.source || 'INVESTMENT';
        });
        setInvestTags(tags);
      }
      lastWsRef.current = Date.now();
    };
    window.addEventListener('holdings_update', onWs);
    const id = setInterval(() => {
      if (Date.now() - lastWsRef.current > 20000) load();
    }, 30000);
    return () => { clearInterval(id); window.removeEventListener('holdings_update', onWs); };
  }, [load]);

  if (!holdings.length) return <div className="empty">No holdings</div>;

  const toggleInvestment = async (h) => {
    const sym = h.tradingsymbol.toUpperCase();
    const brk = (h.broker || 'zerodha').toLowerCase();
    const key = `${sym}:${brk}`;
    if (busyKeys.has(key)) return;
    setBusyKeys(prev => new Set(prev).add(key));
    setToggleErr('');
    try {
      // [FIX] Check the actual source value, not just truthiness.
      // GHOST_DETECT means auto-tagged by drift loop — NOT user-set as investment.
      // Only DELETE when it's already INVESTMENT or PLEDGED (user-set).
      // For GHOST_DETECT (or untagged), POST to create/upgrade to INVESTMENT.
      const src = investTags[key];
      if (src === 'INVESTMENT' || src === 'PLEDGED') {
        await api('DELETE', `/api/holdings/mark-investment?symbol=${sym}&broker=${brk}`);
      } else {
        await api('POST', '/api/holdings/mark-investment', { symbol: sym, broker: brk, type: 'INVESTMENT' });
      }
      load();
    } catch (e) {
      setToggleErr(`${sym}: ${e.message}`);
    } finally {
      setBusyKeys(prev => { const next = new Set(prev); next.delete(key); return next; });
    }
  };

  // Compute totals using live LTP where available
  const totalPnl = holdings.reduce((s, h) => {
    const liveLtp = (liveTickKey(h) && ltps[String(liveTickKey(h))]) ?? h.ltp;
    const pnl = liveLtp ? (liveLtp - h.avg_price) * h.total_quantity : (h.pnl || 0);
    return s + pnl;
  }, 0);
  const totalInvested = holdings.reduce((s, h) => s + (h.invested_value ?? (h.avg_price * h.total_quantity)), 0);
  const totalCurrent  = holdings.reduce((s, h) => {
    const liveLtp = (liveTickKey(h) && ltps[String(liveTickKey(h))]) ?? h.ltp;
    return s + (liveLtp ? liveLtp * h.total_quantity : (h.current_value || 0));
  }, 0);

  // ── One view-model per holding (same formulas as before) ──
  const rows = holdings.map(h => {
    const liveLtp    = (liveTickKey(h) && ltps[String(liveTickKey(h))]) ?? h.ltp;
    const livePnl    = liveLtp ? (liveLtp - h.avg_price) * h.total_quantity : (h.pnl || 0);
    const invested   = h.invested_value ?? (h.avg_price * h.total_quantity);
    const currentVal = liveLtp ? liveLtp * h.total_quantity : (h.current_value || 0);
    const hBroker    = (h.broker || 'zerodha').toLowerCase();
    const key        = `${h.tradingsymbol.toUpperCase()}:${hBroker}`;
    const mon        = tradeMap[`${h.tradingsymbol}:${hBroker}`];
    // Net % = (LTP - avg) / avg * 100 — matches Zerodha's "Net chg." column
    const netPct     = h.avg_price > 0 ? (liveLtp - h.avg_price) / h.avg_price * 100 : 0;
    // Day % = (LTP - prev_close) / prev_close * 100 — matches Zerodha's "Day chg." column
    const hpc        = pcMap[String(liveTickKey(h))];
    const dayPct     = liveDayPct(liveLtp, hpc) ?? (h.day_change_pct || 0);
    const prevClose  = hpc || (liveLtp && dayPct > -100 ? liveLtp / (1 + dayPct / 100) : null);
    const dayPnl     = (liveLtp && prevClose) ? (liveLtp - prevClose) * h.total_quantity : 0;
    const tagSrc     = investTags[key];
    const isInvest   = ['INVESTMENT','PLEDGED'].includes(tagSrc);
    return { h, liveLtp, livePnl, invested, currentVal, hBroker, key, mon, netPct, dayPct, dayPnl, tagSrc, isInvest };
  });
  const totalDay = rows.reduce((a, r) => a + r.dayPnl, 0);
  const brokersPresent = [...new Set(rows.map(r => r.hBroker))];
  const q = query.trim().toUpperCase();
  let view = rows.filter(r =>
    (hf === 'all' || (hf === 'monitored' && r.mon) || (hf === 'investment' && r.isInvest) || r.hBroker === hf) &&
    (!q || r.h.tradingsymbol.toUpperCase().includes(q)));
  if (sortBy === 'value') view = [...view].sort((a, b) => b.currentVal - a.currentVal);
  if (sortBy === 'pnl')   view = [...view].sort((a, b) => b.livePnl - a.livePnl);
  if (sortBy === 'day')   view = [...view].sort((a, b) => b.dayPct - a.dayPct);
  const maxVal = Math.max(1, ...rows.map(r => r.currentVal));
  const pnlPct = totalInvested > 0 ? totalPnl / totalInvested * 100 : 0;
  const cls = (x) => (x > 0 ? 'rv-pos' : x < 0 ? 'rv-neg' : '');
  const qtyCell = (h) => h.mtf_quantity > 0 ? h.mtf_quantity : h.is_pledged ? h.collateral_quantity : (h.quantity > 0 ? h.quantity : '—');

  const tagsFor = (r) => (
    <>
      {r.mon && <Tag tone="run" title="Terminal is watching SL / target for this holding">MONITORED</Tag>}
      {r.isInvest && <Tag tone="hold" title="Marked as investment — drift alerts silenced">INVESTMENT</Tag>}
      {r.tagSrc && !r.isInvest && <Tag tone="outline" title={`Externally managed (${r.tagSrc})`}>{r.tagSrc === 'GHOST_DETECT' ? 'EXTERNAL' : r.tagSrc}</Tag>}
      {r.h.mtf_quantity > 0 && <Tag tone="buy">MTF</Tag>}
      {r.h.is_pledged && <Tag tone="hold">PLEDGED</Tag>}
    </>
  );
  const actionsFor = (r) => (
    <div className="actions">
      <button className="rv-btn" onClick={()=>setModal({type:'track',holding:r.h})}>Track</button>
      <button className="rv-btn" onClick={()=>setModal({type:'order',holding:r.h})}>Order</button>
      <label className="rv-check" style={{fontSize:11.5,color:'var(--muted)',marginLeft:4}}
             title="Mark as a long-term investment (drift alerts silenced)">
        <input type="checkbox" checked={r.isInvest} disabled={busyKeys.has(r.key)} onChange={()=>toggleInvestment(r.h)} />
        Investment
      </label>
    </div>
  );

  return (
    <div className="rv-holdings">
      {loadErr && (
        <div style={{
          padding:'6px 12px', borderRadius:6, fontSize:'12.5px',
          border:'1px solid var(--wait)', background:'var(--wait-bg)', color:'var(--text)',
        }}>
          ⚠ {loadErr}
        </div>
      )}

      <div className="rv-kpis rv-hkpis">
        <Kpi label="Invested" value={rupees(totalInvested, { decimals: 0 })} sub={`${holdings.length} holdings`} />
        <Kpi label="Current value" value={rupees(totalCurrent, { decimals: 0 })} valueClass={cls(totalCurrent - totalInvested)} />
        <Kpi label="Total P&L" value={<>{rupees(totalPnl, { sign: true, decimals: 0 })} <small className={cls(totalPnl)}>{pnlPct >= 0 ? '+' : ''}{pnlPct.toFixed(2)}%</small></>}
             valueClass={cls(totalPnl)} />
        <Kpi label="Today" value={rupees(totalDay, { sign: true, decimals: 0 })} valueClass={cls(totalDay)}
             title="Change since previous close, live" />
        <Kpi label="By broker" value={<span style={{display:'flex',gap:6,marginTop:4}}>
              {brokersPresent.map(b => <span key={b} className={`rv-tag brk ${b === 'dhan' ? 'd' : 'z'}`}>{b === 'dhan' ? 'Dhan' : 'Zerodha'} {rows.filter(r => r.hBroker === b).length}</span>)}
            </span>}
             sub={`${rows.filter(r => r.mon).length} monitored · ${rows.filter(r => r.isInvest).length} investment`} />
      </div>

      <div className="rv-toolbar">
        <div className="rv-chips">
          <Chip on={hf === 'all'} count={rows.length} onClick={() => setHf('all')}>All</Chip>
          <Chip on={hf === 'monitored'} count={rows.filter(r => r.mon).length} dot="run" onClick={() => setHf('monitored')}>Monitored</Chip>
          <Chip on={hf === 'investment'} count={rows.filter(r => r.isInvest).length} dot="hold" onClick={() => setHf('investment')}>Investment</Chip>
          {brokersPresent.length > 1 && brokersPresent.map(b => (
            <Chip key={b} on={hf === b} onClick={() => setHf(hf === b ? 'all' : b)}>{b === 'dhan' ? 'Dhan' : 'Zerodha'}</Chip>
          ))}
        </div>
        <input className="rv-input rv-search" placeholder="Search symbol…" value={query} onChange={e => setQuery(e.target.value)} aria-label="Search holdings" />
        <span style={{flex:1}} />
        <span className="rv-muted" style={{fontSize:11.5}}>Sort</span>
        <div className="rv-seg sm" role="group" aria-label="Sort holdings" style={{width:260}}>
          {[['default','Default'],['value','Value'],['pnl','P&L'],['day','Day %']].map(([v,l]) => (
            <button key={v} type="button" className={sortBy === v ? 'on' : ''} onClick={() => setSort(v)}>{l}</button>
          ))}
        </div>
      </div>

      {toggleErr && <div className="error-msg" style={{margin:0}}>{toggleErr}</div>}

      <section className="rv-card rv-tablecard" style={{flex:'1 1 auto',minHeight:0}}>
      <div className="tbl-wrap holdings-tbl-wrap rv-mtable rv-htable" style={{flex:1}}>
        <table>
          <thead><tr>
            <th>Instrument</th><th className="r-al">Qty</th><th className="r-al hide-laptop">Avg</th><th className="r-al">LTP</th>
            <th className="r-al">Day</th><th className="r-al">P&amp;L</th><th className="r-al hide-laptop">Value</th><th className="hide-laptop">Share</th>
            <th className="hide-mobile">Stop ← → Target</th><th className="hide-mobile">Tags</th><th></th>
          </tr></thead>
          <tbody>
            {view.map(r => (
              <tr key={`${r.h.tradingsymbol}:${r.hBroker}`}>
                <td>
                  <span style={{display:'inline-flex',alignItems:'center',gap:6}}>
                    <b>{r.h.tradingsymbol}</b>
                    <BrokerTag broker={r.hBroker} short />
                  </span>
                </td>
                <td className="r-al rv-num">
                  {qtyCell(r.h)}
                  {!r.h.mtf_quantity && !r.h.is_pledged && r.h.t1_quantity > 0 && <div className="rv-sub" style={{color:'var(--wait)'}} title="T1 — bought, not yet in demat">+{r.h.t1_quantity} T1</div>}
                </td>
                <td className="r-al rv-num hide-laptop">{fmt(r.h.avg_price)}</td>
                <td className="r-al rv-num"><b>{fmt(r.liveLtp)}</b></td>
                <td className={`r-al rv-num ${cls(r.dayPct)}`}>
                  {r.dayPct >= 0 ? '+' : ''}{fmt(r.dayPct, 2)}%
                  <div className="rv-sub">{r.dayPnl >= 0 ? '+' : ''}{fmt(r.dayPnl)}</div>
                </td>
                <td className={`r-al rv-num ${cls(r.livePnl)}`}>
                  <b>{r.livePnl >= 0 ? '+' : ''}{fmt(r.livePnl)}</b>
                  <div className="rv-sub">{r.netPct >= 0 ? '+' : ''}{fmt(r.netPct, 2)}%</div>
                </td>
                <td className="r-al rv-num hide-laptop" title={`Invested ₹${fmt(r.invested)} · current ₹${fmt(r.currentVal)}`}>{fmt(r.currentVal, 0)}</td>
                <td className="hide-laptop">
                  <span className="rv-share">
                    <span className="rv-share-track"><i className={r.hBroker === 'dhan' ? 'd' : ''} style={{width: `${Math.max(2, r.currentVal / maxVal * 100)}%`}} /></span>
                    <span>{totalCurrent > 0 ? (r.currentVal / totalCurrent * 100).toFixed(0) : 0}%</span>
                  </span>
                </td>
                <td className="hide-mobile">
                  {r.mon ? <RiskBar direction={r.mon.direction || "BUY"} entry={r.mon.entry_price ?? r.h.avg_price} ltp={r.liveLtp}
                                    sl={r.mon.sl_price} tsl={r.mon.trailing_sl_price} target={r.mon.target_price} />
                         : <span className="rv-muted" style={{fontSize:11}}>—</span>}
                </td>
                <td className="hide-mobile"><span style={{display:'inline-flex',gap:4,flexWrap:'wrap'}}>{tagsFor(r)}</span></td>
                <td>{actionsFor(r)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {view.length === 0 && <div className="rv-muted" style={{padding:16,fontSize:12.5}}>No holdings match this filter.</div>}
      </div>
      </section>

      {/* ── Mobile card view (replaces table on ≤768px) ── */}
      <div className="holdings-cards-mobile">
        {view.map(r => (
          <div key={`${r.h.tradingsymbol}:${r.hBroker}`} className="holding-card-mobile">
            <div style={{display:'flex',justifyContent:'space-between',alignItems:'flex-start',marginBottom:8,gap:8}}>
              <div style={{display:'flex',alignItems:'center',gap:5,flexWrap:'wrap'}}>
                <b>{r.h.tradingsymbol}</b><BrokerTag broker={r.hBroker} short />{tagsFor(r)}
              </div>
              <b className={`rv-num ${cls(r.livePnl)}`}>{rupees(r.livePnl, { sign: true, decimals: 2 })}</b>
            </div>
            <div style={{display:'grid',gridTemplateColumns:'repeat(4,1fr)',gap:'6px 8px',marginBottom:8}}>
              <div><div className="card-field-label">Qty</div><div className="card-field-value rv-num">{qtyCell(r.h)}</div></div>
              <div><div className="card-field-label">Avg</div><div className="card-field-value rv-num">{fmt(r.h.avg_price)}</div></div>
              <div><div className="card-field-label">LTP</div><div className="card-field-value rv-num">{fmt(r.liveLtp)}</div></div>
              <div><div className="card-field-label">Day</div><div className={`card-field-value rv-num ${cls(r.dayPct)}`}>{r.dayPct >= 0 ? '+' : ''}{fmt(r.dayPct,2)}%</div></div>
            </div>
            {r.mon && <div style={{marginBottom:8}}><RiskBar direction={r.mon.direction || "BUY"} entry={r.mon.entry_price ?? r.h.avg_price} ltp={r.liveLtp}
                          sl={r.mon.sl_price} tsl={r.mon.trailing_sl_price} target={r.mon.target_price} width="100%" /></div>}
            {actionsFor(r)}
          </div>
        ))}
      </div>

      {modal?.type === 'track' && <TrackModal holding={modal.holding} onClose={()=>setModal(null)} onDone={()=>{setModal(null);load();}} />}
      {modal?.type === 'order' && <HoldingOrderModal holding={modal.holding} onClose={()=>setModal(null)} onDone={()=>{setModal(null);load();}} />}
    </div>
  );
}

/* ─────────────────── Orders Tab (Zerodha order book + trade history) ─────────────────── */

export { HoldingsTab };
