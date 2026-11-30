"""SQLite persistence. Every query is parameterised (?) -> no SQL injection.
A fresh connection per operation keeps this safe to call from many threads."""
import sqlite3
import time
from contextlib import contextmanager

from backend.models import ChatMessage

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    username      TEXT PRIMARY KEY COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    username   TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id         TEXT PRIMARY KEY,
    sender     TEXT NOT NULL,
    recipient  TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_pair ON messages(sender, recipient, created_at);
"""


class Database:
    def __init__(self, path):
        self.path = str(path)
        with self._conn() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ---- users
    def create_user(self, username, password_hash, created_at):
        try:
            with self._conn() as c:
                c.execute("INSERT INTO users (username, password_hash, created_at) VALUES (?,?,?)",
                          (username, password_hash, created_at))
            return True
        except sqlite3.IntegrityError:
            return False

    def get_user(self, username):
        with self._conn() as c:
            return c.execute("SELECT username, password_hash, created_at FROM users WHERE username = ?",
                             (username,)).fetchone()

    def list_usernames(self):
        with self._conn() as c:
            return [r["username"] for r in c.execute("SELECT username FROM users ORDER BY username COLLATE NOCASE")]

    # ---- sessions (only a SHA-256 of the token is stored)
    def create_session(self, token_hash, username, expires_at):
        with self._conn() as c:
            c.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
            c.execute("INSERT INTO sessions (token_hash, username, expires_at) VALUES (?,?,?)",
                      (token_hash, username, expires_at))

    def get_session_user(self, token_hash):
        with self._conn() as c:
            row = c.execute("SELECT username, expires_at FROM sessions WHERE token_hash = ?",
                            (token_hash,)).fetchone()
            if row and row["expires_at"] >= time.time():
                return row["username"]
            if row:
                c.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            return None

    def delete_session(self, token_hash):
        with self._conn() as c:
            c.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    # ---- messages
    def add_message(self, m: ChatMessage):
        """Raises sqlite3.IntegrityError if the message id already exists."""
        with self._conn() as c:
            c.execute("INSERT INTO messages (id, sender, recipient, body, created_at) VALUES (?,?,?,?,?)",
                      (m.id, m.sender, m.recipient, m.text, m.timestamp))

    def history(self, user_a, user_b, limit=100, before=None):
        """Messages between exactly these two users, oldest first."""
        sql = ("SELECT id, sender, recipient, body, created_at FROM messages "
               "WHERE ((sender = ? AND recipient = ?) OR (sender = ? AND recipient = ?))")
        args = [user_a, user_b, user_b, user_a]
        if before:
            sql += " AND created_at < ?"
            args.append(before)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        args.append(limit)
        with self._conn() as c:
            rows = c.execute(sql, args).fetchall()
        return [ChatMessage(r["id"], r["sender"], r["recipient"], r["body"], r["created_at"])
                for r in reversed(rows)]

    def last_messages(self, user):
        """Most recent message of each conversation `user` takes part in."""
        sql = ("SELECT id, sender, recipient, body, created_at FROM messages WHERE rowid IN ("
               " SELECT MAX(rowid) FROM messages WHERE sender = ? OR recipient = ? "
               " GROUP BY CASE WHEN sender = ? THEN recipient ELSE sender END)")
        with self._conn() as c:
            rows = c.execute(sql, (user, user, user)).fetchall()
        return [ChatMessage(r["id"], r["sender"], r["recipient"], r["body"], r["created_at"]) for r in rows]
