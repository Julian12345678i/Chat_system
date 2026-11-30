'use strict';
/* Voice + video calls with WebRTC.

   Media (audio/video) flows browser-to-browser over UDP (SRTP) - or through a TURN
   relay if no direct path exists. This file only SIGNALS over the WebSocket:
     CALL_REQUEST -> CALL_ACCEPT -> OFFER -> ANSWER, ICE_CANDIDATE both ways, CALL_END.
   The caller creates the offer after the callee accepts. */

const OGCalls = (() => {
  const RING_TIMEOUT_MS = 45000;
  let call = null;   // {id, peer, media, role, pc, local, remote, pendingIce, remoteSet, timer, ringTimer, startedAt, reqId}
  const $ = id => document.getElementById(id);
  const ui = {};

  /* ---------------- UI ---------------- */
  function show(status, buttons) {
    ui.overlay.classList.remove('hidden');
    ui.overlay.classList.toggle('audio-only', call.media === 'audio');
    ui.peer.textContent = call.peer;
    ui.avatar.textContent = call.peer.slice(0, 2);
    ui.status.textContent = status;
    for (const [name, btn] of Object.entries(ui.btns)) btn.classList.toggle('hidden', !buttons.includes(name));
    if (call.media === 'audio') ui.cam.classList.add('hidden');
    ui.local.classList.toggle('hidden', !(call.media === 'video' && call.local));
  }

  function startTimer() {
    if (call.timer) return;
    call.startedAt = Date.now();
    const tick = () => {
      const s = Math.floor((Date.now() - call.startedAt) / 1000);
      ui.status.textContent = String(Math.floor(s / 60)).padStart(2, '0') + ':' + String(s % 60).padStart(2, '0');
    };
    tick();
    call.timer = setInterval(tick, 1000);
    ui.overlay.classList.toggle('has-video', call.media === 'video');
    show(ui.status.textContent, ['mute', 'cam', 'end']);
  }

  /* ---------------- media + peer connection ---------------- */
  async function getMedia(media) {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw new Error('Camera/microphone need a secure page: use http://localhost or HTTPS.');
    }
    try {
      return await navigator.mediaDevices.getUserMedia({ audio: true, video: media === 'video' });
    } catch (e) {
      const reasons = { NotAllowedError: 'Permission to use the microphone/camera was denied.',
                        NotFoundError: 'No microphone/camera found.', NotReadableError: 'Microphone/camera is in use by another app.' };
      throw new Error(reasons[e.name] || ('Could not access media: ' + e.message));
    }
  }

  function createPeerConnection() {
    const pc = new RTCPeerConnection({ iceServers: OG.config.iceServers });
    call.local.getTracks().forEach(t => pc.addTrack(t, call.local));
    pc.onicecandidate = e => {
      if (e.candidate && call) OG.socket.send('ICE_CANDIDATE', call.peer, { call_id: call.id, candidate: e.candidate.toJSON() });
    };
    pc.ontrack = e => {
      if (!call) return;
      call.remote = e.streams[0];
      ui.remote.srcObject = call.remote;      // <video> plays remote audio as well
    };
    pc.onconnectionstatechange = () => {
      if (!call || call.pc !== pc) return;
      if (pc.connectionState === 'connected') startTimer();
      else if (pc.connectionState === 'disconnected') ui.status.textContent = 'Reconnecting...';
      else if (pc.connectionState === 'failed') {
        toast('Call failed to connect. Across different networks a TURN server is usually required.', 6000);
        endCall('failed', true);
      }
    };
    call.pc = pc;
    return pc;
  }

  async function flushIce() {
    call.remoteSet = true;
    for (const c of call.pendingIce.splice(0)) {
      try { await call.pc.addIceCandidate(c); } catch (e) { console.warn('addIceCandidate', e); }
    }
  }

  /* ---------------- cleanup ---------------- */
  function cleanup() {
    if (!call) return;
    clearInterval(call.timer); clearTimeout(call.ringTimer);
    if (call.local) call.local.getTracks().forEach(t => t.stop());     // releases camera/mic light
    if (call.pc) {
      call.pc.onicecandidate = call.pc.ontrack = call.pc.onconnectionstatechange = null;
      call.pc.close();
    }
    ui.remote.srcObject = null; ui.local.srcObject = null;
    ui.overlay.classList.add('hidden'); ui.overlay.classList.remove('has-video', 'audio-only');
    ui.mute.textContent = 'Mute'; ui.mute.classList.remove('off');
    ui.cam.textContent = 'Camera off'; ui.cam.classList.remove('off');
    call = null;
  }

  function endCall(reason, notify) {
    if (!call) return;
    if (notify && call.id) OG.socket.send('CALL_END', call.peer, { call_id: call.id, reason });
    cleanup();
  }

  /* ---------------- outgoing ---------------- */
  async function start(media) {
    if (call) { toast('You are already in a call'); return; }
    const peer = OGChat.peer;
    if (!peer) return;
    if (!OGChat.userOnline(peer)) { toast(peer + ' is offline'); return; }
    if (!OG.socket.ready) { toast('Not connected to the server'); return; }
    call = { id: null, peer, media, role: 'caller', pc: null, local: null, remote: null, pendingIce: [],
             remoteSet: false, timer: null, ringTimer: null };
    show('Requesting ' + (media === 'video' ? 'camera and microphone' : 'microphone') + '...', ['end']);
    let stream;
    try {
      stream = await getMedia(media);
    } catch (e) { toast(e.message, 6000); cleanup(); return; }
    if (!call) { stream.getTracks().forEach(t => t.stop()); return; }   // cancelled while the permission prompt was open
    call.local = stream;
    ui.local.srcObject = call.local;
    call.reqId = OG.socket.send('CALL_REQUEST', peer, { media });
    show('Calling...', ['end']);
    call.ringTimer = setTimeout(() => { toast(peer + ' did not answer'); endCall('no_answer', true); }, RING_TIMEOUT_MS);
  }

  /* ---------------- incoming ---------------- */
  function onIncoming(m) {
    if (call) return;                                         // server prevents this; ignore defensively
    call = { id: m.payload.call_id, peer: m.sender, media: m.payload.media, role: 'callee', pc: null, local: null,
             remote: null, pendingIce: [], remoteSet: false, timer: null, ringTimer: null };
    show('Incoming ' + (call.media === 'video' ? 'video' : 'voice') + ' call...', ['accept', 'reject']);
  }

  async function accept() {
    if (!call || call.role !== 'callee') return;
    show('Requesting permission...', ['reject']);
    let stream;
    try {
      stream = await getMedia(call.media);
    } catch (e) {
      toast(e.message, 6000);
      OG.socket.send('CALL_REJECT', call.peer, { call_id: call.id, reason: 'media_error' });
      cleanup(); return;
    }
    if (!call) { stream.getTracks().forEach(t => t.stop()); return; }   // caller hung up during the prompt
    call.local = stream;
    ui.local.srcObject = call.local;
    createPeerConnection();
    OG.socket.send('CALL_ACCEPT', call.peer, { call_id: call.id });
    show('Connecting...', ['end']);
  }

  function reject() {
    if (!call) return;
    OG.socket.send('CALL_REJECT', call.peer, { call_id: call.id, reason: 'declined' });
    cleanup();
  }

  /* ---------------- signalling events ---------------- */
  OG.socket.on('MESSAGE_ACK', m => {
    if (call && call.role === 'caller' && m.payload.ref === call.reqId && m.payload.status === 'ringing') call.id = m.payload.call_id;
  });

  OG.socket.on('ERROR', m => {
    if (call && call.role === 'caller' && !call.id && m.payload.ref === call.reqId) {   // CALL_REQUEST refused
      toast(m.payload.message); cleanup();
    }
  });

  OG.socket.on('CALL_REQUEST', onIncoming);

  OG.socket.on('CALL_ACCEPT', async m => {                     // caller: callee is ready -> send the offer
    if (!call || call.role !== 'caller' || m.payload.call_id !== call.id) return;
    clearTimeout(call.ringTimer);
    show('Connecting...', ['end']);
    try {
      const pc = createPeerConnection();
      await pc.setLocalDescription(await pc.createOffer());
      OG.socket.send('OFFER', call.peer, { call_id: call.id, sdp: { type: pc.localDescription.type, sdp: pc.localDescription.sdp } });
    } catch (e) { toast('Could not start call: ' + e.message); endCall('error', true); }
  });

  OG.socket.on('OFFER', async m => {                           // callee: answer the offer
    if (!call || call.role !== 'callee' || m.payload.call_id !== call.id || !call.pc) return;
    try {
      await call.pc.setRemoteDescription(m.payload.sdp);
      await flushIce();
      await call.pc.setLocalDescription(await call.pc.createAnswer());
      OG.socket.send('ANSWER', call.peer, { call_id: call.id, sdp: { type: call.pc.localDescription.type, sdp: call.pc.localDescription.sdp } });
    } catch (e) { toast('Could not answer call: ' + e.message); endCall('error', true); }
  });

  OG.socket.on('ANSWER', async m => {
    if (!call || call.role !== 'caller' || m.payload.call_id !== call.id || !call.pc) return;
    try { await call.pc.setRemoteDescription(m.payload.sdp); await flushIce(); }
    catch (e) { toast('Call negotiation failed: ' + e.message); endCall('error', true); }
  });

  OG.socket.on('ICE_CANDIDATE', async m => {
    if (!call || m.payload.call_id !== call.id || !m.payload.candidate) return;
    if (call.remoteSet) { try { await call.pc.addIceCandidate(m.payload.candidate); } catch (e) { console.warn(e); } }
    else call.pendingIce.push(m.payload.candidate);            // remote description not set yet: hold it
  });

  OG.socket.on('CALL_REJECT', m => {
    if (!call || m.payload.call_id !== call.id) return;
    toast(call.peer + (m.payload.reason === 'media_error' ? " couldn't access their microphone/camera" : ' declined the call'));
    cleanup();
  });

  OG.socket.on('CALL_END', m => {
    if (!call || (call.id && m.payload.call_id !== call.id)) return;
    const why = { disconnected: ' disconnected', no_answer: ' (missed call)', failed: ' - connection failed', unreachable: ' could not be reached' }[m.payload.reason] || ' ended the call';
    toast(call.peer + why);
    cleanup();
  });

  OG.socket.on('close', () => { if (call) { toast('Connection to server lost - call ended'); cleanup(); } });

  /* ---------------- in-call controls ---------------- */
  function toggleMute() {
    if (!call || !call.local) return;
    const tracks = call.local.getAudioTracks();
    const muted = tracks.length && tracks[0].enabled;          // enabled -> about to mute
    tracks.forEach(t => { t.enabled = !muted; });
    ui.mute.textContent = muted ? 'Unmute' : 'Mute';
    ui.mute.classList.toggle('off', muted);
  }

  function toggleCamera() {
    if (!call || !call.local) return;
    const tracks = call.local.getVideoTracks();
    if (!tracks.length) return;
    const turningOff = tracks[0].enabled;
    tracks.forEach(t => { t.enabled = !turningOff; });
    ui.cam.textContent = turningOff ? 'Camera on' : 'Camera off';
    ui.cam.classList.toggle('off', turningOff);
  }

  document.addEventListener('DOMContentLoaded', () => {
    Object.assign(ui, {
      overlay: $('call-overlay'), remote: $('remote-video'), local: $('local-video'), peer: $('call-peer'),
      status: $('call-status'), avatar: $('call-avatar'), mute: $('mute-btn'), cam: $('cam-btn'),
      btns: { accept: $('accept-btn'), reject: $('reject-btn'), mute: $('mute-btn'), cam: $('cam-btn'), end: $('end-btn') },
    });
    $('accept-btn').addEventListener('click', accept);
    $('reject-btn').addEventListener('click', reject);
    $('mute-btn').addEventListener('click', toggleMute);
    $('cam-btn').addEventListener('click', toggleCamera);
    $('end-btn').addEventListener('click', () => {
      if (call && call.role === 'caller' && !call.pc) endCall('cancelled', true);   // cancel while ringing
      else endCall('hangup', true);
    });
  });

  return { start };
})();
window.OGCalls = OGCalls;
