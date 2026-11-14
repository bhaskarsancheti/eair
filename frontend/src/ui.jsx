/**
 * ui.jsx — shared components for the 2026-10-28 UI revamp (a sibling app grammar).
 * Styling lives in revamp.css (rv- classes); rules live in semantic.ts.
 * Nothing here calls the API.
 */
import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  sideTone, brokerKey, BROKER_LABEL, BROKER_SHORT, BROKER_CLASS,
  tradeStatusTone, tradeStatusLabel, orderStatusTone, parseInstrument, riskProximity,
} from './semantic';

const cx = (...a) => a.filter(Boolean).join(' ');
const fmt2 = (n) => (n === null || n === undefined || !Number.isFinite(Number(n)))
  ? '—' : Number(n).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const fmtLevel = (n) => {
  if (n === null || n === undefined || !Number.isFinite(Number(n))) return '—';
  const v = Number(n);
  return Number.isInteger(v) ? v.toLocaleString('en-IN') : fmt2(v);
};

/* ── Tags ──────────────────────────────────────────────────────────────── */
export function Tag({ tone = 'done', className, title, children }) {
  return <span className={cx('rv-tag', tone, className)} title={title}>{children}</span>;
}

/** BUY / SELL / FLAT. Pass `side` ("BUY"|"SELL") or a signed `qty`. */
export function SideTag({ side, qty }) {
  let s = side ? String(side).toUpperCase() : null;
  if (!s && qty !== undefined) s = qty > 0 ? 'BUY' : qty < 0 ? 'SELL' : 'FLAT';
  if (s === 'FLAT' || !s) return <Tag tone="done">FLAT</Tag>;
  return <Tag tone={sideTone(s)}>{s}</Tag>;
}

/** Outlined broker tag. short → "Z" / "D" / "F". */
export function BrokerTag({ broker, short = false }) {
  const k = brokerKey(broker);
  return (
    <span className={cx('rv-tag brk', BROKER_CLASS[k])} title={BROKER_LABEL[k]}>
      {short ? BROKER_SHORT[k] : BROKER_LABEL[k]}
    </span>
  );
}

export function TradeStatusTag({ status }) {
  const tone = tradeStatusTone(status);
  return <Tag tone={tone}><span className={cx('rv-dot', tone)} />{tradeStatusLabel(status).toUpperCase()}</Tag>;
}

export function OrderStatusTag({ status }) {
  return <Tag tone={orderStatusTone(status)}>{String(status || '—').toUpperCase()}</Tag>;
}

export function Dot({ tone = 'done' }) { return <span className={cx('rv-dot', tone)} />; }

/** Readable instrument: NIFTY 04 Nov 24800 [CE]; equities stay as-is. */
export function InstrumentName({ symbol, exchange, showExchange = false }) {
  const p = parseInstrument(symbol);
  const hasParts = p.expiry || p.strike || p.fut;
  return (
    <span title={symbol} style={{ display: 'inline-flex', alignItems: 'center', gap: 5, minWidth: 0 }}>
      <span style={{ fontWeight: 600 }}>
        {p.name}
        {hasParts && p.expiry ? <span style={{ fontWeight: 500, color: 'var(--muted)' }}> {p.expiry}</span> : null}
        {p.strike ? ` ${p.strike}` : ''}
      </span>
      {p.opt && <Tag tone="opt">{p.opt}</Tag>}
      {p.fut && <Tag tone="opt">FUT</Tag>}
      {showExchange && exchange && <span className="rv-muted" style={{ fontSize: 10.5 }}>{exchange}</span>}
    </span>
  );
}

/* ── Risk bar ──────────────────────────────────────────────────────────── */
/** Left half fills toward the stop in force (amber ≥70%, red ≥90%);
 *  right half fills toward target (green ≥70%). Labels show the levels. */
export function RiskBar({ direction, entry, ltp, sl, tsl, target, width }) {
  const r = riskProximity({ direction, entry, ltp, sl, tsl, target });
  if (r.stop === null && !target) return <span className="rv-muted" style={{ fontSize: 11 }}>no SL / target</span>;
  const leftW = `${(r.toStop * 50).toFixed(1)}%`;
  const rightW = `${(r.toTarget * 50).toFixed(1)}%`;
  const title = [
    r.stop !== null ? `${r.stopKind} ${fmt2(r.stop)}${r.locked ? ' (locks profit)' : ''} · ${(r.toStop * 100).toFixed(0)}% of the way` : 'no stop',
    target ? `Target ${fmt2(target)} · ${(r.toTarget * 100).toFixed(0)}% of the way` : 'no target',
  ].join('\n');
  return (
    <div className="rv-risk" style={width ? { width } : undefined} title={title}>
      <div className="rv-risk-bar">
        <span className={cx('rv-risk-l', r.stopTone)} style={{ width: leftW }} />
        <span className={cx('rv-risk-r', r.targetTone)} style={{ width: rightW }} />
        <span className="rv-risk-mid" />
      </div>
      <div className="rv-risk-t">
        <span>{r.stop !== null ? `${r.stopKind} ${fmtLevel(r.stop)}` : '—'}</span>
        <span>{target ? `TGT ${fmtLevel(target)}` : '—'}</span>
      </div>
    </div>
  );
}

/* ── KPI + meter ───────────────────────────────────────────────────────── */
export function Meter({ pct, tone }) {
  const w = Math.max(0, Math.min(100, Number(pct) || 0));
  return <div className="rv-meter"><b className={tone} style={{ width: `${w}%` }} /></div>;
}

export function Kpi({ label, value, sub, valueClass, dim, title, children }) {
  return (
    <div className={cx('rv-kpi', dim && 'dim')} title={title}>
      <div className="rv-kpi-l">{label}</div>
      <div className={cx('rv-kpi-v', valueClass)}>{value}</div>
      {children}
      {sub !== undefined && sub !== null && <div className="rv-kpi-s">{sub}</div>}
    </div>
  );
}

/* ── Filter chips ──────────────────────────────────────────────────────── */
export function Chip({ on, count, dot, onClick, title, children }) {
  return (
    <button type="button" className={cx('rv-chip', on && 'on')} onClick={onClick} title={title} aria-pressed={!!on}>
      {dot && <Dot tone={dot} />}
      {children}
      {count !== undefined && <em>{count}</em>}
    </button>
  );
}
export function Chips({ children }) { return <div className="rv-chips">{children}</div>; }

/* ── Segmented control ─────────────────────────────────────────────────── */
/** options: [{ value, label, cls?, disabled?, title? }] */
export function Segmented({ options, value, onChange, side = false, size, className, ariaLabel }) {
  return (
    <div className={cx('rv-seg', side && 'side', size, className)} role="group" aria-label={ariaLabel}>
      {options.map(o => (
        <button key={o.value} type="button"
                className={cx(o.cls, value === o.value && 'on')}
                aria-pressed={value === o.value}
                disabled={o.disabled} title={o.title}
                onClick={() => !o.disabled && onChange && onChange(o.value)}>
          {o.label}
        </button>
      ))}
    </div>
  );
}

/* ── Card ──────────────────────────────────────────────────────────────── */
export function Card({ title, sub, acc, right, children, bodyClass, style, className }) {
  return (
    <section className={cx('rv-card', className)} style={style}>
      {(title || right) && (
        <header className="rv-card-h">
          <span className={cx('rv-card-acc', acc)} />
          {title && <h3 className="rv-card-title">{title}</h3>}
          {sub && <span className="rv-card-sub">{sub}</span>}
          {right && <div className="rv-card-right">{right}</div>}
        </header>
      )}
      {bodyClass === false ? children : <div className={bodyClass || 'rv-card-body'}>{children}</div>}
    </section>
  );
}

/* ── Drawer (right side, portal, Esc / backdrop closes) ────────────────── */
export function Drawer({ open, title, onClose, width, children, footer }) {
  useEffect(() => {
    if (!open) return;
    const onKey = (e) => { if (e.key === 'Escape') onClose && onClose(); };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open, onClose]);
  if (!open) return null;
  return createPortal(
    <>
      <div className="rv-scrim" onClick={onClose} />
      <aside className="rv-drawer" style={width ? { width: `min(${width}px, 100vw)` } : undefined} role="dialog" aria-label={title}>
        <div className="rv-drawer-h">
          <h3>{title}</h3>
          <button type="button" className="rv-btn icon" onClick={onClose} aria-label="Close">✕</button>
        </div>
        <div className="rv-drawer-b">{children}</div>
        {footer && <div className="rv-drawer-h" style={{ borderTop: '1px solid var(--border)', borderBottom: 0 }}>{footer}</div>}
      </aside>
    </>,
    document.body,
  );
}

/**
 * FlashNum — briefly tints a number green/red when it ticks up/down
 * (Phase 6). Display only; respects prefers-reduced-motion via CSS.
 */
export function FlashNum({ value, children, className }) {
  const prev = useRef(value);
  const [dir, setDir] = useState(null);
  const [n, setN] = useState(0);
  useEffect(() => {
    const a = Number(prev.current), b = Number(value);
    if (Number.isFinite(a) && Number.isFinite(b) && a !== b) { setDir(b > a ? 'up' : 'dn'); setN(x => x + 1); }
    prev.current = value;
  }, [value]);
  return <span key={n} className={cx('rv-flash', dir && n ? `rv-flash-${dir}` : null, className)}>{children}</span>;
}

export { fmt2, fmtLevel };
