import { useState, useEffect } from 'react';
import { api } from './utils';

function AuthScreen({ onAuth }) {
  const [step, setStep] = useState('loading');
  const [apiKey, setApiKey] = useState('');
  const [apiSecret, setApiSecret] = useState('');
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api('GET', '/api/settings').then(s => {
      if (!s.api_key_configured) setStep('setup');
      else onAuth(); // API key present → enter terminal; use Login Now in header for Kite auth
    }).catch(() => {
      api('GET', '/api/health').then(() => onAuth()).catch(() => setStep('setup'));
    });
  }, []);

  useEffect(() => {
    const handler = (e) => {
      if (e.data === 'kite-auth-success') {
        api('GET', '/api/health').then(h => { if (h.access_token_configured) onAuth(); }).catch(() => {});
      }
    };
    window.addEventListener('message', handler);
    return () => window.removeEventListener('message', handler);
  }, [onAuth]);

  const saveSetup = async () => {
    setErr(''); setBusy(true);
    try {
      await api('POST', '/api/settings/save', { api_key: apiKey, api_secret: apiSecret });
      onAuth(); // API key saved — enter terminal immediately; Login Now handles Kite auth
    } catch(e) { setErr(e.message); }
    setBusy(false);
  };

  if (step === 'loading') return (
    <div className="auth-wrap">
      <div style={{ color: 'var(--muted)', fontSize: '0.9em' }}>Connecting…</div>
    </div>
  );

  return (
    <div className="auth-wrap">
      <div className="auth-card">
        <div className="auth-title"><span className="logo-glyph" aria-hidden="true">☀</span> EAIR</div>
        {step === 'setup' && <>
          <div className="auth-sub">Enter your Zerodha API credentials to continue.</div>
          <div className="field"><label>API Key</label><input value={apiKey} onChange={e=>setApiKey(e.target.value)} placeholder="kite_xxxxxxxxxxxxxxxx" /></div>
          <div className="field"><label>API Secret</label><input type="password" value={apiSecret} onChange={e=>setApiSecret(e.target.value)} placeholder="••••••••••••••••" /></div>
          {err && <div className="error-msg">{err}</div>}
          <button className="btn btn-primary" style={{width:'100%',padding:'10px',marginTop:'8px'}} onClick={saveSetup} disabled={busy}>
            {busy ? 'Saving…' : 'Save & Continue'}
          </button>
        </>}
      </div>
    </div>
  );
}

/* ─────────────────── Header ─────────────────── */

export { AuthScreen };
