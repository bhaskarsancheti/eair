import React, { useRef, useEffect, useState } from 'react';
import { api, useLtpMap, liveTickKey } from './utils';

/* PositionChartCard — one customisable lightweight chart for an active equity
   position.  Candles come from /api/chart/ohlc (Dhan-default, Zerodha-fallback).
   When BOTH history sources are unavailable the card degrades to a live-tick
   line built forward from the WS LTP feed.  Entry / SL / target render as
   dashed price lines; a live HH:MM:SS clock shows wall time.

   `settings` (shared across all cards, persisted by ChartsTab):
     { type:'candles'|'line', scale:'linear'|'log'|'percent', grid:bool,
       lines:{ entry:bool, sl:bool, target:bool } } */

function cssVar(name, fallback) {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return v || fallback;
}
function nowStr() { return new Date().toTimeString().slice(0, 8); }
const _SCALE_MODE = { linear: 0, log: 1, percent: 2 };

let _lwcPromise = null;
function waitForLWC() {
  if (window.LightweightCharts) return Promise.resolve(window.LightweightCharts);
  if (_lwcPromise) return _lwcPromise;
  _lwcPromise = new Promise((resolve, reject) => {
    let tries = 0;
    const iv = setInterval(() => {
      if (window.LightweightCharts) { clearInterval(iv); resolve(window.LightweightCharts); }
      else if (++tries > 100)       { clearInterval(iv); reject(new Error('lib missing')); }
    }, 50);
  });
  return _lwcPromise;
}

export function PositionChartCard({ pos, timeframe, brokerPref, settings }) {
  const wrapRef     = useRef(null);
  const chartRef    = useRef(null);
  const seriesRef   = useRef(null);
  const dataRef     = useRef([]);       // raw candles (history) or {time,value} pts (live)
  const lastBarRef  = useRef(null);
  const liveSecRef  = useRef(0);        // last appended second in live mode
  const linesRef    = useRef([]);
  const modeRef     = useRef('history');
  const settingsRef = useRef(settings);
  settingsRef.current = settings;
  // Chart height tracks the card's actual WIDTH x a fixed aspect ratio, so the
  // whole card scales evenly: S/M/L change the column count -> width -> the
  // height follows proportionally (no stretched, wide-and-short cards).
  const _ASPECT  = 0.56;
  const _calcH   = (w) => Math.max(150, Math.min(520, Math.round((w || 0) * _ASPECT)));
  const [chartH, setChartH] = useState(180);
  const [errMsg, setErrMsg] = useState(null);
  const lastWRef = useRef(0);
  const pendingViewRef = useRef(false);   // default zoom deferred until the card has a real width
  const pendingFitRef  = useRef(false);   // price-axis fit/freeze deferred until the card has a real width

  const ltps = useLtpMap();
  const [status, setStatus] = useState('loading'); // loading | ok | live | err
  const [mode, setMode]     = useState('history');  // history | live
  const [clock, setClock]   = useState(nowStr);

  const liveLtp = (liveTickKey(pos) && ltps[String(liveTickKey(pos))]) ?? pos.ltp ?? null;
  const dirSign = pos.direction === 'BUY' ? 1 : -1;
  const pnl = (liveLtp != null && pos.entry) ? (liveLtp - pos.entry) * Math.abs(pos.qty) * dirSign : null;

  // live wall clock
  useEffect(() => { const iv = setInterval(() => setClock(nowStr()), 1000); return () => clearInterval(iv); }, []);

  function drawLines() {
    const LWC = window.LightweightCharts, s = seriesRef.current;
    if (!s || !LWC) return;
    linesRef.current.forEach(l => { try { s.removePriceLine(l); } catch (_) {} });
    linesRef.current = [];
    const L = settingsRef.current.lines || {};
    const add = (price, color, title) => {
      if (price == null || !(Number(price) > 0)) return;
      linesRef.current.push(s.createPriceLine({
        price: Number(price), color, lineWidth: 1,
        lineStyle: LWC.LineStyle.Dashed, axisLabelVisible: true, title,
      }));
    };
    if (L.entry)  add(pos.entry,  cssVar('--blue',  '#6090CC'), 'Entry');
    if (L.sl)     add(pos.sl,     cssVar('--red',   '#D95C5C'), 'SL');
    if (L.target) add(pos.target, cssVar('--green', '#52C87A'), 'Tgt');
  }

  function rebuildSeries() {
    const chart = chartRef.current;
    if (!chart) return;
    if (seriesRef.current) { try { chart.removeSeries(seriesRef.current); } catch (_) {} seriesRef.current = null; linesRef.current = []; }
    const useLine = modeRef.current === 'live' || settingsRef.current.type === 'line';
    let s;
    if (useLine) {
      s = chart.addLineSeries({ color: cssVar('--blue', '#6090CC'), lineWidth: 2, priceLineVisible: false });
      s.setData((dataRef.current || []).map(c => ({ time: c.time, value: (c.close != null ? c.close : c.value) })));
    } else {
      s = chart.addCandlestickSeries({
        upColor: cssVar('--green', '#52C87A'), downColor: cssVar('--red', '#D95C5C'),
        wickUpColor: cssVar('--green', '#52C87A'), wickDownColor: cssVar('--red', '#D95C5C'),
        borderVisible: false,
      });
      s.setData(dataRef.current || []);
    }
    seriesRef.current = s;
    drawLines();
  }

  function applyDefaultView() {
    const ch = chartRef.current;
    const w  = wrapRef.current ? wrapRef.current.clientWidth : 0;
    // While the Charts tab is hidden the card width is 0 and any range we set is
    // ignored (-> squeezed view until you poke a timeframe). Defer instead: the
    // resize observer re-applies this the first time the card gets a real width.
    if (!ch || !w) { pendingViewRef.current = true; return; }
    try {
      const len = (dataRef.current || []).length;
      if (len > 2) {
        // open zoomed-in to the most recent ~90 bars (comfortable spacing);
        // scroll left for older history. Avoids cramming hundreds of bars.
        ch.timeScale().setVisibleLogicalRange({ from: Math.max(0, len - 90), to: len + 3 });
      } else {
        ch.timeScale().fitContent();
      }
      pendingViewRef.current = false;
    } catch (_) {}
  }

  // Fit the price axis to the data once, then freeze it (autoScale off) so the
  // chart stops jumping vertically on every tick. The next load / 45s refresh
  // re-fits, so the price never drifts off-screen for long.
  function refitPriceScale() {
    const c = chartRef.current;
    const w = wrapRef.current ? wrapRef.current.clientWidth : 0;
    // While the card is hidden (Charts tab not open) width is 0; freezing the
    // axis here locks a bad range and the chart renders blank until you double-
    // click the scale. Defer: leave auto-scale ON and let the resize observer
    // fit+freeze once the card actually has a width.
    if (!c || !w) { pendingFitRef.current = true; return; }
    try {
      c.priceScale('right').applyOptions({ autoScale: true });
      setTimeout(() => { try { if (chartRef.current) chartRef.current.priceScale('right').applyOptions({ autoScale: false }); } catch (_) {} }, 80);
      pendingFitRef.current = false;
    } catch (_) {}
  }

  // preserveView=true → silent periodic refresh that keeps the user's zoom/scroll.
  function loadData(preserveView = false) {
    if (!preserveView) setStatus('loading');
    setErrMsg(null);
    const url = `/api/chart/ohlc?exchange=${encodeURIComponent(pos.exchange)}`
              + `&symbol=${encodeURIComponent(pos.symbol)}`
              + `&tf=${encodeURIComponent(timeframe)}`
              + `&broker=${encodeURIComponent(brokerPref)}`;
    api('GET', url).then(res => {
      if (!chartRef.current) return;
      const candles = (res.candles || []).map(c => ({ time: c.time, open: c.open, high: c.high, low: c.low, close: c.close }));
      setErrMsg(res.error || null);
      // Preserve the view in LOGICAL coords (includes the right-side whitespace
      // gap). getVisibleRange() returns only the candles' TIME span — restoring
      // that pins the last candle to the right edge and collapses the gap, which
      // is what made the chart jump right on every 45s refresh.
      let prevLogical = null;
      const _oldLen = (dataRef.current || []).length;
      if (preserveView) { try { prevLogical = chartRef.current.timeScale().getVisibleLogicalRange(); } catch (_) {} }
      if (candles.length) {
        modeRef.current = 'history'; setMode('history');
        dataRef.current = candles;
        lastBarRef.current = { ...candles[candles.length - 1] };
        setStatus('ok');
      } else {
        modeRef.current = 'live'; setMode('live');
        dataRef.current = []; liveSecRef.current = 0; lastBarRef.current = null;
        setStatus('live');
      }
      rebuildSeries();
      if (prevLogical) {
        const _delta = (dataRef.current || []).length - _oldLen;   // new bars appended at the right
        try {
          chartRef.current.timeScale().setVisibleLogicalRange({ from: prevLogical.from + _delta, to: prevLogical.to + _delta });
        } catch (_) { applyDefaultView(); }
      } else { applyDefaultView(); }
      refitPriceScale();
    }).catch(() => { if (!preserveView) setStatus('err'); });
  }

  // create chart once
  useEffect(() => {
    let disposed = false, ro = null;
    waitForLWC().then(LWC => {
      if (disposed || !wrapRef.current) return;
      const grid = !!settingsRef.current.grid;
      const _w0 = wrapRef.current.clientWidth;
      const _h0 = _calcH(_w0);
      lastWRef.current = _w0;
      const chart = LWC.createChart(wrapRef.current, {
        width: _w0, height: _h0,
        layout: { background: { color: 'transparent' }, textColor: cssVar('--muted', '#808080') },
        grid: { vertLines: { visible: grid, color: cssVar('--border', '#242424') },
                horzLines: { visible: grid, color: cssVar('--border', '#242424') } },
        rightPriceScale: { borderColor: cssVar('--border', '#242424'), mode: _SCALE_MODE[settingsRef.current.scale] ?? 0, minimumWidth: 64 },
        timeScale: { borderColor: cssVar('--border', '#242424'), timeVisible: timeframe !== '1D', secondsVisible: false, rightOffset: 4, shiftVisibleRangeOnNewBar: false },
        crosshair: { mode: 0 }, handleScale: true, handleScroll: true,
      });
      chartRef.current = chart;
      setChartH(_h0);
      ro = new ResizeObserver(() => {
        if (!wrapRef.current || !chartRef.current) return;
        const w = wrapRef.current.clientWidth;
        if (w === lastWRef.current) return;        // react to WIDTH changes only (avoids a height feedback loop)
        lastWRef.current = w;
        const h = _calcH(w);
        try { chartRef.current.applyOptions({ width: w, height: h }); } catch (_) {}
        setChartH(h);
        if (w > 0 && (pendingViewRef.current || pendingFitRef.current)) {   // first real width -> apply deferred view + price fit
          if (pendingViewRef.current) applyDefaultView();
          if (pendingFitRef.current) refitPriceScale();
        }
      });
      ro.observe(wrapRef.current);
      loadData();
    }).catch(() => setStatus('err'));
    return () => {
      disposed = true;
      if (ro) ro.disconnect();
      if (chartRef.current) { try { chartRef.current.remove(); } catch (_) {} chartRef.current = null; }
      seriesRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // reload on timeframe / source change
  useEffect(() => { if (chartRef.current) loadData(); /* eslint-disable-next-line */ }, [timeframe, brokerPref]);

  // periodic refresh: pull newly-completed bars from the broker every 45s and
  // self-correct the last bar, preserving the user's zoom. Backend caches the
  // response so this is cheap. Combined with the per-tick last-bar update below,
  // the chart stays live without a manual reload.
  useEffect(() => {
    const id = setInterval(() => { if (chartRef.current) loadData(true); }, 45000);
    return () => clearInterval(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [timeframe, brokerPref]);

  // live customisation: type / scale / grid / line toggles
  useEffect(() => { if (chartRef.current && seriesRef.current) rebuildSeries(); /* eslint-disable-next-line */ }, [settings.type]);
  useEffect(() => {
    const c = chartRef.current; if (!c) return;
    try { c.priceScale('right').applyOptions({ mode: _SCALE_MODE[settings.scale] ?? 0 }); refitPriceScale(); } catch (_) {}
  }, [settings.scale]);
  useEffect(() => {
    const c = chartRef.current; if (!c) return; const v = !!settings.grid;
    try { c.applyOptions({ grid: { vertLines: { visible: v }, horzLines: { visible: v } } }); } catch (_) {}
  }, [settings.grid]);
  useEffect(() => { if (seriesRef.current) drawLines(); /* eslint-disable-next-line */ },
    [settings.lines.entry, settings.lines.sl, settings.lines.target]);

  // live LTP → update last bar (history) or append point (live mode)
  useEffect(() => {
    if (liveLtp == null || !seriesRef.current) return;
    const isLine = modeRef.current === 'live' || settingsRef.current.type === 'line';
    if (modeRef.current === 'history') {
      if (status !== 'ok' || !lastBarRef.current) return;
      const b = lastBarRef.current;
      const upd = { time: b.time, open: b.open, high: Math.max(b.high, liveLtp), low: Math.min(b.low, liveLtp), close: liveLtp };
      lastBarRef.current = upd;
      try { seriesRef.current.update(isLine ? { time: upd.time, value: liveLtp } : upd); } catch (_) {}
    } else {
      const sec = Math.floor(Date.now() / 1000);
      const t = Math.max(sec, liveSecRef.current);
      const isNewPoint = t > liveSecRef.current;
      if (isNewPoint) {
        liveSecRef.current = t;
        dataRef.current.push({ time: t, value: liveLtp });
        // Cap the rolling live buffer so a long session never grows unbounded.
        if (dataRef.current.length > 700) {
          dataRef.current = dataRef.current.slice(-600);
          try { seriesRef.current.setData(dataRef.current); } catch (_) {}
        }
      }
      try { seriesRef.current.update({ time: t, value: liveLtp }); } catch (_) {}
      // Follow the latest point: keep it at the fixed right gap so the live line
      // scrolls left as it grows, instead of crawling into the price scale.
      if (isNewPoint && chartRef.current) {
        const len = dataRef.current.length;
        try { chartRef.current.timeScale().setVisibleLogicalRange({ from: Math.max(0, len - 90), to: len + 3 }); } catch (_) {}
      }
    }
  }, [liveLtp, status]);

  function fit() {
    const c = chartRef.current; if (!c) return;
    try { c.timeScale().fitContent(); } catch (_) {}
    refitPriceScale();
  }

  const pnlColor = pnl == null ? 'var(--muted)' : pnl >= 0 ? 'var(--green)' : 'var(--red)';
  return (
    <div style={{ background:'var(--surface)', border:'1px solid var(--border)', borderRadius:'var(--radius)', padding:'10px 12px' }}>
      <div style={{ display:'flex', alignItems:'center', justifyContent:'space-between', marginBottom:6, gap:8 }}>
        <div style={{ display:'flex', alignItems:'center', gap:7, minWidth:0 }}>
          <span style={{ fontWeight:700, fontSize:'0.95em' }}>{pos.symbol}</span>
          <span style={{ fontSize:'0.7em', color:'var(--muted)', border:'1px solid var(--border)', padding:'0 5px', borderRadius:'var(--radius)' }}>{pos.exchange}</span>
          <span className={`pill p-${pos.direction}`}>{pos.direction} · {Math.abs(pos.qty)}</span>
        </div>
        <div style={{ display:'flex', alignItems:'center', gap:8 }}>
          <button className="btn btn-xs" onClick={fit} title="Fit / reset scale" style={{ padding:'2px 6px' }}>⤢</button>
          <span style={{ fontFamily:'var(--mono)', fontSize:'0.95em' }}>{liveLtp != null ? Number(liveLtp).toFixed(2) : '—'}</span>
          <span style={{ fontFamily:'var(--mono)', fontSize:'0.85em', color: pnlColor, fontWeight:600 }}>
            {pnl == null ? '' : (pnl >= 0 ? '+' : '') + pnl.toFixed(0)}
          </span>
        </div>
      </div>
      <div ref={wrapRef} style={{ width:'100%', height:chartH }} />
      <div style={{ display:'flex', alignItems:'center', justifyContent:'space-between', marginTop:6, fontSize:'0.72em', color:'var(--muted)' }}>
        <div style={{ display:'flex', gap:10, fontFamily:'var(--mono)' }}>
          {pos.entry  ? <span style={{ color:'var(--blue)'  }}>E {Number(pos.entry).toFixed(2)}</span> : null}
          {pos.sl     ? <span style={{ color:'var(--red)'   }}>SL {Number(pos.sl).toFixed(2)}</span> : null}
          {pos.target ? <span style={{ color:'var(--green)' }}>T {Number(pos.target).toFixed(2)}</span> : null}
          {!pos.entry && !pos.sl && !pos.target ? <span>broker position</span> : null}
        </div>
        <div style={{ display:'flex', alignItems:'center', gap:8 }}>
          {status === 'err' && <span style={{ color:'var(--red)' }}>chart error</span>}
          {status !== 'err' && errMsg && (
            <span style={{ color:'var(--red)' }} title={errMsg}>no data: {String(errMsg).slice(0, 48)}</span>
          )}
          {status !== 'err' && !errMsg && mode === 'live' && (
            <span style={{ color:'var(--yellow)' }}>live · no history</span>
          )}
          <span style={{ fontFamily:'var(--mono)' }}>{clock}</span>
        </div>
      </div>
    </div>
  );
}
