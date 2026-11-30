import os
import tempfile
import time
import unittest

from backend.auth import AuthError, AuthService, MAX_FAILS
from backend.database import Database


class AuthTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.db = Database(self.path)
        self.auth = AuthService(self.db, session_ttl_hours=1)

    def tearDown(self):
        os.remove(self.path)

    def test_register_and_login(self):
        self.auth.register("alice", "supersecret1")
        name, token = self.auth.login("ALICE", "supersecret1")      # usernames are case-insensitive
        self.assertEqual(name, "alice")
        self.assertEqual(self.auth.verify_token(token), "alice")

    def test_password_is_hashed_not_plaintext(self):
        self.auth.register("alice", "supersecret1")
        h = self.db.get_user("alice")["password_hash"]
        self.assertNotIn("supersecret1", h)
        self.assertTrue(h.startswith(("scrypt:", "pbkdf2:")))

    def test_duplicate_username_rejected_case_insensitively(self):
        self.auth.register("alice", "supersecret1")
        with self.assertRaises(AuthError) as cm:
            self.auth.register("Alice", "another-pass1")
        self.assertEqual(cm.exception.code, "USERNAME_TAKEN")

    def test_validation(self):
        for bad in ("ab", "has space", "x" * 21, "bob'; DROP TABLE users;--", "", None, 5):
            with self.assertRaises(AuthError, msg=repr(bad)):
                self.auth.register(bad, "supersecret1")
        with self.assertRaises(AuthError):
            self.auth.register("carol", "short")
        with self.assertRaises(AuthError):
            self.auth.register("carol", "x" * 129)

    def test_wrong_password_and_unknown_user_same_error(self):
        self.auth.register("alice", "supersecret1")
        for u, p in (("alice", "wrong-password"), ("nobody", "supersecret1")):
            with self.assertRaises(AuthError) as cm:
                self.auth.login(u, p)
            self.assertEqual(cm.exception.code, "INVALID_CREDENTIALS")

    def test_sql_injection_in_login_is_inert(self):
        self.auth.register("alice", "supersecret1")
        with self.assertRaises(AuthError):
            self.auth.login("alice' OR '1'='1", "x' OR '1'='1")
        self.assertEqual(self.db.list_usernames(), ["alice"])

    def test_logout_invalidates_token(self):
        self.auth.register("alice", "supersecret1")
        _, token = self.auth.login("alice", "supersecret1")
        self.auth.logout(token)
        self.assertIsNone(self.auth.verify_token(token))

    def test_expired_session(self):
        self.auth.register("alice", "supersecret1")
        self.auth.ttl = -1
        _, token = self.auth.login("alice", "supersecret1")
        self.assertIsNone(self.auth.verify_token(token))

    def test_garbage_tokens(self):
        for t in (None, "", "short", 123, "x" * 500):
            self.assertIsNone(self.auth.verify_token(t))

    def test_rate_limit_after_repeated_failures(self):
        self.auth.register("alice", "supersecret1")
        for _ in range(MAX_FAILS):
            with self.assertRaises(AuthError):
                self.auth.login("alice", "wrong-password")
        with self.assertRaises(AuthError) as cm:                      # even the right password is now refused
            self.auth.login("alice", "supersecret1")
        self.assertEqual(cm.exception.code, "TOO_MANY_ATTEMPTS")


if __name__ == "__main__":
    unittest.main()
