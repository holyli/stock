"""config 鉴权单测：口令哈希、会话 Cookie、CSRF、登录限流、无口令拒绝启动。"""

from __future__ import annotations

import unittest

from domains.config import auth


class AuthTests(unittest.TestCase):
    def setUp(self):
        self._fails = dict(auth._FAILS)
        self._key = auth._SESSION_KEY
        auth._FAILS = {}
        auth.LOGIN_FAIL_LIMIT = 5

    def tearDown(self):
        auth._FAILS = self._fails
        auth._SESSION_KEY = self._key

    # ---------- 口令 ----------
    def test_hash_and_verify(self):
        h = auth.hash_password("secret123")
        self.assertTrue(h.startswith("pbkdf2_sha256$"))
        self.assertTrue(auth.verify_password("secret123", h))
        self.assertFalse(auth.verify_password("wrong", h))
        self.assertFalse(auth.verify_password("", h))

    def test_hash_uses_random_salt(self):
        self.assertNotEqual(auth.hash_password("same"), auth.hash_password("same"))

    def test_verify_bad_format(self):
        for bad in ("", "x", "pbkdf2_sha256$1$zz$gg", "sha$x$y$z"):
            self.assertFalse(auth.verify_password("p", bad))

    def test_set_password_writes_env(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / ".env"
            with patch.object(auth.Path, "home", return_value=Path(d)):
                p = auth.set_password("mypassword")
            self.assertEqual(p, env)
            content = env.read_text(encoding="utf-8")
            self.assertIn(f"{auth.PASSWORD_ENV}=", content)
            self.assertNotIn("mypassword", content)

    def test_require_password_configured_rejects_missing(self):
        from unittest.mock import patch
        with patch.object(auth, "load_secret", return_value=None):
            with self.assertRaises(RuntimeError):
                auth.require_password_configured()

    def test_require_password_configured_accepts_valid(self):
        from unittest.mock import patch
        h = auth.hash_password("p")
        with patch.object(auth, "load_secret", return_value=h):
            self.assertEqual(auth.require_password_configured(), h)

    def test_require_password_rejects_bad_format(self):
        from unittest.mock import patch
        with patch.object(auth, "load_secret", return_value="bad"):
            with self.assertRaises(RuntimeError):
                auth.require_password_configured()

    # ---------- 会话 ----------
    def test_session_roundtrip(self):
        s = auth.issue_session()
        self.assertTrue(auth.verify_session(s))

    def test_session_tampered(self):
        s = auth.issue_session()
        self.assertFalse(auth.verify_session(s[:-1] + ("0" if s[-1] != "0" else "1")))
        self.assertFalse(auth.verify_session("garbage"))
        self.assertFalse(auth.verify_session(None))

    def test_session_expired(self):
        from unittest.mock import patch
        with patch.object(auth.time, "time", return_value=1000):
            s = auth.issue_session()
        with patch.object(auth.time, "time", return_value=1000 + auth.SESSION_TTL + 10):
            self.assertFalse(auth.verify_session(s))

    def test_session_key_rotation_invalidates(self):
        s = auth.issue_session()
        auth._SESSION_KEY = b"0" * 32
        self.assertFalse(auth.verify_session(s))

    # ---------- CSRF ----------
    def test_csrf_roundtrip(self):
        s = auth.issue_session()
        t = auth.csrf_token(s)
        self.assertTrue(auth.verify_csrf(s, t))
        self.assertFalse(auth.verify_csrf(s, None))
        self.assertFalse(auth.verify_csrf(s, "bad"))
        self.assertFalse(auth.verify_csrf(auth.issue_session(), t))

    # ---------- 限流 ----------
    def test_login_lockout_and_reset(self):
        ip = "1.2.3.4"
        for _ in range(auth.LOGIN_FAIL_LIMIT):
            auth.login_failed(ip)
        self.assertTrue(auth.is_locked(ip))
        auth.login_success(ip)
        self.assertFalse(auth.is_locked(ip))
        self.assertEqual(auth._FAILS.get(ip), None)

    def test_different_ip_independent(self):
        for _ in range(auth.LOGIN_FAIL_LIMIT):
            auth.login_failed("1.1.1.1")
        self.assertTrue(auth.is_locked("1.1.1.1"))
        self.assertFalse(auth.is_locked("2.2.2.2"))


if __name__ == "__main__":
    unittest.main()
