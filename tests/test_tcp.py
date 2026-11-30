import json
import socket
import threading
import time
import unittest

from backend import protocol
from backend.protocol import ProtocolError
from tests.helpers import PASSWORD, Stack
from backend.tcp_client import TCPChatClient


class FramingTests(unittest.TestCase):
    """TCP is a byte stream - prove the framing survives partial and glued reads."""

    def _pair(self):
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        return a, b

    def test_roundtrip(self):
        a, b = self._pair()
        msg = protocol.make_message("BROADCAST", sender="x", payload={"text": "héllo ✓"})
        a.sendall(protocol.encode_frame(msg))
        self.assertEqual(json.loads(protocol.read_frame(b)), msg)

    def test_byte_by_byte_delivery(self):
        a, b = self._pair()
        data = protocol.encode_frame(protocol.make_message("BROADCAST", payload={"text": "slow"}))

        def trickle():
            for i in range(len(data)):
                a.sendall(data[i:i + 1])
                time.sleep(0.001)
        threading.Thread(target=trickle, daemon=True).start()
        self.assertEqual(json.loads(protocol.read_frame(b))["payload"]["text"], "slow")

    def test_two_frames_in_one_send(self):
        a, b = self._pair()
        f1 = protocol.encode_frame(protocol.make_message("BROADCAST", payload={"text": "one"}))
        f2 = protocol.encode_frame(protocol.make_message("BROADCAST", payload={"text": "two"}))
        a.sendall(f1 + f2)
        self.assertEqual(json.loads(protocol.read_frame(b))["payload"]["text"], "one")
        self.assertEqual(json.loads(protocol.read_frame(b))["payload"]["text"], "two")

    def test_oversized_and_zero_length_frames_rejected(self):
        for length in (protocol.config.MAX_FRAME_BYTES + 1, 0):
            a, b = self._pair()
            a.sendall(protocol.HEADER.pack(length))
            with self.assertRaises(ProtocolError):
                protocol.read_frame(b)

    def test_clean_eof_and_mid_frame_eof(self):
        a, b = self._pair()
        a.close()
        self.assertIsNone(protocol.read_frame(b))
        a, b = self._pair()
        a.sendall(protocol.HEADER.pack(100) + b"abc")
        a.close()
        with self.assertRaises(ConnectionError):
            protocol.read_frame(b)

    def test_validation(self):
        for raw, code in ((b"\xff\xfe", "BAD_ENCODING"), (b"{not json", "BAD_JSON"), (b"[1]", "INVALID_MESSAGE"),
                          (b'{"type":"NOPE"}', "UNSUPPORTED_TYPE"), (b'{"type":"ERROR"}', "UNSUPPORTED_TYPE"),
                          (b'{"type":"BROADCAST","payload":5}', "INVALID_PAYLOAD"),
                          (b'{"type":"BROADCAST","id":"bad id!"}', "INVALID_ID")):
            with self.assertRaises(ProtocolError, msg=raw) as cm:
                protocol.validate_incoming(raw)
            self.assertEqual(cm.exception.code, code)


class TCPServerTests(unittest.TestCase):
    def setUp(self):
        self.s = Stack()

    def tearDown(self):
        self.s.close()

    def test_login_and_online_list(self):
        a = self.s.tcp_user("alice")
        b = self.s.tcp_user("bob")
        m = a.wait_for("ONLINE_USERS", match=lambda m: "bob" in m["payload"]["users"])
        self.assertIsNotNone(m)
        self.assertEqual(self.s.chat.online_users(), ["alice", "bob"])

    def test_must_login_first(self):
        c = TCPChatClient("127.0.0.1", self.s.tcp.port).connect()
        mid = c.send("BROADCAST", payload={"text": "sneaky"})
        r = c.wait_for_reply(mid)
        self.assertEqual(r["payload"]["code"], "NOT_AUTHENTICATED")
        c.close()

    def test_bad_json_gives_error_but_connection_survives(self):
        a = self.s.tcp_user("alice")
        junk = b"{broken"
        a.sock.sendall(protocol.HEADER.pack(len(junk)) + junk)
        self.assertEqual(a.wait_for("ERROR")["payload"]["code"], "BAD_JSON")
        a.send("ONLINE_USERS")
        self.assertIsNotNone(a.wait_for("ONLINE_USERS"))

    def test_broadcast_reaches_everyone_else(self):
        a, b, c = (self.s.tcp_user(n) for n in ("alice", "bob", "carol"))
        a.send("BROADCAST", payload={"text": "hi all"})
        for peer in (b, c):
            m = peer.wait_for("BROADCAST")
            self.assertEqual((m["sender"], m["payload"]["text"]), ("alice", "hi all"))
        self.assertIsNone(a.wait_for("BROADCAST", timeout=0.3))      # sender does not get an echo
        self.assertEqual(a.wait_for("MESSAGE_ACK")["payload"]["recipients"], 2)

    def test_many_simultaneous_clients(self):
        n = 15
        clients = [self.s.tcp_user(f"user{i:02d}") for i in range(n)]
        self.assertEqual(len(self.s.chat.online_users()), n)
        threads = [threading.Thread(target=lambda c=c, i=i: c.send("BROADCAST", payload={"text": f"m{i}"}))
                   for i, c in enumerate(clients)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        got = 0
        for c in clients:
            for _ in range(n - 1):
                if c.wait_for("BROADCAST", timeout=5):
                    got += 1
        self.assertEqual(got, n * (n - 1))                            # every message reached every other client

    def test_graceful_and_abrupt_disconnect_do_not_crash_server(self):
        a = self.s.tcp_user("alice")
        b = self.s.tcp_user("bob")
        b.close()                                                      # graceful
        m = a.wait_for("ONLINE_USERS", match=lambda m: m["payload"]["users"] == ["alice"])
        self.assertIsNotNone(m)
        # abrupt: half a frame then slam the socket shut
        raw = socket.create_connection(("127.0.0.1", self.s.tcp.port))
        raw.sendall(protocol.HEADER.pack(500) + b"{")
        raw.close()
        time.sleep(0.2)
        c = self.s.tcp_user("carol")                                   # server still healthy
        c.send("ONLINE_USERS")
        self.assertIsNotNone(c.wait_for("ONLINE_USERS"))

    def test_second_login_replaces_first(self):
        a1 = self.s.tcp_user("alice")
        a2 = TCPChatClient("127.0.0.1", self.s.tcp.port).connect()
        r = a2.login("alice", PASSWORD)
        self.assertEqual(r["type"], "LOGIN")
        self.assertEqual(a1.wait_for("ERROR")["payload"]["code"], "SESSION_REPLACED")
        self.assertEqual(self.s.chat.online_users(), ["alice"])
        a2.close()


if __name__ == "__main__":
    unittest.main()
