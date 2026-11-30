"""Shared test utilities: an isolated server stack and an independent WebSocket test client."""
import base64
import json
import os
import socket
import struct
import tempfile
import threading
import time

from backend.auth import AuthService
from backend.chat_manager import ChatManager
from backend.database import Database
from backend.tcp_client import TCPChatClient
from backend.tcp_server import ChatTCPServer
from backend.websocket_manager import GUID, WebSocketServer
import hashlib

PASSWORD = "correct-horse-1"


class Stack:
    """Fresh temp DB + ChatManager + TCP server + WebSocket server on random free ports."""

    def __init__(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.db = Database(self.db_path)
        self.auth = AuthService(self.db, 1)
        self.chat = ChatManager(self.db, self.auth)
        self.tcp = ChatTCPServer(self.chat, "127.0.0.1", 0).start()
        self.ws = WebSocketServer(self.chat, "127.0.0.1", 0).start()
        self._clients = []

    def tcp_user(self, name, register=True):
        c = TCPChatClient("127.0.0.1", self.tcp.port).connect()
        self._clients.append(c)
        if register:
            r = c.register(name, PASSWORD)
            assert r and r["type"] == "REGISTER", r
        r = c.login(name, PASSWORD)
        assert r and r["type"] == "LOGIN", r
        return c

    def ws_user(self, name, register=True):
        if register:
            self.auth.register(name, PASSWORD)
        _, token = self.auth.login(name, PASSWORD)
        c = WSClient("127.0.0.1", self.ws.port)
        self._clients.append(c)
        c.send("LOGIN", payload={"token": token})
        r = c.wait_for("LOGIN")
        assert r and r["payload"]["status"] == "ok", r
        return c

    def close(self):
        for c in self._clients:
            c.close()
        self.tcp.stop()
        self.ws.stop()
        try:
            os.remove(self.db_path)
        except OSError:
            pass


class WSClient:
    """Minimal RFC 6455 client written independently of the server code (masked frames, handshake check)."""

    def __init__(self, host, port):
        self.sock = socket.create_connection((host, port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET / HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                           "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            resp += self.sock.recv(1024)
        head = resp.decode()
        assert " 101 " in head.split("\r\n")[0], head
        expected = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        assert expected in head, "bad Sec-WebSocket-Accept"
        self._buf, self._cond, self.closed = [], threading.Condition(), False
        self.sock.settimeout(None)
        threading.Thread(target=self._reader, daemon=True).start()

    def _read(self, n):
        out = b""
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise ConnectionError
            out += chunk
        return out

    def _reader(self):
        try:
            while True:
                b0, b1 = self._read(2)
                n = b1 & 0x7F
                if n == 126:
                    n = struct.unpack("!H", self._read(2))[0]
                elif n == 127:
                    n = struct.unpack("!Q", self._read(8))[0]
                payload = self._read(n)
                op = b0 & 0x0F
                if op == 8:
                    break
                if op == 1:
                    with self._cond:
                        self._buf.append(json.loads(payload))
                        self._cond.notify_all()
        except (OSError, ConnectionError):
            pass
        finally:
            self.closed = True
            with self._cond:
                self._cond.notify_all()

    def send_raw_frame(self, opcode, payload, fin=True, mask=True):
        b0 = (0x80 if fin else 0) | opcode
        n = len(payload)
        head = bytes([b0, (0x80 if mask else 0) | (n if n < 126 else 126 if n < 65536 else 127)])
        if 126 <= n < 65536:
            head += struct.pack("!H", n)
        elif n >= 65536:
            head += struct.pack("!Q", n)
        if mask:
            m = os.urandom(4)
            payload = bytes(b ^ m[i % 4] for i, b in enumerate(payload))
            head += m
        self.sock.sendall(head + payload)

    def send(self, mtype, recipient=None, payload=None, msg_id=None):
        msg = {"id": msg_id or os.urandom(6).hex(), "type": mtype, "recipient": recipient, "payload": payload or {}}
        self.send_raw_frame(1, json.dumps(msg).encode())
        return msg["id"]

    def wait_for(self, mtype, timeout=5, match=None):
        deadline = time.time() + timeout
        with self._cond:
            while True:
                for i, m in enumerate(self._buf):
                    if m["type"] == mtype and (match is None or match(m)):
                        return self._buf.pop(i)
                left = deadline - time.time()
                if left <= 0 or self.closed:
                    return None
                self._cond.wait(left)

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)   # sends FIN even while the reader thread is blocked in recv()
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
