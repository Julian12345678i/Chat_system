"""
Entry point:  python -m backend.main

Starts three servers inside one process:
    Flask      (HTTP_PORT)  REST API + the web frontend
    WebSocket  (WS_PORT)    real-time chat + call signalling for browsers
    TCP        (TCP_PORT)   raw TCP chat for terminal clients (optional)

On a host with a single public port (Railway sets $PORT) a gateway serves all of it on that
one port instead - see backend/gateway.py.
"""
import logging
import ssl
from functools import wraps

from flask import Flask, g, jsonify, request, send_from_directory

from backend import config
from backend.auth import AuthError, AuthService
from backend.chat_manager import ChatManager
from backend.database import Database
from backend.gateway import Gateway
from backend.tcp_server import ChatTCPServer
from backend.websocket_manager import WebSocketServer

log = logging.getLogger("ogchat")


def create_app(db_path=None):
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
    db = Database(db_path or config.DB_PATH)
    app.auth = AuthService(db, config.SESSION_TTL_HOURS)
    app.chat = ChatManager(db, app.auth)
    app.db = db

    def error(code, message, status):
        return jsonify({"error": {"code": code, "message": message}}), status

    def require_auth(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            header = request.headers.get("Authorization", "")
            token = header[7:] if header.startswith("Bearer ") else None
            user = app.auth.verify_token(token)
            if not user:
                return error("UNAUTHORIZED", "Missing or invalid session", 401)
            g.user, g.token = user, token
            return fn(*a, **kw)
        return wrapper

    @app.errorhandler(AuthError)
    def _auth_error(e):
        status = 429 if e.code == "TOO_MANY_ATTEMPTS" else 401 if e.code == "INVALID_CREDENTIALS" else \
                 409 if e.code == "USERNAME_TAKEN" else 400
        return error(e.code, e.message, status)

    @app.after_request
    def _headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Cache-Control"] = "no-store" if request.path.startswith("/api/") else "no-cache"
        return resp

    # ------------------------------------------------------------ REST API
    @app.post("/api/register")
    def register():
        body = request.get_json(silent=True) or {}
        name = app.auth.register(body.get("username"), body.get("password"))
        return jsonify({"username": name}), 201

    @app.post("/api/login")
    def login():
        body = request.get_json(silent=True) or {}
        name, token = app.auth.login(body.get("username"), body.get("password"))
        return jsonify({"username": name, "token": token})

    @app.post("/api/logout")
    @require_auth
    def logout():
        app.auth.logout(g.token)
        return jsonify({"status": "ok"})

    @app.get("/api/me")
    @require_auth
    def me():
        return jsonify({"username": g.user})

    @app.get("/api/users")
    @require_auth
    def users():
        online = set(app.chat.online_users())
        return jsonify([{"username": u, "online": u in online} for u in db.list_usernames() if u != g.user])

    @app.get("/api/conversations")
    @require_auth
    def conversations():
        """Last message per conversation - only conversations the caller takes part in."""
        out = {}
        for m in db.last_messages(g.user):
            out[m.recipient if m.sender == g.user else m.sender] = m.to_dict()
        return jsonify(out)

    @app.get("/api/history/<peer>")
    @require_auth
    def history(peer):
        """The query is bound to the *authenticated* user, so nobody can read others' chats."""
        peer_name = app.chat.resolve_user(peer)
        if not peer_name:
            return error("USER_NOT_FOUND", "No such user", 404)
        try:
            limit = max(1, min(int(request.args.get("limit", 100)), 500))
        except ValueError:
            return error("INVALID_LIMIT", "limit must be a number", 400)
        msgs = db.history(g.user, peer_name, limit=limit, before=request.args.get("before"))
        return jsonify([m.to_dict() for m in msgs])

    @app.get("/api/config")
    @require_auth
    def client_config():
        # Single-port hosting: the browser reuses the page's own host/port at /ws.
        return jsonify({"ws_port": config.WS_PORT, "ws_path": "/ws" if config.SINGLE_PORT else None,
                        "iceServers": config.ice_servers(), "max_text_len": config.MAX_TEXT_LEN})

    # ------------------------------------------------------------ frontend
    @app.get("/")
    def index():
        return send_from_directory(config.FRONTEND_DIR, "index.html")

    @app.get("/<path:name>")
    def static_files(name):
        if name.startswith("api/"):
            return error("NOT_FOUND", "Unknown API route", 404)
        return send_from_directory(config.FRONTEND_DIR, name)   # refuses paths outside FRONTEND_DIR

    return app


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    app = create_app()
    if config.SINGLE_PORT:
        run_single_port(app)
        return
    ssl_ctx = None
    if config.SSL_CERT and config.SSL_KEY:
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(config.SSL_CERT, config.SSL_KEY)
    WebSocketServer(app.chat, config.HOST, config.WS_PORT, ssl_ctx).start()
    if config.ENABLE_TCP:
        ChatTCPServer(app.chat, config.HOST, config.TCP_PORT).start()   # plain TCP (no TLS) - see README
    scheme = "https" if ssl_ctx else "http"
    log.info("OG CHAT ready: %s://%s:%s", scheme, config.HOST, config.HTTP_PORT)
    app.run(host=config.HOST, port=config.HTTP_PORT, threaded=True, use_reloader=False, ssl_context=ssl_ctx)


def run_single_port(app):
    """Hosted mode: Flask listens privately on loopback; the gateway owns the public port.
    TLS is terminated by the hosting platform, so everything here is plain HTTP/WS."""
    from werkzeug.serving import make_server
    flask_server = make_server("127.0.0.1", 0, app, threaded=True)      # port 0 = pick a free one
    upstream = ("127.0.0.1", flask_server.server_port)
    ws = WebSocketServer(app.chat, config.HOST, config.HTTP_PORT)       # not started: gateway feeds it
    if config.ENABLE_TCP:
        ChatTCPServer(app.chat, config.HOST, config.TCP_PORT).start()
    Gateway(ws, upstream, config.HOST, config.HTTP_PORT).start()
    log.info("OG CHAT ready (single-port mode) on %s:%s", config.HOST, config.HTTP_PORT)
    flask_server.serve_forever()


if __name__ == "__main__":
    main()
