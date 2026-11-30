"""
Call signalling for WebRTC.

WebRTC moves audio/video peer-to-peer over UDP (SRTP), but the two browsers
first have to exchange "how do I reach you" information. That exchange is
*signalling*, and WebRTC leaves it to the application. Here it travels over the
same authenticated WebSocket/TCP connection as chat messages:

    caller                  server                  callee
      | CALL_REQUEST -------> |  -------------------> |   (rings)
      | <------- MESSAGE_ACK  |                       |
      |                       | <------- CALL_ACCEPT  |
      | <-------------------- |                       |
      | OFFER (SDP) --------> |  -------------------> |
      | <-------------------- |  <------- ANSWER(SDP) |
      | <== ICE_CANDIDATE ==> |  <== ICE_CANDIDATE ==>|   (both directions)
      |                 media flows directly (or via TURN)            |
      | CALL_END -----------> |  -------------------> |

The server never touches media. It does enforce who may signal whom:
every call has exactly two participants, the peer is looked up from the call
(NOT taken from the client's `recipient`), and OFFER/ANSWER/ICE are only
accepted for an accepted call - so nobody can inject signalling into a call
they are not part of.
"""
import logging
import threading

from backend.protocol import ProtocolError, make_message, new_id

log = logging.getLogger("ogchat.signaling")
MEDIA_TYPES = ("audio", "video")


class Call:
    def __init__(self, call_id, caller, callee, media):
        self.id, self.caller, self.callee, self.media = call_id, caller, callee, media
        self.state = "ringing"        # ringing -> active

    def other(self, user):
        return self.callee if user == self.caller else self.caller


class SignalingService:
    def __init__(self, chat):
        self.chat = chat
        self._lock = threading.Lock()
        self._calls = {}              # call_id -> Call
        self._by_user = {}            # username -> call_id (one call per user at a time)

    def handle(self, conn, msg):
        {
            "CALL_REQUEST": self._request, "CALL_ACCEPT": self._accept, "CALL_REJECT": self._reject,
            "CALL_END": self._end, "OFFER": self._sdp, "ANSWER": self._sdp, "ICE_CANDIDATE": self._ice,
        }[msg["type"]](conn, msg)

    # ----------------------------------------------------------- helpers
    def _fwd(self, user, mtype, sender, payload):
        return self.chat.send_to(user, make_message(mtype, sender=sender, recipient=user, payload=payload))

    def _get_call(self, conn, msg):
        """Return the Call this message belongs to; the sender must be a participant."""
        call_id = msg["payload"].get("call_id")
        with self._lock:
            call = self._calls.get(call_id) if isinstance(call_id, str) else None
        if call is None or conn.username not in (call.caller, call.callee):
            raise ProtocolError("INVALID_CALL", "No such call", ref=msg["id"])
        return call

    def _remove(self, call):
        with self._lock:
            self._calls.pop(call.id, None)
            for u in (call.caller, call.callee):
                if self._by_user.get(u) == call.id:
                    del self._by_user[u]

    # ----------------------------------------------------------- handlers
    def _request(self, conn, msg):
        callee = self.chat.resolve_user(msg["recipient"])
        media = msg["payload"].get("media", "audio")
        if not callee:
            raise ProtocolError("USER_NOT_FOUND", "No such user", ref=msg["id"])
        if callee == conn.username:
            raise ProtocolError("INVALID_RECIPIENT", "You cannot call yourself", ref=msg["id"])
        if media not in MEDIA_TYPES:
            raise ProtocolError("INVALID_MEDIA", "media must be 'audio' or 'video'", ref=msg["id"])
        if not self.chat.is_online(callee):
            raise ProtocolError("USER_OFFLINE", f"{callee} is offline", ref=msg["id"])
        with self._lock:
            if conn.username in self._by_user:
                raise ProtocolError("ALREADY_IN_CALL", "You are already in a call", ref=msg["id"])
            if callee in self._by_user:
                raise ProtocolError("USER_BUSY", f"{callee} is busy on another call", ref=msg["id"])
            call = Call(new_id(), conn.username, callee, media)
            self._calls[call.id] = call
            self._by_user[call.caller] = self._by_user[call.callee] = call.id
        # Tell the caller the call id first, then ring the callee.
        conn.send(make_message("MESSAGE_ACK", sender="server", recipient=conn.username,
                               payload={"ref": msg["id"], "status": "ringing", "call_id": call.id}))
        if not self._fwd(callee, "CALL_REQUEST", conn.username, {"call_id": call.id, "media": media}):
            self._remove(call)
            self._fwd(conn.username, "CALL_END", "server", {"call_id": call.id, "reason": "unreachable"})

    def _accept(self, conn, msg):
        call = self._get_call(conn, msg)
        if conn.username != call.callee or call.state != "ringing":
            raise ProtocolError("INVALID_CALL", "Only the callee can accept a ringing call", ref=msg["id"])
        call.state = "active"
        self._fwd(call.caller, "CALL_ACCEPT", conn.username, {"call_id": call.id, "media": call.media})

    def _reject(self, conn, msg):
        call = self._get_call(conn, msg)
        if conn.username != call.callee or call.state != "ringing":
            raise ProtocolError("INVALID_CALL", "Only the callee can reject a ringing call", ref=msg["id"])
        self._remove(call)
        reason = msg["payload"].get("reason")
        self._fwd(call.caller, "CALL_REJECT", conn.username,
                  {"call_id": call.id, "reason": reason if isinstance(reason, str) else "declined"})

    def _end(self, conn, msg):
        call = self._get_call(conn, msg)
        self._remove(call)
        reason = msg["payload"].get("reason")
        self._fwd(call.other(conn.username), "CALL_END", conn.username,
                  {"call_id": call.id, "reason": reason[:40] if isinstance(reason, str) else "hangup"})

    def _sdp(self, conn, msg):
        call = self._get_call(conn, msg)
        expected_sender = call.caller if msg["type"] == "OFFER" else call.callee
        if call.state != "active" or conn.username != expected_sender:
            raise ProtocolError("INVALID_CALL", f"{msg['type']} not allowed now", ref=msg["id"])
        sdp = msg["payload"].get("sdp")
        if not isinstance(sdp, dict) or not isinstance(sdp.get("sdp"), str) or not isinstance(sdp.get("type"), str):
            raise ProtocolError("INVALID_SDP", "sdp must be {type, sdp}", ref=msg["id"])
        self._fwd(call.other(conn.username), msg["type"], conn.username,
                  {"call_id": call.id, "sdp": {"type": sdp["type"], "sdp": sdp["sdp"]}})

    def _ice(self, conn, msg):
        call = self._get_call(conn, msg)
        if call.state != "active":
            raise ProtocolError("INVALID_CALL", "Call is not active", ref=msg["id"])
        cand = msg["payload"].get("candidate")
        if cand is not None and not isinstance(cand, dict):
            raise ProtocolError("INVALID_CANDIDATE", "candidate must be an object", ref=msg["id"])
        self._fwd(call.other(conn.username), "ICE_CANDIDATE", conn.username,
                  {"call_id": call.id, "candidate": cand})

    def on_user_gone(self, username):
        """User disconnected (or was replaced): end their call and tell the other side."""
        with self._lock:
            call = self._calls.get(self._by_user.get(username))
        if call:
            self._remove(call)
            self._fwd(call.other(username), "CALL_END", "server", {"call_id": call.id, "reason": "disconnected"})
