import React, { useState, useEffect, useCallback } from 'react';
import { inr, pill, dirPill, api, fmt } from './utils';
import { Chip, SideTag, BrokerTag, InstrumentName, OrderStatusTag } from './ui';

function brokerTag(broker) {
  const isZ = (broker || '').toLowerCase() === 'zerodha';
  return (
    <span style={{
      fontSize:'10px', fontWeight:700, letterSpacing:'0.05em',
      padding:'1px 5px', borderRadius:3, marginLeft:5, verticalAlign:'middle',
      fontFamily:'var(--mono)',
      background: isZ ? 'rgba(82,130,255,0.18)' : 'rgba(255,180,50,0.18)',
      color: isZ ? 'var(--blue)' : '#f4a523',
      border: `1px solid ${isZ ? 'rgba(82,130,255,0.35)' : 'rgba(244,165,35,0.35)'}`,
    }}>
      {isZ ? '[Z]' : '[D]'}
    </span>
  );
}

/* ─────────────────── Order classification ───────────────────
 * Orders are classified by QUANTITY, not by status string.
 *
 * The old filter matched status substrings (`OPEN`, `PENDING`, `TRIGGER`,
 * `AMO`). "PART_TRADED" contains none of them, so a partially filled order —
 * which still has live quantity working at the exchange — was dropped into the
 * "Other" (rejected/cancelled) bucket and lost its action buttons. That is what
 * can happen, e.g. 1519 of 4387 filled, 2868 left working
 * at the broker with no way to reach it from the terminal.
 *
 * An order is "working" iff it has quantity still pending and has not reached a
 * terminal status. That is broker-agnostic and immune to status spellings.
 */
const TERMINAL_STATUSES = ['COMPLETE', 'REJECTED', 'CANCELLED'];

const isTerminal = (o) => TERMINAL_STATUSES.includes((o.status || '').toUpperCase());

const pendingQty = (o) => {
  // A terminal order has nothing working, whatever the quantity fields say.
  // Without this guard a REJECTED 100-qty order (filled 0) derives 100 and a
  // CANCELLED order that filled 40 of 100 derives 60 — both would render a
  // bogus figure in the Pending column. Brokers also leave a stale
  // pending_quantity on some cancelled payloads.
  if (isTerminal(o)) return 0;
  const pend = Number(o.pending_quantity || 0);
  if (pend > 0) return pend;
  return Math.max(0, Number(o.quantity || 0) - Number(o.filled_quantity || 0));
};

const isWorking = (o) => pendingQty(o) > 0;
const brokerOf   = (o) => (o.broker || 'zerodha').toLowerCase();

/** Amber strip shown when a broker's order-book fetch failed on the last
 *  poll (2026-09-02 / Phase 7) -- same pattern as PositionsTab.jsx's
 *  DegradedBanner. Unlike positions, orders/all has no stale-cache fallback:
 *  a failed broker's orders are simply ABSENT from the merged list, so this
 *  always reads as "nothing is being shown for this broker right now", never
 *  "showing a slightly old book". */
function DegradedBanner({ degraded }) {
  const label = (b) => (b === 'dhan' ? 'Dhan' : b === 'zerodha' ? 'Zerodha' : b);
  return (
    <div style={{
      display:'flex', flexDirection:'column', gap:4,
      padding:'8px 12px', borderRadius:6, marginBottom:6,
      border:'1px solid var(--wait)', background:'var(--wait-bg)',
      color:'var(--text)', fontSize:'13px', lineHeight:1.45,
    }}>
      {degraded.map(d => (
        <div key={d.broker}>
          <strong>⚠ {label(d.broker)} orders unavailable</strong> — nothing is
          being shown for this broker's working/pending orders. This is{' '}
          <em>not</em> evidence of a flat order book; check your broker
          terminal before assuming nothing is working.
          {d.error && <span style={{color:'var(--muted)'}}> ({d.error})</span>}
        </div>
      ))}
    </div>
  );
}

/* ─────────────────── Modify dialog ─────────────────── */

function ModifyDialog({ order, onClose, onDone }) {
  const filled = Number(order.filled_quantity || 0);
  const [price, setPrice]       = useState(order.price > 0 ? String(order.price) : '');
  const [quantity, setQuantity] = useState(String(order.quantity || ''));
  const [busy, setBusy]         = useState(false);
  const [err,  setErr]          = useState('');

  const submit = async () => {
    setErr('');
    const body = {};
    const p = parseFloat(price);
    const q = parseInt(quantity, 10);

    if (price !== '' && !Number.isNaN(p) && p !== Number(order.price)) body.price = p;
    if (quantity !== '' && !Number.isNaN(q) && q !== Number(order.quantity)) body.quantity = q;

    if (Object.keys(body).length === 0) { setErr('Nothing changed.'); return; }
    if (body.quantity !== undefined && body.quantity < filled) {
      setErr(`Quantity cannot go below the ${filled} already filled.`);
      return;
    }

    setBusy(true);
    try {
      await api('POST', `/api/orders/${brokerOf(order)}/${encodeURIComponent(order.order_id)}/modify`, body);
      onDone();
      onClose();
    } catch (e) {
      setErr(e.message || String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div style={{
      position:'fixed', inset:0, background:'var(--overlay)', zIndex:1000,
      display:'flex', alignItems:'center', justifyContent:'center',
    }} onClick={onClose}>
      <div style={{
        background:'var(--card)', color:'var(--text)', border:'1px solid var(--border)', boxShadow:'0 12px 40px rgba(0,0,0,.3)',
        borderRadius:8, padding:20, minWidth:340, maxWidth:420,
      }} onClick={e=>e.stopPropagation()}>
        <div style={{fontWeight:700, marginBottom:4}}>
          Modify {order.tradingsymbol}{brokerTag(order.broker)}
        </div>
        <div style={{fontSize:'12px', color:'var(--muted)', marginBottom:14}}>
          {order.transaction_type} · {order.order_type} · {order.quantity} ordered ·{' '}
          {filled} filled · <strong>{pendingQty(order)} working</strong>
        </div>

        <div className="field" style={{marginBottom:10}}>
          <label>Limit price ₹</label>
          <input type="number" step="0.05" value={price}
                 onChange={e=>setPrice(e.target.value)} placeholder="unchanged" />
        </div>

        <div className="field" style={{marginBottom:6}}>
          <label>Total quantity</label>
          <input type="number" min={filled || 1} value={quantity}
                 onChange={e=>setQuantity(e.target.value)} placeholder="unchanged" />
        </div>
        <div style={{fontSize:'11px', color:'var(--muted)', marginBottom:14}}>
          This is the order's <em>total</em> size (filled + working), which is what
          every broker's modify API expects — not the residual.
          {filled > 0 && <> Minimum is {filled}; setting exactly {filled} cancels
          the {pendingQty(order)} still working.</>}
        </div>

        {err && <div className="error-msg" style={{marginBottom:10}}>{err}</div>}

        <div style={{display:'flex', gap:8, justifyContent:'flex-end'}}>
          <button className="btn btn-sm" onClick={onClose} disabled={busy}
                  style={{padding:'5px 12px', fontSize:'12px'}}>Cancel</button>
          <button className="btn btn-sm btn-buy" onClick={submit} disabled={busy}
                  style={{padding:'5px 12px', fontSize:'12px'}}>
            {busy ? 'Sending…' : 'Modify'}
          </button>
        </div>
      </div>
    </div>
  );
}

/* ─────────────────── Orders Tab ─────────────────── */

function OrdersTab() {
  const [orders,    setOrders]    = useState([]);
  const [section,   setSection]   = useState('open'); // 'open' | 'completed' | 'other' | 'trades'
  const [loading,   setLoading]   = useState(false);
  const [busyIds,   setBusyIds]   = useState({});     // order_id → action label
  const [expandedFills, setExpandedFills] = useState({});
  const [modifyTarget,  setModifyTarget]  = useState(null);
  const [actionErr, setActionErr] = useState('');
  // [2026-09-02 FIX / Phase 7] Which broker(s)' order fetch failed on the
  // last poll. /api/orders/all used to swallow a per-broker fetch failure
  // into a server-side log line only -- the response still came back 200
  // with that broker's orders simply missing, so a Zerodha-only outage
  // looked identical to "Zerodha genuinely has zero working orders right
  // now". Same gap PositionsTab's degraded banner closed for positions.
  const [degraded, setDegraded] = useState([]);
  const [brokerF, setBrokerF] = useState(''); // '' | zerodha | dhan  (view filter only)

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const r = await api('GET', '/api/orders/all');
      setOrders(Array.isArray(r?.orders) ? r.orders : []);
      setDegraded(Array.isArray(r?.degraded) ? r.degraded : []);
    } catch(_) {
      // fallback: Zerodha-only. We reach here only if /api/orders/all itself
      // errored (not a single broker inside it, which it already handles) --
      // treat Dhan as unknown/degraded since this path can't tell either way.
      try {
        const r2 = await api('GET', '/api/orders/kite');
        setOrders((Array.isArray(r2) ? r2 : []).map(o => ({...o, broker:'zerodha'})));
        setDegraded([{ broker: 'dhan', error: '/api/orders/all unavailable — showing Zerodha only' }]);
      } catch(_2) {
        setDegraded([{ broker: 'zerodha', error: 'orders fetch failed' }, { broker: 'dhan', error: 'orders fetch failed' }]);
      }
    }
    setLoading(false);
  }, []);

  useEffect(() => { load(); const id = setInterval(load, 8000); return () => clearInterval(id); }, [load]);

  const shown           = brokerF ? orders.filter(o => brokerOf(o) === brokerF) : orders;
  const openOrders      = shown.filter(isWorking);
  const completedOrders = shown.filter(o => (o.status||'').toUpperCase() === 'COMPLETE');
  const otherOrders     = shown.filter(o => !isWorking(o) && (o.status||'').toUpperCase() !== 'COMPLETE');
  const rejectedCount   = otherOrders.filter(o => (o.status||'').toUpperCase().startsWith('REJECT')).length;
  const brokersPresent  = [...new Set(orders.map(brokerOf))];

  const allTrades = shown.flatMap(o =>
    (o.fills || []).map(f => ({...f, tradingsymbol: o.tradingsymbol, exchange: o.exchange,
      transaction_type: o.transaction_type, product: o.product, order_id: o.order_id,
      broker: o.broker }))
  );

  // HH:MM:SS for today's book (the order book is always today's)
  const fmtClock = (s) => {
    if (!s) return '—';
    const d = new Date(s);
    if (isNaN(d)) return String(s).slice(11, 19) || s;
    return d.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
  };
  const fmtTime = (s) => {
    if (!s) return '—';
    try { return new Date(s).toLocaleString('en-IN', {dateStyle:'short',timeStyle:'short'}); }
    catch { return s; }
  };

  const toggleFills = (oid) => setExpandedFills(prev => ({...prev, [oid]: !prev[oid]}));

  /* ── Actions ──────────────────────────────────────────────
   * Every action is broker-scoped in the URL. The server resolves the adapter
   * from app_state.broker_registry, so a Dhan order can never be sent to the
   * Zerodha adapter just because Zerodha happens to be the active broker.
   */
  const runAction = async (o, label, fn) => {
    setActionErr('');
    setBusyIds(prev => ({...prev, [o.order_id]: label}));
    try {
      await fn();
      await load();
    } catch(e) {
      setActionErr(`${label} failed for ${o.tradingsymbol}: ${e.message || e}`);
    } finally {
      setBusyIds(prev => { const n = {...prev}; delete n[o.order_id]; return n; });
    }
  };

  const cancelOrder = (o) => {
    const pend = pendingQty(o);
    if (!confirm(
      `Cancel ${pend} working qty of ${o.transaction_type} ${o.tradingsymbol}?` +
      (Number(o.filled_quantity) > 0
        ? `\n\n${o.filled_quantity} already filled — that position is kept.`
        : '')
    )) return;
    runAction(o, 'Cancel', () =>
      api('POST', `/api/orders/${brokerOf(o)}/${encodeURIComponent(o.order_id)}/cancel`));
  };

  const toMarket = (o) => {
    const pend = pendingQty(o);
    if (!confirm(
      `Convert ${pend} working qty of ${o.tradingsymbol} to a market-protection order?` +
      `\n\nThis cancels the working limit and re-places ${pend} qty for instant ` +
      `execution at LTP ± protection band. Only the residual is converted.`
    )) return;
    runAction(o, 'To Market', () =>
      api('POST', `/api/orders/${brokerOf(o)}/${encodeURIComponent(o.order_id)}/to-market`));
  };

  const renderOrderRow = (o) => {
    const working = isWorking(o);
    const pend    = pendingQty(o);
    const busy    = busyIds[o.order_id];
    const st = (o.status || '').toUpperCase();
    const rejected = st.startsWith('REJECT');
    return (
      <React.Fragment key={`${brokerOf(o)}-${o.order_id}`}>
        <tr className={`${rejected ? 'rv-rej ' : ''}${o.transaction_type === 'SELL' ? 'rv-edge-sell' : 'rv-edge-buy'}`}
            style={{cursor: o.fills?.length ? 'pointer' : 'default'}}
            onClick={() => o.fills?.length && toggleFills(o.order_id)}>
          <td className="rv-num rv-muted hide-mobile" style={{fontSize:11.5}}>{fmtClock(o.placed_at)}</td>
          <td>
            <span style={{display:'inline-flex',alignItems:'center',gap:6}}>
              <SideTag side={o.transaction_type} />
              <InstrumentName symbol={o.tradingsymbol} />
              <BrokerTag broker={o.broker} short />
              {o.fills?.length > 0 && (
                <span className="rv-muted" style={{fontSize:11}} title="Show fills">{expandedFills[o.order_id] ? '▴' : '▾'} {o.fills.length} fill{o.fills.length !== 1 ? 's' : ''}</span>
              )}
            </span>
          </td>
          <td className="hide-mobile">
            <span className="rv-tag outline">{o.product}</span>{' '}
            <span className="rv-muted" style={{fontSize:11.5}}>{o.order_type}{o.trigger_price > 0 ? ` · trg ${fmt(o.trigger_price)}` : ''}</span>
          </td>
          <td className="r-al rv-num">
            {o.filled_quantity > 0
              ? <><b>{o.filled_quantity}</b><span className="rv-muted">/{o.quantity}</span></>
              : <><span className="rv-muted">0/</span>{o.quantity}</>}
          </td>
          <td className="r-al rv-num" title="Quantity still working at the broker">
            {pend > 0 ? <b style={{color:'var(--wait)'}}>{pend}</b> : <span className="rv-muted">—</span>}
          </td>
          <td className="r-al rv-num">{o.price > 0 ? fmt(o.price) : <span className="rv-muted">{o.trigger_price > 0 ? `SL ${fmt(o.trigger_price)}` : 'MKT'}</span>}</td>
          <td className="r-al rv-num">{o.average_price > 0 ? <b>{fmt(o.average_price)}</b> : <span className="rv-muted">—</span>}</td>
          <td>
            <OrderStatusTag status={o.status} />
            {o.status_message && (rejected || st.startsWith('CANCEL')) && (
              <div className="rv-sub" style={{color: rejected ? 'var(--bad)' : 'var(--muted)', maxWidth:280, whiteSpace:'normal'}} title={o.status_message}>
                {o.status_message}
              </div>
            )}
          </td>
          <td className="rv-num rv-muted hide-mobile" style={{fontSize:11}} title={o.order_id}>…{String(o.order_id || '').slice(-7)}</td>
          <td onClick={e=>e.stopPropagation()} style={{whiteSpace:'nowrap'}}>
            {working && (
              busy ? <span className="rv-muted" style={{fontSize:11.5}}>{busy}…</span> : (
                <div className="actions">
                  <button className="rv-btn"
                          title="Change limit price or total quantity"
                          onClick={()=>setModifyTarget(o)}>Modify</button>
                  <button className="rv-btn"
                          title={`Convert the ${pend} residual to a market-protection order`}
                          onClick={()=>toMarket(o)}>→ Mkt</button>
                  <button className="rv-btn exit"
                          title={`Cancel the ${pend} qty still working`}
                          onClick={()=>cancelOrder(o)}>Cancel</button>
                </div>
              )
            )}
          </td>
        </tr>
        {expandedFills[o.order_id] && o.fills?.map((f,i) => (
          <tr key={`fill-${i}`} className="rv-subrow">
            <td className="hide-mobile"></td>
            <td className="rv-muted" style={{paddingLeft:28,fontSize:12}}>↳ fill #{f.trade_id}</td>
            <td className="hide-mobile rv-muted rv-num" style={{fontSize:11.5}}>{fmtClock(f.fill_time)}</td>
            <td className="r-al rv-num" style={{fontSize:12}}>{f.quantity}</td>
            <td></td>
            <td></td>
            <td className="r-al rv-num" style={{fontSize:12}}><b>{fmt(f.fill_price)}</b></td>
            <td colSpan={3}></td>
          </tr>
        ))}
      </React.Fragment>
    );
  };

  const orderThead = (
    <thead><tr>
      <th className="hide-mobile">Time</th><th>Instrument</th><th className="hide-mobile">Product · type</th>
      <th className="r-al">Filled</th><th className="r-al" title="Quantity still working at the broker">Working</th>
      <th className="r-al">Price</th><th className="r-al">Avg fill</th><th>Status</th><th className="hide-mobile">Order</th><th></th>
    </tr></thead>
  );

  const SECTIONS = [
    { id: 'open',      label: 'Working',              count: openOrders.length,      dot: 'wait' },
    { id: 'completed', label: 'Executed',             count: completedOrders.length, dot: 'run' },
    { id: 'other',     label: 'Rejected / cancelled', count: otherOrders.length,     dot: rejectedCount ? 'bad' : 'done' },
    { id: 'trades',    label: 'Trade history',        count: allTrades.length },
  ];
  const empty = (txt) => <div className="rv-muted" style={{padding:16,fontSize:12.5}}>{txt}{brokerF ? ` for ${brokerF === 'dhan' ? 'Dhan' : 'Zerodha'}` : ''}.</div>;

  return (
    <div className="rv-orders">
      <div className="rv-toolbar orders-subtabs">
        <div className="rv-chips">
          {SECTIONS.map(sec => (
            <Chip key={sec.id} on={section === sec.id} count={sec.count} dot={sec.dot} onClick={()=>setSection(sec.id)}>{sec.label}</Chip>
          ))}
        </div>
        {brokersPresent.length > 1 && <span className="rv-vsep" />}
        {brokersPresent.length > 1 && (
          <div className="rv-chips">
            {brokersPresent.map(b => (
              <Chip key={b} on={brokerF === b} onClick={() => setBrokerF(brokerF === b ? '' : b)}>{b === 'dhan' ? 'Dhan' : b === 'zerodha' ? 'Zerodha' : b}</Chip>
            ))}
          </div>
        )}
        <span style={{flex:1}} />
        <button className="rv-btn" onClick={load} title="Refreshes every 8 s automatically">{loading ? 'Refreshing…' : '⟳ Refresh'}</button>
      </div>

      {degraded.length > 0 && <DegradedBanner degraded={degraded} />}

      {actionErr && (
        <div className="error-msg" style={{margin:'6px 0',flexShrink:0}}
             onClick={()=>setActionErr('')} title="Click to dismiss">
          {actionErr}
        </div>
      )}

      <section className="rv-card" style={{flex:'1 1 auto',minHeight:0}}>
      <div className="tbl-wrap rv-mtable rv-otable" style={{flex:1}}>
        {section === 'open' && (
          openOrders.length
            ? <table>{orderThead}<tbody>{openOrders.map(renderOrderRow)}</tbody></table>
            : empty('No open or pending orders')
        )}
        {section === 'completed' && (
          completedOrders.length
            ? <table>{orderThead}<tbody>{completedOrders.map(renderOrderRow)}</tbody></table>
            : empty('No completed orders today')
        )}
        {section === 'other' && (
          otherOrders.length
            ? <table>{orderThead}<tbody>{otherOrders.map(renderOrderRow)}</tbody></table>
            : empty('No rejected or cancelled orders')
        )}
        {section === 'trades' && (
          allTrades.length ? (
            <table>
              <thead><tr>
                <th className="hide-mobile">Time</th><th>Instrument</th><th className="hide-mobile">Product</th>
                <th className="r-al">Qty</th><th className="r-al">Fill</th><th className="hide-mobile">Trade id</th>
              </tr></thead>
              <tbody>
                {allTrades.sort((a,b) => new Date(b.fill_time) - new Date(a.fill_time)).map((t, i) => (
                  <tr key={i} className={t.transaction_type === 'SELL' ? 'rv-edge-sell' : 'rv-edge-buy'}>
                    <td className="rv-num rv-muted hide-mobile" style={{fontSize:11.5}}>{fmtClock(t.fill_time)}</td>
                    <td>
                      <span style={{display:'inline-flex',alignItems:'center',gap:6}}>
                        <SideTag side={t.transaction_type} />
                        <InstrumentName symbol={t.tradingsymbol} />
                        <BrokerTag broker={t.broker} short />
                      </span>
                    </td>
                    <td className="hide-mobile"><span className="rv-tag outline">{t.product}</span></td>
                    <td className="r-al rv-num">{t.quantity}</td>
                    <td className="r-al rv-num"><b>{fmt(t.fill_price)}</b></td>
                    <td className="rv-num rv-muted hide-mobile" style={{fontSize:11}}>{t.trade_id}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : empty('No trades today')
        )}
      </div>
      </section>

      {modifyTarget && (
        <ModifyDialog
          order={modifyTarget}
          onClose={()=>setModifyTarget(null)}
          onDone={load}
        />
      )}
    </div>
  );
}

/* ─────────────────── Logs Tab ─────────────────── */

export { OrdersTab };
