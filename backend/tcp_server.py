"""
Raw TCP servers (Phases 1-3).

BaseTCPServer holds the socket mechanics every server needs:
    socket() -> setsockopt(SO_REUSEADDR) -> bind() -> listen() -> accept() loop
and starts ONE THREAD PER CLIENT, so a slow or blocked client never stops others.

ChatTCPServer speaks the length-prefixed JSON protocol (protocol.py).
websocket_manager.WebSocketServer reuses BaseTCPServer and speaks WebSocket.
"""
import logging
import socket
import threading

from backend import protocol
from backend.chat_manager import ChatManager, Connection
from backend.protocol import ProtocolError

log = logging.getLogger("ogchat.tcp")
AUTH_TIMEOUT = 30   # seconds a brand-new connection may stay silent before we drop it


class BaseTCPServer:
    name = "tcp"

    def __init__(self, host, port, ssl_context=None):
        self.host, self.port, self.ssl_context = host, port, ssl_context
        self._srv = None
        self._running = False
        self._tracked = set()
        self._tlock = threading.Lock()          # guards _tracked (shared between threads)

    def start(self):
        # AF_INET = IPv4, SOCK_STREAM = TCP
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # Lets us restart immediately instead of waiting for old connections in TIME_WAIT.
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind((self.host, self.port))      # claim the IP address + port
        self._srv.listen(128)                       # start queueing incoming connections
        self.port = self._srv.getsockname()[1]      # real port (useful when port=0)
        self._running = True
        threading.Thread(target=self._accept_loop, daemon=True, name=f"{self.name}-accept").start()
        log.info("%s server listening on %s:%s", self.name, self.host, self.port)
        return self

    def _accept_loop(self):
        while self._running:
            try:
                client, addr = self._srv.accept()   # blocks until a client connects
            except OSError:
                break                               # listening socket closed by stop()
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)   # don't delay small messages
            client.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)   # detect dead peers
            threading.Thread(target=self._client_thread, args=(client, addr), daemon=True,
                             name=f"{self.name}-client").start()

    def _client_thread(self, client, addr):
        self.track(client)
        try:
            self.handle_client(client, addr)
        except Exception:
            log.exception("%s client handler crashed (%s)", self.name, addr)
        finally:
            self.untrack(client)

    def track(self, sock_like):
        with self._tlock:
            self._tracked.add(sock_like)

    def untrack(self, sock_like):
        with self._tlock:
            self._tracked.discard(sock_like)
        try:
            sock_like.close()
        except OSError:
            pass

    def handle_client(self, sock, addr):
        raise NotImplementedError

    def stop(self):
        self._running = False
        if self._srv:
            try:
                self._srv.close()
            except OSError:
                pass
        with self._tlock:
            victims = list(self._tracked)
        for v in victims:
            try:
                v.close()
            except OSError:
                pass


class TCPConnection(Connection):
    def __init__(self, sock, addr):
        self.sock, self.peer = sock, f"{addr[0]}:{addr[1]}"
        self._send_lock = threading.Lock()   # several threads may send to this client; keep frames intact
        self._closed = False

    def send(self, msg):
        if self._closed:
            return False
        try:
            data = protocol.encode_frame(msg)
            with self._send_lock:
                self.sock.sendall(data)       # sendall() loops until every byte is handed to the OS
            return True
        except (OSError, ProtocolError):
            return False

    def close(self):
        self._closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)   # wakes up a thread blocked in recv()
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class ChatTCPServer(BaseTCPServer):
    name = "tcp-chat"

    def __init__(self, chat: ChatManager, host="127.0.0.1", port=9000, ssl_context=None):
        super().__init__(host, port, ssl_context)
        self.chat = chat

    def handle_client(self, sock, addr):
        conn = TCPConnection(sock, addr)
        log.info("TCP client connected: %s", conn.peer)
        try:
            while True:
                # Unauthenticated sockets must speak up quickly; logged-in ones may idle.
                sock.settimeout(None if conn.username else AUTH_TIMEOUT)
                try:
                    raw = protocol.read_frame(sock)
                except ProtocolError as e:            # framing broke: tell the client, then hang up
                    conn.send(protocol.make_error(e.code, e.message))
                    break
                if raw is None:                       # client closed the connection cleanly
                    break
                self.chat.handle_message(conn, raw)
        except (ConnectionError, OSError) as e:       # reset, timeout, abrupt close...
            log.info("TCP client %s dropped: %s", conn.peer, e)
        finally:
            self.chat.on_disconnect(conn)
            conn.close()
