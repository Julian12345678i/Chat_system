"""Central configuration. Every value comes from an environment variable (see .env.example)."""
import os
from pathlib import Path

try:  # python-dotenv is optional; plain environment variables work without it
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"


def _csv(name, default=""):
    return [v.strip() for v in os.getenv(name, default).split(",") if v.strip()]


# Hosting platforms such as Railway give the app ONE public port in $PORT. When that is set (or
# OG_SINGLE_PORT=1) everything - website, REST API and WebSocket - is served on that one port by
# backend/gateway.py. Locally nothing changes: Flask on 5000, WebSocket on 8765, TCP on 9000.
PLATFORM_PORT = os.getenv("PORT", "")
SINGLE_PORT = bool(PLATFORM_PORT) or os.getenv("OG_SINGLE_PORT", "0") == "1"

# Network. 127.0.0.1 = this machine only. Use 0.0.0.0 to accept LAN connections.
HOST = os.getenv("OG_HOST", "0.0.0.0" if SINGLE_PORT else "127.0.0.1")
HTTP_PORT = int(os.getenv("OG_HTTP_PORT", PLATFORM_PORT or "5000"))   # Flask: REST + static frontend
WS_PORT = int(os.getenv("OG_WS_PORT", "8765"))       # WebSocket bridge (browser <-> backend)
TCP_PORT = int(os.getenv("OG_TCP_PORT", "9000"))     # raw TCP chat server (terminal clients)
# Raw TCP cannot be reached through a hosting platform's HTTP domain, so it is off in single-port mode.
ENABLE_TCP = os.getenv("OG_ENABLE_TCP", "0" if SINGLE_PORT else "1") == "1"

# Storage / auth
DB_PATH = os.getenv("OG_DB_PATH", str(BASE_DIR / "ogchat.db"))
SESSION_TTL_HOURS = int(os.getenv("OG_SESSION_TTL_HOURS", "72"))

# Limits
MAX_FRAME_BYTES = 256 * 1024     # biggest single protocol message we accept
MAX_TEXT_LEN = 2000              # biggest chat text

# Optional TLS (needed for camera/mic when the page is not on localhost)
SSL_CERT = os.getenv("OG_SSL_CERT", "")
SSL_KEY = os.getenv("OG_SSL_KEY", "")

# WebRTC ICE servers. STUN discovers your public address; TURN relays media when
# a direct path is impossible (different networks, strict NAT/firewall).
STUN_URLS = _csv("OG_STUN_URLS", "stun:stun.l.google.com:19302")
TURN_URLS = _csv("OG_TURN_URLS")
TURN_USERNAME = os.getenv("OG_TURN_USERNAME", "")
TURN_CREDENTIAL = os.getenv("OG_TURN_CREDENTIAL", "")


def ice_servers():
    servers = [{"urls": STUN_URLS}] if STUN_URLS else []
    if TURN_URLS:
        servers.append({"urls": TURN_URLS, "username": TURN_USERNAME, "credential": TURN_CREDENTIAL})
    return servers
