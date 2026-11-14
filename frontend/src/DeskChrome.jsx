/**
 * DeskChrome.jsx — grouped main nav + Trade KPI strip (revamp Phase 1, 2026-10-28).
 * Both read the shared desk snapshot (desk.ts); neither calls the API.
 */
import { useDesk, monitorCounts } from './desk';
import { Kpi, Meter } from './ui';
import { rupees } from './semantic';

// Trade · Monitor | Orders · Holdings | Charts | Logs · System
const NAV_GROUPS = [
  [{ id: 'trade', label: 'Trade' }, { id: 'trades', label: 'Monitor' }],
  [{ id: 'orders', label: 'Orders' }, { id: 'holdings', label: 'Holdings' }],
  [{ id: 'charts', label: 'Charts' }],
  [{ id: 'logs', label: 'Logs' }, { id: 'system', label: 'System' }],
];

export function MainNav({ tab, onTab }) {
  const desk = useDesk();
  const mc = monitorCounts(desk.trades);
  return (
    <nav className="tabs top-tabs rv-nav" aria-label="Main navigation">
      {NAV_GROUPS.map((g, gi) => (
        <span key={gi} className="rv-nav-group">
          {gi > 0 && <span className="rv-nav-sep" aria-hidden="true" />}
          {g.map(t => (
            <button key={t.id} type="button" className={`tab rv-nav-item ${tab === t.id ? 'active' : ''}`}
                    aria-current={tab === t.id ? 'page' : undefined} onClick={() => onTab(t.id)}>
              {t.label}
              {t.id === 'trades' && (mc.active + mc.pending) > 0 && (
                <span className={`rv-nav-badge ${mc.pending ? 'wait' : 'run'}`}
                      title={`${mc.active} active · ${mc.pending} pending`}>
                  {mc.active + mc.pending}
                </span>
              )}
            </button>
          ))}
        </span>
      ))}
    </nav>
  );
}

function brokerMargin(funds, key) {
  const info = ((funds && funds.brokers) || {})[key] || { connected: false };
  const avail = Number(info.available_margin) || 0;
  const used = Number(info.used_margin) || 0;
  const cash = Number(info.available_cash) || 0;
  const pct = avail + used > 0 ? (used / (avail + used)) * 100 : 0;
  return { connected: !!info.connected, avail, used, cash, pct };
}

export function KpiStrip() {
  const desk = useDesk();
  const mc = monitorCounts(desk.trades);
  const open = desk.positions.filter(p => !p.is_squared_off && p.quantity).length;
  const flat = desk.positions.length - open;
  const z = brokerMargin(desk.funds, 'zerodha');
  const d = brokerMargin(desk.funds, 'dhan');
  const pnlCls = (x) => (x > 0 ? 'rv-pos' : x < 0 ? 'rv-neg' : '');
  const loading = desk.updatedAt === 0;

  return (
    <div className="rv-kpis" aria-label="Key numbers">
      <Kpi label="Positions P&L today"
           value={loading ? '—' : rupees(desk.totalPnl, { sign: true, decimals: 0 })}
           valueClass={pnlCls(desk.totalPnl)}
           sub={`squared-off ${rupees(desk.realisedPnl, { sign: true, decimals: 0 })} · open ${rupees(desk.openPnl, { sign: true, decimals: 0 })}`}
           title="Sum of today's broker positions (both brokers), live-ticked. Same number as the positions table total." />
      <Kpi label="Positions"
           value={<>{open} <small>open</small>{flat ? <> · {flat} <small>flat</small></> : null}</>}
           sub={desk.degraded.length ? `⚠ ${desk.degraded.map(x => x.broker || x).join(', ')} not answering` : 'both brokers answering'} />
      <Kpi label="Monitored"
           value={desk.trades === null ? '—' : <>{mc.active} <small>active</small> · <span style={{ color: mc.pending ? 'var(--wait)' : undefined }}>{mc.pending}</span> <small>pending</small></>}
           sub={mc.noStop ? <span style={{ color: 'var(--wait)' }}>{mc.noStop} active without SL</span> : (mc.active ? 'every active trade has a stop' : 'nothing being watched')} />
      <div className="rv-kpi-group">
        <Kpi label={<><span style={{ color: 'var(--brk-z)' }}>Zerodha</span> margin</>}
             dim={!z.connected}
             value={z.connected ? rupees(z.avail) : 'not connected'}
             sub={z.connected ? `used ${rupees(z.used)} · cash ${rupees(z.cash)}` : null}>
          {z.connected && <Meter pct={z.pct} tone="z" />}
        </Kpi>
        <Kpi label={<><span style={{ color: 'var(--brk-d)' }}>Dhan</span> margin</>}
             dim={!d.connected}
             value={d.connected ? rupees(d.avail) : 'not connected'}
             sub={d.connected ? `used ${rupees(d.used)} · cash ${rupees(d.cash)}` : null}>
          {d.connected && <Meter pct={d.pct} tone="d" />}
        </Kpi>
      </div>
    </div>
  );
}
