"""Duración absoluta de la sesión del tablero.

Antes, al cumplirse la hora el navegador mandaba al login, el login veía la
sesión todavía válida (Flask-Login renovaba la cookie) y regresaba al
tablero, en bucle, hasta que el límite de peticiones del login respondía 429.
"""
import base64
from contextlib import redirect_stdout
from io import StringIO
import os
import time
import unittest


os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["FLASK_ENV"] = "testing"
os.environ["SECRET_KEY"] = "test-secret-key-0123456789-abcdef"
os.environ["INGEST_API_KEY"] = "test-ingest-key-0123456789-abcdef"
os.environ["SECURITY_EVENTS_API_KEY"] = (
    "test-security-events-key-0123456789-abcdef"
)
os.environ["DASHBOARD_PROXY_KEY"] = (
    "test-dashboard-proxy-key-0123456789-abcdef"
)
os.environ["JWT_SECRET_KEY"] = "test-jwt-secret-key-0123456789-abcdef"
os.environ["MFA_ENCRYPTION_KEY"] = base64.urlsafe_b64encode(
    b"container-hardening-test-key-000"
).decode("ascii")

with redirect_stdout(StringIO()):
    from dashboard_avicola import dashboard


LIFETIME_S = dashboard.dashboard_session_expires_minutes * 60


class SessionExpiryTests(unittest.TestCase):
    def setUp(self):
        dashboard.limiter.reset()
        self.client = dashboard.app.test_client()
        with dashboard.app.app_context():
            dashboard.db.drop_all()
            dashboard.db.create_all()
            user = dashboard.User(username="visor1", role="visor",
                                  full_name="Visor")
            user.set_password("visor-password-123")
            dashboard.db.session.add(user)
            dashboard.db.session.commit()
            self.user_key = user.get_id()

    def sign_in(self, login_at):
        with self.client.session_transaction() as sess:
            sess["_user_id"] = self.user_key
            sess["_fresh"] = True
            if login_at is not None:
                sess["login_at"] = login_at
            sess.permanent = True

    def test_live_session_opens_the_dashboard(self):
        self.sign_in(int(time.time()) - 60)
        res = self.client.get("/dashboard")
        self.assertEqual(res.status_code, 200)

    def test_remaining_time_is_sent_as_a_duration(self):
        self.sign_in(int(time.time()) - 60)
        with dashboard.app.test_request_context():
            from flask import session
            session["login_at"] = int(time.time()) - 60
            data = dashboard.serialize_dashboard_user(
                dashboard.db.session.get(dashboard.User, 1))
        left = data["session_expires_in_ms"]
        self.assertGreater(left, (LIFETIME_S - 70) * 1000)
        self.assertLessEqual(left, (LIFETIME_S - 60) * 1000)
        self.assertNotIn("session_expires_at", data)

    def test_expired_session_goes_to_login_once_and_login_does_not_bounce_back(self):
        self.sign_in(int(time.time()) - LIFETIME_S - 1)
        res = self.client.get("/dashboard")
        self.assertEqual(res.status_code, 302)
        self.assertIn("/login?reason=session-expired", res.headers["Location"])
        # El login ya no regresa al tablero: muestra el formulario.
        res = self.client.get("/login?reason=session-expired")
        self.assertEqual(res.status_code, 200)
        res = self.client.get("/dashboard")
        self.assertEqual(res.status_code, 302)
        self.assertNotIn("reason=session-expired", res.headers["Location"])

    def test_login_page_with_an_expired_session_shows_the_form(self):
        self.sign_in(int(time.time()) - LIFETIME_S - 1)
        res = self.client.get("/login?reason=session-expired")
        self.assertEqual(res.status_code, 200)

    def test_expired_session_gets_401_from_dashboard_api(self):
        self.sign_in(int(time.time()) - LIFETIME_S - 1)
        res = self.client.get("/api/umbrales")
        self.assertEqual(res.status_code, 401)

    def test_session_without_login_time_is_treated_as_expired(self):
        self.sign_in(None)
        res = self.client.get("/dashboard")
        self.assertEqual(res.status_code, 302)
        self.assertIn("/login", res.headers["Location"])


if __name__ == "__main__":
    unittest.main()
