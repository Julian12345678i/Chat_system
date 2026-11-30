"""
OG CHAT wire protocol.

TCP is a *byte stream*: one send() can arrive as several recv()s, and several
send()s can arrive glued into one recv(). So every message is framed:

    +----------------------+-----------------------------+
    | 4 bytes, big-endian  |  UTF-8 JSON, `length` bytes |
    |  length of the JSON  |                             |
    +----------------------+-----------------------------+

The receiver reads exactly 4 bytes, then exactly `length` bytes (recv_exact).
WebSockets already deliver whole messages, so they carry the same JSON without
the length prefix.

Envelope:
    {"id": "...", "type": "PRIVATE_MESSAGE", "sender": "alice",
     "recipient": "bob", "timestamp": "2026-...Z", "payload": {...}}
`sender` is ALWAYS stamped by the server from the authenticated connection;
whatever a client puts there is ignored (prevents impersonation).
"""
import json
import re
import struct
import uuid
from datetime import datetime, timezone

from backend import config

HEADER = struct.Struct("!I")  # 4-byte unsigned big-endian ("network order")

CLIENT_TYPES = {
    "REGISTER", "LOGIN", "LOGOUT",
    "CHAT", "PRIVATE_MESSAGE", "BROADCAST", "ONLINE_USERS", "MESSAGE_ACK", "TYPING",
    "CALL_REQUEST", "CALL_ACCEPT", "CALL_REJECT", "CALL_END",
    "OFFER", "ANSWER", "ICE_CANDIDATE",
}
SERVER_ONLY_TYPES = {"ERROR"}
ALL_TYPES = CLIENT_TYPES | SERVER_ONLY_TYPES

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class ProtocolError(Exception):
    """A problem the client should hear about. `fatal` = close the connection."""

    def __init__(self, code, message, ref=None, fatal=False):
        super().__init__(message)
        self.code, self.message, self.ref, self.fatal = code, message, ref, fatal


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_id():
    return uuid.uuid4().hex


def make_message(msg_type, sender=None, recipient=None, payload=None, msg_id=None, timestamp=None):
    return {
        "id": msg_id or new_id(),
        "type": msg_type,
        "sender": sender,
        "recipient": recipient,
        "timestamp": timestamp or now_iso(),
        "payload": payload or {},
    }


def make_error(code, message, ref=None):
    return make_message("ERROR", sender="server", payload={"code": code, "message": message, "ref": ref})


# ---------------------------------------------------------------- TCP framing
def encode_frame(msg):
    body = json.dumps(msg, separators=(",", ":")).encode("utf-8")
    if len(body) > config.MAX_FRAME_BYTES:
        raise ProtocolError("FRAME_TOO_LARGE", "message too large to send")
    return HEADER.pack(len(body)) + body


def recv_exact(sock, n):
    """Read exactly n bytes, looping over partial recv()s.

    Returns None if the peer closed cleanly before sending anything;
    raises ConnectionError if it closed in the middle of the data.
    """
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:                       # b"" means the peer closed the connection
            if not buf:
                return None
            raise ConnectionError("peer closed the connection mid-frame")
        buf.extend(chunk)
    return bytes(buf)


def read_frame(sock, max_bytes=None):
    """Read one length-prefixed frame. Returns raw JSON bytes, or None on clean EOF."""
    max_bytes = max_bytes or config.MAX_FRAME_BYTES
    header = recv_exact(sock, HEADER.size)
    if header is None:
        return None
    (length,) = HEADER.unpack(header)
    if length == 0 or length > max_bytes:
        # We cannot find the next frame boundary any more, so this is fatal.
        raise ProtocolError("BAD_FRAME", f"invalid frame length {length}", fatal=True)
    body = recv_exact(sock, length)
    if body is None:
        raise ConnectionError("peer closed before sending frame body")
    return body


# ----------------------------------------------------------------- validation
def validate_incoming(raw):
    """Parse + validate a client message. Returns a normalised dict (no 'sender')."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            raise ProtocolError("BAD_ENCODING", "message is not valid UTF-8")
    try:
        obj = json.loads(raw)
    except ValueError:
        raise ProtocolError("BAD_JSON", "message is not valid JSON")
    if not isinstance(obj, dict):
        raise ProtocolError("INVALID_MESSAGE", "message must be a JSON object")

    mid = obj.get("id")
    if mid is None:
        mid = new_id()
    elif not isinstance(mid, str) or not _ID_RE.match(mid):
        raise ProtocolError("INVALID_ID", "id must be 1-64 chars of [A-Za-z0-9_-]")

    mtype = obj.get("type")
    if not isinstance(mtype, str) or mtype not in CLIENT_TYPES:
        raise ProtocolError("UNSUPPORTED_TYPE", f"unsupported message type: {str(mtype)[:30]}", ref=mid)

    recipient = obj.get("recipient")
    if recipient is not None and (not isinstance(recipient, str) or len(recipient) > 32):
        raise ProtocolError("INVALID_RECIPIENT", "recipient must be a username string", ref=mid)

    payload = obj.get("payload", {})
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise ProtocolError("INVALID_PAYLOAD", "payload must be a JSON object", ref=mid)

    return {"id": mid, "type": mtype, "recipient": recipient, "payload": payload}
