/**
 * UiKit.jsx — hidden gallery of the revamp components (open /#ui-kit).
 * Static sample values only; no API calls. Used to review all 5 themes.
 */
import { useState } from 'react';
import {
  Tag, SideTag, BrokerTag, TradeStatusTag, OrderStatusTag, InstrumentName, RiskBar,
  Kpi, Meter, Chip, Chips, Segmented, Card, Drawer, Dot,
} from './ui';

export function UiKit() {
  const [side, setSide] = useState('BUY');
  const [otype, setOtype] = useState('MARKET');
  const [filter, setFilter] = useState('active');
  const [drawer, setDrawer] = useState(false);
  return (
    <div className="rv-kit">
      <div>
        <h2>Tags</h2>
        <div className="rv-kit-row">
          <SideTag side="BUY" /><SideTag side="SELL" /><SideTag qty={0} />
          <BrokerTag broker="zerodha" /><BrokerTag broker="dhan" /><BrokerTag broker="firstock" />
          <BrokerTag broker="zerodha" short /><BrokerTag broker="dhan" short />
          <Tag tone="opt">CE</Tag><Tag tone="outline">MIS</Tag>
        </div>
        <div className="rv-kit-row" style={{ marginTop: 8 }}>
          {['WAITING_ENTRY', 'MONITORING', 'PARTIAL_EXIT', 'SL_TRIGGERED', 'TARGET_TRIGGERED', 'MANUALLY_EXITED'].map(s => <TradeStatusTag key={s} status={s} />)}
        </div>
        <div className="rv-kit-row" style={{ marginTop: 8 }}>
          {['TRIGGER PENDING', 'OPEN', 'COMPLETE', 'PART_TRADED', 'REJECTED', 'CANCELLED'].map(s => <OrderStatusTag key={s} status={s} />)}
          <Dot tone="run" /><Dot tone="wait" /><Dot tone="bad" /><Dot tone="hold" /><Dot />
        </div>
      </div>

      <div>
        <h2>Instrument names</h2>
        <div className="rv-kit-row" style={{ gap: 18 }}>
          <InstrumentName symbol="NIFTY25N0424800CE" />
          <InstrumentName symbol="BANKNIFTY25NOV51500PE" />
          <InstrumentName symbol="NIFTY-Sep2026-24800-CE" />
          <InstrumentName symbol="BANKNIFTY25NOVFUT" />
          <InstrumentName symbol="RELIANCE" exchange="NSE" showExchange />
        </div>
      </div>

      <div>
        <h2>Risk bar — stop ← entry → target</h2>
        <div className="rv-kit-row" style={{ gap: 28 }}>
          <RiskBar direction="SELL" entry={118.4} ltp={96.2} sl={150} target={60} />
          <RiskBar direction="BUY" entry={1314} ltp={1322.4} sl={1302} tsl={1306} target={1345} />
          <RiskBar direction="BUY" entry={100} ltp={92.5} sl={90} target={120} />
          <RiskBar direction="BUY" entry={100} ltp={90.6} sl={90} target={120} />
          <RiskBar direction="BUY" entry={100} ltp={116} sl={90} target={120} />
          <RiskBar direction="BUY" entry={100} ltp={100} />
        </div>
      </div>

      <div>
        <h2>Controls</h2>
        <div className="rv-kit-row" style={{ gap: 16, alignItems: 'flex-start' }}>
          <div style={{ width: 280 }}>
            <Segmented side value={side} onChange={setSide}
                       options={[{ value: 'BUY', label: 'BUY', cls: 'buy' }, { value: 'SELL', label: 'SELL', cls: 'sell' }]} />
          </div>
          <div style={{ width: 300 }}>
            <Segmented value={otype} onChange={setOtype}
                       options={[{ value: 'MARKET', label: 'Market' }, { value: 'LIMIT', label: 'Limit' }, { value: 'TRIGGER', label: 'Trigger' }]} />
          </div>
          <Chips>
            <Chip on={filter === 'all'} count={4} onClick={() => setFilter('all')}>All</Chip>
            <Chip on={filter === 'pending'} count={1} dot="wait" onClick={() => setFilter('pending')}>Pending</Chip>
            <Chip on={filter === 'active'} count={2} dot="run" onClick={() => setFilter('active')}>Active</Chip>
            <Chip on={filter === 'closed'} count={1} dot="done" onClick={() => setFilter('closed')}>Closed</Chip>
          </Chips>
          <button type="button" className="rv-btn">Modify</button>
          <button type="button" className="rv-btn exit">Exit</button>
          <button type="button" className="rv-btn pri" onClick={() => setDrawer(true)}>Open drawer</button>
        </div>
      </div>

      <div>
        <h2>KPI strip</h2>
        <div className="rv-kpis" style={{ border: '1px solid var(--border)', borderRadius: 10 }}>
          <Kpi label="Positions P&L today" value="+₹4,590" valueClass="rv-pos" sub="realised −₹420 · open +₹5,010" />
          <Kpi label="Monitored" value={<>2 <small>active</small> · 1 <small>pending</small></>} sub="every active trade has a stop" />
          <Kpi label="Zerodha margin" value="₹5,12,400" sub="used ₹1,88,200 · cash ₹7,00,600"><Meter pct={27} tone="z" /></Kpi>
          <Kpi label="Dhan margin" value="not connected" dim />
        </div>
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 18 }}>
        <Card title="Card" sub="2 · subtitle" acc="run" right={<button type="button" className="rv-btn">Action</button>}>
          Body text sits on the card colour with a hairline border.
        </Card>
        <Card title="Waiting for trigger" acc="wait" sub="1">
          <div style={{ display: 'flex', justifyContent: 'space-between' }}>
            <span><SideTag side="BUY" /> <b>HDFCBANK</b> <BrokerTag broker="zerodha" short /></span>
            <span className="rv-num" style={{ color: 'var(--wait)' }}>₹5.90 away · 0.35%</span>
          </div>
          <Meter pct={82} tone="wait" />
        </Card>
      </div>

      <Drawer open={drawer} title="Drawer" onClose={() => setDrawer(false)}>
        Secondary panels (T/SL, Partial, Settings sections) open here instead of modals.
      </Drawer>
    </div>
  );
}
