"""Single-port gateway: website, REST and WebSocket must all work on ONE port."""
import base64
import hashlib
import json
import os
import socket
import tempfile
import threading
import unittest
import urllib.request

from werkzeug.serving import make_server

from backend.gateway import Gateway
from backend.main import create_app
from backend.websocket_manager import GUID, WebSocketServer


class GatewayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        app = create_app(os.path.join(cls.tmp.name, "gw.db"))
        cls.flask = make_server("127.0.0.1", 0, app, threaded=True)
        threading.Thread(target=cls.flask.serve_forever, daemon=True).start()
        ws = WebSocketServer(app.chat, "127.0.0.1", 0)
        cls.gw = Gateway(ws, ("127.0.0.1", cls.flask.server_port), "127.0.0.1", 0).start()
        cls.port = cls.gw.port

    @classmethod
    def tearDownClass(cls):
        cls.gw.stop()
        cls.flask.shutdown()
        cls.tmp.cleanup()

    def api(self, path, body=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())

    def test_http_is_proxied_to_flask(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/login.html", timeout=5) as r:
            self.assertEqual(r.status, 200)
        status, _ = self.api("/api/register", {"username": "gwuser", "password": "pass12345"})
        self.assertEqual(status, 201)

    def test_websocket_upgrade_and_login_on_same_port(self):
        self.api("/api/register", {"username": "wsuser", "password": "pass12345"})
        _, login = self.api("/api/login", {"username": "wsuser", "password": "pass12345"})

        key = base64.b64encode(os.urandom(16)).decode()
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(s.close)
        s.sendall((f"GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += s.recv(1024)
        self.assertIn(b"101", buf.split(b"\r\n")[0])
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest())
        self.assertIn(accept, buf)

        payload = json.dumps({"id": "1", "type": "LOGIN", "recipient": None,
                              "payload": {"token": login["token"]}}).encode()
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        s.sendall(bytes([0x81, 0x80 | 126]) + len(payload).to_bytes(2, "big") + mask + masked)
        data = buf.split(b"\r\n\r\n", 1)[1]
        while len(data) < 2:
            data += s.recv(4096)
        n = data[1] & 0x7F
        off = 2
        if n == 126:
            while len(data) < 4:
                data += s.recv(4096)
            n, off = int.from_bytes(data[2:4], "big"), 4
        while len(data) < off + n:
            data += s.recv(4096)
        reply = json.loads(data[off:off + n])
        self.assertEqual(reply["type"], "LOGIN")
        self.assertEqual(reply["payload"]["status"], "ok")

    def test_bad_upstream_gives_502(self):
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        port = dead.getsockname()[1]
        dead.close()
        gw = Gateway(None, ("127.0.0.1", port), "127.0.0.1", 0).start()
        self.addCleanup(gw.stop)
        s = socket.create_connection(("127.0.0.1", gw.port), timeout=5)
        self.addCleanup(s.close)
        s.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertIn(b"502", s.recv(200).split(b"\r\n")[0])


if __name__ == "__main__":
    unittest.main()
