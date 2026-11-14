import React, { useState, useEffect, useContext } from 'react';
import { api, BrokerInfoContext } from './utils';

function ExternallyManagedSection() {
  const [rows, setRows]       = useState([]);
  const [busy, setBusy]       = useState(false);
  const [newSym, setNewSym]   = useState('');
  const load = (signal) => api('GET', '/api/externally-managed', undefined, { signal })
    .then(r => setRows(r && Array.isArray(r.symbols) ? r.symbols : []))
    .catch(e => { if (e?.name !== 'AbortError') setRows([]); });
  useEffect(() => {
    const ctrl = new AbortController();
    load(ctrl.signal);
    const id = setInterval(() => load(ctrl.signal), 15000);
    return () => { clearInterval(id); ctrl.abort(); };
  }, []);

  const remove = async (sym, brk) => {
    if (!confirm(`Remove externally-managed tag for ${sym}?\n\nFuture drift alerts on this symbol will fire normally again.`)) return;
    setBusy(true);
    try {
      await api('DELETE', `/api/externally-managed?symbol=${encodeURIComponent(sym)}&broker=${encodeURIComponent(brk || 'zerodha')}`);
      await load();
    } catch(e) { alert('Remove failed: ' + e.message); }
    finally   { setBusy(false); }
  };

  const add = async () => {
    const s = (newSym || '').trim().toUpperCase();
    if (!s) return;
    setBusy(true);
    try {
      await api('POST', '/api/externally-managed', {symbol: s});
      setNewSym('');
      await load();
    } catch(e) { alert('Tag failed: ' + e.message); }
    finally   { setBusy(false); }
  };

  return (
    <div className="card" style={{marginBottom:12}}>
      <div className="section-header" style={{padding:'8px 4px'}}>
        <span className="section-title">Externally-Managed Symbols ({rows.length})</span>
        <span style={{fontSize:'12px',color:'var(--muted)'}}>
          Symbols traded outside this terminal — drift alerts are silenced for these.
        </span>
      </div>
      <div style={{display:'flex',gap:6,alignItems:'center',marginBottom:8}}>
        <input type="text" placeholder="Add symbol (e.g. NIFTY2651224600CE)"
               value={newSym} onChange={e => setNewSym(e.target.value)}
               style={{flex:1,padding:'4px 8px',fontSize:'12px'}} disabled={busy} />
        <button className="btn btn-sm" onClick={add} disabled={busy || !newSym.trim()}>+ Tag</button>
      </div>
      {rows.length ? (
        <div className="tbl-wrap" style={{maxHeight:200,overflowY:'auto'}}>
          <table style={{fontSize:'12px'}}>
            <thead><tr>
              <th style={{textAlign:'left'}}>Symbol</th>
              <th style={{textAlign:'left'}}>Broker</th>
              <th style={{textAlign:'left'}}>Source</th>
              <th style={{textAlign:'left'}}>Marked</th>
              <th></th>
            </tr></thead>
            <tbody>
              {rows.map(r => (
                <tr key={r.id}>
                  <td style={{fontWeight:600}}>{r.tradingsymbol}</td>
                  <td>{r.broker}</td>
                  <td><span className="m">{r.source}</span></td>
                  <td><span className="m">{r.marked_at ? r.marked_at.slice(0,19).replace('T',' ') : '—'}</span></td>
                  <td><button className="btn btn-xs" disabled={busy}
                              onClick={() => remove(r.tradingsymbol, r.broker)}>Remove</button></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : <span className="m" style={{fontSize:'12px'}}>No externally-managed tags.</span>}
    </div>
  );
}


function SystemTab() {
  const brokerInfo = React.useContext(BrokerInfoContext);
  const [health,   setHealth]   = useState(null);   // { snapshots: [...] }
  const [latency,  setLatency]  = useState(null);   // { overall, by_type, recent }
  const [summary,  setSummary]  = useState(null);   // { findings, counts, error_patterns }
  const [liveHealth, setLiveHealth] = useState(null); // /api/health response with broker status
  const [loading,  setLoading]  = useState(true);
  const [lastRefresh, setLastRefresh] = useState(null);

  const load = () => {
    setLoading(true);
    Promise.all([
      api('GET', '/api/debug/health-trend').catch(() => null),
      api('GET', '/api/debug/latency-stats').catch(() => null),
      api('GET', '/api/debug/summary').catch(() => null),
      api('GET', '/api/health').catch(() => null),
    ]).then(([h, l, s, lh]) => {
      setHealth(h);
      setLatency(l);
      setSummary(s);
      setLiveHealth(lh);
      setLastRefresh(new Date().toLocaleTimeString());
      setLoading(false);
    });
  };

  useEffect(() => { load(); }, []);

  // ── Mini sparkline SVG ─────────────────────────────────────────────────────
  const Sparkline = ({ scores, w = 200, h = 48 }) => {
    if (!scores || scores.length < 2) return (
      <span style={{ color:'var(--muted)', fontSize:'0.8em' }}>No data yet</span>
    );
    const pts = scores.map((s, i) => {
      const x = (i / (scores.length - 1)) * w;
      const y = h - ((s - 0) / 100) * (h - 4) - 2;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    }).join(' ');
    const last = scores[scores.length - 1];
    const col  = last >= 80 ? 'var(--green)' : last >= 50 ? 'var(--yellow)' : 'var(--red)';
    return (
      <svg width={w} height={h} style={{ display:'block', overflow:'visible' }}>
        {/* 80% and 50% guide lines */}
        <line x1={0} y1={h - 0.8*(h-4) - 2} x2={w} y2={h - 0.8*(h-4) - 2}
              stroke="var(--border)" strokeWidth={1} strokeDasharray="3,3" />
        <line x1={0} y1={h - 0.5*(h-4) - 2} x2={w} y2={h - 0.5*(h-4) - 2}
              stroke="var(--border)" strokeWidth={1} strokeDasharray="3,3" />
        <polyline points={pts} fill="none" stroke={col}
                  strokeWidth={2} strokeLinejoin="round" strokeLinecap="round" />
        {/* last point dot */}
        {(() => {
          const lx = w, ly = h - ((last - 0)/100)*(h-4) - 2;
          return <circle cx={lx} cy={ly} r={3} fill={col} />;
        })()}
      </svg>
    );
  };

  // ── Stat card ──────────────────────────────────────────────────────────────
  const StatCard = ({ label, value, unit = '', color = 'var(--fg)' }) => (
    <div style={{
      padding: '12px 16px', background: 'var(--surface2)',
      border: '1px solid var(--border)', borderRadius: 'var(--radius)',
      minWidth: 90, textAlign: 'center',
    }}>
      <div style={{ fontSize: '1.6em', fontWeight: 700, color, fontVariantNumeric: 'tabular-nums' }}>
        {value}<span style={{ fontSize: '0.55em', color: 'var(--muted)', marginLeft: 2 }}>{unit}</span>
      </div>
      <div style={{ fontSize: '0.72em', color: 'var(--muted)', marginTop: 2 }}>{label}</div>
    </div>
  );

  // ── Section header ─────────────────────────────────────────────────────────
  const SectionHead = ({ children }) => (
    <div style={{
      fontSize: '0.72em', fontWeight: 700, color: 'var(--muted)',
      textTransform: 'uppercase', letterSpacing: '0.07em',
      marginBottom: 10, marginTop: 4,
    }}>{children}</div>
  );

  const scores    = (health?.snapshots || []).map(s => s.score);
  const latestScore = scores.length ? scores[scores.length - 1] : null;
  const scoreColor  = latestScore == null ? 'var(--muted)'
                    : latestScore >= 80   ? 'var(--green)'
                    : latestScore >= 50   ? 'var(--yellow)'
                                          : 'var(--red)';

  const LEVEL_COLOR = { critical:'var(--red)', warning:'var(--yellow)', ok:'var(--green)' };
  const LEVEL_ICON  = { critical:'🔴', warning:'🟡', ok:'✅' };

  return (
    <div className="rv-system" style={{ padding: '16px 20px', maxWidth: 1100, margin: '0 auto', overflowY: 'auto', height: '100%' }}>

      {/* Toolbar */}
      <div style={{ display:'flex', alignItems:'center', gap:10, marginBottom:20 }}>
        <h3 style={{ margin:0, flex:1, fontSize:'1em' }}>⚙ System Health &amp; Performance</h3>
        {lastRefresh && <span style={{ fontSize:'0.75em', color:'var(--muted)' }}>Updated {lastRefresh}</span>}
        <button className="btn btn-sm" onClick={load} disabled={loading}>
          {loading ? '⏳' : '↻ Refresh'}
        </button>
      </div>

      {/* ── Externally-Managed Symbols ──────────────────────────────────── */}
      <ExternallyManagedSection />

      {/* ── Max Daily Loss Circuit Breaker ── */}

      {loading && !health && (
        <div style={{ textAlign:'center', padding:'48px 0', color:'var(--muted)' }}>⏳ Loading…</div>
      )}

      {/* ── Phase 4A: Broker Connection Status ── */}
      {liveHealth && (
        <div style={{ marginBottom: 20 }}>
          <SectionHead>Broker Status</SectionHead>
          <div style={{ display:'flex', gap:12, flexWrap:'wrap' }}>
            {Object.entries(liveHealth.brokers || {}).map(([name, brokerData]) => {
              // brokerData now comes directly from /api/health as a rich object
              // {connected, has_credentials, display_name} — no dependency on
              // BrokerInfoContext (fixes race where liveHealth loads before brokerInfo).
              // Graceful fallback: if server is old and still returns a plain bool, degrade safely.
              const isObj        = brokerData !== null && typeof brokerData === 'object';
              const connected    = isObj ? Boolean(brokerData.connected)      : Boolean(brokerData);
              const hasCredentials = isObj ? Boolean(brokerData.has_credentials) : Boolean(brokerInfo.brokers?.[name]?.connected);
              const label        = (isObj && brokerData.display_name)
                                   ? brokerData.display_name
                                   : (name.charAt(0).toUpperCase() + name.slice(1));
              // Two dimensions: session live (connected) and credentials set (hasCredentials).
              // "Active" = live session present regardless of which broker is routing orders.
              // Routing broker is already shown by the header badges — no duplication here.
              const statusText  = !hasCredentials ? 'Not configured'
                                : connected       ? 'Active (Connected)'
                                :                   'Inactive (Disconnected)';
              const dotColor    = !hasCredentials ? 'var(--yellow,#f59e0b)'
                                : connected       ? 'var(--green)'
                                :                   'var(--red)';
              const borderColor = !hasCredentials ? 'var(--border)'
                                : connected       ? 'var(--green)'
                                :                   'rgba(239,68,68,0.4)';
              const textColor   = !hasCredentials ? 'var(--yellow,#f59e0b)'
                                : connected       ? 'var(--green)'
                                :                   'var(--red)';
              return (
                <div key={name} style={{
                  display:'flex', alignItems:'center', gap:8,
                  padding:'8px 14px', background:'var(--surface2)',
                  border:`1px solid ${borderColor}`,
                  borderRadius:'var(--radius)',
                }}>
                  <span style={{
                    width:8, height:8, borderRadius:'50%',
                    background: dotColor,
                    flexShrink:0,
                  }} />
                  <span style={{fontWeight:600,fontSize:'0.9em'}}>{label}</span>

                  <span style={{fontSize:'0.78em', color: textColor}}>
                    {statusText}
                  </span>
                </div>
              );
            })}
            {liveHealth.ticker_connected !== undefined && (
              <div style={{
                display:'flex', alignItems:'center', gap:8,
                padding:'8px 14px', background:'var(--surface2)',
                border:`1px solid ${liveHealth.ticker_connected ? 'var(--green)' : 'var(--red)'}`,
                borderRadius:'var(--radius)',
              }}>
                <span style={{
                  width:8, height:8, borderRadius:'50%',
                  background: liveHealth.ticker_connected ? 'var(--green)' : 'var(--red)',
                  flexShrink:0,
                }} />
                <span style={{fontWeight:600,fontSize:'0.9em'}}>WebSocket Ticker</span>
                <span style={{fontSize:'0.78em',color: liveHealth.ticker_connected ? 'var(--green)' : 'var(--red)'}}>
                  {liveHealth.ticker_connected ? 'Live' : 'Offline'}
                </span>
              </div>
            )}
          </div>
        </div>
      )}

      {/* ── Row 1: Health score + sparkline ── */}
      {health !== null && (
        <div style={{ marginBottom: 24 }}>
          <SectionHead>System Health (24h)</SectionHead>
          <div style={{
            display: 'flex', gap: 20, alignItems: 'flex-start', flexWrap: 'wrap',
            padding: '14px 18px', background: 'var(--surface2)',
            border: '1px solid var(--border)', borderRadius: 'var(--radius)',
          }}>
            {/* Score */}
            <div style={{ textAlign: 'center', minWidth: 80 }}>
              <div style={{ fontSize: '3em', fontWeight: 800, lineHeight: 1, color: scoreColor }}>
                {latestScore ?? '—'}
              </div>
              <div style={{ fontSize: '0.72em', color: 'var(--muted)', marginTop: 4 }}>/ 100</div>
              <div style={{ fontSize: '0.72em', color: scoreColor, marginTop: 2, fontWeight: 600 }}>
                {latestScore == null ? 'No data' : latestScore >= 80 ? 'Healthy' : latestScore >= 50 ? 'Degraded' : 'Critical'}
              </div>
            </div>
            {/* Sparkline */}
            <div style={{ flex: 1, minWidth: 160 }}>
              <Sparkline scores={scores} w={320} h={52} />
              <div style={{ display:'flex', justifyContent:'space-between', fontSize:'0.68em', color:'var(--muted)', marginTop:3 }}>
                <span>{scores.length ? `${scores.length} samples` : ''}</span>
                <span style={{color:'var(--green)'}}>— 80%</span>
                <span style={{color:'var(--yellow)'}}>— 50%</span>
              </div>
            </div>
            {/* Counts from latest summary */}
            {summary?.counts && (
              <div style={{ display:'flex', flexDirection:'column', gap:6, fontSize:'0.84em' }}>
                <span style={{color:'var(--red)',fontWeight:600}}>🔴 {summary.counts.critical} Critical</span>
                <span style={{color:'var(--yellow)',fontWeight:600}}>🟡 {summary.counts.warning} Warning</span>
                <span style={{color:'var(--green)',fontWeight:600}}>✅ {summary.counts.ok} OK</span>
              </div>
            )}
          </div>
        </div>
      )}

      {/* ── Row 2: Active issues ── */}
      {summary?.findings && (() => {
        const issues = summary.findings.filter(f => f.level !== 'ok');
        if (!issues.length) return (
          <div style={{ marginBottom: 24 }}>
            <SectionHead>Active Issues</SectionHead>
            <div style={{
              padding: '10px 14px', background: 'var(--surface2)',
              border: '1px solid var(--border)', borderRadius: 'var(--radius)',
              fontSize: '0.84em', color: 'var(--green)',
            }}>✅ No active issues</div>
          </div>
        );
        return (
          <div style={{ marginBottom: 24 }}>
            <SectionHead>Active Issues ({issues.length})</SectionHead>
            {issues.map((f, i) => (
              <div key={i} style={{
                display:'flex', gap:10, padding:'8px 12px', marginBottom:4,
                background:'var(--surface)', border:'1px solid var(--border)',
                borderLeft:`3px solid ${LEVEL_COLOR[f.level]}`,
                borderRadius:'var(--radius)', fontSize:'0.84em', lineHeight:'1.4',
              }}>
                <span style={{flexShrink:0}}>{LEVEL_ICON[f.level]}</span>
                <span><b style={{color:'var(--muted)',marginRight:6}}>{f.category}</b>{f.message}</span>
              </div>
            ))}
          </div>
        );
      })()}

      {/* ── Row 3: Latency stats ── */}
      <div style={{ marginBottom: 24 }}>
        <SectionHead>Tick → Trigger Latency (Today)</SectionHead>
        {loading ? (
          <div style={{
            padding:'10px 14px', background:'var(--surface2)',
            border:'1px solid var(--border)', borderRadius:'var(--radius)',
            fontSize:'0.84em', color:'var(--muted)',
          }}>Loading latency data…</div>
        ) : (!latency || !latency.overall) ? (
          <div style={{
            padding:'10px 14px', background:'var(--surface2)',
            border:'1px solid var(--border)', borderRadius:'var(--radius)',
            fontSize:'0.84em', color:'var(--muted)',
          }}>No trigger events today yet — latency data populates as trades fire.</div>
        ) : (<>
            {/* Overall stat cards */}
            <div style={{ display:'flex', gap:10, flexWrap:'wrap', marginBottom:14 }}>
              <StatCard label="Avg"   value={latency.overall.avg_ms} unit="ms"
                color={latency.overall.avg_ms < 100 ? 'var(--green)' : latency.overall.avg_ms < 500 ? 'var(--yellow)' : 'var(--red)'} />
              <StatCard label="p95"   value={latency.overall.p95_ms} unit="ms"
                color={latency.overall.p95_ms < 200 ? 'var(--green)' : latency.overall.p95_ms < 800 ? 'var(--yellow)' : 'var(--red)'} />
              <StatCard label="Max"   value={latency.overall.max_ms} unit="ms" />
              <StatCard label="Min"   value={latency.overall.min_ms} unit="ms" color="var(--green)" />
              <StatCard label="Triggers" value={latency.overall.count} />
            </div>

            {/* Per-type breakdown */}
            {latency.by_type.length > 1 && (
              <div style={{
                display:'grid', gridTemplateColumns:'repeat(auto-fill,minmax(180px,1fr))', gap:8, marginBottom:14,
              }}>
                {latency.by_type.map((bt, i) => (
                  <div key={i} style={{
                    padding:'8px 12px', background:'var(--surface)',
                    border:'1px solid var(--border)', borderRadius:'var(--radius)', fontSize:'0.82em',
                  }}>
                    <div style={{fontWeight:700,marginBottom:4,color:'var(--fg)',fontSize:'0.85em'}}>
                      {bt.event_type.replace('_TRIGGERED','').replace('_ICEBERG',' (iceberg)')}
                    </div>
                    <div style={{color:'var(--muted)'}}>
                      avg <b style={{color:'var(--fg)'}}>{bt.avg_ms}ms</b>
                      {' · '}p95 <b style={{color:'var(--fg)'}}>{bt.p95_ms}ms</b>
                      {' · '}n={bt.count}
                    </div>
                  </div>
                ))}
              </div>
            )}

            {/* Recent trigger timeline */}
            {latency.recent.length > 0 && (
              <>
                <div style={{fontSize:'0.72em',color:'var(--muted)',marginBottom:6}}>LAST {latency.recent.length} TRIGGERS</div>
                <div style={{
                  border:'1px solid var(--border)', borderRadius:'var(--radius)',
                  overflow:'hidden', fontSize:'0.82em',
                }}>
                  <div style={{
                    display:'grid', gridTemplateColumns:'1fr 1.4fr auto auto',
                    padding:'5px 10px', background:'var(--surface2)',
                    borderBottom:'1px solid var(--border)', color:'var(--muted)',
                    fontWeight:700, fontSize:'0.9em',
                  }}>
                    <span>Time</span><span>Event</span><span style={{textAlign:'right'}}>LTP</span><span style={{textAlign:'right',minWidth:60}}>Latency</span>
                  </div>
                  {latency.recent.map((r, i) => {
                    const ms = r.latency_ms;
                    const msCol = ms < 100 ? 'var(--green)' : ms < 500 ? 'var(--yellow)' : 'var(--red)';
                    return (
                      <div key={i} style={{
                        display:'grid', gridTemplateColumns:'1fr 1.4fr auto auto',
                        padding:'5px 10px',
                        borderBottom: i < latency.recent.length-1 ? '1px solid var(--border)' : 'none',
                        background: i % 2 === 0 ? 'var(--surface)' : 'var(--surface2)',
                      }}>
                        <span style={{color:'var(--muted)'}}>{r.logged_at ? r.logged_at.slice(11,19) : '—'}</span>
                        <span>{r.event_type.replace('_TRIGGERED','')}</span>
                        <span style={{textAlign:'right',color:'var(--muted)'}}>{r.ltp ? `₹${r.ltp}` : '—'}</span>
                        <span style={{textAlign:'right',minWidth:60,fontWeight:600,color:msCol,fontVariantNumeric:'tabular-nums'}}>
                          {ms < 1 ? ms.toFixed(2) : ms < 10 ? ms.toFixed(1) : ms.toFixed(0)}ms
                        </span>
                      </div>
                    );
                  })}
                </div>
              </>
            )}
          </>)}
        </div>

      {/* ── Row 4: Error patterns ── */}
      {summary?.error_patterns !== undefined && (
        <div style={{ marginBottom: 24 }}>
          <SectionHead>Error Patterns (Last 200 Events)</SectionHead>
          {!summary.error_patterns.length ? (
            <div style={{
              padding:'10px 14px', background:'var(--surface2)',
              border:'1px solid var(--border)', borderRadius:'var(--radius)',
              fontSize:'0.84em', color:'var(--green)',
            }}>✅ No error events in recent history</div>
          ) : (
            <div style={{ display:'flex', flexWrap:'wrap', gap:8 }}>
              {summary.error_patterns.map((ep, i) => {
                const hot = ep.count > 5;
                return (
                  <div key={i} style={{
                    display:'flex', alignItems:'center', gap:8,
                    padding:'8px 14px', background:'var(--surface)',
                    border:`1px solid ${hot ? 'var(--red)' : 'var(--border)'}`,
                    borderRadius:'var(--radius)', fontSize:'0.84em',
                  }}>
                    <span style={{fontWeight:700}}>{ep.type}</span>
                    <span style={{
                      background: hot ? 'var(--red)' : 'var(--surface2)',
                      color: hot ? '#fff' : 'var(--muted)',
                      borderRadius:10, padding:'1px 8px', fontWeight:600,
                      fontSize:'0.9em',
                    }}>×{ep.count}</span>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {/* ── Row 5: Backtest Replay (P2-5) ── */}
      <ReplayPanel />

    </div>
  );
}


/* ─────────── Backtest Replay Panel (P2-5) ─────────── */
function ReplayPanel() {
  const PLACEHOLDER = `ts\to\th\tl\tc\tv
2024-01-15T09:15:00\t450.00\t455.50\t449.00\t453.00\t12000
2024-01-15T09:20:00\t453.00\t458.00\t452.00\t457.50\t9500
2024-01-15T09:25:00\t457.50\t462.00\t456.00\t460.00\t8200`;

  const [open,       setOpen]       = useState(false);
  const [entry,      setEntry]      = useState('');
  const [sl,         setSl]         = useState('');
  const [target,     setTarget]     = useState('');
  const [direction,  setDirection]  = useState('BUY');
  const [qty,        setQty]        = useState('1');
  const [trigDir,    setTrigDir]    = useState('IMMEDIATE');
  const [tsvText,    setTsvText]    = useState('');
  const [result,     setResult]     = useState(null);
  const [err,        setErr]        = useState('');
  const [loading,    setLoading]    = useState(false);

  const parseBars = (raw) => {
    const lines = raw.trim().split('\n').filter(l => l.trim());
    const bars = [];
    for (const line of lines) {
      const cols = line.split('\t');
      if (cols.length < 5) continue;
      const [ts, o, h, l, c, v] = cols;
      if (isNaN(parseFloat(o))) continue; // skip header
      bars.push({ ts: ts.trim(), o: parseFloat(o), h: parseFloat(h),
                  l: parseFloat(l), c: parseFloat(c), v: parseInt(v||0) });
    }
    return bars;
  };

  const runReplay = async () => {
    setErr(''); setResult(null);
    const bars = parseBars(tsvText);
    if (!bars.length) { setErr('Paste at least one valid bar (TSV: ts o h l c v)'); return; }
    if (!entry) { setErr('Entry price is required'); return; }
    setLoading(true);
    try {
      const body = {
        entry_price: parseFloat(entry),
        sl_price:    sl     ? parseFloat(sl)     : null,
        target_price: target ? parseFloat(target) : null,
        direction,
        quantity:    parseInt(qty) || 1,
        entry_trigger_direction: trigDir,
        bars,
      };
      const r = await api('POST', '/api/debug/replay', body);
      setResult(r);
    } catch(e) { setErr(String(e)); }
    finally { setLoading(false); }
  };

  const exitColor = (t) => t === 'TARGET_TRIGGERED' ? 'var(--green)'
                          : t === 'SL_TRIGGERED'     ? 'var(--red)'
                          : 'var(--muted)';

  return (
    <div style={{ marginBottom: 24 }}>
      <div style={{ display:'flex', alignItems:'center', gap:10, marginBottom: open ? 12 : 0 }}>
        <div style={{
          fontSize: '0.72em', fontWeight: 700, color: 'var(--muted)',
          textTransform: 'uppercase', letterSpacing: '0.07em', flex:1,
        }}>Backtest Replay</div>
        <button className="btn btn-sm" onClick={() => setOpen(v => !v)}>
          {open ? '▲ Hide' : '▼ Open Replay'}
        </button>
      </div>

      {open && (
        <div style={{
          padding: '16px', background: 'var(--surface2)',
          border: '1px solid var(--border)', borderRadius: 'var(--radius)',
        }}>
          <div style={{ display:'grid', gridTemplateColumns:'repeat(3,1fr)', gap:10, marginBottom:12 }}>
            {[
              ['Entry Price', entry, setEntry],
              ['SL Price (opt)', sl, setSl],
              ['Target (opt)', target, setTarget],
            ].map(([lbl, val, setVal]) => (
              <div key={lbl}>
                <div style={{fontSize:'0.74em',color:'var(--muted)',marginBottom:3}}>{lbl}</div>
                <input type="number" step="0.05" className="form-input"
                  value={val} onChange={e => setVal(e.target.value)}
                  style={{width:'100%', background:'var(--surface)', color:'var(--fg)',
                          border:'1px solid var(--border)', borderRadius:4, padding:'4px 8px'}} />
              </div>
            ))}
          </div>
          <div style={{ display:'grid', gridTemplateColumns:'repeat(3,1fr)', gap:10, marginBottom:12 }}>
            <div>
              <div style={{fontSize:'0.74em',color:'var(--muted)',marginBottom:3}}>Direction</div>
              <select value={direction} onChange={e => setDirection(e.target.value)}
                style={{width:'100%', background:'var(--surface)', color:'var(--fg)',
                        border:'1px solid var(--border)', borderRadius:4, padding:'4px 8px'}}>
                <option>BUY</option><option>SELL</option>
              </select>
            </div>
            <div>
              <div style={{fontSize:'0.74em',color:'var(--muted)',marginBottom:3}}>Quantity</div>
              <input type="number" min="1" className="form-input" value={qty}
                onChange={e => setQty(e.target.value)}
                style={{width:'100%', background:'var(--surface)', color:'var(--fg)',
                        border:'1px solid var(--border)', borderRadius:4, padding:'4px 8px'}} />
            </div>
            <div>
              <div style={{fontSize:'0.74em',color:'var(--muted)',marginBottom:3}}>Entry Trigger</div>
              <select value={trigDir} onChange={e => setTrigDir(e.target.value)}
                style={{width:'100%', background:'var(--surface)', color:'var(--fg)',
                        border:'1px solid var(--border)', borderRadius:4, padding:'4px 8px'}}>
                <option value="IMMEDIATE">Immediate (first bar)</option>
                <option value="ABOVE">Above (breakout)</option>
                <option value="BELOW">Below (dip/stop)</option>
              </select>
            </div>
          </div>

          <div style={{marginBottom:10}}>
            <div style={{fontSize:'0.74em',color:'var(--muted)',marginBottom:3}}>
              OHLCV Bars (TSV — columns: ts, o, h, l, c, v)
            </div>
            <textarea rows={6} value={tsvText} onChange={e => setTsvText(e.target.value)}
              placeholder={PLACEHOLDER}
              style={{
                width:'100%', boxSizing:'border-box',
                background:'var(--surface)', color:'var(--fg)',
                border:'1px solid var(--border)', borderRadius:4,
                padding:'6px 8px', fontSize:'0.8em',
                fontFamily:'monospace', resize:'vertical',
              }} />
          </div>

          <div style={{display:'flex', gap:8, alignItems:'center'}}>
            <button className="btn" onClick={runReplay} disabled={loading}>
              {loading ? '⏳ Running…' : '▶ Run Replay'}
            </button>
            <button className="btn btn-sm" onClick={() => { setResult(null); setErr(''); }}>Clear</button>
          </div>

          {err && <div style={{color:'var(--red)',marginTop:8,fontSize:'0.84em'}}>{err}</div>}

          {result && (
            <div style={{marginTop:16, padding:'12px 14px', background:'var(--surface)',
                         border:'1px solid var(--border)', borderRadius:'var(--radius)'}}>
              {/* Summary row */}
              <div style={{display:'flex', flexWrap:'wrap', gap:12, marginBottom:12}}>
                <div style={{textAlign:'center', minWidth:80}}>
                  <div style={{fontSize:'0.72em', color:'var(--muted)', marginBottom:2}}>Entry</div>
                  <div style={{fontWeight:700, color: result.entry_triggered ? 'var(--green)' : 'var(--red)'}}>
                    {result.entry_triggered ? `Bar ${result.entry_bar_index + 1}` : 'Not triggered'}
                  </div>
                  {result.entry_bar_ts && <div style={{fontSize:'0.7em', color:'var(--muted)'}}>{result.entry_bar_ts.slice(0,19)}</div>}
                </div>
                <div style={{textAlign:'center', minWidth:80}}>
                  <div style={{fontSize:'0.72em', color:'var(--muted)', marginBottom:2}}>Exit</div>
                  <div style={{fontWeight:700, color: exitColor(result.exit_type)}}>
                    {result.exit_type ? result.exit_type.replace('_TRIGGERED','').replace('_',' ') : '—'}
                  </div>
                  {result.exit_bar_ts && <div style={{fontSize:'0.7em', color:'var(--muted)'}}>{result.exit_bar_ts.slice(0,19)}</div>}
                </div>
                {result.pnl !== null && (
                  <div style={{textAlign:'center', minWidth:80}}>
                    <div style={{fontSize:'0.72em', color:'var(--muted)', marginBottom:2}}>P&amp;L</div>
                    <div style={{fontWeight:700, color: result.pnl >= 0 ? 'var(--green)' : 'var(--red)'}}>
                      ₹{result.pnl >= 0 ? '+' : ''}{result.pnl.toFixed(2)}
                    </div>
                  </div>
                )}
                <div style={{textAlign:'center', minWidth:60}}>
                  <div style={{fontSize:'0.72em', color:'var(--muted)', marginBottom:2}}>Bars in trade</div>
                  <div style={{fontWeight:700}}>{result.bars_in_trade} / {result.bars_total}</div>
                </div>
                <div style={{textAlign:'center', minWidth:70}}>
                  <div style={{fontSize:'0.72em', color:'var(--muted)', marginBottom:2}}>MAE</div>
                  <div style={{fontWeight:700, color:'var(--red)'}}>-₹{result.max_adverse_excursion.toFixed(2)}</div>
                </div>
                <div style={{textAlign:'center', minWidth:70}}>
                  <div style={{fontSize:'0.72em', color:'var(--muted)', marginBottom:2}}>MFE</div>
                  <div style={{fontWeight:700, color:'var(--green)'}}>+₹{result.max_favorable_excursion.toFixed(2)}</div>
                </div>
              </div>
              {/* Event log */}
              {result.events.length > 0 && (
                <div style={{fontSize:'0.82em'}}>
                  <div style={{color:'var(--muted)', marginBottom:4, fontWeight:600}}>EVENT LOG</div>
                  {result.events.map((ev, i) => (
                    <div key={i} style={{display:'flex', gap:16, padding:'3px 0',
                      borderBottom: i < result.events.length-1 ? '1px solid var(--border)' : 'none'}}>
                      <span style={{color:'var(--muted)', minWidth:60}}>Bar {ev.bar_index+1}</span>
                      <span style={{color:'var(--muted)', minWidth:130}}>{ev.ts?.slice(0,19)}</span>
                      <span style={{fontWeight:600, color: exitColor(ev.type)}}>{ev.type.replace('_',' ')}</span>
                      {ev.price !== null && <span style={{color:'var(--muted)'}}>@ ₹{Number(ev.price).toFixed(2)}</span>}
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}


/* ─────────────────── App ─────────────────── */

export { SystemTab };
