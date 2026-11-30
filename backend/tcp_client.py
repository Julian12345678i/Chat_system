"""
Terminal client for the raw TCP server  (Phases 1-3).

    python -m backend.tcp_client --user alice            # asks for the password
    python -m backend.tcp_client --user alice --register

Commands inside the client:
    hello everyone          broadcast to everybody online
    /pm bob hi bob          private message
    /who                    list online users
    /quit                   disconnect
"""
import argparse
import getpass
import json
import socket
import sys
import threading
import time

from backend import config, protocol


class TCPChatClient:
    """Small reusable client (the CLI below and the tests both use it)."""

    def __init__(self, host="127.0.0.1", port=9000, on_message=None):
        self.host, self.port, self.on_message = host, port, on_message
        self.sock = None
        self._buf = []
        self._cond = threading.Condition()
        self.closed = False

    def connect(self, timeout=10):
        self.sock = socket.create_connection((self.host, self.port), timeout=timeout)  # socket() + connect()
        self.sock.settimeout(None)
        threading.Thread(target=self._reader, daemon=True).start()
        return self

    def _reader(self):
        try:
            while True:
                raw = protocol.read_frame(self.sock)
                if raw is None:
                    break
                msg = json.loads(raw.decode("utf-8"))
                if self.on_message:
                    self.on_message(msg)
                else:
                    with self._cond:
                        self._buf.append(msg)
                        self._cond.notify_all()
        except (OSError, ConnectionError, ValueError, protocol.ProtocolError):
            pass
        finally:
            self.closed = True
            with self._cond:
                self._cond.notify_all()

    def send(self, msg_type, recipient=None, payload=None, msg_id=None):
        msg = {"id": msg_id or protocol.new_id(), "type": msg_type, "recipient": recipient,
               "payload": payload or {}}
        self.sock.sendall(protocol.encode_frame(msg))
        return msg["id"]

    def wait_for(self, msg_type, timeout=5, match=None):
        """Return (and remove) the first buffered message of this type; None on timeout."""
        deadline = time.time() + timeout
        with self._cond:
            while True:
                for i, m in enumerate(self._buf):
                    if m["type"] == msg_type and (match is None or match(m)):
                        return self._buf.pop(i)
                left = deadline - time.time()
                if left <= 0 or self.closed:
                    return None
                self._cond.wait(left)

    def register(self, username, password):
        mid = self.send("REGISTER", payload={"username": username, "password": password})
        return self.wait_for_reply(mid)

    def login(self, username, password):
        mid = self.send("LOGIN", payload={"username": username, "password": password})
        return self.wait_for_reply(mid)

    def wait_for_reply(self, ref, timeout=10):
        """Wait for the REGISTER/LOGIN reply or an ERROR that references `ref`."""
        deadline = time.time() + timeout
        with self._cond:
            while True:
                for i, m in enumerate(self._buf):
                    if m["id"] == ref or (m["type"] == "ERROR" and m["payload"].get("ref") == ref):
                        return self._buf.pop(i)
                left = deadline - time.time()
                if left <= 0 or self.closed:
                    return None
                self._cond.wait(left)

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def _print_msg(msg):
    t, who, p = msg["type"], msg.get("sender"), msg.get("payload", {})
    if t == "PRIVATE_MESSAGE":
        print(f"\r[private] {who}: {p.get('text')}")
    elif t == "BROADCAST":
        print(f"\r[all] {who}: {p.get('text')}")
    elif t == "ONLINE_USERS":
        print(f"\r[online] {', '.join(p.get('users', []))}")
    elif t == "ERROR":
        print(f"\r[error] {p.get('code')}: {p.get('message')}")
    elif t == "MESSAGE_ACK":
        print(f"\r[ack] {p.get('status')}")
    elif t.startswith("CALL_"):
        print(f"\r[call] {t} from {who} (calls need a browser)")


def main():
    ap = argparse.ArgumentParser(description="OG CHAT terminal client")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=config.TCP_PORT)
    ap.add_argument("--user", required=True)
    ap.add_argument("--register", action="store_true", help="create the account first")
    args = ap.parse_args()
    password = getpass.getpass("Password: ")

    client = TCPChatClient(args.host, args.port)
    try:
        client.connect()
    except OSError as e:
        sys.exit(f"Cannot connect to {args.host}:{args.port} - is the server running? ({e})")
    if args.register:
        r = client.register(args.user, password)
        if not r or r["type"] == "ERROR":
            sys.exit(f"Register failed: {r['payload']['message'] if r else 'no reply'}")
    r = client.login(args.user, password)
    if not r or r["type"] == "ERROR":
        sys.exit(f"Login failed: {r['payload']['message'] if r else 'no reply'}")
    print(f"Logged in as {r['payload']['username']}. Online: {', '.join(r['payload']['users'])}")
    client.on_message = _print_msg
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            if line == "/quit":
                break
            if line == "/who":
                client.send("ONLINE_USERS")
            elif line.startswith("/pm "):
                parts = line.split(" ", 2)
                if len(parts) < 3:
                    print("usage: /pm <user> <text>")
                else:
                    client.send("PRIVATE_MESSAGE", recipient=parts[1], payload={"text": parts[2]})
            else:
                client.send("BROADCAST", payload={"text": line})
            if client.closed:
                print("Disconnected from server.")
                break
    except (KeyboardInterrupt, OSError):
        pass
    finally:
        client.close()


if __name__ == "__main__":
    main()
