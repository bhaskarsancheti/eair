import React, { useState, useEffect, useRef, useContext, createContext } from 'react';
import { fmt, inr, pill, api, useLtpMap, useBusyAction, BrokerInfoContext, liveTickKey } from './utils';
import { useDesk } from './desk';
import { triggerDistance, eventTone, eventNeedsAttention } from './semantic';
import { SideTag, BrokerTag, InstrumentName } from './ui';

const OrderCtx = React.createContext(null);

function OrderProvider({ children }) {
  const brokerInfo = React.useContext(BrokerInfoContext);
  const connectedBrokers = Object.entries(brokerInfo.brokers || {})
    .filter(([, v]) => v?.connected)
    .map(([k, v]) => ({ id: k, label: v.display_name || k }));
  const [selectedBroker, setSelectedBroker] = useState('');

  const [symbol, setSymbol]           = useState('');
  const [exchange, setExchange]       = useState('NSE');
  const [product, setProduct]         = useState('CNC');
  const [direction, setDirection]     = useState('BUY');
  const [orderType, setOrderType]     = useState('MARKET');
  const [triggerPrice, setTriggerPrice] = useState('');
  const [triggerDirection, setTriggerDirection] = useState('ABOVE'); // ABOVE | BELOW | EXACT
  const [brokerPrice, setBrokerPrice] = useState('');
  const [quantity, setQuantity]       = useState('');
  const [amount, setAmount]           = useState('');
  const [target, setTarget]           = useState('');
  const [sl, setSl]                   = useState('');
  const [eodEnabled, setEodEnabled]   = useState(false);
  const [eodTime,    setEodTime]      = useState('');         // F6a: no default — user must set explicitly
  const [tgtSlMode, setTgtSlMode]     = useState('price'); // 'price' | 'points' | 'pct'
  const [tif, setTif]                 = useState('');
  const [tifUnit, setTifUnit]         = useState('minutes');
  const [tifFallback, setTifFallback] = useState('CANCEL');
  const [results, setResults]         = useState([]);
  const [hlIdx, setHlIdx]             = useState(-1);
  const [ltp, setLtp]                 = useState(null);
  const [quote, setQuote]             = useState(null);
  const [instrumentToken, setInstrumentToken] = useState(null);
  const [err, setErr]                 = useState('');
  const [ok, setOk]                   = useState('');
  const debounceRef = useRef(null);

  // Live LTP map from WebSocket LTP_UPDATE events — same hook used by all other tabs.
  const ltps = useLtpMap();
  // Prefer the live WebSocket price over the one-time REST snapshot.
  // Falls back to the snapshot when the token is not yet in the ticker subscription
  // (e.g. a brand-new symbol that has no active trade / holding yet).
  const liveLtp = (instrumentToken && ltps[String(instrumentToken)]) ?? ltp;

  // ── Iceberg ───────────────────────────────────────────────────────────────
  const [icebergOn,    setIcebergOn]    = useState(false);
  const [chunkSize,    setChunkSize]    = useState('');
  const [iceInterval,  setIceInterval]  = useState('0');
  const [lotSize,      setLotSize]      = useState('1');  // F&O lot size (shared with position sizer)

  // Poll /api/quote every 3 s while a symbol is selected.
  // This keeps the order-ticket LTP fresh for symbols that are NOT yet in an
  // active trade / holding and therefore are not subscribed to KiteTicker.
  // When a symbol IS streamed via WebSocket, liveLtp (above) will take over
  // immediately with sub-second updates, making this poll a silent no-op.
  useEffect(() => {
    if (!symbol) { setLtp(null); setQuote(null); setInstrumentToken(null); return; }
    const id = setInterval(async () => {
      try {
        const q = await api('GET', `/api/quote/${symbol}?exchange=${exchange}`);
        setLtp(q.ltp);
        setQuote(q);
        if (q.instrument_token) setInstrumentToken(q.instrument_token);
      } catch(_) {}
    }, 3000);
    return () => clearInterval(id);
  }, [symbol, exchange]);

  const search = (val) => {
    setSymbol(val);
    setResults([]);
    setLtp(null); setQuote(null); setInstrumentToken(null);
    if (val.length < 1) return;
    clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(async () => {
      try {
        const r = await api('GET', `/api/instruments?q=${encodeURIComponent(val)}&exchange=${exchange}`);
        setResults(r.results || []);
      } catch(_) {}
    }, 200);
  };

  const pick = (s) => {
    setSymbol(s.symbol);
    setResults([]);
    setHlIdx(-1);
    // fetch quote
    api('GET', `/api/quote/${s.symbol}?exchange=${s.exchange || exchange}`).then(q => {
      setLtp(q.ltp);
      setQuote(q);
      setInstrumentToken(q.instrument_token || null);
    }).catch(() => {});
  };

  const keyDown = (e) => {
    if (e.key === 'ArrowDown') { e.preventDefault(); setHlIdx(i => Math.min(i+1, results.length-1)); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setHlIdx(i => Math.max(i-1, -1)); }
    else if (e.key === 'Enter' && hlIdx >= 0) { e.preventDefault(); pick(results[hlIdx]); }
    else if (e.key === 'Escape') { setResults([]); }
  };

  // qty/amount helpers — no effects (they loop); handled directly in onChange
  const onQtyChange = (val) => {
    setQuantity(val);
    if (liveLtp && val) setAmount(String((parseFloat(val) * liveLtp).toFixed(0)));
    else setAmount('');
  };
  const onAmountChange = (val) => {
    setAmount(val);
    if (liveLtp && val) setQuantity(String(Math.floor(parseFloat(val) / liveLtp)));
    else setQuantity('');
  };

  const triggerHint = () => {
    if (!triggerPrice) return null;
    const tp = parseFloat(triggerPrice);
    if (!tp) return null;
    if (triggerDirection === 'ABOVE') return <span className="hint up">↑ BREAKOUT — fires when LTP ≥ ₹{fmt(tp)}</span>;
    if (triggerDirection === 'BELOW') return <span className="hint down">↓ DIP — fires when LTP ≤ ₹{fmt(tp)}</span>;
    return <span className="hint now">= EXACT — fires only when LTP = ₹{fmt(tp)}</span>;
  };

  // Auto-set direction from trigger price vs live LTP (user can always override via toggle)
  const handleTriggerPriceChange = (val) => {
    setTriggerPrice(val);
    if (val && liveLtp) {
      const tp = parseFloat(val);
      if (!isNaN(tp)) {
        if (tp > liveLtp) setTriggerDirection('ABOVE');
        else if (tp < liveLtp) setTriggerDirection('BELOW');
        else setTriggerDirection('EXACT');
      }
    }
  };

  // [2026-08-27 FIX / audit 2.3] This is the primary order-entry surface —
  // the button used to place every new live order — and it had zero
  // double-submit protection: no busy state anywhere in this file. A
  // double-click/double-tap fired two independent live orders. Now uses
  // the shared useBusyAction hook (see utils.ts) instead of hand-rolling it.
  const [busy, run] = useBusyAction();
  const submit = () => run(async () => {
    setErr(''); setOk('');
    if (!symbol) { setErr('Select a symbol.'); return; }
    const resolvedQty = parseInt(quantity);
    if (!resolvedQty || resolvedQty <= 0) {
      setErr('Quantity is 0 — if you used the ₹ Amount field, the amount may be less than the stock price. Enter quantity directly.');
      return;
    }
    if (!quantity) { setErr('Enter quantity.'); return; }

    // ── Iceberg validation (when toggle is ON) ────────────────────────────────
    if (icebergOn) {
      const cs = parseInt(chunkSize);
      const tq = parseInt(quantity);
      if (!chunkSize || isNaN(cs) || cs <= 0) { setErr('Enter a valid chunk size.'); return; }
      if (cs > tq) { setErr('Chunk size cannot exceed total quantity.'); return; }
      if (orderType === 'LIMIT' && !triggerPrice) { setErr('Enter a Trigger Price for a LIMIT iceberg (this is the entry trigger).'); return; }
    }

    // [2026-10-06 H3] A LIMIT needs a price: either a trigger (synthetic
    // watch-and-fire) or a Broker Limit ₹ (a real resting LIMIT at the broker).
    // Without one, the order used to reach the broker with no price at all.
    if (orderType === 'LIMIT' && !triggerPrice && !(parseFloat(brokerPrice) > 0)) {
      setErr('LIMIT order needs a Broker Limit ₹ price (or a Trigger price).'); return;
    }

    // ── EOD Check validation ──────────────────────────────────────────────────
    // F6a: if EOD is enabled, the time field must be filled explicitly.
    if (eodEnabled && !eodTime) { setErr('Set an EOD check time before enabling Day Close SL.'); return; }

    // ── Unified trade path — always posts to /api/trades/create ──────────────
    // Iceberg fields are included when icebergOn; backend routes to create_iceberg().
    const ref = triggerPrice ? parseFloat(triggerPrice) : liveLtp;
    const isBuy = direction === 'BUY';
    const resolvePrice = (val, isTarget) => {
      if (!val) return null;
      const v = parseFloat(val);
      if (!v) return null;
      if (tgtSlMode === 'price') return v;
      if (!ref) { setErr('Pick a symbol to get LTP before using points/% mode.'); return undefined; }
      if (tgtSlMode === 'points')
        return isTarget ? (isBuy ? ref + v : ref - v) : (isBuy ? ref - v : ref + v);
      if (tgtSlMode === 'pct')
        return isTarget
          ? (isBuy ? ref * (1 + v/100) : ref * (1 - v/100))
          : (isBuy ? ref * (1 - v/100) : ref * (1 + v/100));
      return v;
    };
    const resolvedTarget = resolvePrice(target, true);
    const resolvedSl     = resolvePrice(sl, false);
    if (resolvedTarget === undefined || resolvedSl === undefined) return; // error already set

    try {
      // Trigger is order-type-driven: a Trigger Price set under MARKET routes
      // as MARKET_PROTECTION → WAITING_ENTRY that fires MPP on trigger crossing.
      // MARKET with no Trigger Price = plain immediate market order.
      const submitOrderType = (orderType === 'MARKET' && triggerPrice)
                                ? 'MARKET_PROTECTION'
                                : orderType;
      const res = await api('POST', '/api/trades/create', {
        symbol, exchange, product, direction,
        order_type: submitOrderType,
        trigger_price: triggerPrice ? parseFloat(triggerPrice) : null,
        trigger_direction: triggerPrice ? triggerDirection : null,
        broker_limit_price: (orderType === 'LIMIT' && brokerPrice) ? parseFloat(brokerPrice) : null,
        quantity: parseInt(quantity),
        time_in_force: tif || null,
        time_in_force_unit: tifUnit,
        time_in_force_fallback: tifFallback,
        target:   resolvedTarget ? parseFloat(resolvedTarget.toFixed(2)) : null,
        stoploss: resolvedSl     ? parseFloat(resolvedSl.toFixed(2))     : null,
        day_close_sl_enabled: eodEnabled || false,
        day_close_sl_time:    eodEnabled ? eodTime : null,
        // Iceberg fields — included only when toggle is ON
        iceberg_chunk_size:    icebergOn && chunkSize ? parseInt(chunkSize) : null,
        iceberg_interval_secs: icebergOn ? (parseInt(iceInterval) || 0) : null,
        // Phase 4A: per-trade broker selector (empty = active broker)
        broker: selectedBroker || null,
        // F&O lot-size — backend validates quantity is a whole-number multiple
        lot_size: parseInt(lotSize) > 1 ? parseInt(lotSize) : null,
      });
      if (res.legs) {
        // Both-broker result — two independent orders.  Report each leg.
        const parts = (res.legs || []).map(l => {
          const bk = (l.broker || '').toUpperCase();
          if (l.error) return `${bk} failed: ${l.error}`;
          const r = l.result || {};
          return `${bk} #${r.trade_ref || r.trade_id || '?'} placed`;
        });
        const anyOk   = (res.legs || []).some(l => l.result);
        const allFail = (res.legs || []).every(l => l.error);
        if (allFail) { setErr(parts.join('  ·  ')); }
        else         { setOk(parts.join('  ·  ')); }
      } else if (icebergOn && res.iceberg_ref) {
        setOk(`❄ Iceberg ${res.iceberg_ref} — ${res.legs_total} chunks of ${chunkSize} · ${triggerPrice ? 'waiting for trigger…' : 'executing…'}`);
      } else {
        setOk(`Order placed — Ref: ${res.trade_ref || res.trade_id}`);
      }
      setSymbol(''); setQuantity(''); setAmount(''); setTriggerPrice(''); setSelectedBroker('');
      setBrokerPrice(''); setTarget(''); setSl(''); setTif('');
      setEodEnabled(false); setEodTime('');  // F6a: reset to empty, not '15:20'
      setChunkSize(''); setIceInterval('0');
      setLtp(null); setQuote(null);
    } catch(e) { setErr(e.message); }
  });

  // Expose everything through context
  return (
    <OrderCtx.Provider value={{
      connectedBrokers, selectedBroker, setSelectedBroker,
      symbol, exchange, product, direction, orderType,
      triggerPrice, triggerDirection, brokerPrice,
      quantity, amount, target, sl, tgtSlMode,
      tif, tifUnit, tifFallback,
      results, hlIdx,
      ltp, quote, instrumentToken, liveLtp,
      err, ok, busy,
      icebergOn, chunkSize, iceInterval,
      lotSize, setLotSize,
      setExchange, setProduct, setDirection, setOrderType,
      setTriggerDirection, setBrokerPrice,
      setTarget, setSl, setTgtSlMode, setTif, setTifUnit, setTifFallback,
      setIcebergOn, setChunkSize, setIceInterval,
      search, pick, keyDown, onQtyChange, onAmountChange,
      handleTriggerPriceChange, triggerHint, submit,
      eodEnabled, setEodEnabled, eodTime, setEodTime,
    }}>
      {children}
    </OrderCtx.Provider>
  );
}

/* ═══════════════════════════════════════════════════════════════════════════
   Revamp Phase 2 (2026-10-28): the panels below are layout only. Everything
   that decides WHAT is sent (validation, price resolution, the
   /api/trades/create payload, busy guard) lives in OrderProvider above and is
   unchanged — a payload-capture test compares old and new bundles.
   ═══════════════════════════════════════════════════════════════════════════ */

// Equity only: NSE/BSE cash stocks. Derivatives (NFO/BFO) and commodities (MCX)
// are not offered, and the server refuses them too (risk_checks.check_equity_only).
const EXCHANGES = ['NSE', 'BSE'];
const PRODUCTS  = ['CNC', 'MIS', 'MTF'];

/** Same arithmetic as OrderProvider.submit's resolvePrice — display only. */
function previewLevel(val, isTarget, mode, ref, isBuy) {
  if (!val) return null;
  const v = parseFloat(val);
  if (!v) return null;
  if (mode === 'price') return v;
  if (!ref) return null;
  if (mode === 'points') return isTarget ? (isBuy ? ref + v : ref - v) : (isBuy ? ref - v : ref + v);
  if (mode === 'pct') return isTarget ? (isBuy ? ref * (1 + v / 100) : ref * (1 - v / 100)) : (isBuy ? ref * (1 - v / 100) : ref * (1 + v / 100));
  return v;
}

const brokerName = (id) => (id === 'dhan' ? 'Dhan' : id === 'zerodha' ? 'Zerodha' : id === 'both' ? 'Both' : id);

/* ── Order ticket (LEFT column) ── */
function OrderFormPanel() {
  const {
    connectedBrokers, selectedBroker, setSelectedBroker,
    symbol, exchange, product, direction, orderType,
    triggerPrice, triggerDirection, brokerPrice,
    quantity, amount, target, sl, tgtSlMode,
    tif, tifUnit, tifFallback,
    results, hlIdx, liveLtp, quote,
    err, ok, busy, icebergOn, chunkSize, iceInterval,
    setExchange, setProduct, setDirection, setOrderType,
    setTriggerDirection, setBrokerPrice,
    setTarget, setSl, setTgtSlMode, setTif, setTifUnit, setTifFallback,
    setIcebergOn, setChunkSize, setIceInterval,
    search, pick, keyDown, onQtyChange, onAmountChange,
    handleTriggerPriceChange, triggerHint, submit,
    eodEnabled, setEodEnabled, eodTime, setEodTime,
  } = React.useContext(OrderCtx);
  const brokerInfo = React.useContext(BrokerInfoContext);
  const activeBroker = brokerInfo.active || 'zerodha';
  const isBuy = direction === 'BUY';

  // Phase 6: B / S / F2 / palette prepare the ticket. Same as clicking
  // BUY/SELL, then focus Symbol. Never submits.
  useEffect(() => {
    const onTicket = (e) => {
      const d = e.detail || {};
      if (d.side === 'BUY' || d.side === 'SELL') setDirection(d.side);
      if (typeof d.query === 'string') search(d.query);
      setTimeout(() => {
        const el = document.getElementById('rv-ticket-symbol');
        if (el) { el.focus(); if (typeof d.query !== 'string') el.select(); }
      }, 30);
    };
    window.addEventListener('rv-ticket', onTicket);
    return () => window.removeEventListener('rv-ticket', onTicket);
  });

  const advancedActive = icebergOn || !!tif || eodEnabled;
  const [advOpen, setAdvOpen] = useState(false);

  // ── Display-only previews (same maths as submit) ──
  const ref = triggerPrice ? parseFloat(triggerPrice) : liveLtp;
  const tgtP = previewLevel(target, true, tgtSlMode, ref, isBuy);
  const slP  = previewLevel(sl, false, tgtSlMode, ref, isBuy);
  const qtyN = parseInt(quantity) || 0;
  const risk   = (ref && slP && qtyN) ? Math.abs(ref - slP) * qtyN : null;
  const reward = (ref && tgtP && qtyN) ? Math.abs(tgtP - ref) * qtyN : null;
  const rr = (risk && reward) ? reward / risk : null;
  const slWrongSide  = ref && slP  && (isBuy ? slP >= ref  : slP <= ref);
  const tgtWrongSide = ref && tgtP && (isBuy ? tgtP <= ref : tgtP >= ref);

  // ── What will be sent, in words (mirrors submit's order_type routing) ──
  const routeLabel = selectedBroker ? brokerName(selectedBroker) : brokerName(activeBroker);
  let whatLabel;
  if (icebergOn) whatLabel = `Iceberg · chunks of ${chunkSize || '?'}`;
  else if (orderType === 'LIMIT' && !triggerPrice && parseFloat(brokerPrice) > 0) whatLabel = `Limit ₹${parseFloat(brokerPrice)} · resting`;
  else if (orderType === 'LIMIT' && triggerPrice) whatLabel = 'Limit on trigger';
  else if (orderType === 'LIMIT') whatLabel = 'Limit';
  else if (triggerPrice) whatLabel = 'Market-protection on trigger';
  else whatLabel = 'Market-protection';
  const explain = triggerPrice
    ? `Waits for the trigger (${triggerDirection === 'ABOVE' ? 'LTP ≥' : triggerDirection === 'BELOW' ? 'LTP ≤' : 'LTP ='} ₹${fmt(parseFloat(triggerPrice))}), then places the order. No broker order until then.`
    : (orderType === 'LIMIT'
        ? 'Places a resting LIMIT at the broker now.'
        : 'Places a protected LIMIT at LTP ± the market-protection band now.');

  const changePct = quote && quote.change_pct != null ? Number(quote.change_pct) : null;

  return (
    <div className="oe-outer rv-ticket">
      <section className="rv-card" style={{margin:0}}>
        <header className="rv-card-h">
          <span className={`rv-card-acc ${isBuy ? 'buy' : 'sell'}`} />
          <h3 className="rv-card-title">Order ticket</h3>
          <span className="rv-card-sub">routes to <b style={{color:'var(--text)'}}>{routeLabel}</b></span>
        </header>
        <div className="rv-ticket-body">

          {/* Symbol */}
          <div className="rv-field">
            <span>Symbol</span>
            <div className="ac-wrap">
              <input id="rv-ticket-symbol" className="rv-input" value={symbol} onChange={e => search(e.target.value)} onKeyDown={keyDown}
                placeholder="Search e.g. RELIANCE" autoComplete="off" aria-label="Symbol" />
              {liveLtp ? (
                <span className="rv-input-aside rv-num">
                  ₹{liveLtp.toLocaleString('en-IN', {minimumFractionDigits:2, maximumFractionDigits:2})}
                  {changePct !== null && (
                    <span className={changePct >= 0 ? 'rv-pos' : 'rv-neg'}> {changePct >= 0 ? '+' : ''}{changePct.toFixed(2)}%</span>
                  )}
                </span>
              ) : null}
              {results.length > 0 && (
                <div className="ac-list">
                  {results.map((r, i) => (
                    <div key={i} className={`ac-item ${i===hlIdx?'hl':''}`} onMouseDown={() => pick(r)}>
                      <div className="ac-sym">{r.symbol}</div>
                      <div className="ac-name">{r.name}</div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>

          {/* Side */}
          <div className="rv-seg side rv-side" role="group" aria-label="Side">
            <button type="button" className={`buy ${isBuy ? 'on' : ''}`} aria-pressed={isBuy} onClick={() => setDirection('BUY')}>BUY</button>
            <button type="button" className={`sell ${!isBuy ? 'on' : ''}`} aria-pressed={!isBuy} onClick={() => setDirection('SELL')}>SELL</button>
          </div>

          {/* Route — only when both brokers are connected (same choices as before: active / one broker / both) */}
          {connectedBrokers.length >= 2 && (
            <div className="rv-field">
              <span>Route</span>
              <div className="rv-seg sm" role="group" aria-label="Route">
                <button type="button" className={!selectedBroker ? 'on' : ''} onClick={() => setSelectedBroker('')}
                        title="Use the active broker (header ROUTE chip)">Active · {brokerName(activeBroker)}</button>
                {connectedBrokers.map(b => (
                  <button key={b.id} type="button" className={selectedBroker === b.id ? 'on' : ''}
                          onClick={() => setSelectedBroker(prev => prev === b.id ? '' : b.id)}>{b.label}</button>
                ))}
                <button type="button" className={selectedBroker === 'both' ? 'on' : ''}
                        onClick={() => setSelectedBroker(prev => prev === 'both' ? '' : 'both')}
                        title="Place this order on Zerodha AND Dhan as two independent orders (equity only).">Both</button>
              </div>
            </div>
          )}

          <div className="rv-row">
            <div className="rv-field" style={{flex:'1 1 150px'}}>
              <span>Exchange</span>
              <div className="rv-seg sm" role="group" aria-label="Exchange">
                {EXCHANGES.map(x => <button key={x} type="button" className={exchange === x ? 'on' : ''} onClick={() => setExchange(x)}>{x}</button>)}
              </div>
            </div>
            <div className="rv-field" style={{flex:'1 1 150px'}}>
              <span>Product</span>
              <div className="rv-seg sm" role="group" aria-label="Product">
                {PRODUCTS.map(x => <button key={x} type="button" className={product === x ? 'on' : ''} onClick={() => setProduct(x)}>{x}</button>)}
              </div>
            </div>
          </div>

          <div className="rv-field">
            <span>Order type</span>
            <div className="rv-seg" role="group" aria-label="Order type">
              <button type="button" className={orderType === 'MARKET' ? 'on' : ''} onClick={() => setOrderType('MARKET')}>Market</button>
              <button type="button" className={orderType === 'LIMIT' ? 'on' : ''} onClick={() => setOrderType('LIMIT')}>Limit</button>
            </div>
          </div>

          <div className="rv-row">
            <div className="rv-field">
              <span title="Optional. Leave blank to place now; set it to wait for the price.">Trigger ₹ <em>optional</em></span>
              <input className="rv-input rv-num" type="number" step="0.05" value={triggerPrice}
                     onChange={e=>handleTriggerPriceChange(e.target.value)} placeholder="place now" />
            </div>
            {orderType === 'LIMIT' ? (
              <div className="rv-field">
                <span>Broker limit ₹</span>
                <input className="rv-input rv-num" type="number" step="0.05" value={brokerPrice} onChange={e=>setBrokerPrice(e.target.value)} />
              </div>
            ) : (
              <div className="rv-field">
                <span>Fill</span>
                <output className="rv-input rv-output" title="Market orders go out as a LIMIT at LTP ± the market-protection band">MPP band</output>
              </div>
            )}
          </div>
          {triggerPrice && (
            <div className="rv-field">
              <span>Fires when</span>
              <div className="rv-seg sm" role="group" aria-label="Trigger direction">
                {[['ABOVE','↑ LTP ≥'],['EXACT','= LTP ='],['BELOW','↓ LTP ≤']].map(([d,l]) => (
                  <button key={d} type="button" className={triggerDirection === d ? 'on' : ''} onClick={() => setTriggerDirection(d)}>{l}</button>
                ))}
              </div>
              <div className="rv-hint">{triggerHint()}</div>
            </div>
          )}

          <div className="rv-row">
            <div className="rv-field">
              <span>Qty</span>
              <input className="rv-input rv-num" type="number" min="1" value={quantity} onChange={e => onQtyChange(e.target.value)} />
            </div>
            <div className="rv-field">
              <span>Approx ₹</span>
              <input className="rv-input rv-num" type="number" value={amount} onChange={e => onAmountChange(e.target.value)}
                placeholder={liveLtp ? 'amount' : 'pick a symbol'} />
            </div>
          </div>

          <div className="rv-row">
            <div className="rv-field" style={{flex:'0 0 104px'}}>
              <span>Set in</span>
              <div className="rv-seg" role="group" aria-label="Target and SL input mode">
                {[['price','₹'],['points','pts'],['pct','%']].map(([v,l]) => (
                  <button key={v} type="button" className={tgtSlMode===v?'on':''}
                    title={v === 'price' ? 'Prices' : v === 'points' ? 'Points away from entry' : '% away from entry'}
                    onClick={()=>{ setTgtSlMode(v); setTarget(''); setSl(''); }}>{l}</button>
                ))}
              </div>
            </div>
            <div className="rv-field">
              <span>Target {tgtSlMode==='price'?'₹':tgtSlMode==='pct'?'%':'pts'}</span>
              <input className={`rv-input rv-num ${target ? 'tgt' : ''}`} type="number" step={tgtSlMode==='pct'?'0.1':'0.05'} min="0"
                value={target} onChange={e=>setTarget(e.target.value)} placeholder="optional" />
            </div>
            <div className="rv-field">
              <span>SL {tgtSlMode==='price'?'₹':tgtSlMode==='pct'?'%':'pts'}</span>
              <input className={`rv-input rv-num ${sl ? 'stop' : ''}`} type="number" step={tgtSlMode==='pct'?'0.1':'0.05'} min="0"
                value={sl} onChange={e=>setSl(e.target.value)} placeholder="optional" />
            </div>
          </div>

          {/* Risk line — always visible once there is something to measure */}
          <div className="rv-riskline">
            {tgtSlMode !== 'price' && (tgtP || slP) ? (
              <span className="rv-muted">
                {tgtP ? <>TGT → <b className="rv-pos rv-num">{inr(tgtP)}</b></> : null}
                {tgtP && slP ? '  ·  ' : null}
                {slP ? <>SL → <b className="rv-neg rv-num">{inr(slP)}</b></> : null}
              </span>
            ) : null}
            <span>Risk <b className="rv-neg rv-num">{risk !== null ? `₹${fmt(risk)}` : '—'}</b></span>
            <span>Reward <b className="rv-pos rv-num">{reward !== null ? `₹${fmt(reward)}` : '—'}</b></span>
            <span>R:R <b className="rv-num">{rr !== null ? rr.toFixed(2) : '—'}</b></span>
            {(slWrongSide || tgtWrongSide) && (
              <span className="rv-warn">⚠ {slWrongSide ? `SL is ${isBuy ? 'above' : 'below'} entry for a ${direction}` : `Target is ${isBuy ? 'below' : 'above'} entry for a ${direction}`}</span>
            )}
          </div>

          {/* Advanced — iceberg · TIF · EOD check · position sizer */}
          <div className={`rv-adv ${advOpen ? 'open' : ''}`}>
            <button type="button" className="rv-adv-h" onClick={() => setAdvOpen(v => !v)} aria-expanded={advOpen}>
              <span>{advOpen ? '▾' : '▸'} Advanced</span>
              <span className="rv-adv-tags">
                {icebergOn && <span className="rv-tag hold">ICEBERG {chunkSize || '?'}</span>}
                {tif && <span className="rv-tag wait">TIF {tif}{tifUnit[0]} → {tifFallback === 'CANCEL' ? 'cancel' : 'mkt'}</span>}
                {eodEnabled && <span className="rv-tag wait">EOD {eodTime || '?'}</span>}
                {!advancedActive && <span className="rv-muted">iceberg · TIF · EOD · sizer</span>}
              </span>
            </button>
            {advOpen && (
              <div className="rv-adv-b">
                <label className="rv-check">
                  <input type="checkbox" checked={icebergOn} onChange={() => setIcebergOn(v => !v)} />
                  <span><b>Iceberg</b> — split into chunks</span>
                </label>
                {icebergOn && (
                  <div className="rv-row">
                    <div className="rv-field">
                      <span>Chunk size</span>
                      <input className="rv-input rv-num" type="number" min="1" value={chunkSize} onChange={e => setChunkSize(e.target.value)} placeholder="e.g. 100" />
                    </div>
                    <div className="rv-field">
                      <span title="0 = next chunk fires right after the previous one fills">Interval (sec)</span>
                      <input className="rv-input rv-num" type="number" min="0" value={iceInterval} onChange={e => setIceInterval(e.target.value)} placeholder="0 = on fill" />
                    </div>
                    {chunkSize && quantity && parseInt(chunkSize) > 0 && (
                      <div className="rv-hint" style={{flexBasis:'100%'}}>{Math.ceil(parseInt(quantity) / parseInt(chunkSize))} legs total · 0 s = next chunk on fill</div>
                    )}
                  </div>
                )}

                <div className="rv-row">
                  <div className="rv-field">
                    <span>Time in force</span>
                    <input className="rv-input rv-num" type="number" min="1" value={tif} onChange={e=>setTif(e.target.value)} placeholder="off" />
                  </div>
                  <div className="rv-field">
                    <span>Unit</span>
                    <select className="rv-input" value={tifUnit} onChange={e=>setTifUnit(e.target.value)}>
                      <option value="seconds">Seconds</option>
                      <option value="minutes">Minutes</option>
                      <option value="hours">Hours</option>
                    </select>
                  </div>
                  <div className="rv-field">
                    <span>On expiry</span>
                    <select className="rv-input" value={tifFallback} onChange={e=>setTifFallback(e.target.value)}>
                      <option value="CANCEL">Cancel</option>
                      <option value="CONVERT_TO_MARKET">To market</option>
                    </select>
                  </div>
                </div>

                <div className="rv-row" style={{alignItems:'center'}}>
                  <label className="rv-check" style={{flex:1}}
                         title={eodEnabled ? `EOD check at ${eodTime} IST — SL is not checked intraday` : 'SL is checked once a day at a set time, not intraday'}>
                    <input type="checkbox" checked={eodEnabled} onChange={() => setEodEnabled(v => !v)} />
                    <span><b>EOD check</b> — SL evaluated once a day</span>
                  </label>
                  {eodEnabled && (
                    <input className="rv-input rv-num" type="time" value={eodTime} onChange={e=>setEodTime(e.target.value)}
                           style={{width:110}} title="SL is checked at this IST time every trading day" />
                  )}
                </div>

                <PositionSizerPanel embedded />
              </div>
            )}
          </div>

          {err && <div className="error-msg" role="alert">{err}</div>}
          {ok  && <div className="rv-ok" role="status">{ok}</div>}

          <button type="button" onClick={submit} disabled={busy}
                  className={`rv-submit ${isBuy ? 'buy' : 'sell'}`}>
            {busy ? 'Placing…' : (
              <>
                <b>{direction}{qtyN ? ` ${qtyN}` : ''}{symbol ? ` ${symbol}` : ''}</b>
                <span>{whatLabel} · {routeLabel}</span>
              </>
            )}
          </button>
          <div className="rv-hint" style={{textAlign:'center'}}>{explain}</div>
        </div>
      </section>
    </div>
  );
}

/* ── Right rail: quote · waiting for trigger · alerts today ── */
function OrderTicketPanel() {
  const { symbol, exchange, liveLtp, quote } = React.useContext(OrderCtx);
  const desk = useDesk();
  const ltps = useLtpMap();

  const pending = (desk.trades || []).filter(t => t.status === 'WAITING_ENTRY' || t.status === 'ORDER_PLACED');
  const today = new Date();
  const ymd = `${today.getFullYear()}-${String(today.getMonth()+1).padStart(2,'0')}-${String(today.getDate()).padStart(2,'0')}`;
  const alerts = (desk.logs || [])
    .filter(l => String(l.logged_at || '').startsWith(ymd) && eventNeedsAttention(l.event_type))
    .slice(0, 6);

  const q = quote || {};
  const chg = q.change_pct != null ? Number(q.change_pct) : null;
  const range = (q.high && q.low && liveLtp && q.high > q.low) ? Math.max(0, Math.min(100, (liveLtp - q.low) / (q.high - q.low) * 100)) : null;

  return (
    <div className="ticket-wrap rv-rail">

      <section className="rv-card">
        <header className="rv-card-h">
          <span className="rv-card-acc" />
          <h3 className="rv-card-title">{symbol || 'Quote'}</h3>
          {symbol && <span className="rv-card-sub">{exchange}</span>}
        </header>
        <div className="rv-card-body">
          {symbol && liveLtp ? (
            <>
              <div style={{display:'flex',alignItems:'baseline',gap:10}}>
                <span className="rv-num" style={{fontSize:22,fontWeight:600}}>{inr(liveLtp)}</span>
                {chg !== null && <span className={`rv-num ${chg >= 0 ? 'rv-pos' : 'rv-neg'}`}>{chg >= 0 ? '+' : ''}{chg.toFixed(2)}%</span>}
              </div>
              {range !== null && (
                <div style={{marginTop:8}} title="Where LTP sits in today's low–high range">
                  <div className="rv-meter"><b className="run" style={{width:`${range}%`}} /></div>
                  <div className="rv-risk-t" style={{marginTop:3}}><span>L {inr(q.low)}</span><span>H {inr(q.high)}</span></div>
                </div>
              )}
              <div className="rv-kv">
                <span>Open</span><b className="rv-num">{q.open != null ? inr(q.open) : '—'}</b>
                <span>Prev close</span><b className="rv-num">{q.close != null ? inr(q.close) : '—'}</b>
                <span>Volume</span><b className="rv-num">{q.volume != null ? Number(q.volume).toLocaleString('en-IN') : '—'}</b>
              </div>
            </>
          ) : <div className="rv-muted" style={{fontSize:12}}>Pick a symbol in the ticket to see its quote.</div>}
        </div>
      </section>

      <section className="rv-card">
        <header className="rv-card-h">
          <span className="rv-card-acc wait" />
          <h3 className="rv-card-title">Waiting for trigger</h3>
          <span className="rv-card-sub">{pending.length}</span>
        </header>
        <div className="rv-card-body" style={{display:'flex',flexDirection:'column',gap:12}}>
          {pending.length === 0 && <div className="rv-muted" style={{fontSize:12}}>No pending entries.</div>}
          {pending.map(t => {
            const live = (liveTickKey(t) && ltps[String(liveTickKey(t))]) ?? t.ltp;
            const d = triggerDistance({ direction: t.direction, trigger: t.entry_price, ltp: live, triggerDirection: t.entry_trigger_direction });
            const placed = t.status === 'ORDER_PLACED';
            const near = d.pct !== null ? Math.max(0, Math.min(100, 100 - d.pct * 20)) : 0; // 0% away = full, 5%+ away = empty
            return (
              <div key={t.id} className="rv-pend">
                <div style={{display:'flex',alignItems:'center',gap:6}}>
                  <SideTag side={t.direction} />
                  <InstrumentName symbol={t.tradingsymbol} />
                  <BrokerTag broker={t.broker} short />
                  <span className="rv-num" style={{marginLeft:'auto'}}>{t.quantity}</span>
                </div>
                <div style={{display:'flex',justifyContent:'space-between',fontSize:11.5,marginTop:4}}>
                  <span className="rv-muted rv-num">{placed ? 'order at broker' : d.label}</span>
                  {!placed && <span className="rv-num" style={{color:'var(--wait)'}}>
                    {d.away === null ? 'no LTP' : d.away === 0 ? 'at trigger' : `₹${fmt(d.away)} · ${d.pct}%`}
                  </span>}
                </div>
                {!placed && <div className="rv-meter" title="Fuller = closer to firing"><b className="wait" style={{width:`${near}%`}} /></div>}
              </div>
            );
          })}
        </div>
      </section>

      <section className="rv-card">
        <header className="rv-card-h">
          <span className="rv-card-acc bad" />
          <h3 className="rv-card-title">Alerts today</h3>
          <span className="rv-card-sub">{alerts.length ? `latest ${alerts.length}` : ''}</span>
        </header>
        <div className="rv-feed">
          {alerts.length === 0 && <div className="rv-muted" style={{fontSize:12,padding:'12px 14px'}}>Nothing needs attention today.</div>}
          {alerts.map(a => (
            <div key={a.id} className="rv-feed-row" title={a.payload || ''}>
              <time className="rv-num">{String(a.logged_at).slice(11, 16)}</time>
              <span className={`rv-tag ${eventTone(a.event_type)}`}>{String(a.event_type).replace(/_/g, ' ')}</span>
              {a.trade_id ? <span className="rv-muted rv-num">#{a.trade_id}</span> : null}
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}

/* ─────────────────── Position Sizer (inside the ticket's Advanced section) ─────────────────── */
function PositionSizerPanel() {
  // ── Inputs ──────────────────────────────────────────────────────────────────
  const [entry,    setEntry]    = useState('');
  const [sl,       setSl]       = useState('');
  const [target,   setTarget]   = useState('');
  const [capital,  setCapital]  = useState('');   // total account capital ₹
  const [riskPct,  setRiskPct]  = useState('1');  // % of capital to risk
  const [riskAmt,  setRiskAmt]  = useState('');   // fixed ₹ risk (alternative)
  const [mode,     setMode]     = useState('pct');// 'pct' | 'amt'

  // ── Output ───────────────────────────────────────────────────────────────────
  const [result,   setResult]   = useState(null);
  const [err,      setErr]      = useState('');
  const [loading,  setLoading]  = useState(false);

  // Auto-populate entry/sl/target from the order form context
  const ctx = React.useContext(OrderCtx);
  const { lotSize, setLotSize } = ctx;
  const handleAutoFill = () => {
    const ltp = ctx.liveLtp;
    if (ctx.triggerPrice) setEntry(ctx.triggerPrice);
    else if (ltp)          setEntry(String(ltp));
    // sl / target: resolve from ctx if already set as price
    if (ctx.tgtSlMode === 'price') {
      if (ctx.sl)     setSl(ctx.sl);
      if (ctx.target) setTarget(ctx.target);
    }
  };

  const calculate = async () => {
    setErr(''); setResult(null);
    const e = parseFloat(entry), s = parseFloat(sl);
    if (!e || !s)     { setErr('Entry and SL are required.'); return; }
    if (e === s)      { setErr('Entry and SL cannot be equal.'); return; }

    const params = new URLSearchParams({
      entry_price: e,
      sl_price:    s,
      direction:   ctx.direction || 'BUY',
      lot_size:    parseInt(lotSize) || 1,
    });

    if (mode === 'pct') {
      const c = parseFloat(capital), r = parseFloat(riskPct);
      if (!c || c <= 0) { setErr('Capital is required for %-of-capital mode.'); return; }
      if (!r || r <= 0) { setErr('Risk % must be positive.'); return; }
      params.set('capital_inr', c);
      params.set('risk_pct',    r);
    } else {
      const r = parseFloat(riskAmt);
      if (!r || r <= 0) { setErr('Risk ₹ must be positive.'); return; }
      params.set('risk_amount_inr', r);
      // pass capital so position-value cap is applied
      const c = parseFloat(capital);
      if (c > 0) params.set('capital_inr', c);
    }

    const tgt = parseFloat(target);
    if (tgt && !isNaN(tgt) && tgt !== e) params.set('target_price', tgt);

    setLoading(true);
    try {
      const res = await api('GET', `/api/trades/position-size?${params}`);
      setResult(res);
    } catch(ex) {
      setErr(ex?.detail || ex?.message || 'Calculation failed');
    } finally {
      setLoading(false);
    }
  };

  const inr2 = v => typeof v === 'number' ? v.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : '—';

  return (
    <div className="rv-sizer">
      <div className="rv-sizer-h">
        <b>Position sizer</b>
        <button type="button" className="rv-btn" onClick={handleAutoFill} title="Copy entry / SL / target from the ticket">↓ From ticket</button>
      </div>
      <div className="rv-row">
        <div className="rv-field"><span>Entry ₹</span>
          <input className="rv-input rv-num" type="number" step="0.05" placeholder="1450" value={entry} onChange={e=>setEntry(e.target.value)} /></div>
        <div className="rv-field"><span>Stop ₹</span>
          <input className="rv-input rv-num" type="number" step="0.05" placeholder="1420" value={sl} onChange={e=>setSl(e.target.value)} /></div>
      </div>
      <div className="rv-row">
        <div className="rv-field"><span>Target ₹ <em>optional</em></span>
          <input className="rv-input rv-num" type="number" step="0.05" placeholder="1510" value={target} onChange={e=>setTarget(e.target.value)} /></div>
        <div className="rv-field"><span title="F&O lot size — also sent with the order so the server checks qty is whole lots">Lot size</span>
          <input className="rv-input rv-num" type="number" step="1" min="1" placeholder="1" value={lotSize} onChange={e=>setLotSize(e.target.value)} /></div>
      </div>
      <div className="rv-seg sm" role="group" aria-label="Risk mode">
        <button type="button" className={mode==='pct'?'on':''} onClick={()=>setMode('pct')}>% of capital</button>
        <button type="button" className={mode==='amt'?'on':''} onClick={()=>setMode('amt')}>Fixed ₹ risk</button>
      </div>
      {mode === 'pct' ? (
        <div className="rv-row">
          <div className="rv-field"><span>Capital ₹</span>
            <input className="rv-input rv-num" type="number" step="10000" placeholder="500000" value={capital} onChange={e=>setCapital(e.target.value)} /></div>
          <div className="rv-field"><span>Risk %</span>
            <input className="rv-input rv-num" type="number" step="0.1" min="0.1" max="5" placeholder="1" value={riskPct} onChange={e=>setRiskPct(e.target.value)} /></div>
        </div>
      ) : (
        <div className="rv-row">
          <div className="rv-field"><span>Risk ₹</span>
            <input className="rv-input rv-num" type="number" step="100" placeholder="2000" value={riskAmt} onChange={e=>setRiskAmt(e.target.value)} /></div>
          <div className="rv-field"><span>Capital ₹ <em>cap</em></span>
            <input className="rv-input rv-num" type="number" step="10000" placeholder="500000" value={capital} onChange={e=>setCapital(e.target.value)} /></div>
        </div>
      )}
      <div style={{display:'flex',gap:8}}>
        <button type="button" className="rv-btn" onClick={calculate} disabled={loading}>{loading ? 'Calculating…' : 'Calculate'}</button>
        {result && result.recommended_qty > 0 && (
          <button type="button" className="rv-btn pri" onClick={() => ctx.onQtyChange(String(result.recommended_qty))}
                  title="Put this quantity into the ticket's Qty field (nothing is placed)">
            Use qty {result.recommended_qty}
          </button>
        )}
      </div>
      {err && <div className="error-msg" style={{marginTop:0}}>{err}</div>}
      {result && (() => {
        const rr = result.reward_risk_ratio;
        const lots = result.lot_size > 1;
        return (
          <div className={`rv-sizer-out ${result.capped_by_capital ? 'capped' : ''}`}>
            {result.capped_by_capital && <div style={{color:'var(--wait)',fontSize:11.5,marginBottom:6}}>⚠ Qty capped — position value would exceed capital</div>}
            <div className="rv-kv">
              <span>Qty</span><b className="rv-num">{lots ? `${result.recommended_qty} (${result.lots} × ${result.lot_size})` : result.recommended_qty}</b>
              <span>Risk / unit</span><b className="rv-num">₹{inr2(result.risk_per_unit)}</b>
              <span>Total risk</span><b className="rv-num rv-neg">₹{inr2(result.total_risk_inr)}</b>
              <span>Position value</span><b className="rv-num">₹{inr2(result.position_value_inr)}</b>
              {rr != null && <><span>Total reward</span><b className="rv-num rv-pos">₹{inr2(result.total_reward_inr)}</b>
                <span>R:R</span><b className="rv-num">{rr.toFixed(2)}R</b></>}
            </div>
          </div>
        );
      })()}
    </div>
  );
}

export { OrderCtx, OrderProvider, OrderFormPanel, OrderTicketPanel, PositionSizerPanel };
