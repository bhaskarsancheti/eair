/**
 * utils.ts — Shared utilities, hooks, and context for the terminal.
 *
 * Converted from utils.jsx as part of the F10 TypeScript migration.
 * The typed api<T>() generic catches response-shape mismatches at compile time
 * — preventing the class of bugs exemplified by B1 (reading r.tags when the
 * API returns r.symbols).
 */
import React, { useState, useEffect } from 'react';
import type { BrokerStatus } from './types';

// ── Formatting helpers ────────────────────────────────────────────────────────

export function fmt(n: number | string | null | undefined, d = 2): string {
  if (n == null || n === '') return '—';
  return parseFloat(String(n)).toFixed(d);
}

export function inr(n: number | null | undefined): string {
  if (n == null) return '—';
  return '₹' + fmt(n);
}

export function pnlEl(n: number | null | undefined): React.ReactElement {
  if (n == null) return React.createElement('span', { className: 'm' }, '—');
  const cls = n > 0 ? 'pnl-pos' : n < 0 ? 'pnl-neg' : 'm';
  return React.createElement(
    'span', { className: cls },
    `${n > 0 ? '+' : ''}${fmt(n)}`
  );
}

export function pill(label: string, extra = ''): React.ReactElement {
  return React.createElement(
    'span', { className: `pill p-${label} ${extra}` },
    label.replace(/_/g, ' ')
  );
}

export function dirPill(d: string): React.ReactElement {
  return React.createElement('span', { className: `pill p-${d}` }, d);
}

// ── API client ────────────────────────────────────────────────────────────────
// Guard: prevent multiple simultaneous 401→login redirects from parallel in-flight requests
export let _redirectingToLogin = false;

/**
 * Typed fetch wrapper.  Pass the expected response shape as a generic:
 *
 *   const data = await api<ExternallyManagedResponse>('GET', '/api/externally-managed');
 *   // data.symbols is string[] — data.tags would be a TypeScript error here.
 */
export async function api<T = unknown>(
  method: string,
  path:   string,
  body:   unknown = null,
  extraOpts: RequestInit = {},
): Promise<T> {
  const opts: RequestInit = {
    method,
    headers: { 'Content-Type': 'application/json' },
    credentials: 'include',   // always send session cookie — required on Windows/Edge
    ...extraOpts,
  };
  if (body) opts.body = JSON.stringify(body);
  const res = await fetch(path, opts);
  if (!res.ok) {
    // Session expired — redirect to login and stop polling.
    if (res.status === 401 && !_redirectingToLogin) {
      _redirectingToLogin = true;
      window.location.href = '/login';
      return undefined as unknown as T;
    }
    let msg = `HTTP ${res.status}`;
    try {
      const j = await res.json();
      if (typeof j.detail === 'string') msg = j.detail;
      else if (Array.isArray(j.detail)) msg = j.detail.map((e: { msg?: string }) => e.msg ?? JSON.stringify(e)).join('; ');
      else if (j.message) msg = j.message;
    } catch (_) { /* ignore parse errors */ }
    throw new Error(msg);
  }
  return res.json() as Promise<T>;
}

// ── Real-time LTP + Prev-close cache ──────────────────────────────────────────
// Keyed by instrument_token (string). Updated by the WebSocket LTP_UPDATE event.

export const ltpCache:       Record<string, number> = {};
export const prevCloseCache: Record<string, number> = {};

export function dispatchLtp(
  data:      Record<string, number>,
  prevClose: Record<string, number> | undefined,
): void {
  Object.assign(ltpCache, data);
  window.dispatchEvent(new CustomEvent('ltp_update', { detail: data }));
  if (prevClose && Object.keys(prevClose).length > 0) {
    Object.assign(prevCloseCache, prevClose);
    window.dispatchEvent(new CustomEvent('prev_close_update', { detail: prevClose }));
  }
}

export function useLtpMap(): Record<string, number> {
  const [ltps, setLtps] = useState<Record<string, number>>({});
  useEffect(() => {
    setLtps({ ...ltpCache });
    const handler = (e: Event) =>
      setLtps(prev => ({ ...prev, ...(e as CustomEvent<Record<string, number>>).detail }));
    window.addEventListener('ltp_update', handler);
    return () => window.removeEventListener('ltp_update', handler);
  }, []);
  return ltps;
}

export function usePrevCloseMap(): Record<string, number> {
  const [pcMap, setPcMap] = useState<Record<string, number>>({});
  useEffect(() => {
    setPcMap({ ...prevCloseCache });
    const handler = (e: Event) =>
      setPcMap(prev => ({ ...prev, ...(e as CustomEvent<Record<string, number>>).detail }));
    window.addEventListener('prev_close_update', handler);
    return () => window.removeEventListener('prev_close_update', handler);
  }, []);
  return pcMap;
}

/**
 * [2026-08-27, audit systemic observation #2] Shared busy-guard hook.
 *
 * Every mutating button (place order, cancel, modify, exit, disconnect, ...)
 * needs the same three lines: block a second click while one request is in
 * flight, and always clear the flag whether the request succeeded or threw.
 * That pattern had been hand-written 5+ times across the app (TradesTab, the
 * 5 TradeModals sub-modals) with inconsistent coverage every time — several
 * components (OrderForm's live-order submit button, HoldingsTab, SettingsModal,
 * LogsTab) never got it at all. One hook instead of re-deriving it per button.
 *
 * Deliberately does NOT swallow the action's error — it re-throws after
 * clearing `busy`, so callers keep their own try/catch for setErr()/user-
 * facing messaging exactly as before; this hook only owns the busy flag and
 * the double-click guard.
 *
 * Usage:
 *   const [busy, run] = useBusyAction();
 *   const submit = () => run(async () => {
 *     setErr('');
 *     try { await api(...); onDone(); } catch (e) { setErr(e.message); }
 *   });
 *   <button disabled={busy} onClick={submit}>{busy ? 'Placing…' : 'Submit'}</button>
 */
export function useBusyAction(): [boolean, <T,>(fn: () => Promise<T>) => Promise<T | undefined>] {
  const [busy, setBusy] = useState(false);
  async function run<T>(fn: () => Promise<T>): Promise<T | undefined> {
    if (busy) return undefined;
    setBusy(true);
    try {
      return await fn();
    } finally {
      setBusy(false);
    }
  }
  return [busy, run];
}

export function liveDayPct(
  ltp:       number | null | undefined,
  prevClose: number | null | undefined,
): number | null {
  if (!ltp || !prevClose || prevClose === 0) return null;
  return (ltp - prevClose) / prevClose * 100;
}

// [2026-08-19] Broker-correct key for looking up a row's live tick in the
// useLtpMap()/usePrevCloseMap() caches. Dhan's WebSocket ticks are broadcast
// keyed by the Dhan security_id directly (dhan_ticker_supervisor._on_tick ->
// _broadcast_ltp), never by a Zerodha instrument_token — the backend
// stopped resolving a cross-broker Kite token for Dhan positions/holdings
// (broker-isolation fix, same date). A Dhan-sourced row therefore carries a
// security_id field and should be looked up by that; a Zerodha row (or a
// Dhan *trade* row, which already stores its security_id in instrument_token
// per the terminal's Trade-model convention) has no security_id and falls
// back to instrument_token. Never resolves one broker's token from another's
// data — if neither field is present, returns null and the caller falls back
// to its own REST-snapshot value.
export function liveTickKey(
  row: { security_id?: string | number | null; instrument_token?: number | null } | null | undefined,
): string | number | null {
  if (!row) return null;
  return row.security_id || row.instrument_token || null;
}

// ── Broker context ────────────────────────────────────────────────────────────

export const BrokerInfoContext = React.createContext<BrokerStatus>({
  active:  'zerodha',
  brokers: {},
});

export function useShowBrokerTags(): [boolean, (v?: boolean) => void] {
  const [show, setShow] = useState<boolean>(() => {
    try { return localStorage.getItem('kite-show-broker-tags') !== 'false'; }
    catch (_) { return true; }
  });
  const toggle = (v?: boolean) => {
    const next = v !== undefined ? v : !show;
    setShow(next);
    try { localStorage.setItem('kite-show-broker-tags', String(next)); } catch (_) { /* ignore */ }
  };
  return [show, toggle];
}

interface BrokerBadgeProps { broker?: string }

export function BrokerBadge({ broker }: BrokerBadgeProps): React.ReactElement {
  const b = (broker ?? 'zerodha').toLowerCase();
  const [label, color]: [string, string] = b === 'dhan'
    ? ['Dhan',    'var(--green,#22c55e)']
    : ['Zerodha', '#2196f3'];
  return React.createElement('span', {
    style: {
      display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
      height: 16, borderRadius: 3,
      background: color, color: '#fff',
      fontSize: '0.60em', fontWeight: 800, marginLeft: 5, flexShrink: 0,
      lineHeight: 1, letterSpacing: 0, padding: '0 4px',
    },
  }, label);
}

export function playSound(type: 'target' | 'sl' | 'entry'): void {
  try {
    const ctx = new (window.AudioContext || (window as Window & { webkitAudioContext?: typeof AudioContext }).webkitAudioContext!)();
    const osc  = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.connect(gain);
    gain.connect(ctx.destination);
    const cfg: Record<string, { f: number; d: number }> = {
      target: { f: 880, d: 0.6 },
      sl:     { f: 260, d: 0.5 },
      entry:  { f: 528, d: 0.4 },
    };
    const { f, d } = cfg[type] ?? { f: 528, d: 0.4 };
    osc.frequency.value = f;
    osc.type = 'sine';
    gain.gain.setValueAtTime(0, ctx.currentTime);
    gain.gain.linearRampToValueAtTime(0.2, ctx.currentTime + 0.04);
    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + d);
    osc.start(ctx.currentTime);
    osc.stop(ctx.currentTime + d);
  } catch (_) { /* audio not available */ }
}
