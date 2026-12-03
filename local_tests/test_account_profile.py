"""Página "Mi cuenta": foto de perfil, datos de contacto, contraseña y
actividad reciente.

Usa la API real con SQLite en memoria (create_all), sin mocks de la base.
"""
import base64
from contextlib import redirect_stdout
from io import BytesIO, StringIO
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

from PIL import Image  # noqa: E402

PASSWORD = "operator-password-1"


def image_bytes(fmt="PNG", size=(400, 300), mode="RGBA", exif=False):
    img = Image.new(mode, size, (200, 30, 30, 128) if mode == "RGBA" else (200, 30, 30))
    out = BytesIO()
    kwargs = {}
    if exif:
        ex = Image.Exif()
        ex[0x010F] = "CameraMaker"        # Make
        ex[0x8825] = {2: (19.0, 26.0, 0.0)}  # GPSInfo
        kwargs["exif"] = ex.tobytes()
    img.save(out, format=fmt, **kwargs)
    return out.getvalue()


class AccountProfileTests(unittest.TestCase):
    def setUp(self):
        self.client = api.app.test_client()
        api.limiter.reset()
        with api.app.app_context():
            api.db.drop_all()
            api.db.create_all()
            me = api.User(username="account_operator", role="operador")
            me.set_password(PASSWORD)
            other = api.User(username="account_other", role="visor")
            other.set_password("other-password-123")
            api.db.session.add_all([me, other])
            api.db.session.commit()
            self.me_id, self.other_id = me.id, other.id
            self.auth = {"Authorization": f"Bearer {api.generate_jwt_token(me)}"}
            self.other_auth = {"Authorization": f"Bearer {api.generate_jwt_token(other)}"}

    def upload(self, data, user_id=None, auth=None, name="foto.png"):
        return self.client.put(
            f"/api/user/{user_id or self.me_id}/avatar",
            data={"avatar": (BytesIO(data), name)},
            content_type="multipart/form-data",
            headers=auth or self.auth,
        )

    # ----- foto de perfil -----
    def test_avatar_is_square_jpeg_without_metadata(self):
        res = self.upload(image_bytes("JPEG", (640, 480), "RGB", exif=True), name="x.jpg")
        self.assertEqual(res.status_code, 200, res.get_json())
        url = res.get_json()["profile_image_url"]
        self.assertTrue(url.startswith(f"/api/user/{self.me_id}/avatar?v="))

        got = self.client.get(url, headers=self.other_auth)
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.mimetype, "image/jpeg")
        self.assertEqual(got.headers["X-Content-Type-Options"], "nosniff")
        with Image.open(BytesIO(got.data)) as img:
            self.assertEqual(img.size, (256, 256))
            self.assertEqual(img.format, "JPEG")
            self.assertEqual(len(img.getexif()), 0, "no debe conservar EXIF/GPS")

    def test_transparent_png_is_flattened(self):
        res = self.upload(image_bytes("PNG", (300, 500), "RGBA"))
        self.assertEqual(res.status_code, 200, res.get_json())

    def test_rejects_files_that_are_not_allowed_images(self):
        self.assertEqual(self.upload(b"not an image at all", name="x.png").status_code, 400)
        gif = BytesIO()
        Image.new("RGB", (100, 100)).save(gif, format="GIF")
        self.assertEqual(self.upload(gif.getvalue(), name="x.gif").status_code, 400)
        self.assertEqual(self.upload(image_bytes("PNG", (40, 40), "RGB")).status_code, 400)

    def test_rejects_uploads_over_5_mb(self):
        res = self.upload(b"\x89PNG" + b"0" * (5 * 1024 * 1024 + 10))
        self.assertEqual(res.status_code, 413)

    def test_only_the_owner_can_change_the_photo(self):
        res = self.upload(image_bytes(), user_id=self.other_id)
        self.assertEqual(res.status_code, 403)
        res = self.client.delete(f"/api/user/{self.other_id}/avatar", headers=self.auth)
        self.assertEqual(res.status_code, 403)

    def test_delete_photo(self):
        self.upload(image_bytes())
        res = self.client.delete(f"/api/user/{self.me_id}/avatar", headers=self.auth)
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.get_json()["profile_image_url"])
        self.assertEqual(self.client.get(f"/api/user/{self.me_id}/avatar", headers=self.auth).status_code, 404)

    def test_profile_image_url_cannot_be_set_by_hand(self):
        res = self.client.put(f"/api/user/{self.me_id}", json={"profile_image_url": "https://evil.example/x.png"},
                              headers=self.auth)
        self.assertEqual(res.status_code, 400)

    # ----- datos de contacto -----
    def test_email_and_phone_are_validated(self):
        put = lambda body: self.client.put(f"/api/user/{self.me_id}", json=body, headers=self.auth)
        self.assertEqual(put({"email": "no-es-correo"}).status_code, 400)
        self.assertEqual(put({"phone": "abc"}).status_code, 400)
        self.assertEqual(put({"email": "luis@example.mx", "phone": "+52 442 123 4567"}).status_code, 200)
        data = self.client.get(f"/api/user/{self.me_id}", headers=self.auth).get_json()
        self.assertEqual((data["email"], data["phone"]), ("luis@example.mx", "+52 442 123 4567"))
        self.assertEqual(put({"email": ""}).status_code, 200)
        self.assertIsNone(self.client.get(f"/api/user/{self.me_id}", headers=self.auth).get_json()["email"])

    # ----- contraseña -----
    def change_password(self, current, new, user_id=None):
        return self.client.put(f"/api/user/{user_id or self.me_id}/password",
                               json={"current_password": current, "new_password": new}, headers=self.auth)

    def test_password_change_requires_current_password(self):
        res = self.change_password("wrong-password-xx", "a-brand-new-password")
        self.assertEqual(res.status_code, 400)
        with api.app.app_context():
            events = api.SecurityEvent.query.filter_by(event_type="password_change_failed").count()
        self.assertEqual(events, 1)

    def test_password_policy_applies(self):
        self.assertEqual(self.change_password(PASSWORD, "short").status_code, 400)
        self.assertEqual(self.change_password(PASSWORD, "account_operator").status_code, 400)
        self.assertEqual(self.change_password(PASSWORD, PASSWORD).status_code, 400)

    def test_password_change_revokes_existing_tokens(self):
        res = self.change_password(PASSWORD, "a-brand-new-password")
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertTrue(res.get_json()["reauth_required"])
        # El token emitido antes del cambio ya no sirve.
        self.assertEqual(self.client.get(f"/api/user/{self.me_id}", headers=self.auth).status_code, 401)
        # La contraseña nueva sí, y la vieja no.
        ok = self.client.post("/api/login", json={"username": "account_operator", "password": "a-brand-new-password"})
        self.assertEqual(ok.status_code, 200, ok.get_json())
        bad = self.client.post("/api/login", json={"username": "account_operator", "password": PASSWORD})
        self.assertEqual(bad.status_code, 401)

    def test_cannot_change_someone_elses_password(self):
        self.assertEqual(self.change_password(PASSWORD, "a-brand-new-password", user_id=self.other_id).status_code, 403)

    # ----- actividad -----
    def test_login_is_recorded_and_listed_in_activity(self):
        self.client.post("/api/login", json={"username": "account_operator", "password": "nope-nope-nope"})
        ok = self.client.post("/api/login", json={"username": "account_operator", "password": PASSWORD})
        self.assertEqual(ok.status_code, 200, ok.get_json())
        token = ok.get_json()["access_token"]
        auth = {"Authorization": f"Bearer {token}"}

        me = self.client.get(f"/api/user/{self.me_id}", headers=auth).get_json()
        self.assertIsNotNone(me["last_login_at"])

        activity = self.client.get(f"/api/user/{self.me_id}/activity", headers=auth).get_json()
        types = [e["event_type"] for e in activity]
        self.assertEqual(types[0], "login_succeeded")
        self.assertIn("login_failed", types)

    def test_activity_is_private(self):
        res = self.client.get(f"/api/user/{self.me_id}/activity", headers=self.other_auth)
        self.assertEqual(res.status_code, 403)


if __name__ == "__main__":
    unittest.main()
