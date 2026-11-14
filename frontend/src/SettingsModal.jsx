import React, { useState, useEffect, useCallback } from 'react';
import { createPortal } from 'react-dom';
import { api, useShowBrokerTags, useBusyAction } from './utils';

/* ─── Shared sub-components ─────────────────────────────────────── */

const CredDot = ({ ok }) => (
  <span style={{
    display: 'inline-block', width: 7, height: 7, borderRadius: '50%',
    background: ok ? 'var(--green, #22c55e)' : 'var(--red, #ef4444)',
    marginRight: 5, flexShrink: 0, verticalAlign: 'middle',
  }} />
);

const StatusBadge = ({ connected, labelOn, labelOff }) => (
  <span style={{
    fontSize: '0.7em', fontWeight: 400, padding: '2px 9px', borderRadius: 10,
    background: connected ? 'rgba(34,197,94,0.13)' : 'rgba(239,68,68,0.13)',
    color: connected ? 'var(--green, #22c55e)' : 'var(--red, #ef4444)',
    border: `1px solid ${connected ? 'rgba(34,197,94,0.3)' : 'rgba(239,68,68,0.3)'}`,
    whiteSpace: 'nowrap',
  }}>
    {connected ? labelOn : labelOff}
  </span>
);

const InfoBadge = ({ children }) => (
  <span style={{
    fontSize: '0.7em', fontWeight: 400, padding: '2px 8px', borderRadius: 10,
    background: 'rgba(99,102,241,0.13)', color: 'var(--blue, #818CF8)',
    border: '1px solid rgba(99,102,241,0.3)',
  }}>
    {children}
  </span>
);

const SectionDivider = () => (
  <hr style={{ border: 'none', borderTop: '1px solid var(--border)', margin: '10px 0' }} />
);

const SubLabel = ({ children }) => (
  <div style={{ fontSize: '0.78em', fontWeight: 600, color: 'var(--muted)', marginBottom: 8,
                display: 'flex', alignItems: 'center', gap: 8 }}>
    {children}
  </div>
);

/* ─── Accordion section wrapper ─────────────────────────────────── */

// [2026-10-29 revamp] Settings is a right-side drawer with tabs. Each former
// accordion section renders as a card on the tab it belongs to; nothing inside
// a section changed. 'brokers' was a parent group: on the Brokers tab its
// children render directly. Form state still lives in SettingsModal, so values
// typed on one tab are kept when switching tabs and saved by the one Save button.
const SettingsTabCtx = React.createContext('brokers');
const SECTION_TAB = { safety: 'risk', zerodha: 'brokers', dhan: 'brokers', firstock: 'brokers', risk: 'risk', notif: 'alerts', display: 'display', sec: 'security' };

function AccordionSection({ id, title, badge, children }) {
  const tab = React.useContext(SettingsTabCtx);
  if (id === 'brokers') return tab === 'brokers' ? <>{children}</> : null;
  if (SECTION_TAB[id] !== tab) return null;
  return (
    <section className="rv-card rv-set-card">
      <header className="rv-card-h">
        <span className="rv-card-acc" />
        <h3 className="rv-card-title">{title}</h3>
        {badge && <div className="rv-card-right">{badge}</div>}
      </header>
      <div className="rv-card-body">{children}</div>
    </section>
  );
}

/* ── Dhan API usage (read-only, local ledger — GET /api/dhan/quota makes no Dhan call) ── */
function DhanQuotaCard() {
  const [q, setQ] = useState(null);
  const [err, setErr] = useState('');
  const load = () => api('GET', '/api/dhan/quota').then(r => { setQ(r); setErr(''); }).catch(e => setErr(e.message || 'unavailable'));
  useEffect(() => { load(); }, []);
  const label = { order: 'Orders + trade book', quote: 'Quotes (LTP)', data: 'Charts / option chain', non_trading: 'Positions / funds' };
  const buckets = q && q.buckets ? Object.entries(q.buckets) : [];
  return (
    <section className="rv-card rv-set-card">
      <header className="rv-card-h">
        <span className="rv-card-acc d" style={{background:'var(--brk-d)'}} />
        <h3 className="rv-card-title">Dhan API usage</h3>
        <span className="rv-card-sub">this terminal only · other apps not counted</span>
        <div className="rv-card-right"><button type="button" className="rv-btn" onClick={load}>⟳</button></div>
      </header>
      <div className="rv-card-body" style={{display:'flex',flexDirection:'column',gap:10}}>
        {err && <div className="rv-muted" style={{fontSize:12}}>Could not read the quota ledger ({err}).</div>}
        {buckets.map(([b, v]) => {
          const pctH = v.pct_of_limit && v.pct_of_limit.hour;
          const pctD = v.pct_of_limit && v.pct_of_limit.day;
          const worst = Math.max(pctH || 0, pctD || 0);
          const tone = worst >= 90 ? 'bad' : worst >= 70 ? 'wait' : 'run';
          return (
            <div key={b}>
              <div style={{display:'flex',justifyContent:'space-between',fontSize:12}}>
                <span>{label[b] || b}</span>
                <span className="rv-num rv-muted">
                  {pctH != null ? `hour ${v.used.hour}/${v.limits.hour} (${pctH}%)` : `${v.used.min}/min`}
                  {pctD != null ? ` · day ${v.used.day}/${v.limits.day} (${pctD}%)` : ''}
                </span>
              </div>
              {(pctH != null || pctD != null) && <div className="rv-meter"><b className={tone} style={{width:`${Math.min(100, worst)}%`}} /></div>}
            </div>
          );
        })}
        {q && q.note && <div className="rv-muted" style={{fontSize:11}}>{q.note}</div>}
      </div>
    </section>
  );
}

/* ─── Grid helpers ──────────────────────────────────────────────── */

const Grid2 = ({ children, style }) => (
  <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8,
                marginBottom: 8, ...style }}>
    {children}
  </div>
);

const Grid3 = ({ children }) => (
  <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr 1fr', gap: 8, marginBottom: 12 }}>
    {children}
  </div>
);

const StatCard = ({ label, value, color }) => (
  <div style={{ background: 'var(--surface2)', borderRadius: 8, padding: '9px 10px', textAlign: 'center' }}>
    <div style={{ fontSize: '0.72em', color: 'var(--muted)', marginBottom: 3 }}>{label}</div>
    <div style={{ fontWeight: 700, fontSize: '1em', color: color || 'var(--text)' }}>{value}</div>
  </div>
);

const Field = ({ label, style, children }) => (
  <div style={{ marginBottom: 8, ...style }}>
    <label style={{ fontSize: '0.78em', display: 'flex', alignItems: 'center',
                    gap: 4, marginBottom: 4, color: 'var(--muted)' }}>
      {label}
    </label>
    {children}
  </div>
);

/* ─── Firstock (login only, 2026-10-10) ─────────────────────────── */
/* Self-contained: owns its own state and talks only to
   /api/auth/firstock/*. Every mutating button goes through useBusyAction
   (double-click guard — project convention). Secrets are never echoed back:
   the server returns *_set booleans only. */

function FirstockSection({ open, onToggle }) {
  const [st, setSt] = useState(null);
  const [userId, setUserId] = useState('');
  const [password, setPassword] = useState('');
  const [totp, setTotp] = useState('');
  const [vendor, setVendor] = useState('');
  const [apiKey, setApiKey] = useState('');
  const [msg, setMsg] = useState('');
  const [loadErr, setLoadErr] = useState('');
  const [disabled, setDisabled] = useState(false);   // server has FIRSTOCK_ENABLED off
  const [saveBusy, runSave] = useBusyAction();
  const [loginBusy, runLogin] = useBusyAction();
  const [autoBusy, runAuto] = useBusyAction();
  const [logoutBusy, runLogout] = useBusyAction();

  const load = useCallback(async () => {
    try {
      setSt(await api('GET', '/api/auth/firstock/status'));
      setLoadErr('');
    } catch (e) {
      if (/404|not found/i.test(e.message || '')) setDisabled(true);
      else setLoadErr('Could not load Firstock status: ' + e.message);
    }
  }, []);
  useEffect(() => { load(); }, [load]);

  const save = () => runSave(async () => {
    const body = {};
    if (userId.trim()) body.user_id = userId.trim();
    if (password) body.password = password;
    if (totp.trim()) body.totp_secret = totp.trim();
    if (vendor.trim()) body.vendor_code = vendor.trim();
    if (apiKey.trim()) body.api_key = apiKey.trim();
    if (!Object.keys(body).length) return;
    setMsg('Saving…');
    try {
      const r = await api('POST', '/api/auth/firstock/credentials', body);
      setSt(r.status);
      setUserId(''); setPassword(''); setTotp(''); setVendor(''); setApiKey('');
      setMsg('✓ Saved: ' + (r.updated || []).join(', '));
    } catch (e) { setMsg('Error: ' + e.message); }
  });

  const loginNow = () => runLogin(async () => {
    setMsg('Logging in…');
    try {
      const r = await api('POST', '/api/auth/firstock/login');
      setSt(r);
      setMsg('✓ ' + (r.last_action === 'adopted' ? 'Connected (re-used the session other apps on this server already had).' : 'Logged in.'));
    } catch (e) { setMsg('Error: ' + e.message); load(); }
  });

  const setAuto = (enabled) => runAuto(async () => {
    try { setSt(await api('POST', '/api/auth/firstock/auto-login', { enabled })); }
    catch (e) { setMsg('Error: ' + e.message); }
  });

  const logout = (everywhere) => runLogout(async () => {
    if (everywhere && !window.confirm(
      'Log out of Firstock EVERYWHERE?\n\nThis invalidates the shared session for other apps on this server too.')) return;
    try {
      setSt(await api('POST', '/api/auth/firstock/logout', { everywhere }));
      setMsg(everywhere ? 'Logged out everywhere.' : 'Logged out on this terminal (auto-login switched off).');
    } catch (e) { setMsg('Error: ' + e.message); }
  });

  if (disabled) return null;
  const s = st || {};
  const gov = s.governor || {};
  const anyTyped = userId || password || totp || vendor || apiKey;

  return (
    <AccordionSection
      id="firstock" open={open} onToggle={onToggle}
      title="Firstock broker"
      badge={<StatusBadge connected={!!s.connected}
        labelOn={'● Connected' + (s.user_name ? ' · ' + s.user_name.split(' ')[0] : '')}
        labelOff="○ Not connected" />}
    >
      {loadErr && <div style={{ fontSize: '0.8em', color: 'var(--amber, #f59e0b)', marginBottom: 6 }}>{loadErr}</div>}
      <div style={{
        fontSize: '0.75em', color: 'var(--muted)', lineHeight: 1.65,
        background: 'rgba(99,102,241,0.07)', borderLeft: '2px solid var(--blue, #818CF8)',
        padding: '7px 10px', marginBottom: 10,
      }}>
        <strong style={{ color: 'var(--text)' }}>One-time setup:</strong>{' '}
        firstock.in/api → API Keys → generate (gives API key + vendor code) → <strong>Add IP</strong> and
        whitelist this server's public IP (mandatory) → enable TOTP and copy its base32 key.
        Login only for now — Firstock is not used for orders yet.
      </div>

      <Grid2>
        <Field label={<><CredDot ok={!!s.user_id} />User ID</>}>
          <input value={userId} onChange={e => setUserId(e.target.value)}
            placeholder={s.user_id ? `${s.user_id} (enter to change)` : 'e.g. AB1234'} />
        </Field>
        <Field label={<><CredDot ok={!!s.password_set} />Password</>}>
          <input type="password" value={password} onChange={e => setPassword(e.target.value)}
            placeholder={s.password_set ? '(set — enter to change)' : 'Stored only as SHA-256'} autoComplete="new-password" />
        </Field>
      </Grid2>
      <Grid2>
        <Field label={<><CredDot ok={!!s.vendor_code_set} />Vendor code</>}>
          <input value={vendor} onChange={e => setVendor(e.target.value)}
            placeholder={s.vendor_code_set ? '(set — enter to change)' : 'e.g. AB1234_API'} />
        </Field>
        <Field label={<><CredDot ok={!!s.api_key_set} />API key</>}>
          <input type="password" value={apiKey} onChange={e => setApiKey(e.target.value)}
            placeholder={s.api_key_set ? '(set — enter to change)' : 'From firstock.in/api'} />
        </Field>
      </Grid2>
      <Field label={<><CredDot ok={!!s.totp_secret_set} />TOTP secret key (base32 seed, not the 6-digit code)</>}>
        <input type="password" value={totp} onChange={e => setTotp(e.target.value)}
          placeholder={s.totp_secret_set ? '(set — enter to change)' : 'e.g. JBSWY3DPEHPK3PXP'} />
      </Field>

      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 6, flexWrap: 'wrap' }}>
        <button className="btn btn-sm" disabled={!anyTyped || saveBusy} onClick={save}>
          {saveBusy ? 'Saving…' : 'Save credentials'}
        </button>
        <button className="btn btn-sm btn-primary" disabled={!s.configured || loginBusy} onClick={loginNow}>
          {loginBusy ? 'Logging in…' : 'Login now'}
        </button>
        <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: '0.8em', cursor: 'pointer' }}>
          <input type="checkbox" checked={!!s.auto_login} disabled={autoBusy || !s.configured}
            onChange={e => setAuto(e.target.checked)} />
          Auto-login (checks every 5 min, fresh session by {s.relogin_time || '08:45'} on weekdays)
        </label>
      </div>
      {s.connected && (
        <div style={{ display: 'flex', gap: 8, marginBottom: 6 }}>
          <button className="btn btn-sm" disabled={logoutBusy} onClick={() => logout(false)}>
            {logoutBusy ? 'Logging out…' : 'Log out here'}
          </button>
          <button className="btn btn-sm" disabled={logoutBusy} onClick={() => logout(true)}
            style={{ color: 'var(--red, #ef4444)', borderColor: 'rgba(239,68,68,0.4)' }}>
            Log out everywhere
          </button>
        </div>
      )}
      {msg && (
        <div style={{ fontSize: '0.8em', marginBottom: 4,
          color: msg.startsWith('Error') ? 'var(--red)' : 'var(--green, #22c55e)' }}>{msg}</div>
      )}
      <div style={{ fontSize: '0.72em', color: 'var(--muted)', lineHeight: 1.6 }}>
        {s.last_action && <>Last: {s.last_action}{s.last_detail ? ' — ' + s.last_detail : ''}<br /></>}
        {gov.halted && <span style={{ color: 'var(--red)' }}>Automatic login stopped: {gov.halted_reason}. Fix and save credentials to resume.<br /></span>}
        {!gov.halted && gov.next_retry_in_s > 0 && <>Next automatic retry in {gov.next_retry_in_s}s.<br /></>}
        {s.token_fp && <>Session {s.token_fp} · shared with other apps on this server</>}
      </div>
    </AccordionSection>
  );
}

/* ═══════════════════════════════════════════════════════════════════
   SettingsModal
   ═══════════════════════════════════════════════════════════════════ */

function SettingsModal({ onClose }) {

  /* ── Zerodha / KiteConnect ── */
  const [apiKey,    setApiKey]    = useState('');
  const [apiSecret, setApiSecret] = useState('');
  const [zUserId,   setZUserId]   = useState('');
  const [zPwd,      setZPwd]      = useState('');
  const [zTotp,     setZTotp]     = useState('');
  const [zStatus,   setZStatus]   = useState({ user_id: false, pwd: false, totp: false });
  const [mktProtPct, setMktProtPct] = useState('1.0');
  // [2026-10-06 H1] Risk limits — all three were .env-only and silently OFF (0) by default.
  const [dailyLoss, setDailyLoss] = useState('0');
  const [maxQty, setMaxQty]       = useState('0');
  const [maxValue, setMaxValue]   = useState('0');
  const [automation, setAutomation] = useState(false);   // AUTOMATION_ENABLED (off by default)
  const [zLoginMsg,  setZLoginMsg]  = useState('');
  const [zLoginBusy, setZLoginBusy] = useState(false);
  const [zConnected, setZConnected] = useState(false);
  const [zAutoLogin, setZAutoLogin] = useState(false);

  /* ── Dhan Broker ── */
  const [dhanClientId,  setDhanClientId]  = useState('');
  const [dhanAppId,     setDhanAppId]     = useState('');
  const [dhanAppSecret, setDhanAppSecret] = useState('');
  const [dhanPin,       setDhanPin]       = useState('');
  const [dhanStatus,    setDhanStatus]    = useState({
    client_id: false, app_id: false, app_secret: false, connected: false, ready: false,
  });
  const [dhanCredsMsg,  setDhanCredsMsg]  = useState('');
  const [dhanInstr,     setDhanInstr]     = useState({ loaded: false, count: 0, last_loaded: null, error: null });
  const [dhanInstrMsg,  setDhanInstrMsg]  = useState('');
  /* ── Dhan unattended (daily) auto-login ── */
  const [dhanTotpSeed, setDhanTotpSeed] = useState('');
  const [dhanAutoMsg,  setDhanAutoMsg]  = useState('');
  const [dhanAutoBusy, setDhanAutoBusy] = useState(false);
  const [dhanAuto,     setDhanAuto]     = useState({ pin_set: false, seed_set: false, enabled: false, ready: false });

  /* ── Risk Management (circuit breaker) ── */
  const [cb,       setCb]       = useState(null);
  const [limitVal, setLimitVal] = useState('');
  const [cbBusy,   setCbBusy]   = useState(false);
  const [cbMsg,    setCbMsg]    = useState('');

  /* ── Notifications ── */
  const [tgToken, setTgToken] = useState('');
  const [tgChat,  setTgChat]  = useState('');
  const [tgConfigured, setTgConfigured] = useState(false);

  /* ── Display ── */
  const [showTags, setShowTagsLocal] = useShowBrokerTags();

  /* ── Security ── */
  const [termUsername, setTermUsername] = useState('');
  const [termPwd,      setTermPwd]      = useState('');
  const [termPwdConfirm, setTermPwdConfirm] = useState('');

  /* ── General ── */
  const [msg, setMsg] = useState('');

  /* ── Accordion open/close state ── */
  const [open, setOpen] = useState({
    brokers: true, zerodha: false, dhan: false, firstock: false, risk: false, notif: false, display: false, sec: false,
  });
  const toggle = (id) => setOpen(s => ({ ...s, [id]: !s[id] }));
  const [tab, setTab] = useState('brokers');
  useEffect(() => {
    const onKey = (e) => { if (e.key === 'Escape') onClose(); };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [onClose]);

  /* ── Load settings on mount ── */
  useEffect(() => {
    api('GET', '/api/settings').then(s => {
      if (s.market_protection_pct != null) setMktProtPct(String(s.market_protection_pct));
      if (s.daily_loss_limit   != null) setDailyLoss(String(Math.abs(s.daily_loss_limit)));
      if (s.max_order_quantity != null) setMaxQty(String(s.max_order_quantity));
      if (s.max_order_value    != null) setMaxValue(String(s.max_order_value));
      if (s.automation_enabled != null) setAutomation(!!s.automation_enabled);
      // Secrets are never returned by the API; show a "configured" hint instead
      // of echoing the token back. Leaving the inputs blank means a save without
      // re-typing keeps the existing values (the save path only sends non-empty).
      setTgConfigured(!!s.telegram_configured);
      setTgToken('');
      setTgChat('');
      setZStatus({
        user_id: !!s.zerodha_user_id_set,
        pwd:     !!s.zerodha_password_set,
        totp:    !!s.zerodha_totp_set,
      });
      // Reflect the LIVE broker session (creds + active ticker), not mere
      // token presence — a stale token from a previous day no longer shows
      // "Connected".
      setZConnected(!!s.zerodha_connected);
      setZAutoLogin(!!s.zerodha_auto_login);
      // Pre-fill terminal username (not a secret).
      if (s.terminal_username) setTermUsername(s.terminal_username);
      const ds = {
        client_id:  !!s.dhan_client_id_set,
        app_id:     !!s.dhan_app_id_set,
        app_secret: !!s.dhan_app_secret_set,
        connected:  !!s.dhan_connected,
        ready:      !!s.dhan_ready,
      };
      setDhanStatus(ds);
      setDhanAuto({
        pin_set:  !!s.dhan_pin_set,
        seed_set: !!s.dhan_totp_secret_set,
        enabled:  !!s.dhan_auto_login,
        ready:    !!s.dhan_auto_login_ready,
      });
    }).catch(() => {});

    api('GET', '/api/instruments/dhan/status')
      .then(d => setDhanInstr(d)).catch(() => {});
  }, []);

  /* ── Circuit breaker polling ── */
  const loadCb = useCallback(() => {
    api('GET', '/api/risk/circuit-breaker')
      .then(r => { setCb(r); setLimitVal(r.limit === 0 ? '' : String(r.limit)); })
      .catch(() => {});
  }, []);

  useEffect(() => {
    loadCb();
    const id = setInterval(loadCb, 10000);
    return () => clearInterval(id);
  }, [loadCb]);

  /* ── Derived values ── */
  const pctNum  = parseFloat(mktProtPct);
  const pctHint = !isNaN(pctNum)
    ? `BUY up to ${(100 + pctNum).toFixed(2)}%  ·  SELL down to ${(100 - pctNum).toFixed(2)}% of LTP`
    : 'e.g. 1 = 1% band';

  const cbTripped   = cb?.tripped;
  const cbEnabled   = cb?.enabled;
  const cbDayPnl    = cb?.day_pnl  ?? 0;
  const cbLimit     = cb?.limit    ?? 0;
  const cbHeadroom  = cbEnabled ? (Math.abs(cbLimit) + cbDayPnl) : null;

  const zReady = zStatus.user_id && zStatus.pwd && zStatus.totp;

  /* ── Actions ── */
  const loginZerodha = async () => {
    setZLoginMsg('Logging in…');
    setZLoginBusy(true);
    try {
      const r = await api('POST', '/api/auth/auto-login');
      setZLoginMsg('✓ ' + (r?.message || 'Logged in to Zerodha.'));
      setZConnected(true);
    } catch(e) {
      setZLoginMsg('Error: ' + e.message);
    } finally {
      setZLoginBusy(false);
    }
  };

  // Persist the Zerodha daily auto-login toggle immediately (mirror of Dhan).
  const saveZerodhaAuto = async (enabled) => {
    setZAutoLogin(enabled);
    try {
      await api('POST', '/api/settings/save', { zerodha_auto_login: enabled });
      setZLoginMsg(enabled ? '✓ Daily auto-login enabled.' : 'Daily auto-login disabled.');
    } catch(e) { setZLoginMsg('Error: ' + e.message); }
  };

  // [2026-08-27 FIX / audit 2.10] Save had no busy guard at all — a double-click
  // during a slow request could fire duplicate credential-save POSTs.
  const [zDisconnectBusy, runZDisconnect] = useBusyAction();
  const [dhanDisconnectBusy, runDhanDisconnect] = useBusyAction();
  const [saveBusy, runSave] = useBusyAction();
  const save = () => runSave(async () => {
    setMsg('');
    const pct = parseFloat(mktProtPct);
    if (isNaN(pct) || pct < 0.1 || pct > 5) {
      setMsg('Error: Market protection must be between 0.1% and 5%.');
      return;
    }
    // ── Security field validation ─────────────────────────────────────────
    // If a password is being set, a username is mandatory.
    if (termPwd && !termUsername.trim()) {
      setMsg('Error: Username is required when setting a password.');
      return;
    }
    // Confirm password must match if provided.
    if (termPwd && termPwdConfirm && termPwd !== termPwdConfirm) {
      setMsg('Error: Passwords do not match.');
      return;
    }
    if (termPwd && termPwd.length < 8) {
      setMsg('Error: Password must be at least 8 characters.');
      return;
    }

    const body = {};
    if (apiKey)    body.api_key            = apiKey;
    if (apiSecret) body.api_secret         = apiSecret;
    if (tgToken)   body.telegram_bot_token = tgToken;
    if (tgChat)    body.telegram_chat_id   = tgChat;
    // Always send terminal_username if it has a value (allows clearing it too).
    if (termUsername.trim() !== '') body.terminal_username = termUsername.trim();
    if (termPwd)                    body.terminal_password = termPwd;
    body.market_protection_pct = pct;
    body.daily_loss_limit   = -Math.abs(parseFloat(dailyLoss) || 0);   // stored negative
    body.max_order_quantity = Math.max(0, parseInt(maxQty) || 0);
    body.max_order_value    = Math.max(0, parseFloat(maxValue) || 0);
    body.automation_enabled = !!automation;
    if (zUserId) body.zerodha_user_id  = zUserId;
    if (zPwd)    body.zerodha_password = zPwd;
    if (zTotp)   body.zerodha_totp_key = zTotp;
    try {
      await api('POST', '/api/settings/save', body);
      const s = await api('GET', '/api/settings');
      setZStatus({ user_id: !!s.zerodha_user_id_set, pwd: !!s.zerodha_password_set, totp: !!s.zerodha_totp_set });
      setZUserId(''); setZPwd(''); setZTotp('');
      setTermPwd(''); setTermPwdConfirm('');
      setMsg('Saved.' + (body.terminal_password ? ' You will be asked to sign in again on next visit.' : ''));
    } catch(e) { setMsg('Error: ' + e.message); }
  });

  const [dhanCredsBusy, runSaveDhanCreds] = useBusyAction();
  // [2026-09-02 FIX / Phase 7] saveDhanAuto had no busy guard at all -- the
  // checkbox's onChange and the "Save PIN & seed" button could both fire it
  // concurrently (or the same one twice on a double-click), racing two
  // POST /api/settings/save calls against the same encrypted-at-rest fields.
  const [dhanAutoSaveBusy, runSaveDhanAuto] = useBusyAction();
  const saveDhanCreds = () => runSaveDhanCreds(async () => {
    if (!dhanClientId && !dhanAppId && !dhanAppSecret) return;
    setDhanCredsMsg('Saving…');
    try {
      await api('POST', '/api/auth/dhan/credentials', {
        client_id:  dhanClientId.trim(),
        app_id:     dhanAppId.trim(),
        app_secret: dhanAppSecret.trim(),
      });
      const s = await api('GET', '/api/settings');
      setDhanStatus({
        client_id:  !!s.dhan_client_id_set,
        app_id:     !!s.dhan_app_id_set,
        app_secret: !!s.dhan_app_secret_set,
        connected:  !!s.dhan_connected,
        ready:      !!s.dhan_ready,
      });
      setDhanClientId(''); setDhanAppId(''); setDhanAppSecret('');
      setDhanCredsMsg('✓ Credentials saved.');
    } catch(e) { setDhanCredsMsg('Error: ' + e.message); }
  });

  // Save the Dhan auto-login credentials (PIN + BASE32 seed) and the enable
  // toggle. PIN/seed are encrypted at rest server-side; only non-empty values
  // are sent so re-saving without re-typing keeps the stored values.
  const saveDhanAuto = (enabledOverride) => runSaveDhanAuto(async () => {
    const body = {};
    if (dhanPin.trim())      body.dhan_pin          = dhanPin.trim();
    if (dhanTotpSeed.trim()) body.dhan_totp_secret  = dhanTotpSeed.trim();
    body.dhan_auto_login = typeof enabledOverride === 'boolean' ? enabledOverride : dhanAuto.enabled;
    setDhanAutoMsg('Saving…');
    try {
      await api('POST', '/api/settings/save', body);
      const s = await api('GET', '/api/settings');
      setDhanAuto({
        pin_set:  !!s.dhan_pin_set,
        seed_set: !!s.dhan_totp_secret_set,
        enabled:  !!s.dhan_auto_login,
        ready:    !!s.dhan_auto_login_ready,
      });
      setDhanTotpSeed('');
      setDhanAutoMsg('✓ Saved.');
    } catch(e) { setDhanAutoMsg('Error: ' + e.message); }
  });

  // Trigger an unattended login right now using the stored PIN + TOTP seed.
  const autoLoginDhan = async () => {
    setDhanAutoBusy(true);
    setDhanAutoMsg('Logging in…');
    try {
      const r = await api('POST', '/api/auth/dhan/auto-login');
      const s = await api('GET', '/api/settings');
      setDhanStatus(ds => ({ ...ds, connected: !!s.dhan_connected }));
      setDhanAutoMsg('✓ ' + (r?.client_id ? `Connected (client ${r.client_id}).` : 'Connected.'));
    } catch(e) { setDhanAutoMsg('Error: ' + e.message); }
    finally { setDhanAutoBusy(false); }
  };

  const setCbLimit = async () => {
    const v = parseFloat(limitVal);
    if (limitVal !== '' && (isNaN(v) || v > 0)) {
      setCbMsg('Limit must be a negative number (e.g. −10000) or blank to disable.'); return;
    }
    setCbBusy(true); setCbMsg('');
    try {
      const limit = limitVal === '' ? 0 : v;
      await api('POST', `/api/risk/circuit-breaker/set?limit=${limit}`);
      setCbMsg(limit === 0 ? 'Circuit breaker disabled.' : `Limit set to ₹${limit.toLocaleString('en-IN')}.`);
      loadCb();
    } catch(e) { setCbMsg('Error: ' + e.message); }
    finally    { setCbBusy(false); }
  };

  const resetCb = async () => {
    if (!window.confirm('Reset circuit breaker? New entries will be allowed again.')) return;
    setCbBusy(true); setCbMsg('');
    try {
      await api('POST', '/api/risk/circuit-breaker/reset');
      setCbMsg('Circuit breaker reset. New entries are now allowed.');
      loadCb();
    } catch(e) { setCbMsg('Error: ' + e.message); }
    finally    { setCbBusy(false); }
  };

  const disableCb = async () => {
    setCbBusy(true); setCbMsg('');
    try {
      await api('POST', '/api/risk/circuit-breaker/set?limit=0');
      setLimitVal('');
      setCbMsg('Circuit breaker disabled.');
      loadCb();
    } catch(e) { setCbMsg('Error: ' + e.message); }
    finally    { setCbBusy(false); }
  };

  /* ─────────────────────────────────────────────────────────────── */

  const TABS = [
    { id: 'brokers',  label: 'Brokers',     badge: `${(zConnected ? 1 : 0) + (dhanStatus.connected ? 1 : 0)}/2`, tone: (zConnected && dhanStatus.connected) ? 'run' : 'wait' },
    { id: 'risk',     label: 'Risk limits', badge: (parseFloat(dailyLoss) || 0) === 0 ? 'OFF' : null, tone: 'bad' },
    { id: 'alerts',   label: 'Alerts' },
    { id: 'display',  label: 'Display' },
    { id: 'security', label: 'Security' },
  ];

  return createPortal(
    <SettingsTabCtx.Provider value={tab}>
    <div className="rv-scrim" onClick={onClose} />
    <aside className="rv-drawer rv-settings" role="dialog" aria-label="Settings">
      <div className="rv-drawer-h">
        <h3>Settings</h3>
        <button type="button" className="rv-btn icon" onClick={onClose} aria-label="Close">✕</button>
      </div>
      <div className="rv-set-wrap">
        <nav className="rv-set-tabs" aria-label="Settings sections">
          {TABS.map(t => (
            <button key={t.id} type="button" className={tab === t.id ? 'on' : ''} onClick={() => setTab(t.id)}>
              <span>{t.label}</span>
              {t.badge && <span className={`rv-tag ${t.tone || 'done'}`}>{t.badge}</span>}
            </button>
          ))}
        </nav>
        <div className="rv-set-body">
        {/* ═══ Brokers (parent group) ═══ */}
        <AccordionSection
          id="brokers" open={open} onToggle={toggle}
          title="Brokers"
        >

        {/* ═══ Section 1 — Zerodha / KiteConnect ═══ */}
        <AccordionSection
          id="zerodha" open={open} onToggle={toggle}
          title="Zerodha / KiteConnect"
          badge={<StatusBadge connected={zConnected} labelOn="● Connected" labelOff={zReady ? "○ Not connected" : "○ Incomplete"} />}
        >
          <Grid2>
            <Field label={<><CredDot ok={false} />New API key (blank = keep)</>}>
              <input value={apiKey} onChange={e => setApiKey(e.target.value)} placeholder="kite_xxxxxxx" />
            </Field>
            <Field label={<><CredDot ok={false} />New API secret</>}>
              <input type="password" value={apiSecret} onChange={e => setApiSecret(e.target.value)} placeholder="••••••••" />
            </Field>
          </Grid2>

          <SectionDivider />
          <SubLabel>One-click auto-login</SubLabel>

          <Grid2>
            <Field label={<><CredDot ok={zStatus.user_id} />User ID</>}>
              <input value={zUserId} onChange={e => setZUserId(e.target.value)}
                placeholder={zStatus.user_id ? '(set — enter to change)' : 'e.g. AB1234'} />
            </Field>
            <Field label={<><CredDot ok={zStatus.pwd} />Password</>}>
              <input type="password" value={zPwd} onChange={e => setZPwd(e.target.value)}
                placeholder={zStatus.pwd ? '(set — enter to change)' : 'Zerodha login password'} />
            </Field>
          </Grid2>

          <Field label={
            <>
              <CredDot ok={zStatus.totp} />TOTP secret key
              <span
                title={"Permanent BASE32 seed from Zerodha 2FA setup — NOT a live 6-digit code.\n\nWhere to find it:\n1. Kite → My Profile → Security\n2. Click 'Use an authenticator app'\n3. Copy the BASE32 string shown under the QR code (e.g. JBSWY3DPEHPK3PXP)"}
                style={{ marginLeft: 5, cursor: 'help', color: 'var(--muted)', fontSize: '0.85em' }}
              >ⓘ</span>
              <span style={{ marginLeft: 4, fontWeight: 400, fontSize: '0.88em', color: 'var(--muted)' }}>
                (base32 seed — not a live 6-digit code)
              </span>
            </>
          }>
            <input type="password" value={zTotp} onChange={e => setZTotp(e.target.value)}
              placeholder={zStatus.totp ? '(set — enter to change)' : 'BASE32 seed (e.g. JBSWY3DPEHPK3PXP)'} />
          </Field>

          <SectionDivider />
          <SubLabel>Daily login</SubLabel>

          <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 4, flexWrap: 'wrap' }}>
            {/* [2026-08-27 FIX / audit 2.10] busy guard for the Disconnect button below */}
            <button
              className="btn btn-sm btn-primary"
              disabled={!zReady || zLoginBusy}
              onClick={loginZerodha}
            >
              {zLoginBusy ? 'Logging in…' : 'Login to Zerodha'}
            </button>
            {zConnected && (
              <button
                className="btn btn-sm"
                style={{ color: 'var(--red)', borderColor: 'var(--red)' }}
                disabled={zDisconnectBusy}
                onClick={() => runZDisconnect(async () => {
                  // [2026-10-06 H4] Disconnecting Zerodha stops the live feed:
                  // SL/Target on every open Zerodha trade stop being watched.
                  if (!window.confirm(
                    'Disconnect Zerodha?\n\nThis stops the live price feed — SL/Target ' +
                    'monitoring on ALL open Zerodha trades stops until you log in again.'
                  )) return;
                  try {
                    await api('POST', '/api/auth/kite/disconnect');
                    setZConnected(false);
                    setZLoginMsg('Zerodha API disconnected.');
                  } catch(e) {
                    setZLoginMsg('Error: ' + e.message);
                  }
                })}
              >
                {zDisconnectBusy ? 'Disconnecting…' : 'Disconnect'}
              </button>
            )}
            <span style={{ fontSize: '0.72em', color: 'var(--muted)' }}>
              Credentials stored on server — no redirect
            </span>
          </div>

          <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: '0.8em',
            cursor: zReady ? 'pointer' : 'not-allowed', marginBottom: 4, opacity: zReady ? 1 : 0.5 }}>
            <input type="checkbox" checked={zAutoLogin} disabled={!zReady}
              onChange={e => saveZerodhaAuto(e.target.checked)} />
            Enable daily auto-login
            <span style={{ fontSize: '0.92em', color: 'var(--muted)' }}>
              — logs in automatically at startup (headless browser)
            </span>
          </label>
          {zLoginMsg && (
            <div style={{ fontSize: '0.8em', marginBottom: 4,
              color: zLoginMsg.startsWith('Error') ? 'var(--red)' : 'var(--green, #22c55e)' }}>
              {zLoginMsg}
            </div>
          )}

        </AccordionSection>

        {/* ═══ Section 2 — Dhan Broker ═══ */}
        <AccordionSection
          id="dhan" open={open} onToggle={toggle}
          title="Dhan broker"
          badge={<StatusBadge connected={dhanStatus.connected} labelOn="● Connected" labelOff="○ Not connected" />}
        >
          {/* One-time setup info box */}
          <div style={{
            fontSize: '0.75em', color: 'var(--muted)', lineHeight: 1.65,
            background: 'rgba(99,102,241,0.07)', borderLeft: '2px solid var(--blue, #818CF8)',
            borderRadius: 0, padding: '7px 10px', marginBottom: 10,
          }}>
            <strong style={{ color: 'var(--text)' }}>One-time setup:</strong>{' '}
            Dhan portal → API → Create app → copy Client ID, App ID, App Secret below → Save credentials
          </div>

          <Grid2>
            <Field label={<><CredDot ok={dhanStatus.client_id} />Client ID</>}>
              <input value={dhanClientId} onChange={e => setDhanClientId(e.target.value)}
                placeholder={dhanStatus.client_id ? '(set — enter to change)' : 'Trading account ID'} />
            </Field>
            <Field label={<><CredDot ok={dhanStatus.app_id} />App ID</>}>
              <input value={dhanAppId} onChange={e => setDhanAppId(e.target.value)}
                placeholder={dhanStatus.app_id ? '(set — enter to change)' : 'From Dhan portal'} />
            </Field>
          </Grid2>

          <Field label={<><CredDot ok={dhanStatus.app_secret} />App secret</>}>
            <input type="password" value={dhanAppSecret} onChange={e => setDhanAppSecret(e.target.value)}
              placeholder={dhanStatus.app_secret ? '(set — enter to change)' : 'From Dhan portal'} />
          </Field>

          <div style={{ display: 'flex', gap: 8, marginBottom: 4 }}>
            <button className="btn btn-sm"
              disabled={(!dhanClientId && !dhanAppId && !dhanAppSecret) || dhanCredsBusy}
              onClick={saveDhanCreds}>
              {dhanCredsBusy ? 'Saving…' : 'Save credentials'}
            </button>
            {dhanStatus.connected && (
              <button className="btn btn-sm"
                style={{ color: 'var(--red, #ef4444)', borderColor: 'rgba(239,68,68,0.4)' }}
                disabled={dhanDisconnectBusy}
                onClick={() => runDhanDisconnect(async () => {
                  try {
                    await api('POST', '/api/auth/dhan/logout');
                    setDhanStatus(s => ({ ...s, connected: false }));
                    setDhanCredsMsg('Dhan session cleared.');
                  } catch(e) {
                    setDhanCredsMsg('Error: ' + e.message);
                  }
                })}>
                {dhanDisconnectBusy ? 'Disconnecting…' : 'Disconnect'}
              </button>
            )}
          </div>
          {dhanCredsMsg && (
            <div style={{ fontSize: '0.8em', marginBottom: 6,
              color: dhanCredsMsg.startsWith('Error') ? 'var(--red)' : 'var(--green, #22c55e)' }}>
              {dhanCredsMsg}
            </div>
          )}

          <SectionDivider />
          <SubLabel>
            Daily auto-login
            <InfoBadge>unattended — generates the TOTP for you</InfoBadge>
          </SubLabel>

          <div style={{ fontSize: '0.74em', color: 'var(--muted)', lineHeight: 1.6, marginBottom: 8 }}>
            Store your Trading PIN and the permanent BASE32 TOTP seed once; the
            server then mints a fresh Dhan token automatically at startup each
            day — no 6-digit code to type. Both are encrypted at rest.
          </div>

          <Grid2>
            <Field label={<><CredDot ok={dhanAuto.pin_set} />Trading PIN</>}>
              <input type="password" value={dhanPin} onChange={e => setDhanPin(e.target.value)}
                placeholder={dhanAuto.pin_set ? '(set — enter to change)' : '4–6 digit PIN'} maxLength={6} />
            </Field>
            <Field label={
              <>
                <CredDot ok={dhanAuto.seed_set} />TOTP secret key
                <span
                  title={"Permanent BASE32 seed from Dhan TOTP setup — NOT a live 6-digit code.\n\nWhere to find it:\nDhan Web → DhanHQ Trading APIs → Setup TOTP → copy the BASE32 string under the QR code (e.g. JBSWY3DPEHPK3PXP)"}
                  style={{ marginLeft: 5, cursor: 'help', color: 'var(--muted)', fontSize: '0.85em' }}
                >ⓘ</span>
              </>
            }>
              <input type="password" value={dhanTotpSeed} onChange={e => setDhanTotpSeed(e.target.value)}
                placeholder={dhanAuto.seed_set ? '(set — enter to change)' : 'BASE32 seed (e.g. JBSWY3DPEHPK3PXP)'} />
            </Field>
          </Grid2>

          <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 4, flexWrap: 'wrap' }}>
            <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: '0.8em', cursor: 'pointer' }}>
              <input type="checkbox" checked={dhanAuto.enabled} disabled={dhanAutoSaveBusy}
                onChange={e => { setDhanAuto(a => ({ ...a, enabled: e.target.checked })); saveDhanAuto(e.target.checked); }} />
              Enable daily auto-login
            </label>
            <button className="btn btn-sm" onClick={() => saveDhanAuto()}
              disabled={(!dhanPin.trim() && !dhanTotpSeed.trim()) || dhanAutoSaveBusy}>
              {dhanAutoSaveBusy ? 'Saving…' : 'Save PIN & seed'}
            </button>
            <button className="btn btn-sm btn-primary" onClick={autoLoginDhan}
              disabled={!dhanAuto.ready || dhanAutoBusy}>
              {dhanAutoBusy ? 'Logging in…' : 'Auto-login now'}
            </button>
          </div>
          {dhanAutoMsg && (
            <div style={{ fontSize: '0.8em', marginBottom: 4,
              color: dhanAutoMsg.startsWith('Error') ? 'var(--red)' : 'var(--green, #22c55e)' }}>
              {dhanAutoMsg}
            </div>
          )}

          <SectionDivider />

          {/* Instrument master */}
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <span style={{ fontSize: '0.8em', fontWeight: 600, color: 'var(--muted)' }}>
              Instrument master
            </span>
            <span style={{
              fontSize: '0.72em', padding: '2px 8px', borderRadius: 10,
              background: dhanInstr.loaded ? 'rgba(34,197,94,0.12)' : 'rgba(239,68,68,0.12)',
              color: dhanInstr.loaded ? 'var(--green, #22c55e)' : 'var(--red, #ef4444)',
            }}>
              {dhanInstr.loaded ? `● ${dhanInstr.count.toLocaleString()} instruments` : '○ Not loaded'}
            </span>
            {dhanInstr.last_loaded && (
              <span style={{ fontSize: '0.72em', color: 'var(--muted)' }}>
                {dhanInstr.last_loaded.replace('T', ' ')}
              </span>
            )}
            <button className="btn btn-sm"
              style={{ marginLeft: 'auto', padding: '2px 10px', fontSize: '0.75em' }}
              onClick={async () => {
                setDhanInstrMsg('Refreshing…');
                try {
                  await api('POST', '/api/instruments/dhan/refresh');
                  let tries = 0;
                  const poll = setInterval(async () => {
                    tries++;
                    try {
                      const d = await api('GET', '/api/instruments/dhan/status');
                      setDhanInstr(d);
                      if (d.loaded || tries >= 15) {
                        clearInterval(poll);
                        setDhanInstrMsg(d.loaded
                          ? `✓ ${d.count.toLocaleString()} instruments loaded.`
                          : (d.error || 'Still downloading…'));
                      }
                    } catch(_) { clearInterval(poll); }
                  }, 2000);
                } catch(e) { setDhanInstrMsg('Error: ' + e.message); }
              }}>
              ↻ Refresh
            </button>
          </div>
          {dhanInstr.error && (
            <div style={{ fontSize: '0.75em', color: 'var(--red)', marginTop: 4 }}>
              {dhanInstr.error}
            </div>
          )}
          {dhanInstrMsg && (
            <div style={{ fontSize: '0.75em', marginTop: 4,
              color: dhanInstrMsg.startsWith('Error') ? 'var(--red)' : 'var(--green)' }}>
              {dhanInstrMsg}
            </div>
          )}
        </AccordionSection>

        {/* ═══ Firstock (login only) ═══ */}
        <FirstockSection open={open} onToggle={toggle} />
        </AccordionSection>
        {/* ═══ Brokers group end ═══ */}

        {/* ═══ Order safety — applies to both brokers (moved out of the Zerodha card, 2026-10-29) ═══ */}
        <AccordionSection
          id="safety" open={open} onToggle={toggle}
          title="Order safety (both brokers)"
        >
          <Field label="Market protection %">
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <input type="number" min="0.1" max="5" step="0.1" value={mktProtPct}
                onChange={e => setMktProtPct(e.target.value)} style={{ width: 70 }} />
              <span style={{ fontSize: '0.75em', color: 'var(--muted)' }}>{pctHint}</span>
            </div>
            <div style={{ fontSize: '0.72em', color: 'var(--muted)', marginTop: 3 }}>
              Range: 0.1–5%. Recommended: 0.5–1%.
            </div>
          </Field>

          {/* [2026-10-06 H1] Risk limits — 0 means OFF; shown in red so OFF is never silent. */}
          <SectionDivider />
          {[
            ['Daily loss limit ₹', dailyLoss, setDailyLoss, '1',
             'Blocks NEW entries once today\'s realized loss (from actual fills) reaches this. Exits are never blocked. Resets automatically each IST day.'],
            ['Max quantity per order', maxQty, setMaxQty, '1',
             'Fat-finger cap on any single new entry (UI + webhook).'],
            ['Max order value ₹', maxValue, setMaxValue, '1000',
             'Fat-finger cap on quantity × price for any single new entry.'],
          ].map(([label, val, setVal, step, hint]) => (
            <Field key={label} label={label}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <input type="number" min="0" step={step} value={val}
                  onChange={e => setVal(e.target.value)} style={{ width: 110 }} />
                {!(parseFloat(val) > 0) && (
                  <span style={{ fontSize: '0.72em', fontWeight: 700, color: '#fff',
                                 background: 'var(--red)', borderRadius: 4, padding: '1px 6px' }}>
                    OFF
                  </span>
                )}
              </div>
              <div style={{ fontSize: '0.72em', color: 'var(--muted)', marginTop: 3 }}>{hint}</div>
            </Field>
          ))}

          {/* [2026-11-14] Master switch for features that place orders without a click. */}
          <SectionDivider />
          <Field label="Automated order features">
            <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer' }}>
              <input type="checkbox" id="automation-enabled" checked={automation}
                onChange={e => setAutomation(e.target.checked)} />
              <span>{automation ? 'On' : 'Off'}</span>
              {!automation && (
                <span style={{ fontSize: '0.72em', fontWeight: 700, color: '#fff',
                               background: 'var(--red)', borderRadius: 4, padding: '1px 6px' }}>OFF</span>
              )}
            </label>
            <div style={{ fontSize: '0.72em', color: 'var(--muted)', marginTop: 3 }}>
              Price-triggered entries, iceberg, time-in-force, end-of-day SL and the TradingView webhook
              place orders without a click at that moment. Learn them in demo mode first.
              Stop-loss and target protection on open trades always works, whatever this is set to.
            </div>
          </Field>
        </AccordionSection>

        {/* ═══ Section 3 — Risk Management ═══ */}
        <AccordionSection
          id="risk" open={open} onToggle={toggle}
          title="Risk management"
          badge={
            <StatusBadge
              connected={cbEnabled && !cbTripped}
              labelOn={cbTripped ? '● TRIPPED' : '● Active'}
              labelOff="○ Disabled"
            />
          }
        >
          {/* Live P&L stat cards */}
          {cb && (
            <Grid3>
              <StatCard
                label="Today's P&L"
                value={`${cbDayPnl >= 0 ? '+' : ''}₹${cbDayPnl.toLocaleString('en-IN', { maximumFractionDigits: 0 })}`}
                color={cbDayPnl >= 0 ? 'var(--green, #22c55e)' : 'var(--red, #ef4444)'}
              />
              <StatCard
                label="Loss limit"
                value={cbEnabled ? `₹${cbLimit.toLocaleString('en-IN')}` : 'Not set'}
                color={cbEnabled ? 'var(--red, #ef4444)' : 'var(--muted)'}
              />
              <StatCard
                label="Headroom"
                value={cbEnabled && cbHeadroom != null
                  ? `₹${cbHeadroom.toLocaleString('en-IN', { maximumFractionDigits: 0 })}`
                  : '—'}
              />
            </Grid3>
          )}

          <div style={{ display: 'flex', alignItems: 'flex-end', gap: 8, flexWrap: 'wrap' }}>
            <Field style={{ flex: 1, minWidth: 140, marginBottom: 0 }}
              label={<>Max daily loss limit <span style={{ fontWeight: 400 }}>(negative, e.g. −10000)</span></>}>
              <input type="number" value={limitVal}
                onChange={e => setLimitVal(e.target.value)}
                placeholder="e.g. −10000  (blank = disabled)"
                style={{ width: '100%' }} />
            </Field>
            <div style={{ display: 'flex', gap: 6, paddingBottom: 0 }}>
              <button className="btn btn-sm" disabled={cbBusy} onClick={setCbLimit}>Set</button>
              {cbTripped && (
                <button className="btn btn-sm"
                  style={{ color: 'var(--green, #22c55e)', borderColor: 'rgba(34,197,94,0.4)' }}
                  disabled={cbBusy} onClick={resetCb}>
                  Reset breaker
                </button>
              )}
              <button className="btn btn-sm"
                style={{ color: 'var(--muted)' }}
                disabled={cbBusy} onClick={disableCb}>
                Disable
              </button>
            </div>
          </div>

          {cbMsg && (
            <div style={{ fontSize: '0.8em', marginTop: 6,
              color: cbMsg.startsWith('Error') ? 'var(--red)' : 'var(--green, #22c55e)' }}>
              {cbMsg}
            </div>
          )}
          <div style={{ fontSize: '0.72em', color: 'var(--muted)', marginTop: 6, lineHeight: 1.5 }}>
            When tripped, all new order entries are blocked until you reset above.
            {cbTripped && cb?.tripped_at && (
              <span style={{ color: 'var(--red)', marginLeft: 6 }}>
                Tripped at {cb.tripped_at.slice(0, 19).replace('T', ' ')}
              </span>
            )}
          </div>
        </AccordionSection>

        {/* ═══ Section 4 — Notifications ═══ */}
        <AccordionSection
          id="notif" open={open} onToggle={toggle}
          title="Notifications"
          badge={<InfoBadge>Telegram</InfoBadge>}
        >
          <Grid2 style={{ marginBottom: 0 }}>
            <Field label="Telegram bot token" style={{ marginBottom: 0 }}>
              <input type="password" value={tgToken} onChange={e => setTgToken(e.target.value)}
                placeholder={tgConfigured ? '(set — enter to change)' : 'Bot token from @BotFather'} />
            </Field>
            <Field label="Telegram chat ID" style={{ marginBottom: 0 }}>
              <input value={tgChat} onChange={e => setTgChat(e.target.value)}
                placeholder={tgConfigured ? '(set — enter to change)' : 'Chat ID from @userinfobot'} />
            </Field>
          </Grid2>
        </AccordionSection>

        {/* ═══ Section 5 — Display ═══ */}
        <AccordionSection
          id="display" open={open} onToggle={toggle}
          title="Display"
          badge={
            <span style={{
              fontSize: '0.7em', fontWeight: 400, padding: '2px 9px', borderRadius: 10,
              background: showTags ? 'rgba(34,197,94,0.13)' : 'var(--surface2)',
              color: showTags ? 'var(--green, #22c55e)' : 'var(--muted)',
              border: `1px solid ${showTags ? 'rgba(34,197,94,0.3)' : 'var(--border)'}`,
            }}>
              Broker tags {showTags ? 'on' : 'off'}
            </span>
          }
        >
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
            <div>
              <div style={{ fontSize: '0.85em' }}>Show broker tags on trade rows</div>
              <div style={{ fontSize: '0.72em', color: 'var(--muted)', marginTop: 3 }}>
                Displays [Zerodha] or [Dhan] label next to each trade entry
              </div>
            </div>
            <button
              onClick={() => setShowTagsLocal(!showTags)}
              style={{
                padding: '3px 14px', borderRadius: 20, fontWeight: 700,
                fontSize: '0.78em', cursor: 'pointer', flexShrink: 0,
                border: `1px solid ${showTags ? 'var(--green)' : 'var(--border)'}`,
                background: showTags ? 'rgba(82,200,122,0.15)' : 'var(--surface2)',
                color: showTags ? 'var(--green)' : 'var(--muted)',
              }}>
              {showTags ? 'ON' : 'OFF'}
            </button>
          </div>
        </AccordionSection>

        {/* ═══ Section 6 — Security ═══ */}
        <AccordionSection
          id="sec" open={open} onToggle={toggle}
          title="Security"
          badge={<InfoBadge>Login credentials</InfoBadge>}
        >
          <Field label="Username">
            <input
              type="text"
              value={termUsername}
              onChange={e => setTermUsername(e.target.value)}
              placeholder="Pick a username for the login screen"
              autoComplete="username"
            />
          </Field>
          <div style={{ fontSize: '0.72em', color: 'var(--muted)', marginTop: -8, marginBottom: 10 }}>
            Shown on the login screen. Required when a password is set.
          </div>

          <Grid2>
            <Field label="New password (blank = keep current)">
              <input
                type="password"
                value={termPwd}
                onChange={e => setTermPwd(e.target.value)}
                placeholder="Min 8 characters"
                autoComplete="new-password"
              />
            </Field>
            <Field label="Confirm password">
              <input
                type="password"
                value={termPwdConfirm}
                onChange={e => setTermPwdConfirm(e.target.value)}
                placeholder="Repeat password"
                autoComplete="new-password"
                style={termPwdConfirm && termPwd !== termPwdConfirm
                  ? { borderColor: 'var(--red)' } : {}}
              />
            </Field>
          </Grid2>

          <div style={{ fontSize: '0.72em', color: 'var(--muted)', marginTop: 6 }}>
            After saving, you'll be asked to sign in with your new credentials.{' '}
            <a href="/logout" style={{ color: 'var(--blue)' }}>Sign out now</a>
          </div>
        </AccordionSection>

        {tab === 'brokers' && <DhanQuotaCard />}
        </div>
      </div>

      {msg && (
        <div style={{
          padding: '6px 16px', fontSize: '0.82em', flexShrink: 0, borderTop: '1px solid var(--border)',
          color: msg.startsWith('Error') ? 'var(--red)' : 'var(--green, #22c55e)',
        }}>
          {msg}
        </div>
      )}
      <div className="rv-drawer-h" style={{ borderTop: '1px solid var(--border)', borderBottom: 0, justifyContent: 'flex-end' }}>
        <span className="rv-muted" style={{ fontSize: 11.5, flex: 1 }}>Save stores the fields on every tab. Login / connect buttons act immediately.</span>
        <button type="button" className="rv-btn" onClick={onClose}>Close</button>
        <button type="button" className="rv-btn pri" disabled={saveBusy} onClick={save}>{saveBusy ? 'Saving…' : 'Save'}</button>
      </div>
    </aside>
    </SettingsTabCtx.Provider>,
    document.body,
  );
}

export { SettingsModal };
