"""Administración de usuarios desde el tablero: alta con contraseña temporal,
desactivar/reactivar, restablecer contraseña y MFA. Solo admin.

Usa la API real con SQLite en memoria (create_all), sin mocks de la base.
"""
import base64
from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
import os
import unittest


def _test_value(name):
    """Valor de prueba de 32+ caracteres; no es un secreto real."""
    return f"test-{name}-0123456789-abcdef"


os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("FLASK_ENV", "testing")
for _var in ("SECRET_KEY", "INGEST_API_KEY", "SECURITY_EVENTS_API_KEY",
             "DASHBOARD_PROXY_KEY", "JWT_SECRET_KEY"):
    os.environ.setdefault(_var, _test_value(_var.lower().replace("_", "-")))
os.environ.setdefault(
    "MFA_ENCRYPTION_KEY",
    base64.urlsafe_b64encode(b"utc-timestamps-test-000000000000").decode("ascii"),
)

with redirect_stdout(StringIO()):
    from api_avicola import api


class UserAdminTests(unittest.TestCase):
    def setUp(self):
        self.client = api.app.test_client()
        api.limiter.reset()
        with api.app.app_context():
            api.db.drop_all()
            api.db.create_all()
            admin = api.User(username="boss", role="admin", mfa_enabled=True,
                             mfa_secret_encrypted="encrypted-test-secret", mfa_enrolled_at=datetime.utcnow())
            admin.set_password("boss-password-123")
            worker = api.User(username="worker", role="operador")
            worker.set_password("worker-password-1")
            api.db.session.add_all([admin, worker])
            api.db.session.commit()
            self.admin_id, self.worker_id = admin.id, worker.id
            self.admin = {"Authorization": f"Bearer {api.generate_jwt_token(admin, mfa_verified=True)}"}
            self.worker = {"Authorization": f"Bearer {api.generate_jwt_token(worker)}"}

    def login(self, username, password):
        return self.client.post("/api/login", json={"username": username, "password": password})

    def test_only_admin_can_manage_users(self):
        self.assertEqual(self.client.get("/api/users", headers=self.worker).status_code, 403)
        self.assertEqual(self.client.post("/api/users", json={"username": "x"}, headers=self.worker).status_code, 403)
        self.assertEqual(self.client.put(f"/api/user/{self.admin_id}/status", json={"active": False},
                                         headers=self.worker).status_code, 403)
        listed = self.client.get("/api/users", headers=self.admin)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual([u["username"] for u in listed.get_json()], ["boss", "worker"])

    def test_create_user_returns_a_working_temporary_password_once(self):
        res = self.client.post("/api/users", json={"username": "nuevo.op", "full_name": "Nuevo Operador",
                                                    "role": "operador", "email": "nuevo@example.mx"},
                               headers=self.admin)
        self.assertEqual(res.status_code, 201, res.get_json())
        temp = res.get_json()["temporary_password"]
        self.assertGreaterEqual(len(temp), 12)
        self.assertEqual(self.login("nuevo.op", temp).status_code, 200)
        listed = self.client.get("/api/users", headers=self.admin).get_json()
        self.assertNotIn("temporary_password", str(listed))
        with api.app.app_context():
            self.assertEqual(api.SecurityEvent.query.filter_by(event_type="privileged_action").count() >= 1, True)

    def test_create_user_validation(self):
        post = lambda body: self.client.post("/api/users", json=body, headers=self.admin)
        self.assertEqual(post({"username": "a b", "role": "visor"}).status_code, 400)
        self.assertEqual(post({"username": "valid_user", "role": "superadmin"}).status_code, 400)
        self.assertEqual(post({"username": "valid_user", "role": 7}).status_code, 400)
        self.assertEqual(post({"username": "Worker", "role": "visor"}).status_code, 409)

    def test_deactivated_user_cannot_sign_in_or_use_old_tokens(self):
        res = self.client.put(f"/api/user/{self.worker_id}/status", json={"active": False}, headers=self.admin)
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertFalse(res.get_json()["user"]["is_active"])
        self.assertEqual(self.login("worker", "worker-password-1").status_code, 403)
        self.assertEqual(self.client.get(f"/api/user/{self.worker_id}", headers=self.worker).status_code, 401)

        self.client.put(f"/api/user/{self.worker_id}/status", json={"active": True}, headers=self.admin)
        self.assertEqual(self.login("worker", "worker-password-1").status_code, 200)

    def test_admin_cannot_act_on_own_account(self):
        for method, path, body in (("put", "status", {"active": False}),
                                   ("post", "reset-password", None),
                                   ("post", "reset-mfa", None)):
            res = getattr(self.client, method)(f"/api/user/{self.admin_id}/{path}", json=body, headers=self.admin)
            self.assertEqual(res.status_code, 400, path)

    def test_reset_password_replaces_it_and_revokes_sessions(self):
        res = self.client.post(f"/api/user/{self.worker_id}/reset-password", headers=self.admin)
        self.assertEqual(res.status_code, 200)
        temp = res.get_json()["temporary_password"]
        self.assertEqual(self.login("worker", "worker-password-1").status_code, 401)
        self.assertEqual(self.login("worker", temp).status_code, 200)
        self.assertEqual(self.client.get(f"/api/user/{self.worker_id}", headers=self.worker).status_code, 401)

    def test_reset_mfa_forces_new_enrollment(self):
        with api.app.app_context():
            other = api.User(username="second_admin", role="admin", mfa_enabled=True,
                             mfa_secret_encrypted="x", mfa_enrolled_at=datetime.utcnow())
            other.set_password("second-admin-pass")
            api.db.session.add(other)
            api.db.session.commit()
            other_id = other.id
        res = self.client.post(f"/api/user/{other_id}/reset-mfa", headers=self.admin)
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.get_json()["user"]["mfa_enabled"])
        login = self.login("second_admin", "second-admin-pass")
        # 202: la contraseña es correcta pero falta volver a enrolar el TOTP.
        self.assertEqual(login.status_code, 202, login.get_json())
        self.assertTrue(login.get_json()["mfa_setup_required"])


if __name__ == "__main__":
    unittest.main()
