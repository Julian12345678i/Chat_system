"""Registration, login, session tokens.

* Passwords are hashed with scrypt (werkzeug) - salted, deliberately slow, never stored in plaintext.
* Session tokens are random 256-bit values; only their SHA-256 is stored in the DB.
* Failed logins are rate-limited per username.
"""
import hashlib
import re
import secrets
import threading
import time

from werkzeug.security import check_password_hash, generate_password_hash

from backend.protocol import ProtocolError, now_iso

USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,20}$")
MIN_PASSWORD, MAX_PASSWORD = 8, 128   # upper bound stops giant-password CPU abuse
MAX_FAILS, FAIL_WINDOW = 5, 60        # 5 failures per 60 s per username
_DUMMY_HASH = generate_password_hash("not-a-real-password")  # equalises timing for unknown users


class AuthError(ProtocolError):
    pass


def _hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


class AuthService:
    def __init__(self, db, session_ttl_hours=72):
        self.db = db
        self.ttl = session_ttl_hours * 3600
        self._fails = {}
        self._lock = threading.Lock()

    def register(self, username, password):
        if not isinstance(username, str) or not USERNAME_RE.match(username):
            raise AuthError("INVALID_USERNAME", "Username must be 3-20 characters: letters, digits, underscore")
        if not isinstance(password, str) or not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
            raise AuthError("INVALID_PASSWORD", f"Password must be {MIN_PASSWORD}-{MAX_PASSWORD} characters")
        if not self.db.create_user(username, generate_password_hash(password), now_iso()):
            raise AuthError("USERNAME_TAKEN", "That username is already taken")
        return username

    def login(self, username, password):
        """Returns (canonical_username, session_token)."""
        key = username.lower() if isinstance(username, str) else ""
        self._check_rate_limit(key)
        user = self.db.get_user(username) if isinstance(username, str) and USERNAME_RE.match(username) else None
        ok = check_password_hash(user["password_hash"] if user else _DUMMY_HASH,
                                 password if isinstance(password, str) else "")
        if not (user and ok):
            self._record_failure(key)
            raise AuthError("INVALID_CREDENTIALS", "Wrong username or password")
        with self._lock:
            self._fails.pop(key, None)
        token = secrets.token_urlsafe(32)
        self.db.create_session(_hash_token(token), user["username"], time.time() + self.ttl)
        return user["username"], token

    def verify_token(self, token):
        if not isinstance(token, str) or not 10 <= len(token) <= 200:
            return None
        return self.db.get_session_user(_hash_token(token))

    def logout(self, token):
        if isinstance(token, str):
            self.db.delete_session(_hash_token(token))

    def _check_rate_limit(self, key):
        now = time.time()
        with self._lock:
            recent = [t for t in self._fails.get(key, []) if now - t < FAIL_WINDOW]
            self._fails[key] = recent
            if len(recent) >= MAX_FAILS:
                raise AuthError("TOO_MANY_ATTEMPTS", "Too many failed logins. Try again in a minute.")

    def _record_failure(self, key):
        with self._lock:
            if len(self._fails) > 10000:
                self._fails.clear()
            self._fails.setdefault(key, []).append(time.time())
