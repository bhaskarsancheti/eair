/**
 * CommandBar.jsx — Revamp Phase 6 (2026-10-29): command palette, keyboard
 * shortcuts and toasts.
 *
 * SAFETY RULE: nothing in this file places, modifies, cancels or exits an
 * order. Shortcuts and palette commands only navigate, change the theme,
 * open Settings, or prepare the order ticket (side + symbol search) — the
 * same thing clicking the BUY/SELL buttons does. Submitting still needs the
 * ticket's own button. Keep it that way.
 */
import { useState, useEffect, useRef, useMemo } from 'react';

/* ── Toasts ──────────────────────────────────────────────────────────────── */
let _toasts = [];
let _seq = 0;
const _subs = new Set();
const _emit = () => _subs.forEach(f => f(_toasts));

/** pushToast({ tone: 'run'|'bad'|'wait'|'done'|'buy'|'sell', title, body, ms }) */
export function pushToast({ tone = 'done', title, body, ms = 6000 }) {
  const id = ++_seq;
  _toasts = [..._toasts, { id, tone, title, body }].slice(-4);
  _emit();
  if (ms > 0) setTimeout(() => dismissToast(id), ms);
  return id;
}
export function dismissToast(id) {
  _toasts = _toasts.filter(t => t.id !== id);
  _emit();
}

export function Toaster() {
  const [list, setList] = useState(_toasts);
  useEffect(() => { _subs.add(setList); return () => _subs.delete(setList); }, []);
  return (
    <div className="rv-toasts" role="status" aria-live="polite">
      {list.map(t => (
        <button type="button" key={t.id} className={`rv-toast ${t.tone}`} onClick={() => dismissToast(t.id)} title="Dismiss">
          <b>{t.title}</b>
          {t.body && <span>{t.body}</span>}
        </button>
      ))}
    </div>
  );
}

/** Map a WebSocket message to a toast (display only). Returns true if shown. */
export function toastFromWs(m) {
  const d = m && m.data ? m.data : {};
  const sym = d.symbol || '';
  const ref = d.trade_id ? ` · #${d.trade_id}` : '';
  const at = d.ltp != null ? ` @ ₹${Number(d.ltp).toLocaleString('en-IN', { maximumFractionDigits: 2 })}` : '';
  if (m.type === 'ENTRY_TRIGGERED') {
    pushToast({ tone: 'run', title: `Entry fired · ${sym}`, body: `trigger hit${at}${ref}` });
    return true;
  }
  if (m.type === 'TRADE_TRIGGERED') {
    const r = d.reason || '';
    if (r === 'TARGET_TRIGGERED') pushToast({ tone: 'run', title: `Target hit · ${sym}`, body: `exit placed${at}${ref}` });
    else if (r === 'SL_TRIGGERED') pushToast({ tone: 'bad', title: `Stop-loss hit · ${sym}`, body: `exit placed${at}${ref}`, ms: 10000 });
    else pushToast({ tone: 'done', title: `Exit · ${sym}`, body: `${r.replace(/_/g, ' ').toLowerCase()}${at}${ref}` });
    return true;
  }
  if (m.type === 'BROKER_SWITCHED') {
    pushToast({ tone: 'wait', title: 'Active broker switched', body: d.active ? `now routing to ${d.active}` : undefined });
    return true;
  }
  return false;
}

/* ── Keyboard helpers ────────────────────────────────────────────────────── */
export function isTypingTarget(el) {
  if (!el) return false;
  const tag = (el.tagName || '').toLowerCase();
  return tag === 'input' || tag === 'textarea' || tag === 'select' || !!el.isContentEditable;
}
/** A dialog, drawer or menu is open — single-key shortcuts must stay quiet. */
function overlayOpen() {
  return !!document.querySelector('.overlay, .modal-overlay, .rv-drawer, .rv-settings, .rv-palette-bg, .more-drawer.open');
}

export const TABS = [
  { id: 'trade',    label: 'Trade',    key: '1' },
  { id: 'trades',   label: 'Monitor',  key: '2' },
  { id: 'orders',   label: 'Orders',   key: '3' },
  { id: 'holdings', label: 'Holdings', key: '4' },
  { id: 'charts',   label: 'Charts',   key: '5' },
  { id: 'logs',     label: 'Logs',     key: '6' },
  { id: 'system',   label: 'System',   key: '7' },
];
const THEMES = [
  { id: 'dark', label: 'Dark' }, { id: 'light', label: 'Light' }, { id: 'indigo', label: 'Indigo' },
  { id: 'silver', label: 'Pure Silver' }, { id: 'mono', label: 'Mono' },
];

/** Prepare the order ticket. Same effect as clicking BUY/SELL, then focus Symbol. */
export function prepTicket(setTab, detail) {
  setTab('trade');
  setTimeout(() => window.dispatchEvent(new CustomEvent('rv-ticket', { detail })), 0);
}

/**
 * Global shortcuts. Ctrl/Cmd+K works everywhere; single keys only when not
 * typing and no dialog is open.
 */
export function useGlobalShortcuts({ setTab, openPalette }) {
  useEffect(() => {
    const onKey = (e) => {
      if ((e.metaKey || e.ctrlKey) && !e.altKey && (e.key === 'k' || e.key === 'K')) {
        e.preventDefault(); openPalette(); return;
      }
      if (e.metaKey || e.ctrlKey || e.altKey || e.repeat) return;
      if (isTypingTarget(e.target) || overlayOpen()) return;
      const k = e.key;
      if (k === 'b' || k === 'B') { e.preventDefault(); prepTicket(setTab, { side: 'BUY' }); }
      else if (k === 's' || k === 'S') { e.preventDefault(); prepTicket(setTab, { side: 'SELL' }); }
      else if (k === 'F2') { e.preventDefault(); prepTicket(setTab, {}); }
      else if (k === '?') { e.preventDefault(); openPalette('?'); }
      else {
        const t = TABS.find(x => x.key === k);
        if (t) { e.preventDefault(); setTab(t.id); }
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [setTab, openPalette]);
}

/* ── Command palette ─────────────────────────────────────────────────────── */
function istDate() {
  const p = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Kolkata', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date());
  return p; // YYYY-MM-DD
}

export function CommandPalette({ open, initial = '', onClose, setTab, openSettings }) {
  // Mounted fresh on every open (see main.tsx), so state starts clean.
  const [q, setQ] = useState(initial === '?' ? '' : initial);
  const [hl, setHl] = useState(0);
  const inputRef = useRef(null);
  useEffect(() => { inputRef.current?.focus(); }, []);

  const commands = useMemo(() => {
    const c = [];
    TABS.forEach(t => c.push({ id: 'go-' + t.id, group: 'Go to', label: t.label, hint: t.key, run: () => setTab(t.id) }));
    c.push({ id: 'buy',  group: 'Ticket', label: 'New BUY ticket',  hint: 'B',  run: () => prepTicket(setTab, { side: 'BUY' }) });
    c.push({ id: 'sell', group: 'Ticket', label: 'New SELL ticket', hint: 'S',  run: () => prepTicket(setTab, { side: 'SELL' }) });
    c.push({ id: 'sym',  group: 'Ticket', label: 'Focus symbol search', hint: 'F2', run: () => prepTicket(setTab, {}) });
    c.push({ id: 'settings', group: 'App', label: 'Open Settings', run: () => openSettings() });
    c.push({ id: 'logs-day', group: 'App', label: "Download today's full log (TSV)", run: () => window.open(`/api/logs/export.tsv?date=${istDate()}`, '_blank') });
    THEMES.forEach(t => c.push({ id: 'theme-' + t.id, group: 'Theme', label: `Theme: ${t.label}`,
      run: () => window.dispatchEvent(new CustomEvent('rv-theme', { detail: t.id })) }));
    return c;
  }, [setTab, openSettings]);

  const term = q.trim().toLowerCase();
  const list = useMemo(() => {
    const base = term ? commands.filter(c => (c.group + ' ' + c.label).toLowerCase().includes(term)) : commands;
    // Free text that looks like a symbol → offer to search it in the ticket.
    if (term && /^[a-z0-9&\-]{2,}$/i.test(q.trim())) {
      const sym = q.trim().toUpperCase();
      const find = { id: 'find', group: 'Symbol', label: `Search “${sym}” in the order ticket`, run: () => prepTicket(setTab, { query: sym }) };
      // A matching command wins; the symbol search comes after it.
      return base.length ? [...base, find] : [find];
    }
    return base;
  }, [term, q, commands, setTab]);

  useEffect(() => { setHl(0); }, [term]);
  // Esc closes even if focus has not reached the input yet.
  useEffect(() => {
    if (!open) return;
    const onEsc = (e) => { if (e.key === 'Escape') { e.preventDefault(); onClose(); } };
    document.addEventListener('keydown', onEsc);
    return () => document.removeEventListener('keydown', onEsc);
  }, [open, onClose]);
  if (!open) return null;

  const runAt = (i) => { const c = list[i]; if (!c) return; onClose(); c.run(); };
  const onKey = (e) => {
    if (e.key === 'ArrowDown') { e.preventDefault(); setHl(i => Math.min(i + 1, list.length - 1)); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setHl(i => Math.max(i - 1, 0)); }
    else if (e.key === 'Enter') { e.preventDefault(); runAt(hl); }
  };

  let lastGroup = null;
  return (
    <div className="rv-palette-bg" onMouseDown={onClose}>
      <div className="rv-palette" role="dialog" aria-label="Command palette" onMouseDown={e => e.stopPropagation()}>
        <input ref={inputRef} autoFocus className="rv-palette-in" value={q} onChange={e => setQ(e.target.value)} onKeyDown={onKey}
          placeholder="Type a command or a symbol…" aria-label="Command" autoComplete="off" />
        <div className="rv-palette-list">
          {list.length === 0 && <div className="rv-palette-empty">No matching command</div>}
          {list.map((c, i) => {
            const head = c.group !== lastGroup ? <div className="rv-palette-group">{c.group}</div> : null;
            lastGroup = c.group;
            return (
              <div key={c.id}>
                {head}
                <button type="button" className={`rv-palette-item ${i === hl ? 'on' : ''}`}
                  onMouseEnter={() => setHl(i)} onClick={() => runAt(i)}>
                  <span>{c.label}</span>
                  {c.hint && <kbd>{c.hint}</kbd>}
                </button>
              </div>
            );
          })}
        </div>
        <div className="rv-palette-foot">
          <span><kbd>↑</kbd><kbd>↓</kbd> move</span><span><kbd>↵</kbd> run</span><span><kbd>Esc</kbd> close</span>
          <span className="rv-muted">Shortcuts never place an order — the ticket's button still does.</span>
        </div>
      </div>
    </div>
  );
}
