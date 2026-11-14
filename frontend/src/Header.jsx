import { useState, useEffect } from 'react';
import { api } from './utils';
import { marketSession, istParts } from './semantic';

function Header({ ticker, onRelogin, onSettings, brokerInfo = { active: 'zerodha', brokers: {} }, onBrokerSwitch, nav }) {
  const [theme, setTheme]           = useState(localStorage.getItem('arch-theme') || localStorage.getItem('kite-theme') || 'dark');

  const [switchingTo, setSwitchingTo] = useState(null); // broker key being switched to, or null

  // Firstock (2026-10-10) is LOGIN-ONLY: it is deliberately NOT in
  // /api/broker/status (OrderForm builds its broker picker from that list), so
  // its badge reads its own endpoint and can never become the active broker.
  const [firstock, setFirstock] = useState(null);
  useEffect(() => {
    let alive = true;
    const load = () => api('GET', '/api/auth/firstock/status')
      .then(s => { if (alive) setFirstock(s); })
      .catch(() => { if (alive) setFirstock(f => f ? { ...f, connected: false } : f); });
    load();
    const t = setInterval(load, 60000);
    return () => { alive = false; clearInterval(t); };
  }, []);

  const [showThemePicker, setShowThemePicker] = useState(false);
  const themeOptions = [
    {id:'dark',       label:'Dark',        glyph:'☾'},
    {id:'light',      label:'Light',       glyph:'☀'},
    {id:'indigo',     label:'Indigo',       glyph:'◆'},
    {id:'silver',     label:'Pure Silver', glyph:'○'},
    {id:'mono',       label:'Mono',        glyph:'◐'},
  ];
  const applyTheme = (next) => {
    setTheme(next);
    document.documentElement.setAttribute('data-theme', next);
    localStorage.setItem('arch-theme', next);
    // Keep legacy key in sync for any code still reading it.
    localStorage.setItem('kite-theme', next);
    setShowThemePicker(false);
  };
  // Phase 6: the command palette changes theme through this event.
  useEffect(() => {
    const onTheme = (e) => { if (themeOptions.some(o => o.id === e.detail)) applyTheme(e.detail); };
    window.addEventListener('rv-theme', onTheme);
    return () => window.removeEventListener('rv-theme', onTheme);
  });
  const [showMenu,     setShowMenu]     = useState(false);
  // Close the overflow menu when clicking outside.
  useEffect(() => {
    if (!showMenu) return;
    const onDoc = () => setShowMenu(false);
    const t = setTimeout(() => document.addEventListener('click', onDoc), 0);
    return () => { clearTimeout(t); document.removeEventListener('click', onDoc); };
  }, [showMenu]);

  // Close the picker when clicking outside.
  useEffect(() => {
    if (!showThemePicker) return;
    const onDoc = () => setShowThemePicker(false);
    // Defer to next tick so the opening click doesn't immediately close it.
    const t = setTimeout(() => document.addEventListener('click', onDoc), 0);
    return () => { clearTimeout(t); document.removeEventListener('click', onDoc); };
  }, [showThemePicker]);

  const [debugState,   setDebugState]   = useState('idle'); // idle | loading | ok | err
  const [showAiDebug,  setShowAiDebug]  = useState(false);
  const [sparkScores,  setSparkScores]  = useState([]); // health sparkline data

  // Load health sparkline once on mount (no polling — it's a 15-min sampled metric)
  useEffect(() => {
    fetch('/api/debug/health-trend', { credentials: 'include' })
      .then(r => r.ok ? r.json() : null)
      .then(d => {
        if (d && d.snapshots) {
          setSparkScores(d.snapshots.map(s => s.score));
        }
      })
      .catch(() => {});
  }, []);

  const exportDebug = async () => {
    if (debugState === 'loading') return;
    setDebugState('loading');
    try {
      const res = await fetch('/api/debug/report', {
        method: 'GET',
        credentials: 'include',
        headers: { 'Accept': 'text/plain' },
      });
      if (res.status === 401) {
        setDebugState('err');
        setTimeout(() => setDebugState('idle'), 4000);
        alert('Session expired — please log in again.');
        window.location.href = '/login';
        return;
      }
      if (!res.ok) {
        const errText = await res.text().catch(() => '');
        throw new Error(`Server error ${res.status}${errText ? ': ' + errText.slice(0,120) : ''}`);
      }
      const text = await res.text();
      if (!text || text.trim().length === 0) throw new Error('Server returned an empty report');
      const blob = new Blob([text], { type: 'text/plain' });
      const url  = URL.createObjectURL(blob);
      const now  = new Date();
      const pad  = n => String(n).padStart(2, '0');
      const ts   = `${now.getFullYear()}-${pad(now.getMonth()+1)}-${pad(now.getDate())}`
                 + `-${pad(now.getHours())}-${pad(now.getMinutes())}`;
      const a    = document.createElement('a');
      a.href     = url;
      a.download = `kite-debug-${ts}.txt`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      setDebugState('ok');
      setTimeout(() => setDebugState('idle'), 3000);
    } catch (e) {
      setDebugState('err');
      setTimeout(() => setDebugState('idle'), 5000);
      alert('Debug export failed: ' + e.message);
    }
  };

  const doLogout = async () => {
    try {
      await fetch('/api/auth/logout', { method: 'POST', credentials: 'include' });
    } catch(_) {}
    window.location.href = '/login';
  };


  // ── Broker switch handler ────────────────────────────────────────────────
  const doSwitchBroker = async (target) => {
    if (switchingTo || target === brokerInfo.active) return;
    setSwitchingTo(target);
    try {
      await api('POST', '/api/broker/switch', { broker: target });
      // Refresh status from server (broadcast also triggers this, but fetch directly too)
      const nb = await api('GET', '/api/broker/status');
      onBrokerSwitch && onBrokerSwitch(nb);
    } catch (e) {
      alert('Broker switch failed: ' + (e.message || e));
    } finally {
      setSwitchingTo(null);
    }
  };

  const fsConnected = !!(firstock && firstock.connected);

  return (
    <div className="header rv-header">
      <div className="logo">
        <span className="logo-glyph" aria-hidden="true">☀</span>
        <span className="logo-name">EAIR</span>
        <span className="logo-sub">v1.1</span>
      </div>

      {nav}

      <span className="rv-header-spacer" />

      {/* 2026-10-12: status chips grouped so narrow screens can move them to their own row */}
      <div className="header-brokers">
        <SessionPill />

        {/* ── Broker chips — also the order-routing switch (click a connected, inactive broker) ── */}
        {['zerodha', 'dhan'].map(key => {
          const info      = (brokerInfo.brokers || {})[key] || {};
          const isActive  = brokerInfo.active === key;
          const connected = !!info.connected;
          const label     = info.display_name || (key === 'zerodha' ? 'Zerodha' : 'Dhan');
          const isBusy    = switchingTo === key;
          const canSwitch = !isActive && connected && !switchingTo;
          const sub = key === 'zerodha'
            ? (connected ? (ticker ? 'ticker live' : 'ticker offline') : 'logged out')
            : (connected ? 'connected' : 'logged out');
          return (
            <button
              key={key}
              type="button"
              className={`rv-bchip ${key === 'zerodha' ? 'z' : 'd'}${isActive ? ' active' : ''}${connected ? '' : ' off'}`}
              title={
                isActive    ? `${label} is the active broker — all orders route here` :
                !connected  ? `${label} not connected — log in via ⚙ Settings` :
                isBusy      ? 'Switching…' :
                              `Switch order routing to ${label}`
              }
              onClick={() => canSwitch && doSwitchBroker(key)}
              style={{ cursor: canSwitch ? 'pointer' : 'default' }}
            >
              <span className={`rv-dot ${connected ? (key === 'zerodha' && !ticker ? 'wait' : 'run') : 'bad'}`} />
              {isBusy ? 'Switching…' : label}
              <small className="hide-laptop">{sub}</small>
              {isActive && <span className="rv-route" title="Orders route to this broker">ROUTE</span>}
            </button>
          );
        })}

        {/* Firstock — login-only chip (never in the routing list); opens Settings.
            Hidden unless the server has FIRSTOCK_ENABLED (status endpoint answers). */}
        {firstock && <button
          key="firstock"
          type="button"
          className={`rv-bchip login${fsConnected ? '' : ' off'}`}
          title={fsConnected
            ? `Firstock logged in${firstock.user_name ? ' — ' + firstock.user_name : ''} (login only, not used for orders yet)`
            : 'Firstock not connected — log in via ⚙ Settings (login only, not used for orders yet)'}
          onClick={() => onSettings && onSettings()}
        >
          <span className={`rv-dot ${fsConnected ? 'run' : 'bad'}`} />
          Firstock
          <small className="hide-laptop">login only</small>
        </button>}

        <BreakerPill onOpen={onSettings} />
      </div>

      {/* Health sparkline — last 96 health snapshots (24 h × 15 min) */}
      <span className="hide-laptop" style={{display:'contents'}}>
      {sparkScores.length >= 2 && (() => {
        const W = 56, H = 20;
        const scores = sparkScores.slice(-32); // show last 32 points to keep it compact
        const min = Math.min(...scores);
        const max = Math.max(...scores, min + 1); // prevent divide-by-zero
        const pts = scores.map((s, i) => {
          const x = (i / (scores.length - 1)) * W;
          const y = H - ((s - min) / (max - min)) * (H - 2) - 1;
          return `${x.toFixed(1)},${y.toFixed(1)}`;
        }).join(' ');
        const lastScore = scores[scores.length - 1];
        const lineColor = lastScore >= 80 ? 'var(--run)' :
                          lastScore >= 50 ? 'var(--wait)' : 'var(--bad)';
        return (
          <span title={`System health (last ${scores.length} checks, current: ${lastScore}/100)`}
                style={{ display:'flex', alignItems:'center', gap:4, cursor:'default' }}>
            <svg width={W} height={H} style={{ display:'block', overflow:'visible' }}>
              <polyline points={pts}
                fill="none" stroke={lineColor} strokeWidth="1.5"
                strokeLinejoin="round" strokeLinecap="round" />
            </svg>
            <span className="rv-num" style={{ fontSize:'11px', color: lineColor }}>
              {lastScore}
            </span>
          </span>
        );
      })()}
      </span>

      {/* Overflow menu — Export report · AI Debug · Logout (all widths) */}
      <div style={{ position:'relative' }}>
        <button type="button" className="rv-btn icon" aria-label="More actions" title="Export report · AI Debug · Logout"
                onClick={(e) => { e.stopPropagation(); setShowMenu(v => !v); }}
                style={debugState === 'ok' ? { borderColor:'var(--run)', color:'var(--run)' }
                     : debugState === 'err' ? { borderColor:'var(--bad)', color:'var(--bad)' } : undefined}>
          {debugState === 'loading' ? '…' : debugState === 'ok' ? '✓' : debugState === 'err' ? '✗' : '⋯'}
        </button>
        {showMenu && (
          <div className="rv-menu" onClick={e => e.stopPropagation()}>
            <button type="button" onClick={() => { exportDebug(); setShowMenu(false); }} disabled={debugState === 'loading'}>
              ⬇ Export diagnostic report
            </button>
            <button type="button" onClick={() => { setShowAiDebug(true); setShowMenu(false); }}>
              ⚕ AI Debug
            </button>
            <hr />
            <button type="button" onClick={() => { doLogout(); setShowMenu(false); }} className="muted">
              ⏏ Log out of EAIR
            </button>
          </div>
        )}
      </div>
      {showAiDebug && <AiDebugModal onClose={() => setShowAiDebug(false)} />}

      <button type="button" className="rv-btn rv-kbtn hide-mobile" title="Command palette (Ctrl/⌘+K) · B buy · S sell · F2 symbol · 1–7 tabs"
        aria-label="Command palette"
        onClick={() => window.dispatchEvent(new KeyboardEvent('keydown', { key: 'k', ctrlKey: true }))}>⌘K</button>
      <button type="button" className="rv-btn icon" onClick={onSettings} title="Settings" aria-label="Settings">⚙</button>
      <div style={{position:'relative'}}>
        <button type="button" className="rv-btn"
                onClick={(e)=>{e.stopPropagation(); setShowThemePicker(v=>!v);}}
                style={{height:30}}
                title={`Theme: ${themeOptions.find(o=>o.id===theme)?.label || theme}`}>
          {themeOptions.find(o=>o.id===theme)?.glyph || '◐'} ▾
        </button>
        {showThemePicker && (
          <div className="rv-menu" onClick={(e)=>e.stopPropagation()}>
            {themeOptions.map(opt => {
              const active = theme === opt.id;
              return (
                <button type="button" key={opt.id} onClick={()=>applyTheme(opt.id)} className={active ? 'on' : ''}>
                  <span style={{width:16,textAlign:'center'}}>{opt.glyph}</span>
                  <span style={{flex:1}}>{opt.label}</span>
                  {active && <span style={{color:'var(--run)'}}>✓</span>}
                </button>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}

/* ─────────────────── Session pill (IST clock, ticks every second) ─────────────────── */
function SessionPill() {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const t = setInterval(() => setNow(new Date()), 1000);
    return () => clearInterval(t);
  }, []);
  const s = marketSession(now);
  const { hhmmss } = istParts(now);
  const label = s === 'open' ? 'Market open' : s === 'pre-open' ? 'Pre-open' : s === 'weekend' ? 'Weekend' : 'Market closed';
  const tone  = s === 'open' ? 'run' : s === 'pre-open' ? 'wait' : 'done';
  return (
    <span className="rv-pill" title="NSE session by IST clock (09:15–15:30, Mon–Fri). Exchange holidays are not checked.">
      <span className={`rv-dot ${tone}`} />
      <span className="hide-tablet">{label} ·</span>
      <b className="rv-num">{hhmmss}</b>
      <span className="hide-tablet">IST</span>
    </span>
  );
}

/* ─────────────────── Daily-loss circuit breaker pill ─────────────────── */
// GET /api/risk/circuit-breaker is served from memory (no broker call); 15 s poll.
function BreakerPill({ onOpen }) {
  const [cb, setCb] = useState(null);
  useEffect(() => {
    let alive = true;
    const load = () => api('GET', '/api/risk/circuit-breaker')
      .then(r => { if (alive) setCb(r); })
      .catch(() => {});
    load();
    const t = setInterval(load, 15000);
    return () => { alive = false; clearInterval(t); };
  }, []);
  if (!cb) return null;
  const pnl = Number(cb.day_pnl) || 0;
  const limit = Number(cb.limit) || 0;
  const pnlTxt = `${pnl >= 0 ? '+' : '−'}₹${Math.abs(pnl).toLocaleString('en-IN', { maximumFractionDigits: 0 })}`;
  const limTxt = limit ? `₹${Math.abs(limit).toLocaleString('en-IN', { maximumFractionDigits: 0 })}` : '';
  const used = limit < 0 && pnl < 0 ? Math.min(1, pnl / limit) : 0;
  const cls = cb.tripped ? 'bad' : used >= 0.7 ? 'wait' : '';
  return (
    <button type="button" className={`rv-pill ${cls}`} onClick={onOpen}
            title={cb.tripped
              ? `Circuit breaker TRIPPED${cb.tripped_at ? ' at ' + cb.tripped_at : ''} — new entries are blocked. Reset in Settings.`
              : cb.enabled
                ? `Daily loss limit: realised P&L of terminal-placed exits today (from fills) is ${pnlTxt}. New entries are blocked at −${limTxt}.`
                : 'Daily loss limit is OFF — set it in Settings → Risk.'}>
      <span aria-hidden="true">⛨</span>
      {cb.tripped ? <b style={{color:'var(--bad)'}}>Breaker tripped</b> : (
        <>
          <span className="hide-tablet">Loss limit</span>
          <b className={`rv-num ${pnl > 0 ? 'rv-pos' : pnl < 0 ? 'rv-neg' : ''}`}>{pnlTxt}</b>
          <span>{cb.enabled ? `of −${limTxt}` : '· off'}</span>
        </>
      )}
    </button>
  );
}

/* ─────────────────── AI Debug Modal ─────────────────── */
function AiDebugModal({ onClose }) {
  const [state,         setState]         = useState('loading'); // loading | done | err
  const [findings,      setFindings]      = useState([]);
  const [counts,        setCounts]        = useState({ critical: 0, warning: 0, ok: 0 });
  const [genAt,         setGenAt]         = useState('');
  const [copyMsg,       setCopyMsg]       = useState('');
  const [dlState,       setDlState]       = useState('idle'); // idle | loading | ok | err
  const [errorPatterns, setErrorPatterns] = useState([]);

  useEffect(() => {
    api('GET', '/api/debug/summary')
      .then(data => {
        setFindings(data.findings       || []);
        setCounts(data.counts           || { critical: 0, warning: 0, ok: 0 });
        setGenAt(data.generated_at      || '');
        setErrorPatterns(data.error_patterns || []);
        setState('done');
      })
      .catch(e => { setState('err'); });
  }, []);

  const LEVEL_ICON  = { critical: '🔴', warning: '🟡', ok: '✅' };
  const LEVEL_COLOR = {
    critical: 'var(--red)',
    warning:  'var(--yellow)',
    ok:       'var(--green)',
  };

  const copyPrompt = async () => {
    try {
      // Download full report text first, then build a ready-to-paste prompt
      const res = await fetch('/api/debug/report', { credentials: 'include' });
      const txt = await res.text();
      const prompt =
        "I need help debugging my Kite trading terminal (FastAPI + KiteConnect). " +
        "Please analyze the diagnostic report below, identify any issues, and suggest fixes:\n\n" +
        txt;
      await navigator.clipboard.writeText(prompt);
      setCopyMsg('Copied! Paste into Claude.ai or any AI assistant.');
      setTimeout(() => setCopyMsg(''), 4000);
    } catch(e) {
      setCopyMsg('Copy failed — try the Download button instead.');
      setTimeout(() => setCopyMsg(''), 4000);
    }
  };

  const downloadReport = async () => {
    if (dlState === 'loading') return;
    setDlState('loading');
    try {
      const res  = await fetch('/api/debug/report', { credentials: 'include' });
      const text = await res.text();
      const blob = new Blob([text], { type: 'text/plain' });
      const url  = URL.createObjectURL(blob);
      const now  = new Date();
      const pad  = n => String(n).padStart(2, '0');
      const ts   = `${now.getFullYear()}-${pad(now.getMonth()+1)}-${pad(now.getDate())}`
                 + `-${pad(now.getHours())}-${pad(now.getMinutes())}`;
      const a    = document.createElement('a');
      a.href     = url;
      a.download = `kite-debug-${ts}.txt`;
      document.body.appendChild(a); a.click(); document.body.removeChild(a);
      URL.revokeObjectURL(url);
      setDlState('ok');
      setTimeout(() => setDlState('idle'), 3000);
    } catch(e) {
      setDlState('err');
      setTimeout(() => setDlState('idle'), 4000);
    }
  };

  // Group findings by category
  const categories = {};
  findings.forEach(f => {
    if (!categories[f.category]) categories[f.category] = [];
    categories[f.category].push(f);
  });

  return (
    <div className="overlay" onClick={onClose}>
      <div className="modal" style={{ width: 580, maxWidth: '96vw', maxHeight: '80vh', overflow: 'auto' }}
           onClick={e => e.stopPropagation()}>

        {/* Header */}
        <div style={{ display:'flex', alignItems:'center', marginBottom:16, gap:10 }}>
          <h3 style={{ margin:0, flex:1 }}>🤖 AI Debug Analysis</h3>
          {genAt && <span style={{ fontSize:'0.75em', color:'var(--muted)' }}>{genAt}</span>}
          <button className="btn btn-sm" onClick={onClose} style={{ color:'var(--muted)' }}>✕</button>
        </div>

        {/* Loading */}
        {state === 'loading' && (
          <div style={{ textAlign:'center', padding:'32px 0', color:'var(--muted)' }}>
            ⏳ Running diagnostics…
          </div>
        )}

        {/* Error */}
        {state === 'err' && (
          <div style={{ color:'var(--red)', padding:'16px 0' }}>
            ⚠ Failed to load diagnostic summary. Is the server running?
          </div>
        )}

        {/* Results */}
        {state === 'done' && <>
          {/* Score bar */}
          <div style={{
            display:'flex', gap:16, marginBottom:20,
            padding:'10px 14px', background:'var(--surface2)',
            border:'1px solid var(--border)', borderRadius:'var(--radius)',
          }}>
            <span style={{ color:'var(--red)',    fontWeight:600 }}>🔴 {counts.critical} Critical</span>
            <span style={{ color:'var(--yellow)', fontWeight:600 }}>🟡 {counts.warning} Warning</span>
            <span style={{ color:'var(--green)',  fontWeight:600 }}>✅ {counts.ok} OK</span>
          </div>

          {/* Findings by category */}
          {Object.entries(categories).map(([cat, items]) => (
            <div key={cat} style={{ marginBottom:14 }}>
              <div style={{ fontSize:'0.78em', fontWeight:700, color:'var(--muted)',
                            textTransform:'uppercase', letterSpacing:'0.06em', marginBottom:6 }}>
                {cat}
              </div>
              {items.map((f, i) => (
                <div key={i} style={{
                  display:'flex', gap:10, padding:'7px 10px', marginBottom:4,
                  background:'var(--surface)', border:'1px solid var(--border)',
                  borderLeft:`3px solid ${LEVEL_COLOR[f.level]}`,
                  borderRadius:'var(--radius)', fontSize:'0.84em', lineHeight:'1.45',
                }}>
                  <span style={{ flexShrink:0 }}>{LEVEL_ICON[f.level]}</span>
                  <span>{f.message}</span>
                </div>
              ))}
            </div>
          ))}

          {/* Error patterns */}
          {errorPatterns.length > 0 && (
            <div style={{ marginBottom:14 }}>
              <div style={{ fontSize:'0.78em', fontWeight:700, color:'var(--muted)',
                            textTransform:'uppercase', letterSpacing:'0.06em', marginBottom:6 }}>
                Error Patterns (last 200 events)
              </div>
              <div style={{ display:'flex', flexWrap:'wrap', gap:6 }}>
                {errorPatterns.map((ep, i) => (
                  <span key={i} style={{
                    padding:'3px 10px', borderRadius:12,
                    background:'var(--surface2)', border:'1px solid var(--border)',
                    fontSize:'0.82em', color: ep.count > 5 ? 'var(--red)' : 'var(--yellow)',
                  }}>
                    {ep.type} ×{ep.count}
                  </span>
                ))}
              </div>
            </div>
          )}

          {/* Copy prompt + download */}
          <div style={{ marginTop:20, display:'flex', gap:8, flexWrap:'wrap', alignItems:'center' }}>
            <button className="btn btn-sm btn-primary" onClick={copyPrompt}
                    title="Copy a ready-to-paste prompt containing this report for Claude.ai">
              📋 Copy prompt for Claude.ai
            </button>
            <button className="btn btn-sm" onClick={downloadReport}
                    style={{
                      ...(dlState==='ok'  ? {background:'var(--green)',color:'#fff',borderColor:'transparent'} : {}),
                      ...(dlState==='err' ? {background:'var(--red)',  color:'#fff',borderColor:'transparent'} : {}),
                    }}>
              {dlState==='loading' ? '⏳ Downloading…' :
               dlState==='ok'      ? '✓ Downloaded'    :
               dlState==='err'     ? '✗ Failed'        : '📥 Download full report (.txt)'}
            </button>
          </div>
          {copyMsg && (
            <div style={{ marginTop:8, fontSize:'0.82em', color:'var(--green)' }}>{copyMsg}</div>
          )}
        </>}
      </div>
    </div>
  );
}

/* ─────────────────── Settings Modal ─────────────────── */

export { Header };
