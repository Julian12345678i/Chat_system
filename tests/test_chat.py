import json
import time
import unittest

from backend import config, protocol
from backend.main import create_app
from tests.helpers import PASSWORD, Stack, WSClient


class MessagingTests(unittest.TestCase):
    def setUp(self):
        self.s = Stack()

    def tearDown(self):
        self.s.close()

    def test_private_message_delivery_ack_and_persistence(self):
        a, b = self.s.tcp_user("alice"), self.s.tcp_user("bob")
        mid = a.send("PRIVATE_MESSAGE", "bob", {"text": "hello bob"})
        m = b.wait_for("PRIVATE_MESSAGE")
        self.assertEqual((m["sender"], m["recipient"], m["payload"]["text"], m["id"]), ("alice", "bob", "hello bob", mid))
        self.assertTrue(m["timestamp"].endswith("Z"))
        ack = a.wait_for("MESSAGE_ACK")
        self.assertEqual((ack["payload"]["ref"], ack["payload"]["status"]), (mid, "delivered"))
        hist = self.s.db.history("alice", "bob")
        self.assertEqual([x.text for x in hist], ["hello bob"])

    def test_private_message_is_not_leaked_to_third_user(self):
        a, b, c = (self.s.tcp_user(n) for n in ("alice", "bob", "carol"))
        a.send("PRIVATE_MESSAGE", "bob", {"text": "secret"})
        self.assertIsNotNone(b.wait_for("PRIVATE_MESSAGE"))
        self.assertIsNone(c.wait_for("PRIVATE_MESSAGE", timeout=0.4))
        self.assertEqual(self.s.db.history("carol", "alice"), [])

    def test_offline_recipient_message_is_stored(self):
        a = self.s.tcp_user("alice")
        self.s.auth.register("bob", PASSWORD)                      # exists but offline
        a.send("PRIVATE_MESSAGE", "bob", {"text": "are you there?"})
        self.assertEqual(a.wait_for("MESSAGE_ACK")["payload"]["status"], "stored")
        self.assertEqual(self.s.db.history("bob", "alice")[0].text, "are you there?")

    def test_sender_field_cannot_be_forged(self):
        a, b = self.s.tcp_user("alice"), self.s.tcp_user("bob")
        # alice claims to be carol; the server ignores the field and stamps the authenticated name
        a.sock.sendall(protocol.encode_frame({"id": "forge2", "type": "PRIVATE_MESSAGE", "sender": "carol",
                                              "recipient": "bob", "payload": {"text": "forged"}}))
        m = b.wait_for("PRIVATE_MESSAGE")
        self.assertEqual((m["sender"], m["payload"]["text"]), ("alice", "forged"))
        a.send("PRIVATE_MESSAGE", "alice", {"text": "note to self"})
        self.assertEqual(a.wait_for("ERROR")["payload"]["code"], "INVALID_RECIPIENT")

    def test_invalid_messages(self):
        a = self.s.tcp_user("alice")
        self.s.auth.register("bob", PASSWORD)
        for rcpt, text, code in (("ghost", "x", "USER_NOT_FOUND"), ("bob", "   ", "INVALID_TEXT"),
                                 ("bob", "x" * (config.MAX_TEXT_LEN + 1), "TEXT_TOO_LONG"), ("bob", 5, "INVALID_TEXT")):
            a.send("PRIVATE_MESSAGE", rcpt, {"text": text})
            self.assertEqual(a.wait_for("ERROR")["payload"]["code"], code)
        a.send("PRIVATE_MESSAGE", "bob", {"text": "one"}, msg_id="dup1")
        a.send("PRIVATE_MESSAGE", "bob", {"text": "two"}, msg_id="dup1")
        self.assertEqual(a.wait_for("ERROR")["payload"]["code"], "DUPLICATE_ID")

    def test_sql_injection_text_stored_literally(self):
        a, b = self.s.tcp_user("alice"), self.s.tcp_user("bob")
        evil = "'); DROP TABLE messages;--"
        a.send("PRIVATE_MESSAGE", "bob", {"text": evil})
        self.assertEqual(b.wait_for("PRIVATE_MESSAGE")["payload"]["text"], evil)
        self.assertEqual(self.s.db.history("alice", "bob")[0].text, evil)

    def test_chat_type_routes_by_recipient(self):
        a, b = self.s.tcp_user("alice"), self.s.tcp_user("bob")
        a.send("CHAT", "bob", {"text": "direct"})
        self.assertEqual(b.wait_for("PRIVATE_MESSAGE")["payload"]["text"], "direct")
        a.send("CHAT", None, {"text": "everyone"})
        self.assertEqual(b.wait_for("BROADCAST")["payload"]["text"], "everyone")

    def test_typing_indicator_relayed_only_to_recipient_and_never_stored(self):
        a, b, c = (self.s.tcp_user(n) for n in ("alice", "bob", "carol"))
        a.send("TYPING", "bob", {"typing": True})
        m = b.wait_for("TYPING")
        self.assertEqual((m["sender"], m["payload"]["typing"]), ("alice", True))
        a.send("TYPING", "bob", {"typing": False})
        self.assertFalse(b.wait_for("TYPING")["payload"]["typing"])
        self.assertIsNone(c.wait_for("TYPING", timeout=0.3))             # third user sees nothing
        self.assertIsNone(a.wait_for("TYPING", timeout=0.2))             # no echo to sender
        self.assertIsNone(a.wait_for("MESSAGE_ACK", timeout=0.2))        # not acknowledged
        self.assertEqual(self.s.db.history("alice", "bob"), [])          # not persisted

    def test_typing_validation_and_forged_sender(self):
        a, b = self.s.tcp_user("alice"), self.s.tcp_user("bob")
        a.send("TYPING", "bob", {"typing": "yes"})
        self.assertEqual(a.wait_for("ERROR")["payload"]["code"], "INVALID_PAYLOAD")
        a.send("TYPING", "ghost", {"typing": True})
        self.assertEqual(a.wait_for("ERROR")["payload"]["code"], "USER_NOT_FOUND")
        a.send("TYPING", "alice", {"typing": True})                       # to self: silently ignored
        self.assertIsNone(a.wait_for("ERROR", timeout=0.3))
        a.sock.sendall(protocol.encode_frame({"id": "t1", "type": "TYPING", "sender": "carol",
                                              "recipient": "bob", "payload": {"typing": True}}))
        self.assertEqual(b.wait_for("TYPING")["sender"], "alice")         # server-stamped

    def test_typing_requires_login_and_works_over_websocket(self):
        raw = WSClient("127.0.0.1", self.s.ws.port)
        raw.send("TYPING", "bob", {"typing": True})
        self.assertEqual(raw.wait_for("ERROR")["payload"]["code"], "NOT_AUTHENTICATED")
        a, b = self.s.ws_user("alice"), self.s.ws_user("bob")
        a.send("TYPING", "bob", {"typing": True})
        self.assertTrue(b.wait_for("TYPING")["payload"]["typing"])

    def test_logout(self):
        a = self.s.tcp_user("alice")
        a.send("LOGOUT")
        self.assertIsNotNone(a.wait_for("LOGOUT"))
        time.sleep(0.2)
        self.assertEqual(self.s.chat.online_users(), [])


class WebSocketTests(unittest.TestCase):
    def setUp(self):
        self.s = Stack()

    def tearDown(self):
        self.s.close()

    def test_ws_login_with_password_token_flow_and_bad_token(self):
        bad = WSClient("127.0.0.1", self.s.ws.port)
        bad.send("LOGIN", payload={"token": "x" * 40})
        self.assertEqual(bad.wait_for("ERROR")["payload"]["code"], "INVALID_TOKEN")
        bad.close()
        a = self.s.ws_user("alice")
        self.assertEqual(self.s.chat.online_users(), ["alice"])
        a.close()

    def test_ws_to_ws_and_ws_to_tcp_messaging(self):
        a = self.s.ws_user("alice")
        b = self.s.ws_user("bob")
        t = self.s.tcp_user("tina")
        a.send("PRIVATE_MESSAGE", "bob", {"text": "ws to ws"})
        self.assertEqual(b.wait_for("PRIVATE_MESSAGE")["payload"]["text"], "ws to ws")
        a.send("PRIVATE_MESSAGE", "tina", {"text": "ws to tcp"})
        self.assertEqual(t.wait_for("PRIVATE_MESSAGE")["payload"]["text"], "ws to tcp")
        t.send("PRIVATE_MESSAGE", "alice", {"text": "tcp to ws"})
        self.assertEqual(a.wait_for("PRIVATE_MESSAGE")["payload"]["text"], "tcp to ws")

    def test_ws_requires_masked_frames_and_handles_ping_fragments_unicode_large(self):
        a = self.s.ws_user("alice")
        self.s.ws_user("bob")
        # ping is answered (server survives) and fragmented text frames are reassembled
        a.send_raw_frame(9, b"hi")
        part1 = b'{"id":"frag1","type":"PRIVATE_MESSAGE","recipient":"bob","payload":{"text":"h\xc3'
        part2 = b'\xa9llo \xe2\x9c\x93"}}'                            # splits the UTF-8 'é' across frames
        a.send_raw_frame(1, part1, fin=False)
        a.send_raw_frame(0, part2, fin=True)
        self.assertEqual(a.wait_for("MESSAGE_ACK")["payload"]["ref"], "frag1")
        # a 1500-char message needs the 16-bit length form of the frame header
        a.send("PRIVATE_MESSAGE", "bob", {"text": "y" * 1500})
        self.assertEqual(a.wait_for("MESSAGE_ACK")["payload"]["status"], "delivered")
        # unmasked client frame is a protocol violation -> connection closed
        c = WSClient("127.0.0.1", self.s.ws.port)
        c.send_raw_frame(1, b"{}", mask=False)
        self.assertEqual(c.wait_for("ERROR")["payload"]["code"], "WS_PROTOCOL")

    def test_plain_http_request_to_ws_port_is_rejected(self):
        import socket
        sock = socket.create_connection(("127.0.0.1", self.s.ws.port))
        sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertIn(b"400", sock.recv(100))
        sock.close()


class CallSignalingTests(unittest.TestCase):
    def setUp(self):
        self.s = Stack()
        self.a, self.b = self.s.ws_user("alice"), self.s.ws_user("bob")

    def tearDown(self):
        self.s.close()

    def _start(self, media="audio"):
        mid = self.a.send("CALL_REQUEST", "bob", {"media": media})
        ring = self.a.wait_for("MESSAGE_ACK", match=lambda m: m["payload"]["ref"] == mid)
        self.assertEqual(ring["payload"]["status"], "ringing")
        incoming = self.b.wait_for("CALL_REQUEST")
        self.assertEqual((incoming["sender"], incoming["payload"]["media"]), ("alice", media))
        self.assertEqual(incoming["payload"]["call_id"], ring["payload"]["call_id"])
        return ring["payload"]["call_id"]

    def test_full_audio_call_signalling_flow(self):
        cid = self._start("audio")
        self.b.send("CALL_ACCEPT", payload={"call_id": cid})
        self.assertEqual(self.a.wait_for("CALL_ACCEPT")["sender"], "bob")
        sdp_offer = {"type": "offer", "sdp": "v=0\r\n..."}
        self.a.send("OFFER", "bob", {"call_id": cid, "sdp": sdp_offer})
        self.assertEqual(self.b.wait_for("OFFER")["payload"]["sdp"], sdp_offer)
        sdp_answer = {"type": "answer", "sdp": "v=0\r\n...answer"}
        self.b.send("ANSWER", "alice", {"call_id": cid, "sdp": sdp_answer})
        self.assertEqual(self.a.wait_for("ANSWER")["payload"]["sdp"], sdp_answer)
        cand = {"candidate": "candidate:1 1 udp 2122260223 192.168.1.5 54321 typ host", "sdpMid": "0"}
        self.a.send("ICE_CANDIDATE", "bob", {"call_id": cid, "candidate": cand})
        self.b.send("ICE_CANDIDATE", "alice", {"call_id": cid, "candidate": cand})
        self.assertEqual(self.b.wait_for("ICE_CANDIDATE")["payload"]["candidate"], cand)
        self.assertEqual(self.a.wait_for("ICE_CANDIDATE")["payload"]["candidate"], cand)
        self.a.send("CALL_END", payload={"call_id": cid, "reason": "hangup"})
        self.assertEqual(self.b.wait_for("CALL_END")["payload"]["reason"], "hangup")
        # both are free again
        self._start("video")

    def test_reject_frees_both_users(self):
        cid = self._start()
        self.b.send("CALL_REJECT", payload={"call_id": cid, "reason": "declined"})
        self.assertEqual(self.a.wait_for("CALL_REJECT")["payload"]["reason"], "declined")
        self._start()

    def test_busy_offline_and_invalid_requests(self):
        self._start()
        c = self.s.ws_user("carol")
        c.send("CALL_REQUEST", "bob", {"media": "audio"})
        self.assertEqual(c.wait_for("ERROR")["payload"]["code"], "USER_BUSY")
        self.a.send("CALL_REQUEST", "carol", {"media": "audio"})
        self.assertEqual(self.a.wait_for("ERROR")["payload"]["code"], "ALREADY_IN_CALL")
        self.s.auth.register("dave", PASSWORD)
        c.send("CALL_REQUEST", "dave", {"media": "audio"})
        self.assertEqual(c.wait_for("ERROR")["payload"]["code"], "USER_OFFLINE")
        c.send("CALL_REQUEST", "carol", {"media": "audio"})
        self.assertEqual(c.wait_for("ERROR")["payload"]["code"], "INVALID_RECIPIENT")
        c.send("CALL_REQUEST", "ghost", {"media": "audio"})
        self.assertEqual(c.wait_for("ERROR")["payload"]["code"], "USER_NOT_FOUND")
        c.send("CALL_REQUEST", "alice", {"media": "hologram"})
        self.assertEqual(c.wait_for("ERROR")["payload"]["code"], "INVALID_MEDIA")

    def test_third_party_cannot_inject_or_end_a_call(self):
        cid = self._start()
        self.b.send("CALL_ACCEPT", payload={"call_id": cid})
        self.a.wait_for("CALL_ACCEPT")
        c = self.s.ws_user("carol")
        for mtype, payload in (("OFFER", {"call_id": cid, "sdp": {"type": "offer", "sdp": "x"}}),
                               ("ICE_CANDIDATE", {"call_id": cid, "candidate": {}}),
                               ("CALL_END", {"call_id": cid}), ("CALL_ACCEPT", {"call_id": cid})):
            c.send(mtype, "bob", payload)
            self.assertEqual(c.wait_for("ERROR")["payload"]["code"], "INVALID_CALL", mtype)
        self.assertIsNone(self.b.wait_for("OFFER", timeout=0.3))
        self.assertIsNone(self.b.wait_for("CALL_END", timeout=0.1))

    def test_role_and_state_rules(self):
        cid = self._start()
        self.a.send("OFFER", "bob", {"call_id": cid, "sdp": {"type": "offer", "sdp": "x"}})   # before accept
        self.assertEqual(self.a.wait_for("ERROR")["payload"]["code"], "INVALID_CALL")
        self.a.send("CALL_ACCEPT", payload={"call_id": cid})                                   # caller can't accept
        self.assertEqual(self.a.wait_for("ERROR")["payload"]["code"], "INVALID_CALL")
        self.b.send("CALL_ACCEPT", payload={"call_id": cid})
        self.a.wait_for("CALL_ACCEPT")
        self.b.send("OFFER", "alice", {"call_id": cid, "sdp": {"type": "offer", "sdp": "x"}})  # callee can't offer
        self.assertEqual(self.b.wait_for("ERROR")["payload"]["code"], "INVALID_CALL")
        self.a.send("OFFER", "bob", {"call_id": cid, "sdp": "not-an-object"})
        self.assertEqual(self.a.wait_for("ERROR")["payload"]["code"], "INVALID_SDP")

    def test_disconnect_ends_call_for_peer(self):
        cid = self._start()
        self.b.send("CALL_ACCEPT", payload={"call_id": cid})
        self.a.wait_for("CALL_ACCEPT")
        self.b.close()                                                       # callee's tab dies mid-call
        end = self.a.wait_for("CALL_END")
        self.assertEqual((end["payload"]["reason"], end["payload"]["call_id"]), ("disconnected", cid))
        self.a.send("OFFER", "bob", {"call_id": cid, "sdp": {"type": "offer", "sdp": "x"}})
        self.assertEqual(self.a.wait_for("ERROR")["payload"]["code"], "INVALID_CALL")


class RestApiTests(unittest.TestCase):
    def setUp(self):
        import os, tempfile
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.app = create_app(self.path)
        self.c = self.app.test_client()

    def tearDown(self):
        import os
        os.remove(self.path)

    def _login(self, name):
        self.c.post("/api/register", json={"username": name, "password": PASSWORD})
        r = self.c.post("/api/login", json={"username": name, "password": PASSWORD})
        return {"Authorization": "Bearer " + r.get_json()["token"]}

    def test_register_login_errors(self):
        self.assertEqual(self.c.post("/api/register", json={"username": "al", "password": PASSWORD}).status_code, 400)
        self.assertEqual(self.c.post("/api/register", json={"username": "alice", "password": PASSWORD}).status_code, 201)
        self.assertEqual(self.c.post("/api/register", json={"username": "alice", "password": PASSWORD}).status_code, 409)
        self.assertEqual(self.c.post("/api/login", json={"username": "alice", "password": "nope-nope-1"}).status_code, 401)
        self.assertEqual(self.c.post("/api/login", data="garbage").status_code, 401)

    def test_endpoints_require_auth(self):
        for path in ("/api/me", "/api/users", "/api/conversations", "/api/history/bob", "/api/config"):
            self.assertEqual(self.c.get(path).status_code, 401, path)
            self.assertEqual(self.c.get(path, headers={"Authorization": "Bearer nope-nope-nope"}).status_code, 401)

    def test_history_is_private_and_persistent(self):
        ha, hb, hc = self._login("alice"), self._login("bob"), self._login("carol")
        stack = self.app.chat
        from backend.models import ChatMessage
        self.app.db.add_message(ChatMessage("m1", "alice", "bob", "hi", protocol.now_iso()))
        self.app.db.add_message(ChatMessage("m2", "bob", "alice", "yo", protocol.now_iso()))
        got = self.c.get("/api/history/bob", headers=ha).get_json()
        self.assertEqual([m["text"] for m in got], ["hi", "yo"])
        self.assertEqual([m["text"] for m in self.c.get("/api/history/alice", headers=hb).get_json()], ["hi", "yo"])
        self.assertEqual(self.c.get("/api/history/alice", headers=hc).get_json(), [])      # carol sees nothing
        self.assertEqual(self.c.get("/api/history/bob", headers=hc).get_json(), [])
        self.assertEqual(self.c.get("/api/history/ghost", headers=ha).status_code, 404)
        convs = self.c.get("/api/conversations", headers=ha).get_json()
        self.assertEqual(list(convs), ["bob"])
        self.assertEqual(convs["bob"]["text"], "yo")

    def test_users_config_and_static_files(self):
        h = self._login("alice")
        self._login("bob")
        users = self.c.get("/api/users", headers=h).get_json()
        self.assertEqual([u["username"] for u in users], ["bob"])                          # never lists yourself
        cfg = self.c.get("/api/config", headers=h).get_json()
        self.assertIn("iceServers", cfg)
        self.assertEqual(self.c.get("/").status_code, 200)
        self.assertEqual(self.c.get("/login.html").status_code, 200)
        self.assertEqual(self.c.get("/../backend/auth.py").status_code, 404)                # no path traversal
        self.assertEqual(self.c.get("/api/nope").status_code, 404)


if __name__ == "__main__":
    unittest.main()
