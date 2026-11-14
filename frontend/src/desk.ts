/**
 * desk.ts — tiny shared snapshot of what PositionsTab already fetches
 * (positions, funds, trades, live total P&L, degraded brokers).
 *
 * Why: the header nav badge and the KPI strip need the same numbers the
 * positions tab shows. Publishing them here means ZERO extra API calls —
 * PositionsTab stays the only fetcher (WS push + its 15 s REST fallback).
 */
import { useSyncExternalStore } from 'react';

export interface DeskSnapshot {
  positions: any[];
  trades: any[] | null;      // null = not loaded yet
  funds: any | null;
  totalPnl: number;
  realisedPnl: number;       // squared-off positions
  openPnl: number;           // positions with non-zero qty
  degraded: any[];
  logs: any[];               // newest-first, published by LogsTab's existing 5 s poll
  updatedAt: number;
}

let snap: DeskSnapshot = {
  positions: [], trades: null, funds: null, totalPnl: 0, realisedPnl: 0, openPnl: 0, degraded: [], logs: [], updatedAt: 0,
};
const subs = new Set<() => void>();

export function publishDesk(patch: Partial<DeskSnapshot>): void {
  let changed = false;
  for (const k of Object.keys(patch) as (keyof DeskSnapshot)[]) {
    if (snap[k] !== patch[k]) { changed = true; break; }
  }
  if (!changed) return;
  snap = { ...snap, ...patch, updatedAt: Date.now() };
  subs.forEach(fn => fn());
}

export function useDesk(): DeskSnapshot {
  return useSyncExternalStore(
    (fn) => { subs.add(fn); return () => { subs.delete(fn); }; },
    () => snap,
    () => snap,
  );
}

/** Counts for the Monitor badge / KPI. */
export function monitorCounts(trades: any[] | null) {
  const list = Array.isArray(trades) ? trades : [];
  const active = list.filter(t => t.status === 'MONITORING' || t.status === 'PARTIAL_EXIT');
  const pending = list.filter(t => t.status === 'WAITING_ENTRY' || t.status === 'ORDER_PLACED');
  const noStop = active.filter(t => !(Number(t.sl_price) > 0) && !(Number(t.trailing_sl_price) > 0));
  return { active: active.length, pending: pending.length, noStop: noStop.length };
}
