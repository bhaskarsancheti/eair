import { publishDesk } from './desk';
import { useState, useEffect, useRef } from 'react';
import { api } from './utils';
import { Chip } from './ui';
import { eventTone, eventNeedsAttention } from './semantic';

// [2026-10-29 revamp] Event categories for the filter chips (view only).
const CATS = [
  { id: 'all',       label: 'All' },
  { id: 'attention', label: 'Needs attention', dot: 'bad' },
  { id: 'trades',    label: 'Trades',  re: /(TRADE|ENTRY|EXIT|SL_|TARGET|PARTIAL|ICEBERG|TIF|MONITOR|TRAIL|CIRCUIT|REARM|CHASE)/ },
  { id: 'orders',    label: 'Orders',  re: /ORDER/ },
  { id: 'feed',      label: 'Broker feed', re: /(FEED|TICKER|WS_|LTP|SUSPICIOUS|REST_|HTTP|RATE_LIMIT|QUOTA|INSTRUMENT|POSITIONS)/ },
  { id: 'auth',      label: 'Auth / tokens', re: /(AUTH|TOKEN|LOGIN|RELOGIN|TOTP|MINT|SESSION|FIRSTOCK|DATA_PLAN|DATA_API)/ },
  { id: 'recon',     label: 'Reconcile / drift', re: /(RECONCILE|DRIFT|GHOST)/ },
];

const parsePayload = (p) => {
  if (p && typeof p === 'object') return p;
  if (typeof p === 'string') { try { return JSON.parse(p) || {}; } catch { return { text: p }; } }
  return {};
};
// One readable line from a payload: the fields a trader looks for first.
const SUMMARY_KEYS = ['tradingsymbol', 'symbol', 'broker', 'reason', 'error', 'error_message', 'message', 'order_type',
  'direction', 'quantity', 'qty', 'price', 'limit_price', 'ltp', 'fill', 'call', 'status_code', 'verdict', 'detail', 'text'];
const summarise = (obj) => {
  const parts = [];
  for (const k of SUMMARY_KEYS) {
    if (obj[k] === undefined || obj[k] === null || obj[k] === '') continue;
    const v = typeof obj[k] === 'object' ? JSON.stringify(obj[k]) : String(obj[k]);
    parts.push(k === 'tradingsymbol' || k === 'symbol' ? v : `${k.replace(/_/g, ' ')} ${v}`);
    if (parts.length >= 5) break;
  }
  if (!parts.length) {
    const ks = Object.keys(obj).slice(0, 4);
    ks.forEach(k => parts.push(`${k.replace(/_/g, ' ')} ${typeof obj[k] === 'object' ? JSON.stringify(obj[k]) : obj[k]}`));
  }
  return parts.join(' · ').slice(0, 220);
};

function LogsTab() {
  const [logs, setLogs] = useState([]);
  const boxRef = useRef(null);
  const [follow, setFollow] = useState(true);
  // [2026-08-27 FIX / audit 2.10] onForceImport had only a confirm() gate —
  // no guard against clicking it again while the POST from a prior confirm
  // is still in flight, which could fire a duplicate force-import. Tracked
  // by symbol since each row's button is independent.
  const [busySyms, setBusySyms] = useState(new Set());
  const [cat, setCat]       = useState('all');
  const [query, setQuery]   = useState('');
  const [raw, setRaw]       = useState(false);
  const [openRow, setOpenRow] = useState(null);

  useEffect(() => {
    // Also feeds the Trade page's "Alerts today" card (desk.ts) — no second poll.
    const load = () => api('GET', '/api/logs').then(r => { const l = Array.isArray(r) ? r : []; setLogs(l); publishDesk({ logs: l }); }).catch(() => {});
    load(); const id = setInterval(load, 5000); return () => clearInterval(id);
  }, []);

  useEffect(() => {
    if (follow && boxRef.current) boxRef.current.scrollTop = 0;
  }, [logs, follow]);

  const download = () => {
    const txt = logs.map(l => `${l.logged_at}\t${l.event_type}\t${JSON.stringify(l.payload)}`).join('\n');
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([txt], {type:'text/tsv'}));
    a.download = `kite-logs-${new Date().toISOString().slice(0,10)}.tsv`;
    a.click();
  };

  const clearLogs = async () => {
    if (!window.confirm('Clear all log entries? This permanently deletes the audit trail.')) return;
    try {
      await api('DELETE', '/api/logs');
      setLogs([]);
    } catch(e) { alert('Clear failed: ' + e.message); }
  };

  const today = (() => { const d = new Date(); return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`; })();
  const q = query.trim().toUpperCase();
  const inCat = (l) => {
    const t = String(l.event_type || '').toUpperCase();
    if (cat === 'all') return true;
    if (cat === 'attention') return eventNeedsAttention(t);
    const c = CATS.find(x => x.id === cat);
    return c && c.re ? c.re.test(t) : true;
  };
  const shown = logs.filter(l => inCat(l) && (!q || String(l.event_type).toUpperCase().includes(q)
    || (typeof l.payload === 'string' ? l.payload : JSON.stringify(l.payload || '')).toUpperCase().includes(q)
    || String(l.trade_id || '') === q.replace('#', '')));
  const counts = Object.fromEntries(CATS.map(c => [c.id, logs.filter(l => {
    const t = String(l.event_type || '').toUpperCase();
    return c.id === 'all' ? true : c.id === 'attention' ? eventNeedsAttention(t) : c.re.test(t);
  }).length]));

  const forceImportFor = (l, payloadObj) => {
    const sym = payloadObj.tradingsymbol || '';
    const canForceImport = sym && (
      l.event_type === 'RECONCILE_SKIPPED' ||
      l.event_type === 'DRIFT_GHOST_POSITION' ||
      l.event_type === 'DRIFT_GHOST_SUPPRESSED'
    );
    if (!canForceImport) return null;
    const forceImportBusy = busySyms.has(sym);
    const onForceImport = async (e) => {
      e.stopPropagation();
      if (forceImportBusy) return;
      if (!confirm(`Force-import ${sym}?\n\nThis re-tracks the broker-side position even if a recent terminal exit suggested it was already closed.`)) return;
      setBusySyms(prev => new Set(prev).add(sym));
      try {
        await api('POST', '/api/reconcile/force-import', {symbol: sym});
        alert(`Force import started for ${sym}. The Monitor tab will refresh in a few seconds.`);
      } catch(err) { alert('Force import failed: ' + err.message); }
      finally { setBusySyms(prev => { const next = new Set(prev); next.delete(sym); return next; }); }
    };
    return (
      <button className="rv-btn" style={{marginLeft:8}} disabled={forceImportBusy}
        onClick={onForceImport} title={`Force-import ${sym} into the terminal (bypass suppression)`}>
        {forceImportBusy ? '⤓ Importing…' : `⤓ Force Import ${sym}`}
      </button>
    );
  };

  return (
    <div className="rv-logs">
      <div className="rv-toolbar">
        <div className="rv-chips">
          {CATS.map(c => <Chip key={c.id} on={cat === c.id} count={counts[c.id]} dot={c.dot} onClick={() => setCat(c.id)}>{c.label}</Chip>)}
        </div>
        <input className="rv-input rv-search" placeholder="Search type, symbol, #trade…" value={query} onChange={e => setQuery(e.target.value)} aria-label="Search logs" />
        <span style={{flex:1}} />
        <label className="rv-check" style={{fontSize:12,color:'var(--muted)'}}>
          <input type="checkbox" checked={follow} onChange={e=>setFollow(e.target.checked)} /> Follow newest
        </label>
        <label className="rv-check" style={{fontSize:12,color:'var(--muted)'}}>
          <input type="checkbox" checked={raw} onChange={e=>setRaw(e.target.checked)} /> Raw
        </label>
        <button className="rv-btn" onClick={download} title="Download the entries loaded here (latest 200)">↓ TSV</button>
        <a className="rv-btn" href={`/api/logs/export.tsv?date=${today}`} title="Download today's FULL log (not just the latest 200) from the server">↓ Full day</a>
        <button className="rv-btn exit" onClick={clearLogs}>Clear</button>
      </div>

      <section className="rv-card" style={{flex:'1 1 auto',minHeight:0}}>
        <header className="rv-card-h">
          <span className="rv-card-acc" />
          <h3 className="rv-card-title">Event log</h3>
          <span className="rv-card-sub">{shown.length} of {logs.length} loaded · newest first · refreshes every 5 s</span>
        </header>
        <div className={`rv-logbox ${raw ? 'raw' : ''}`} ref={boxRef}>
          {shown.map((l, i) => {
            const payloadObj = parsePayload(l.payload);
            const tone = eventTone(l.event_type);
            const key = l.id ?? i;
            const ts = l.logged_at ? l.logged_at.slice(0,19).replace('T',' ') : '—';
            if (raw) {
              return (
                <div key={key} className={`log-row log-${l.event_type}`}>
                  <span className="rv-muted">{ts}</span>{' '}
                  <span style={{fontWeight:600}}>[{l.event_type}]</span>{' '}
                  {l.trade_id ? <span style={{color:'var(--buy)'}}>#{l.trade_id} </span> : null}
                  {typeof l.payload === 'object' ? JSON.stringify(l.payload) : String(l.payload || '')}
                  {forceImportFor(l, payloadObj)}
                </div>
              );
            }
            const isOpen = openRow === key;
            return (
              <div key={key} className={`rv-logrow ${isOpen ? 'open' : ''}`} onClick={() => setOpenRow(isOpen ? null : key)}>
                <time className="rv-num" title={ts}>{ts.slice(11)}</time>
                <span className={`rv-tag ${tone}`}>{String(l.event_type || '').replace(/_/g, ' ')}</span>
                {l.trade_id ? <span className="rv-num" style={{color:'var(--buy)',flex:'none'}}>#{l.trade_id}</span> : null}
                <span className="rv-logsum">{summarise(payloadObj)}</span>
                {forceImportFor(l, payloadObj)}
                {isOpen && (
                  <pre className="rv-logjson" onClick={e => e.stopPropagation()}>
                    {ts} · {l.event_type}{l.trade_id ? ` · trade #${l.trade_id}` : ''}{'\n'}{JSON.stringify(payloadObj, null, 2)}
                  </pre>
                )}
              </div>
            );
          })}
          {!shown.length && <div className="rv-muted" style={{padding:16,fontSize:12.5}}>{logs.length ? 'No entries match this filter.' : 'No log entries yet.'}</div>}
        </div>
      </section>
    </div>
  );
}

/* ─────────────────── System Tab ─────────────────── */

/* ── Externally-Managed Symbols (used inside SystemTab) ─────────────────── */

export { LogsTab };
