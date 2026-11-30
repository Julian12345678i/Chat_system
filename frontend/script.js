'use strict';
/* Shared helpers loaded on every page: session storage, REST wrapper,
   WebSocket client (OG.socket) and the login page logic. */

const OG = {
  config: null,
  getToken: () => localStorage.getItem('og_token'),
  getUser: () => localStorage.getItem('og_user'),
  saveSession(token, user) { localStorage.setItem('og_token', token); localStorage.setItem('og_user', user); },
  clearSession() { localStorage.removeItem('og_token'); localStorage.removeItem('og_user'); },
};

function randomId() {                       // works on plain http too (randomUUID needs a secure context)
  const b = new Uint8Array(12);
  crypto.getRandomValues(b);
  return Array.from(b, x => x.toString(16).padStart(2, '0')).join('');
}

/* fetch() wrapper: JSON in/out, adds the Bearer token, throws Error with .code on failure */
async function api(path, opts = {}) {
  const headers = {};
  if (opts.body !== undefined) headers['Content-Type'] = 'application/json';
  if (opts.auth !== false && OG.getToken()) headers['Authorization'] = 'Bearer ' + OG.getToken();
  let res;
  try {
    res = await fetch(path, {
      method: opts.method || 'GET', headers,
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    });
  } catch (e) {
    throw Object.assign(new Error('Cannot reach the server'), { code: 'NETWORK' });
  }
  let data = null;
  try { data = await res.json(); } catch (e) { /* empty body */ }
  if (!res.ok) {
    const err = (data && data.error) || { code: 'HTTP_' + res.status, message: 'Request failed (' + res.status + ')' };
    throw Object.assign(new Error(err.message), { code: err.code, status: res.status });
  }
  return data;
}

let toastTimer = null;
function toast(msg, ms = 3500) {
  const el = document.getElementById('toast');
  if (!el) return;
  el.textContent = msg;
  el.classList.remove('hidden');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add('hidden'), ms);
}

/* WebSocket client. Protocol: JSON text frames {id,type,recipient,payload}.
   First message after connecting is LOGIN with the session token from REST login.
   Reconnects automatically (exponential backoff) unless stop() was called. */
class OGSocket {
  constructor() {
    this.ws = null; this.handlers = {}; this.ready = false;
    this.stopped = false; this.retry = 0; this.heartbeat = null;
  }
  on(type, fn) { (this.handlers[type] = this.handlers[type] || []).push(fn); return this; }
  emit(type, msg) {
    (this.handlers[type] || []).forEach(fn => { try { fn(msg); } catch (e) { console.error(e); } });
  }
  connect() {
    if (this.stopped) return;
    const proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
    // Hosted (one public port): same host as the page, path /ws. Local: separate WebSocket port.
    const c = OG.config;
    this.ws = new WebSocket(c.ws_path ? proto + location.host + c.ws_path
                                      : proto + location.hostname + ':' + c.ws_port);
    this.ws.onopen = () => this._write({ id: randomId(), type: 'LOGIN', recipient: null, payload: { token: OG.getToken() } });
    this.ws.onmessage = ev => {
      let m;
      try { m = JSON.parse(ev.data); } catch (e) { return; }
      if (m.type === 'LOGIN' && m.payload && m.payload.status === 'ok') {
        this.ready = true; this.retry = 0;
        clearInterval(this.heartbeat);
        this.heartbeat = setInterval(() => this.send('ONLINE_USERS'), 30000);   // keeps NAT/proxies from idling us out
        this.emit('open', m);
      }
      this.emit(m.type, m);
    };
    this.ws.onclose = () => {
      this.ready = false; clearInterval(this.heartbeat);
      this.emit('close');
      if (!this.stopped) setTimeout(() => this.connect(), Math.min(1000 * Math.pow(2, this.retry++), 15000));
    };
  }
  _write(obj) { if (this.ws && this.ws.readyState === WebSocket.OPEN) { this.ws.send(JSON.stringify(obj)); return true; } return false; }
  send(type, recipient = null, payload = {}, id = randomId()) {
    return this._write({ id, type, recipient, payload }) ? id : null;
  }
  stop() { this.stopped = true; if (this.ws) this.ws.close(); }
}
OG.socket = new OGSocket();

function formatTime(iso) {
  const d = new Date(iso);
  return isNaN(d) ? '' : d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

/* ---------------- login page ---------------- */
document.addEventListener('DOMContentLoaded', () => {
  const form = document.getElementById('login-form');
  if (!form) return;                                   // not the login page
  const errEl = document.getElementById('login-error');
  const submit = document.getElementById('login-submit');
  const switchBtn = document.getElementById('switch-mode');
  const switchText = document.getElementById('switch-text');
  const pw = document.getElementById('password');
  let registering = false;

  if (OG.getToken()) {                                 // already signed in? skip the form
    api('/api/me').then(() => location.replace('index.html')).catch(() => OG.clearSession());
  }

  switchBtn.addEventListener('click', () => {
    registering = !registering;
    submit.textContent = registering ? 'Create account' : 'Sign in';
    switchText.textContent = registering ? 'Already have an account?' : 'New here?';
    switchBtn.textContent = registering ? 'Sign in' : 'Create an account';
    pw.autocomplete = registering ? 'new-password' : 'current-password';
    errEl.textContent = '';
  });

  form.addEventListener('submit', async ev => {
    ev.preventDefault();
    errEl.textContent = '';
    submit.disabled = true;
    const body = { username: form.username.value.trim(), password: form.password.value };
    try {
      if (registering) await api('/api/register', { method: 'POST', body, auth: false });
      const r = await api('/api/login', { method: 'POST', body, auth: false });
      OG.saveSession(r.token, r.username);
      location.replace('index.html');
    } catch (e) {
      errEl.textContent = e.message;
      submit.disabled = false;
    }
  });
});
