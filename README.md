# OG CHAT - Connect. Chat. Call.

A WhatsApp-style web app: accounts, real-time private chat, online presence, voice and video calls.
Built to teach **TCP, UDP, sockets, threads and WebRTC** by using all of them in one working system.

## Quick start

```bash
cd OG-CHAT
python3 -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                     # optional
python -m backend.main
```
Open **http://localhost:5000** in two different browsers (or one normal + one private window),
create two accounts, and chat. Expected log:
```
ogchat.websocket: websocket server listening on 127.0.0.1:8765
ogchat.tcp: tcp-chat server listening on 127.0.0.1:9000
OG CHAT ready: http://127.0.0.1:5000
```
> Use `localhost`, not a LAN IP, for calls: browsers only allow camera/mic on `localhost` or HTTPS (see "Calls across devices").
> Two tabs of the *same* browser share one login and replace each other by design - use two browsers/profiles.

Terminal client (talks to the same server, same users, over raw TCP):
```bash
python -m backend.tcp_client --user terry --register        # prompts for a password
# inside: hello all | /pm alice hi | /who | /quit
```
UDP audio lab: `python -m backend.udp_audio selftest` (no hardware) or `... duplex --listen-port 5004 --peer-port 5005` (see the file header).

## Deploy online (Railway)
The repo is Railway-ready. In the service **Settings**:
* **Root Directory**: leave empty (repo root)
* **Custom Start Command**: `python -m backend.main`  (the `Procfile` says the same)

Railway sets `$PORT`; when it is present the app switches to **single-port mode**:
`backend/gateway.py` listens on that one public port and sends WebSocket upgrades to the
chat/signalling server and every other request to Flask. The browser then connects to
`wss://<your-domain>/ws`. Raw TCP (port 9000) is disabled there because Railway only exposes web traffic.
Locally nothing changes (Flask :5000, WebSocket :8765, TCP :9000).

Recommended variables:
* **Keep accounts across redeploys:** add a Railway *Volume* mounted at `/data` and set `OG_DB_PATH=/data/ogchat.db`
  (without it the SQLite file is wiped on every deploy).
* **Calls on mobile data / strict networks:** set `OG_TURN_URLS`, `OG_TURN_USERNAME`, `OG_TURN_CREDENTIAL`
  from a TURN provider. Railway cannot relay UDP itself; WebRTC media goes peer-to-peer or through TURN.

## Architecture

```
 Browser ──HTTP──────────────► Flask :5000   REST: register/login/history/users/config + serves frontend/
 Browser ──WebSocket─────────► WS server :8765 ─┐
 Terminal ─raw TCP (framed)──► TCP server :9000 ─┴─► ChatManager ─► SQLite (users, sessions, messages)
                                                      └─► SignalingService (calls)
 Browser A ◄══ WebRTC audio/video over UDP (SRTP), peer-to-peer or via TURN ══► Browser B
```
| File | Role |
|---|---|
| `protocol.py` | JSON envelope, **length-prefix framing**, `recv_exact`, validation |
| `tcp_server.py` | `BaseTCPServer` (`socket/bind/listen/accept`, one thread per client) + `ChatTCPServer` |
| `websocket_manager.py` | RFC 6455 handshake/framing on top of `BaseTCPServer` (browsers can't open raw TCP) |
| `chat_manager.py` | Shared state (`_online` + lock), login, private/broadcast messages, presence |
| `signaling.py` | Call state machine + relay of OFFER/ANSWER/ICE with authorization |
| `auth.py`, `database.py`, `models.py` | scrypt password hashing, session tokens, parameterised SQLite |
| `udp_audio.py` | UDP voice lab: seq numbers, jitter buffer, loss concealment |
| `main.py` | Flask app + starts all servers |
| `tcp_client.py` | Terminal client / test client |

Both transports implement a tiny `Connection` interface (`send`, `close`), so a terminal user and a browser user are interchangeable inside `ChatManager`.

## How TCP, sockets and threading are used
* **TCP is a byte stream**, not a message stream. `protocol.py` frames each message as `4-byte big-endian length + UTF-8 JSON`; `recv_exact()` loops until all bytes arrive. Tests deliver frames one byte at a time and two frames in one `send` to prove it.
* **Server lifecycle:** `socket()` → `setsockopt(SO_REUSEADDR)` → `bind(ip, port)` → `listen()` → `accept()` loop. Each accepted socket gets its own thread, so one slow client never blocks others. Clients use `connect()`, `sendall()`, `recv()`; closing sends FIN and the server's `recv()` returns `b""` → clean disconnect.
* **Shared state + locks:** all threads touch `ChatManager._online`, guarded by a lock. Rule: *never send while holding the lock* (copy targets, release, then send) so a stalled client cannot freeze everyone. Each connection also has a send-lock so concurrent senders can't interleave bytes of two frames.
* **Robustness:** unauthenticated sockets time out after 30 s, oversized frames close the connection, bad JSON returns `ERROR` but keeps the connection, abrupt resets are caught and cleaned up.

## Protocol (JSON)
`{"id","type","sender","recipient","timestamp","payload"}` - `sender` is **always set by the server** from the authenticated connection; a client-supplied value is ignored.

| Type | Meaning |
|---|---|
| `REGISTER`, `LOGIN`, `LOGOUT` | account/session. LOGIN takes `{username,password}` (TCP) or `{token}` (browser) |
| `PRIVATE_MESSAGE` | 1:1, stored in SQLite, `MESSAGE_ACK` → `delivered` (recipient online) or `stored` |
| `BROADCAST` | to everyone online, not stored |
| `CHAT` | convenience: with a recipient = private, without = broadcast |
| `ONLINE_USERS` | request list; also pushed on every join/leave |
| `TYPING` | `{typing: true/false}` to a recipient: live "user is typing" hint (shown as `.......`). Relayed only, never stored or acked; the client throttles to 1 per 2 s |
| `MESSAGE_ACK` | server→sender status (`delivered`/`stored`/`ringing`); client→server receipt relay |
| `ERROR` | `{code,message,ref}` where `ref` = id of the offending message |
| `CALL_REQUEST/ACCEPT/REJECT/END`, `OFFER`, `ANSWER`, `ICE_CANDIDATE` | call signalling |

## How TCP and UDP work together here
* **TCP (and WebSocket, which is TCP)** carries everything that must be exact and ordered: login, chat text, call setup. A lost chat message is unacceptable, so reliability wins.
* **UDP** carries live media. For a voice frame, an old packet is worthless: waiting to retransmit it (TCP's behaviour) makes audio freeze then rush. UDP just delivers what it can, fast.
* **UDP gives no guarantees**, so media code must cope: **loss** (detected via sequence numbers; concealed by repeating the last frame quieter, then silence), **reordering** (jitter buffer sorts), **jitter** (uneven arrival; the buffer holds ~60 ms then plays a steady 20 ms rhythm), **latency** (small frames: 20 ms = 640 bytes, one datagram each).
* `udp_audio.py selftest` shows this live: it sends a tone through real loopback UDP with simulated loss/reorder/jitter. Example actual output: `sent 100, dropped_by_network 12, received 88, lost 12, reordered 4, late 0`.

## How WebRTC handles voice and video
1. **Signalling (TCP/WebSocket, our code):** caller → `CALL_REQUEST`; callee asks permission for mic/camera, then `CALL_ACCEPT`; caller creates an SDP `OFFER` (codecs, capabilities), callee replies `ANSWER`; both send `ICE_CANDIDATE`s (possible network addresses). The server only relays, and checks that you are a participant of the call, so nobody can inject signalling into someone else's call.
2. **ICE:** the browsers try the candidates (local → STUN-discovered public address → TURN relay) and pick a working path.
3. **Media (UDP, browser's job):** codecs (Opus audio, VP8/H.264 video), encryption (DTLS-SRTP), congestion control and jitter handling are built into WebRTC. We deliberately do **not** reimplement these.
4. **STUN vs TURN:** STUN only tells a browser its public address - works for many home networks. Behind symmetric NAT or strict firewalls (common on mobile data and corporate Wi-Fi) no direct path exists and a **TURN relay is required**. Set `OG_TURN_*` in `.env` (e.g. a self-hosted `coturn`). Without TURN, calls across different networks may fail with "Call failed to connect".

### Calls across devices
Browsers expose camera/mic only in a **secure context**: `https://` or `http://localhost`. To call from a phone/another PC, serve over HTTPS:
```bash
openssl req -x509 -newkey rsa:2048 -nodes -keyout key.pem -out cert.pem -days 365 -subj "/CN=localhost"
# .env: OG_HOST=0.0.0.0  OG_SSL_CERT=cert.pem  OG_SSL_KEY=key.pem
```
Then open `https://<your-LAN-IP>:5000`, accept the self-signed warning, **and also visit `https://<IP>:8765` once and accept it** (the WebSocket uses the same certificate on its own port).

## Testing
```bash
python -m unittest discover -s tests -t . -v       # or: pytest
```
| Area | File | Status |
|---|---|---|
| TCP framing: round-trip, byte-by-byte, glued frames, oversize, EOF, validation | `test_tcp.py` | **Automated, executed** |
| Multi-client TCP: login, broadcast, 15 simultaneous clients, abrupt/graceful disconnect, session replace | `test_tcp.py` | **Automated, executed** |
| Auth: hashing, duplicates, validation, SQL-injection input, logout, expiry, rate limit | `test_auth.py` | **Automated, executed** |
| Typing indicator: relayed to recipient only, not stored/echoed/acked, validation, forged sender, works over WS | `test_chat.py` | **Automated, executed** |
| Private messages, persistence, offline storage, no leakage to third users, forged sender, limits | `test_chat.py` | **Automated, executed** |
| WebSocket: handshake, masking rule, ping, fragmentation, unicode, 16-bit lengths, WS↔TCP chat | `test_chat.py` | **Automated, executed** |
| Call **signalling**: full flow, reject, busy/offline, role/state rules, third-party injection blocked, disconnect cleanup | `test_chat.py` | **Automated, executed** |
| REST API: auth required, history privacy, static files, path traversal | `test_chat.py` | **Automated, executed** |
| UDP jitter buffer + real-UDP loopback with simulated loss/reorder | `test_udp.py` | **Automated, executed** |
| Real server process smoke test (REST + WS + TCP + restart persistence) | manual script | Executed once during development |
| Actual **audio/video flowing** between browsers, call UI, mute/camera toggles, device permission prompts | - | **NOT executed** - needs real browsers + mic/camera (see below) |
| UDP mic/speaker demo (`duplex`) | - | **NOT executed** - needs audio hardware + PortAudio |
| Calls across different networks / TURN relay | - | **NOT executed** - needs separate networks and a TURN server |
| Frontend JS | - | Syntax-checked with `node --check` only; never run in a browser by me |

### Manual browser test (2 users)
1. `python -m backend.main`. Open `http://localhost:5000` in **Chrome** and **Firefox** (or a Chrome profile + incognito).
2. Create `alice` / `bob` (password ≥ 8 chars). Each sees the other with a green dot.
3. Alice opens Bob → send text. Bob sees it instantly; Alice's ticks go ✓ → ✓✓. While Alice types, Bob sees a pulsing `.......` bubble (and in his sidebar); it disappears when she sends or stops for ~3 s. Reload both: history persists.
4. Alice clicks 📞. Allow microphone. Bob sees **Incoming call** → Accept (allow mic). Both show a running timer; speak and confirm audio (use headphones to avoid echo). Test Mute (the other side hears silence), then End.
5. Repeat with 🎥: both previews show; test Camera off/on and End. Camera light must turn off afterwards.
6. Test Decline; calling while Bob is busy; closing Bob's tab mid-call (Alice's call should end with a notice).

## Troubleshooting
| Symptom | Cause / fix |
|---|---|
| `Address already in use` | Another process uses the port; change `OG_*_PORT` or stop it |
| Status stuck on "reconnecting..." | WS port blocked/not reachable; check `OG_WS_PORT`, firewall, and (HTTPS) accept the cert at `https://host:8765` |
| "Camera/microphone need a secure page" | Use `http://localhost:5000` or HTTPS |
| "OG CHAT is open in another window" | One live session per user (keeps call routing unambiguous) |
| Call rings but "failed to connect" | Different networks/NAT → configure TURN |
| No sound | Browser autoplay/permissions; check the OS input device; test with headphones |
| `PortAudio library not found` | `sudo apt install libportaudio2` (Linux) - only for the UDP demo |
| `Too many failed logins` | Rate limit: wait 60 s |

## Security notes
scrypt-hashed passwords; random session tokens stored only as SHA-256; every SQL query parameterised; usernames/passwords/text/frames validated and size-limited; server stamps `sender`; history endpoints are bound to the authenticated user; call signalling restricted to call participants; messages rendered as text (no HTML injection); no secrets in code (all via env).

## Known limitations / future work
* The WebSocket and Flask dev server are fine for learning; for production put a reverse proxy (TLS) in front and run Flask under a real WSGI server (gunicorn/waitress). The raw TCP port is **unencrypted** (use only on trusted networks or add TLS).
* Own RFC 6455 implementation: text frames only, no compression extensions, IPv4 only.
* Calls are 1:1 only; one live session per user; no ringtone, no call history, no screen sharing.
* No read receipts UI, typing indicators, media/file messages, groups, message editing/deleting, or pagination beyond the latest 200 messages.
* Login rate limiting is per username, in memory (resets on restart). Session tokens live in `localStorage`.
* Sequence numbers in `udp_audio.py` are u32 and not wrap-handled (~2.7 years of audio); payload is little-endian PCM with no encryption/codec (educational only; real calls use WebRTC).
* The jitter buffer depth is fixed (3 frames), not adaptive.
