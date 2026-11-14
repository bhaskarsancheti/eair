import React, { useState, useEffect, useRef, useCallback } from 'react';
import type { WsMessage, BrokerStatus } from './types';
import { createRoot } from 'react-dom/client';
import { BrokerInfoContext, dispatchLtp, api, playSound } from './utils';
import { AuthScreen } from './AuthScreen';
import { Header } from './Header';
import { SettingsModal } from './SettingsModal';
import { OrderProvider, OrderFormPanel, OrderTicketPanel, PositionSizerPanel } from './OrderForm';
import { PositionsTab } from './PositionsTab';
import { TradesTab } from './TradesTab';
import { HoldingsTab } from './HoldingsTab';
import { OrdersTab } from './OrdersTab';
import { LogsTab } from './LogsTab';
import { ChartsTab } from './ChartsTab';
import { SystemTab } from './SystemTab';
import './mobile.css';
import './revamp.css';
import { MainNav, KpiStrip } from './DeskChrome';
import { UiKit } from './UiKit';
import { Toaster, CommandPalette, useGlobalShortcuts, toastFromWs } from './CommandBar';

function App() {
  const [authed, setAuthed]       = useState(false);
  const [tab, setTab]             = useState('trade');
  const [ticker, setTicker]       = useState(false);
  const [showSettings, setSettings] = useState(false);
  const [showMore,     setShowMore]     = useState(false);
  const [palette, setPalette] = useState<{open:boolean, initial:string}>({ open: false, initial: '' });
  const openPalette = useCallback((initial = '') => setPalette({ open: true, initial: typeof initial === 'string' ? initial : '' }), []);
  const openSettings = useCallback(() => setSettings(true), []);
  const [tradeLeftWidth,  setTradeLeftWidth]  = useState(380);
  const [tradeRightWidth, setTradeRightWidth] = useState(300);
  const wsRef      = useRef<WebSocket | null>(null);
  // Exponential-backoff delay for WS reconnects (ms). Starts at 1 s, caps at 60 s.
  // Reset to 1 s on every successful onopen so a stable connection doesn't penalise
  // the next disconnect.
  const wsDelayRef  = useRef(1000);
  // Broker status — { active: "zerodha", brokers: { zerodha: {connected,display_name}, dhan: {...} } }
  const [brokerInfo, setBrokerInfo] = useState<BrokerStatus>({ active: 'zerodha', brokers: {} });

  // Left divider resize (between form and positions)
  const startResize = useCallback((e: React.MouseEvent<HTMLElement>) => {
    e.preventDefault();
    const startX = e.clientX;
    const startW = tradeLeftWidth;
    const divider = e.currentTarget;
    divider.classList.add('dragging');
    const onMove = (ev: MouseEvent) => setTradeLeftWidth(Math.max(220, Math.min(700, startW + ev.clientX - startX)));
    const onUp   = () => {
      divider.classList.remove('dragging');
      document.removeEventListener('mousemove', onMove);
      document.removeEventListener('mouseup', onUp);
    };
    document.addEventListener('mousemove', onMove);
    document.addEventListener('mouseup', onUp);
  }, [tradeLeftWidth]);

  // Right divider resize (between positions and ticket+sizer)
  const startResizeRight = useCallback((e: React.MouseEvent<HTMLElement>) => {
    e.preventDefault();
    const startX = e.clientX;
    const startW = tradeRightWidth;
    const divider = e.currentTarget;
    divider.classList.add('dragging');
    // Moving left → increase right width; moving right → decrease
    const onMove = (ev: MouseEvent) => setTradeRightWidth(Math.max(220, Math.min(600, startW - (ev.clientX - startX))));
    const onUp   = () => {
      divider.classList.remove('dragging');
      document.removeEventListener('mousemove', onMove);
      document.removeEventListener('mouseup', onUp);
    };
    document.addEventListener('mousemove', onMove);
    document.addEventListener('mouseup', onUp);
  }, [tradeRightWidth]);

  useEffect(() => {
    if (!authed) return;
    // health poll
    const hpoll = setInterval(() => {
      // On failure (server down / network error) explicitly mark ticker offline
      // so the badge flips to "Offline" within one poll cycle rather than staying
      // green indefinitely because the catch was a silent no-op.
      api('GET', '/api/health').then((h: any) => setTicker(!!h.ticker_connected)).catch(() => setTicker(false));
    }, 5000);
    api('GET', '/api/health').then((h: any) => setTicker(!!h.ticker_connected)).catch(() => setTicker(false));

    // broker status — fetch once on auth; refreshed on BROKER_SWITCHED event
    api('GET', '/api/broker/status').then(b => setBrokerInfo(b as BrokerStatus)).catch(() => {});

    // WebSocket
    const connect = () => {
      const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
      const ws = new WebSocket(`${proto}//${location.host}/ws`);
      wsRef.current = ws;
      ws.onmessage = (e: MessageEvent) => {
        try {
          const m = JSON.parse(e.data) as WsMessage;
          try { toastFromWs(m); } catch(_) {}
          if (m.type === 'TRADE_TRIGGERED') {
            if (m.data?.reason === 'TARGET_TRIGGERED') playSound('target');
            else if (m.data?.reason === 'SL_TRIGGERED') playSound('sl');
          } else if (m.type === 'ENTRY_TRIGGERED') playSound('entry');
          else if (m.type === 'SYSTEM') setTicker(!!m.data?.ticker_connected);
          else if (m.type === 'AUTH_SUCCESS') setAuthed(true);
          else if (m.type === 'AUTH_LOGOUT') {
            // Server cleared the Kite access token — reset to Zerodha auth screen
            setAuthed(false);
            setTicker(false);
          }
          else if (m.type === 'BROKER_SWITCHED' || m.type === 'DHAN_AUTH_SUCCESS') {
            // Refresh broker status when a switch or Dhan login happens
            api('GET', '/api/broker/status').then(b => setBrokerInfo(b as BrokerStatus)).catch(() => {});
          }
          else if (m.type === 'LTP_UPDATE' && m.data) dispatchLtp(m.data, m.prev_close);
          else if (m.type === 'POSITIONS_UPDATE' && Array.isArray(m.data)) {
            window.dispatchEvent(new CustomEvent('positions_update', { detail: m.data }));
            // 2026-08-03: `degraded` names any broker whose positions fetch failed
            // this cycle. Dispatched separately so an empty snapshot can be shown
            // as "broker unreachable" instead of "you have no positions".
            window.dispatchEvent(new CustomEvent('positions_degraded', {
              detail: Array.isArray((m as any).degraded) ? (m as any).degraded : [],
            }));
          }
          else if (m.type === 'ICEBERG_UPDATE' && m.data)
            window.dispatchEvent(new CustomEvent('iceberg_update', { detail: m.data }));
          else if (m.type === 'TRADES_UPDATE' && Array.isArray(m.data))
            window.dispatchEvent(new CustomEvent('trades_update', { detail: m.data }));
          else if (m.type === 'HOLDINGS_UPDATE' && m.data)
            window.dispatchEvent(new CustomEvent('holdings_update', { detail: m }));
          else if (m.type === 'POSITIONS_REFRESH')
            // Signal PositionsTab to re-fetch /api/trades and rebuild its tradeMap.
            // Fired by order_sync whenever a trade transitions to MONITORING so that
            // Target/SL appear immediately after an entry fills — without a page reload.
            window.dispatchEvent(new CustomEvent('positions_refresh'));
        } catch(_) {}
      };
      // onopen: connection established — reset backoff counter and re-sync
      // server-side state.  After a server restart Dhan may be disconnected
      // and Zerodha token may have changed — re-fetching here ensures the
      // header badges and Settings modal reflect reality immediately.
      ws.onopen = () => {
        wsDelayRef.current = 1000;
        api('GET', '/api/broker/status').then(b => setBrokerInfo(b as BrokerStatus)).catch(() => {});
        api('GET', '/api/health').then((h: any) => setTicker(!!h.ticker_connected)).catch(() => {});
      };
      // onerror: some browsers fire this without a subsequent onclose;
      // force-close so the onclose reconnect path always runs.
      ws.onerror = () => { ws.close(); };
      // onclose: reconnect with exponential backoff + jitter.
      // 4003 = Policy Violation (unauthorized) — stop retrying;
      // the user needs to re-authenticate before the WS will accept them.
      ws.onclose = (evt: CloseEvent) => {
        if (evt.code === 4003) return;
        // Server is unreachable — immediately reflect that in the UI.
        // brokerInfo retains the last-seen values otherwise, causing both
        // Zerodha and Dhan badges to stay green after the terminal shuts down.
        setTicker(false);
        setBrokerInfo(prev => ({
          ...prev,
          brokers: Object.fromEntries(
            Object.entries(prev.brokers).map(([k, v]) => [k, { ...(v as object), connected: false }])
          ),
        }) as BrokerStatus);
        const delay = wsDelayRef.current;
        wsDelayRef.current = Math.min(delay * 2 + Math.random() * 300, 60000);
        setTimeout(connect, delay);
      };
    };
    connect();
    const ping = setInterval(() => {
      if (wsRef.current?.readyState === WebSocket.OPEN) wsRef.current.send('ping');
    }, 25000);
    return () => { clearInterval(hpoll); clearInterval(ping); wsRef.current?.close(); };
  }, [authed]);

  // relogin kept as no-op — the Header component now manages auto-login directly.
  const relogin = () => {};

  // Hidden component gallery for the revamp (open /#ui-kit). Not in the nav.
  const [showKit, setShowKit] = useState(() => window.location.hash === '#ui-kit');
  useEffect(() => {
    const onHash = () => setShowKit(window.location.hash === '#ui-kit');
    window.addEventListener('hashchange', onHash);
    return () => window.removeEventListener('hashchange', onHash);
  }, []);


  useGlobalShortcuts({ setTab, openPalette });

  if (!authed) return <AuthScreen onAuth={() => setAuthed(true)} />;

  return (
    <BrokerInfoContext.Provider value={brokerInfo}>
    <div style={{display:'flex',flexDirection:'column',height:'100%'}}>
      <Header ticker={ticker} onRelogin={relogin} onSettings={()=>setSettings(true)}
              brokerInfo={brokerInfo} onBrokerSwitch={(nb: BrokerStatus) => setBrokerInfo(nb)}
              nav={<MainNav tab={tab} onTab={setTab} />} />
      {tab === 'trade' && <KpiStrip />}
      {showKit && <div className="content"><UiKit /></div>}
      <div className="content" style={showKit ? {display:'none'} : undefined}>
        <div className={`pane trade-pane ${tab==='trade'   ?'active':''}`}>
          <OrderProvider>
            {/* LEFT: Order Form */}
            <div className="trade-col-form" style={{flex:`0 0 ${tradeLeftWidth}px`}}>
              <OrderFormPanel />
            </div>
            <div className="trade-divider" onMouseDown={startResize} title="Drag to resize" />
            {/* MIDDLE: Positions */}
            <div className="trade-col-mid">
              <PositionsTab />
            </div>
            <div className="trade-divider" onMouseDown={startResizeRight} title="Drag to resize" />
            {/* RIGHT: Order Ticket + Position Sizer */}
            <div className="trade-col-right" style={{flex:`0 0 ${tradeRightWidth}px`}}>
              <OrderTicketPanel />
            </div>
          </OrderProvider>
        </div>
        <div className={`pane ${tab==='holdings'   ?'active':''}`}><HoldingsTab /></div>
        <div className={`pane ${tab==='orders'     ?'active':''}`}><OrdersTab /></div>
        <div className={`pane ${tab==='trades'     ?'active':''}`}><TradesTab /></div>
        <div className={`pane ${tab==='charts'     ?'active':''}`}><ChartsTab /></div>
        <div className={`pane ${tab==='logs'       ?'active':''}`}><LogsTab /></div>
        <div className={`pane ${tab==='system'     ?'active':''}`}><SystemTab /></div>
      </div>

      {/* ── Bottom nav — mobile only (shown via CSS) ── */}
      {(() => {
        const PRIMARY = [
          { id: 'trade',    label: 'Trade',    icon: '⬡' },
          { id: 'holdings', label: 'Holdings', icon: '◫' },
          { id: 'orders',   label: 'Orders',   icon: '≡' },
          { id: 'trades',   label: 'Monitor',  icon: '◈' },
        ];
        const MORE = [
          { id: 'charts',    label: 'Charts',    icon: '▤' },
          { id: 'logs',      label: 'Logs',      icon: '≋' },
          { id: 'system',    label: 'System',    icon: '⬡' },
        ];
        const moreActive = MORE.some(m => m.id === tab);
        return (
          <>
            {showMore && (
              <div className="more-drawer open" onClick={() => setShowMore(false)}>
                {MORE.map(m => (
                  <button key={m.id}
                    className={`more-drawer-item${tab === m.id ? ' active' : ''}`}
                    onClick={e => { e.stopPropagation(); setTab(m.id); setShowMore(false); }}>
                    <span className="nav-icon">{m.icon}</span>
                    {m.label}
                  </button>
                ))}
              </div>
            )}
            <nav className="bottom-nav" aria-label="Main navigation">
              {PRIMARY.map(p => (
                <button key={p.id}
                  className={`bottom-nav-item${tab === p.id ? ' active' : ''}`}
                  onClick={() => { setTab(p.id); setShowMore(false); }}>
                  <span className="nav-icon">{p.icon}</span>
                  {p.label}
                </button>
              ))}
              <button
                className={`bottom-nav-item${moreActive ? ' active' : ''}`}
                onClick={() => setShowMore(v => !v)}>
                <span className="nav-icon">⋯</span>
                More
              </button>
            </nav>
          </>
        );
      })()}
      {showSettings && <SettingsModal onClose={()=>setSettings(false)} />}
      {palette.open && <CommandPalette open initial={palette.initial} onClose={() => setPalette({ open: false, initial: '' })}
        setTab={setTab} openSettings={openSettings} />}
      <Toaster />
    </div>
    </BrokerInfoContext.Provider>
  );
}


createRoot(document.getElementById('root')!).render(<App />);
