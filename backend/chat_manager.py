"""
Transport-agnostic chat logic.

A *Connection* is anything that can send(dict) and close(): a raw TCP client
(tcp_server.py) or a browser WebSocket (websocket_manager.py). Both feed raw
messages into ChatManager.handle_message(), so a terminal user and a browser
user share the same online list, messages and calls.

Shared state = the `_online` dict (username -> Connection). Many threads touch
it (one per client), so every access is guarded by `_lock`. Rule: NEVER send on
a socket while holding the lock - a slow client would freeze everyone.
Take a snapshot under the lock, then send outside it.
"""
import logging
import sqlite3
import threading

from backend import config, protocol
from backend.auth import AuthError, AuthService
from backend.database import Database
from backend.models import ChatMessage
from backend.protocol import ProtocolError, make_error, make_message
from backend.signaling import SignalingService

log = logging.getLogger("ogchat.chat")


class Connection:
    """Interface implemented by each transport."""
    username = None   # set after a successful LOGIN
    token = None
    peer = "?"

    def send(self, msg):          # -> bool (False if the peer is gone)
        raise NotImplementedError

    def close(self):
        raise NotImplementedError


class ChatManager:
    def __init__(self, db: Database, auth: AuthService):
        self.db, self.auth = db, auth
        self._lock = threading.RLock()
        self._online = {}                       # username -> Connection
        self.signaling = SignalingService(self)
        self._handlers = {
            "REGISTER": self._on_register, "LOGIN": self._on_login, "LOGOUT": self._on_logout,
            "CHAT": self._on_chat, "PRIVATE_MESSAGE": self._on_private, "BROADCAST": self._on_broadcast,
            "ONLINE_USERS": self._on_online_users, "MESSAGE_ACK": self._on_client_ack, "TYPING": self._on_typing,
        }
        for t in ("CALL_REQUEST", "CALL_ACCEPT", "CALL_REJECT", "CALL_END", "OFFER", "ANSWER", "ICE_CANDIDATE"):
            self._handlers[t] = self.signaling.handle

    # ------------------------------------------------------------ registry
    def online_users(self):
        with self._lock:
            return sorted(self._online)

    def is_online(self, username):
        with self._lock:
            return username in self._online

    def send_to(self, username, msg):
        with self._lock:
            conn = self._online.get(username)
        return bool(conn and conn.send(msg))

    def broadcast(self, msg, exclude=None):
        with self._lock:
            targets = [(u, c) for u, c in self._online.items() if u != exclude]
        return sum(1 for _, c in targets if c.send(msg))

    def resolve_user(self, name):
        """Case-insensitive lookup -> canonical username, or None."""
        if not isinstance(name, str):
            return None
        row = self.db.get_user(name)
        return row["username"] if row else None

    def _announce_presence(self):
        self.broadcast(make_message("ONLINE_USERS", sender="server", payload={"users": self.online_users()}))

    def on_disconnect(self, conn):
        """Called by a transport when its connection ends (always, exactly once)."""
        username = conn.username
        if not username:
            return
        with self._lock:
            if self._online.get(username) is not conn:
                return                       # connection was already replaced by a newer login
            del self._online[username]
        log.info("%s disconnected (%s)", username, conn.peer)
        self.signaling.on_user_gone(username)
        self._announce_presence()

    # ------------------------------------------------------------ entry point
    def handle_message(self, conn, raw):
        ref = None
        try:
            msg = protocol.validate_incoming(raw)
            ref = msg["id"]
            if conn.username is None and msg["type"] not in ("REGISTER", "LOGIN"):
                raise ProtocolError("NOT_AUTHENTICATED", "Log in first")
            self._handlers[msg["type"]](conn, msg)
        except ProtocolError as e:           # includes AuthError
            conn.send(make_error(e.code, e.message, ref=e.ref or ref))
        except Exception:                    # a bug must never kill the connection thread silently
            log.exception("unhandled error handling message from %s", conn.peer)
            conn.send(make_error("INTERNAL_ERROR", "Internal server error", ref=ref))

    # ------------------------------------------------------------ auth
    def _on_register(self, conn, msg):
        if conn.username:
            raise ProtocolError("ALREADY_LOGGED_IN", "Already logged in")
        p = msg["payload"]
        name = self.auth.register(p.get("username"), p.get("password"))
        conn.send(make_message("REGISTER", sender="server", payload={"status": "ok", "username": name},
                               msg_id=msg["id"]))

    def _on_login(self, conn, msg):
        if conn.username:
            raise ProtocolError("ALREADY_LOGGED_IN", "Already logged in")
        p = msg["payload"]
        if p.get("token") is not None:                         # browsers: token from REST login
            name = self.auth.verify_token(p["token"])
            if not name:
                raise AuthError("INVALID_TOKEN", "Session expired - please log in again")
            token = p["token"]
        else:                                                  # TCP clients: username + password
            name, token = self.auth.login(p.get("username"), p.get("password"))
        with self._lock:
            old = self._online.get(name)
            conn.username, conn.token = name, token
            self._online[name] = conn
        if old is not None and old is not conn:
            # One live connection per user keeps call routing unambiguous.
            old.send(make_error("SESSION_REPLACED", "You logged in from another window or device"))
            self.signaling.on_user_gone(name)
            old.close()
        log.info("%s logged in (%s)", name, conn.peer)
        conn.send(make_message("LOGIN", sender="server", recipient=name, msg_id=msg["id"],
                               payload={"status": "ok", "username": name, "token": token,
                                        "users": self.online_users()}))
        self._announce_presence()

    def _on_logout(self, conn, msg):
        self.auth.logout(conn.token)
        conn.send(make_message("LOGOUT", sender="server", payload={"status": "ok"}, msg_id=msg["id"]))
        conn.close()                          # transport loop ends -> on_disconnect()

    # ------------------------------------------------------------ messaging
    def _text(self, msg):
        text = msg["payload"].get("text")
        if not isinstance(text, str) or not text.strip():
            raise ProtocolError("INVALID_TEXT", "Message text is empty", ref=msg["id"])
        if len(text) > config.MAX_TEXT_LEN:
            raise ProtocolError("TEXT_TOO_LONG", f"Message exceeds {config.MAX_TEXT_LEN} characters", ref=msg["id"])
        return text.strip()

    def _ack(self, conn, ref, status, **extra):
        conn.send(make_message("MESSAGE_ACK", sender="server", recipient=conn.username,
                               payload={"ref": ref, "status": status, **extra}))

    def _on_chat(self, conn, msg):
        """CHAT = convenience type: with a recipient it is private, without one it is a broadcast."""
        (self._on_private if msg["recipient"] else self._on_broadcast)(conn, msg)

    def _on_private(self, conn, msg):
        text = self._text(msg)
        recipient = self.resolve_user(msg["recipient"])
        if not recipient:
            raise ProtocolError("USER_NOT_FOUND", "No such user", ref=msg["id"])
        if recipient == conn.username:
            raise ProtocolError("INVALID_RECIPIENT", "You cannot message yourself", ref=msg["id"])
        stored = ChatMessage(msg["id"], conn.username, recipient, text, protocol.now_iso())
        try:
            self.db.add_message(stored)       # persist FIRST so nothing is lost if delivery fails
        except sqlite3.IntegrityError:
            raise ProtocolError("DUPLICATE_ID", "Message id already used", ref=msg["id"])
        delivered = self.send_to(recipient, make_message(
            "PRIVATE_MESSAGE", sender=conn.username, recipient=recipient, payload={"text": text},
            msg_id=stored.id, timestamp=stored.timestamp))
        self._ack(conn, stored.id, "delivered" if delivered else "stored", timestamp=stored.timestamp)

    def _on_broadcast(self, conn, msg):
        text = self._text(msg)
        count = self.broadcast(make_message("BROADCAST", sender=conn.username, payload={"text": text},
                                            msg_id=msg["id"]), exclude=conn.username)
        self._ack(conn, msg["id"], "delivered", recipients=count)

    def _on_online_users(self, conn, msg):
        conn.send(make_message("ONLINE_USERS", sender="server", recipient=conn.username,
                               payload={"users": self.online_users()}, msg_id=msg["id"]))

    def _on_typing(self, conn, msg):
        """Typing indicator: relayed live to the recipient only. Never stored, never acknowledged."""
        typing = msg["payload"].get("typing", True)
        if not isinstance(typing, bool):
            raise ProtocolError("INVALID_PAYLOAD", "typing must be true or false", ref=msg["id"])
        target = self.resolve_user(msg["recipient"])
        if not target:
            raise ProtocolError("USER_NOT_FOUND", "No such user", ref=msg["id"])
        if target == conn.username:
            return
        self.send_to(target, make_message("TYPING", sender=conn.username, recipient=target,
                                          payload={"typing": typing}))

    def _on_client_ack(self, conn, msg):
        """Recipient confirms receipt; relay to the original sender (sender field is server-stamped)."""
        target = self.resolve_user(msg["recipient"])
        ref = msg["payload"].get("ref")
        if not target or not isinstance(ref, str):
            raise ProtocolError("INVALID_ACK", "ACK needs a recipient and payload.ref", ref=msg["id"])
        self.send_to(target, make_message("MESSAGE_ACK", sender=conn.username, recipient=target,
                                          payload={"ref": ref, "status": "received"}))
