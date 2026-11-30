"""
Single-port gateway (used on hosts that expose only one port, e.g. Railway).

Browsers talk to ONE public port. The gateway looks at the first HTTP request on each
connection:

    Upgrade: websocket  -> handled in-process by WebSocketServer (chat + call signalling)
    anything else       -> piped byte-for-byte to Flask on a private loopback port

So the website, REST API and WebSocket all share one port and the rest of the code is unchanged.
"""
import logging
import socket
import threading

from backend.tcp_server import AUTH_TIMEOUT, BaseTCPServer
from backend.websocket_manager import WebSocketServer, is_websocket_upgrade, read_head

log = logging.getLogger("ogchat.gateway")

BAD_GATEWAY = b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"


class Gateway(BaseTCPServer):
    name = "gateway"

    def __init__(self, ws_server: WebSocketServer, upstream, host="0.0.0.0", port=8080):
        super().__init__(host, port)
        self.ws_server = ws_server
        self.upstream = upstream            # (host, port) of the private Flask server

    def handle_client(self, sock, addr):
        sock.settimeout(AUTH_TIMEOUT)
        try:
            head = read_head(sock)
        except OSError:
            return
        if head is None:
            return
        if is_websocket_upgrade(head):
            self.ws_server.upgrade_and_serve(sock, addr, head)
        else:
            self._proxy(sock, head)

    def _proxy(self, client, first_bytes):
        try:
            up = socket.create_connection(self.upstream, timeout=10)
        except OSError:
            try:
                client.sendall(BAD_GATEWAY)
            except OSError:
                pass
            return
        self.track(up)
        client.settimeout(None)
        up.settimeout(None)

        def pump(src, dst):
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)     # tell the other side "no more data from me"
                except OSError:
                    pass

        try:
            up.sendall(first_bytes)
            back = threading.Thread(target=pump, args=(up, client), daemon=True, name="gateway-pump")
            back.start()
            pump(client, up)
            back.join()
        except OSError:
            pass
        finally:
            self.untrack(up)
