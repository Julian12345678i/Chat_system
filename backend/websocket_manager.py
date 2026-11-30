"""
WebSocket bridge: browser JavaScript cannot open raw TCP sockets, but it CAN
speak WebSocket (RFC 6455). A WebSocket is "TCP + an HTTP upgrade handshake +
a small framing format", so we implement exactly that on top of the same
BaseTCPServer used for the raw TCP chat.

    browser                                   this server
      | GET / HTTP/1.1, Upgrade: websocket ----> |
      | <---- 101 Switching Protocols ---------- |   (Sec-WebSocket-Accept proves we understood)
      | <======== framed JSON messages ========> |

Frame layout (client -> server frames are always masked):
    byte0: FIN(1) RSV(3) opcode(4)     byte1: MASK(1) length(7) [+2 or +8 length bytes]
    [4 mask bytes] payload (XOR-ed with the mask)

Authentication happens in the first message (LOGIN with a session token), not
via cookies, so cross-site WebSocket hijacking is not possible.
"""
import base64
import hashlib
import json
import logging
import socket
import ssl
import struct
import threading

from backend import config, protocol
from backend.chat_manager import ChatManager, Connection
from backend.protocol import ProtocolError, recv_exact
from backend.tcp_server import AUTH_TIMEOUT, BaseTCPServer

log = logging.getLogger("ogchat.ws")

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"   # fixed constant from RFC 6455
OP_CONT, OP_TEXT, OP_BIN, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


def build_frame(opcode, payload=b""):
    """Server -> client frame (unmasked)."""
    n = len(payload)
    head = bytes([0x80 | opcode])
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack("!H", n)
    else:
        head += bytes([127]) + struct.pack("!Q", n)
    return head + payload


def unmask(data, mask):
    """XOR payload with the repeating 4-byte mask (big-int trick = fast in pure Python)."""
    n = len(data)
    if n == 0:
        return b""
    key = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(key, "big")).to_bytes(n, "big")


def accept_key(client_key):
    return base64.b64encode(hashlib.sha1((client_key + GUID).encode()).digest()).decode()


def _must(sock, n):
    data = recv_exact(sock, n)
    if data is None:
        raise ConnectionError("peer closed mid-frame")
    return data


class WSConnection(Connection):
    def __init__(self, sock, addr):
        self.sock, self.peer = sock, f"{addr[0]}:{addr[1]}"
        self._send_lock = threading.Lock()
        self._closed = False

    def _write(self, data):
        if self._closed:
            return False
        try:
            with self._send_lock:
                self.sock.sendall(data)
            return True
        except OSError:
            return False

    def send(self, msg):
        return self._write(build_frame(OP_TEXT, json.dumps(msg, separators=(",", ":")).encode()))

    def close(self):
        if not self._closed:
            self._write(build_frame(OP_CLOSE, struct.pack("!H", 1000)))
            self._closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def recv_message(self, max_bytes):
        """Return (opcode, bytes) for the next complete message, or None when the peer closes."""
        chunks, total, msg_op = [], 0, None
        while True:
            head = recv_exact(self.sock, 2)
            if head is None:
                return None
            fin, rsv, opcode = head[0] & 0x80, head[0] & 0x70, head[0] & 0x0F
            masked, length = head[1] & 0x80, head[1] & 0x7F
            if rsv or not masked:
                raise ProtocolError("WS_PROTOCOL", "bad frame (RSV bits or unmasked client frame)", fatal=True)
            if length == 126:
                (length,) = struct.unpack("!H", _must(self.sock, 2))
            elif length == 127:
                (length,) = struct.unpack("!Q", _must(self.sock, 8))
            if opcode >= 8 and (length > 125 or not fin):
                raise ProtocolError("WS_PROTOCOL", "invalid control frame", fatal=True)
            if length > max_bytes or total + length > max_bytes:
                raise ProtocolError("FRAME_TOO_LARGE", "message too large", fatal=True)
            mask = _must(self.sock, 4)
            payload = unmask(_must(self.sock, length), mask) if length else b""

            if opcode == OP_PING:
                self._write(build_frame(OP_PONG, payload))
                continue
            if opcode == OP_PONG:
                continue
            if opcode == OP_CLOSE:
                self.close()                      # echo the close frame, then hang up
                return None
            if opcode in (OP_TEXT, OP_BIN):
                if msg_op is not None:
                    raise ProtocolError("WS_PROTOCOL", "new message inside a fragmented one", fatal=True)
                msg_op = opcode
            elif opcode == OP_CONT:
                if msg_op is None:
                    raise ProtocolError("WS_PROTOCOL", "unexpected continuation frame", fatal=True)
            else:
                raise ProtocolError("WS_PROTOCOL", f"unknown opcode {opcode}", fatal=True)
            chunks.append(payload)
            total += len(payload)
            if fin:
                return msg_op, b"".join(chunks)


def read_head(sock):
    """Read the HTTP request head (up to the blank line). Returns the bytes read, or None."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(1024)
        if not chunk or len(data) > 8192:
            return None
        data += chunk
    return data


def is_websocket_upgrade(head):
    """True if an HTTP request head asks for a WebSocket upgrade."""
    for line in head.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")[1:]:
        if line.lower().startswith("upgrade:") and line.split(":", 1)[1].strip().lower() == "websocket":
            return True
    return False


def accept_upgrade(sock, data):
    """Validate an already-read upgrade request and answer 101. Returns True on success."""
    lines = data.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    ok = (len(parts) == 3 and parts[0] == "GET"
          and headers.get("upgrade", "").lower() == "websocket"
          and "upgrade" in headers.get("connection", "").lower()
          and headers.get("sec-websocket-version") == "13"
          and headers.get("sec-websocket-key"))
    if not ok:
        sock.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        return False
    sock.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                  f"Sec-WebSocket-Accept: {accept_key(headers['sec-websocket-key'])}\r\n\r\n").encode())
    return True


def _handshake(sock):
    """Read the HTTP upgrade request and answer 101. Returns True on success."""
    data = read_head(sock)
    if data is None:
        return False
    return accept_upgrade(sock, data)


class WebSocketServer(BaseTCPServer):
    name = "websocket"

    def __init__(self, chat: ChatManager, host="127.0.0.1", port=8765, ssl_context=None):
        super().__init__(host, port, ssl_context)
        self.chat = chat

    def handle_client(self, sock, addr):
        sock.settimeout(AUTH_TIMEOUT)
        if self.ssl_context:                       # wss://  -> TLS first, then the HTTP upgrade
            try:
                sock = self.ssl_context.wrap_socket(sock, server_side=True)
            except (ssl.SSLError, OSError) as e:
                log.info("TLS handshake failed from %s: %s", addr, e)
                return
            self.track(sock)
        try:
            if not _handshake(sock):
                return
        except OSError:
            return
        self.serve_websocket(sock, addr)

    def upgrade_and_serve(self, sock, addr, head):
        """Used by the single-port gateway, which has already read the HTTP request head."""
        try:
            if not accept_upgrade(sock, head):
                return
        except OSError:
            return
        self.serve_websocket(sock, addr)

    def serve_websocket(self, sock, addr):
        conn = WSConnection(sock, addr)
        self.track(conn)
        try:
            while True:
                sock.settimeout(None if conn.username else AUTH_TIMEOUT)
                try:
                    result = conn.recv_message(config.MAX_FRAME_BYTES)
                except ProtocolError as e:
                    conn.send(protocol.make_error(e.code, e.message))
                    break
                if result is None:
                    break
                opcode, data = result
                if opcode == OP_BIN:
                    conn.send(protocol.make_error("BINARY_NOT_SUPPORTED", "Send text frames containing JSON"))
                    continue
                self.chat.handle_message(conn, data)
        except (ConnectionError, OSError) as e:
            log.info("WS client %s dropped: %s", conn.peer, e)
        finally:
            self.chat.on_disconnect(conn)
            conn.close()
            self.untrack(conn)
