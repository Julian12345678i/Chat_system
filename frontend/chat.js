'use strict';
/* Chat UI: user list, conversations, message bubbles, presence.
   Talks to the backend over REST (history, user list) and OG.socket (live messages). */

const OGChat = (() => {
  const state = {
    me: null,
    users: new Map(),      // username -> {online, last:{text,timestamp,sender}|null, unread}
    peer: null,            // username of the open conversation
    pending: new Map(),    // message id -> bubble element awaiting an ack
    rendered: new Set(),   // message ids already on screen (avoids duplicates)
    typing: new Map(),     // username -> timeout id; present while that user is typing to me
    typingEl: null,        // the "......." bubble
    typingSentAt: 0, typingStopTimer: null,
  };
  const $ = id => document.getElementById(id);
  const el = {};

  function initials(name) { return (name || '?').slice(0, 2); }

  /* ------------------------------------------------ user list */
  function renderUserList() {
    const q = el.search.value.trim().toLowerCase();
    const rows = [...state.users.entries()]
      .filter(([name]) => name.toLowerCase().includes(q))
      .sort(([an, a], [bn, b]) => {
        const at = a.last ? a.last.timestamp : '', bt = b.last ? b.last.timestamp : '';
        if (at !== bt) return at < bt ? 1 : -1;                       // latest conversation first
        if (a.online !== b.online) return a.online ? -1 : 1;           // then online users
        return an.localeCompare(bn);
      });
    el.list.textContent = '';
    if (!rows.length) {
      const li = document.createElement('li');
      li.className = 'list-empty';
      li.textContent = state.users.size ? 'No matching users' : 'No other users yet. Open a second browser and register another account.';
      el.list.appendChild(li);
      return;
    }
    for (const [name, u] of rows) {
      const li = document.createElement('li');
      li.className = 'user' + (name === state.peer ? ' active' : '');
      li.dataset.user = name;
      const av = document.createElement('div'); av.className = 'avatar'; av.textContent = initials(name);
      const dot = document.createElement('span'); dot.className = 'dot' + (u.online ? ' online' : ''); av.appendChild(dot);
      const meta = document.createElement('div'); meta.className = 'meta';
      const top = document.createElement('div'); top.className = 'top';
      const nm = document.createElement('span'); nm.className = 'name'; nm.textContent = name;
      const tm = document.createElement('span'); tm.className = 'time'; tm.textContent = u.last ? formatTime(u.last.timestamp) : '';
      top.append(nm, tm);
      const pv = document.createElement('div'); pv.className = 'preview';
      pv.textContent = state.typing.has(name) ? '.......' : u.last ? (u.last.sender === state.me ? 'You: ' : '') + u.last.text : (u.online ? 'online' : 'offline');
      meta.append(top, pv);
      li.append(av, meta);
      if (u.unread) { const b = document.createElement('span'); b.className = 'badge'; b.textContent = u.unread; li.appendChild(b); }
      li.addEventListener('click', () => openConversation(name));
      el.list.appendChild(li);
    }
  }

  function ensureUser(name) {
    if (!state.users.has(name)) state.users.set(name, { online: false, last: null, unread: 0 });
    return state.users.get(name);
  }

  function applyOnline(names) {
    const set = new Set(names);
    for (const [name, u] of state.users) { u.online = set.has(name); if (!u.online && state.typing.has(name)) setTyping(name, false); }
    for (const n of set) if (n !== state.me) ensureUser(n).online = true;
    renderUserList();
    updatePeerHeader();
  }

  /* ------------------------------------------------ conversation view */
  function updatePeerHeader() {
    if (!state.peer) return;
    const u = state.users.get(state.peer);
    el.peerStatus.textContent = u && u.online ? 'online' : 'offline';
    const can = !!(u && u.online) && OG.socket.ready;
    el.voiceBtn.disabled = el.videoBtn.disabled = !can;
    el.voiceBtn.title = can ? 'Voice call' : 'User is offline';
    el.videoBtn.title = can ? 'Video call' : 'User is offline';
  }

  function addBubble(m, mine) {
    if (state.rendered.has(m.id)) return null;
    state.rendered.add(m.id);
    const wasBottom = el.messages.scrollHeight - el.messages.scrollTop - el.messages.clientHeight < 80;
    const b = document.createElement('div');
    b.className = 'msg ' + (mine ? 'out' : 'in');
    b.dataset.id = m.id;
    b.appendChild(document.createTextNode(m.text));          // text node => HTML in messages is never interpreted
    const meta = document.createElement('span'); meta.className = 'meta';
    meta.textContent = formatTime(m.timestamp) + (mine ? ' ' : '');
    if (mine) { const t = document.createElement('span'); t.className = 'tick'; t.textContent = m.status === 'sending' ? '\u23F3' : '\u2713'; meta.appendChild(t); }
    b.appendChild(meta);
    el.messages.appendChild(b);
    if (state.typingEl && state.typingEl.parentNode) el.messages.appendChild(state.typingEl);   // keep "......." last
    if (wasBottom || mine) el.messages.scrollTop = el.messages.scrollHeight;
    return b;
  }

  async function openConversation(name) {
    stopTyping();                                   // tell the previous peer we stopped
    state.peer = name;
    state.rendered.clear(); state.pending.clear();
    ensureUser(name).unread = 0;
    $('app').classList.add('chat-open');
    el.empty.classList.add('hidden'); el.chatView.classList.remove('hidden');
    el.peerName.textContent = name; el.peerAvatar.textContent = initials(name);
    el.messages.textContent = '';
    updatePeerHeader(); renderUserList();
    try {
      const msgs = await api('/api/history/' + encodeURIComponent(name) + '?limit=200');
      if (state.peer !== name) return;                       // user switched while loading
      let lastDay = '';
      for (const m of msgs) {
        const day = new Date(m.timestamp).toDateString();
        if (day !== lastDay) {
          lastDay = day;
          const sep = document.createElement('div'); sep.className = 'day-sep'; sep.textContent = day;
          el.messages.appendChild(sep);
        }
        const b = addBubble(m, m.sender === state.me);
        if (b && m.sender === state.me) b.classList.add('delivered');
      }
      el.messages.scrollTop = el.messages.scrollHeight;
      renderTyping();
    } catch (e) { toast('Could not load history: ' + e.message); }
    el.input.focus();
  }

  function closeConversation() {
    stopTyping();
    state.peer = null;
    $('app').classList.remove('chat-open');
    el.chatView.classList.add('hidden'); el.empty.classList.remove('hidden');
    renderUserList();
  }

  /* ------------------------------------------------ typing indicator */
  function renderTyping() {
    const on = !!state.peer && state.typing.has(state.peer);
    if (on) {
      if (!state.typingEl) {
        state.typingEl = document.createElement('div');
        state.typingEl.className = 'msg in typing';
        state.typingEl.textContent = '.......';
        state.typingEl.setAttribute('aria-label', 'typing');
      }
      const nearBottom = el.messages.scrollHeight - el.messages.scrollTop - el.messages.clientHeight < 80;
      el.messages.appendChild(state.typingEl);
      if (nearBottom) el.messages.scrollTop = el.messages.scrollHeight;
    } else if (state.typingEl && state.typingEl.parentNode) {
      state.typingEl.remove();
    }
    renderUserList();
  }

  function setTyping(user, on) {
    clearTimeout(state.typing.get(user));
    if (on) state.typing.set(user, setTimeout(() => setTyping(user, false), 4000));   // safety: forget if no update arrives
    else state.typing.delete(user);
    renderTyping();
  }

  function sendTyping(on) {
    if (state.peer && OG.socket.ready) OG.socket.send('TYPING', state.peer, { typing: on });
  }

  function stopTyping() {                      // tell the peer we stopped (sent message / cleared box / left chat)
    clearTimeout(state.typingStopTimer);
    if (state.typingSentAt) sendTyping(false);
    state.typingSentAt = 0;
  }

  function onInput() {
    if (!el.input.value.trim()) { stopTyping(); return; }
    const now = Date.now();
    if (now - state.typingSentAt > 2000) { sendTyping(true); state.typingSentAt = now; }   // throttle: max 1 event / 2 s
    clearTimeout(state.typingStopTimer);
    state.typingStopTimer = setTimeout(stopTyping, 3000);
  }

  /* ------------------------------------------------ sending / receiving */
  function sendMessage(text) {
    text = text.trim();
    if (!text || !state.peer) return;
    if (!OG.socket.ready) { toast('Not connected - reconnecting...'); return; }
    stopTyping();
    const id = randomId();
    const now = new Date().toISOString();
    const bubble = addBubble({ id, text, timestamp: now, status: 'sending' }, true);
    state.pending.set(id, bubble);
    OG.socket.send('PRIVATE_MESSAGE', state.peer, { text }, id);
    const u = ensureUser(state.peer); u.last = { text, timestamp: now, sender: state.me }; renderUserList();
  }

  function onPrivateMessage(m) {
    setTyping(m.sender, false);
    const u = ensureUser(m.sender);
    u.last = { text: m.payload.text, timestamp: m.timestamp, sender: m.sender };
    if (m.sender === state.peer) addBubble({ id: m.id, text: m.payload.text, timestamp: m.timestamp }, false);
    else { u.unread += 1; toast('New message from ' + m.sender); }
    renderUserList();
  }

  function onAck(m) {
    const b = state.pending.get(m.payload.ref);
    if (!b || !m.payload.status) return;
    if (m.payload.status === 'delivered' || m.payload.status === 'stored') {
      state.pending.delete(m.payload.ref);
      b.querySelector('.tick').textContent = m.payload.status === 'delivered' ? '\u2713\u2713' : '\u2713';
      if (m.payload.status === 'delivered') b.classList.add('delivered');
    }
  }

  function onError(m) {
    const p = m.payload;
    const bubble = state.pending.get(p.ref);
    if (bubble) { bubble.classList.add('failed'); bubble.querySelector('.tick').textContent = '\u26A0'; state.pending.delete(p.ref); }
    if (['INVALID_TOKEN', 'NOT_AUTHENTICATED'].includes(p.code)) { OG.clearSession(); location.replace('login.html'); return; }
    if (p.code === 'SESSION_REPLACED') {
      OG.socket.stop();
      const bn = $('banner'); bn.textContent = 'OG CHAT is open in another window. Reload this page to use it here.';
      bn.classList.remove('hidden');
      return;
    }
    toast(p.message || 'Error: ' + p.code);
  }

  /* ------------------------------------------------ startup */
  async function init() {
    if (!OG.getToken()) { location.replace('login.html'); return; }
    Object.assign(el, {
      list: $('user-list'), search: $('search'), empty: $('empty-state'), chatView: $('chat-view'),
      peerName: $('peer-name'), peerStatus: $('peer-status'), peerAvatar: $('peer-avatar'),
      messages: $('messages'), input: $('msg-input'), voiceBtn: $('voice-btn'), videoBtn: $('video-btn'),
      status: $('conn-status'),
    });
    try {
      const me = await api('/api/me');
      state.me = me.username;
      $('me-name').textContent = me.username; $('me-avatar').textContent = initials(me.username);
      OG.config = await api('/api/config');
      const [users, convs] = await Promise.all([api('/api/users'), api('/api/conversations')]);
      for (const u of users) state.users.set(u.username, { online: u.online, last: convs[u.username] || null, unread: 0 });
    } catch (e) {
      if (e.status === 401) { OG.clearSession(); location.replace('login.html'); return; }
      toast(e.message); return;
    }
    renderUserList();

    OG.socket.on('open', m => {
      el.status.textContent = 'connected'; el.status.classList.add('ok');
      applyOnline(m.payload.users);
      // pick up users who registered after this page loaded
      api('/api/users').then(list => { list.forEach(u => { const x = ensureUser(u.username); x.online = u.online; }); renderUserList(); }).catch(() => {});
    });
    OG.socket.on('close', () => { el.status.textContent = 'reconnecting...'; el.status.classList.remove('ok'); updatePeerHeader(); });
    OG.socket.on('ONLINE_USERS', m => applyOnline(m.payload.users));
    OG.socket.on('PRIVATE_MESSAGE', onPrivateMessage);
    OG.socket.on('MESSAGE_ACK', onAck);
    OG.socket.on('TYPING', m => setTyping(m.sender, !!m.payload.typing));
    OG.socket.on('ERROR', onError);
    OG.socket.connect();

    el.search.addEventListener('input', renderUserList);
    el.input.addEventListener('input', onInput);
    $('composer').addEventListener('submit', ev => { ev.preventDefault(); sendMessage(el.input.value); el.input.value = ''; el.input.focus(); });
    $('back-btn').addEventListener('click', closeConversation);
    $('logout-btn').addEventListener('click', async () => {
      try { await api('/api/logout', { method: 'POST' }); } catch (e) { /* token may already be invalid */ }
      OG.socket.stop(); OG.clearSession(); location.replace('login.html');
    });
    el.voiceBtn.addEventListener('click', () => window.OGCalls && OGCalls.start('audio'));
    el.videoBtn.addEventListener('click', () => window.OGCalls && OGCalls.start('video'));
  }

  document.addEventListener('DOMContentLoaded', init);
  return { state, get peer() { return state.peer; }, userOnline: n => !!(state.users.get(n) || {}).online };
})();
