"""El oxígeno es peligroso cuando BAJA, no cuando sube.

Las demás variables alertan al subir (valor >= umbral). Para el oxígeno los
umbrales van en orden descendente (medio > alto > grave, p. ej. 19.5 > 19.0 >
18.0 % vol.) y la alerta se dispara cuando el valor cae a o por debajo de ellos.
Usa la API real con SQLite en memoria (create_all), sin mocks de la base.
"""
import base64
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import os
import unittest
import uuid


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


OXYGEN = {"variable": "oxigeno", "valor_medio": 19.5, "valor_alto": 19.0, "valor_grave": 18.0}
TEMPERATURE = {"variable": "temperatura", "valor_medio": 25.0, "valor_alto": 30.0, "valor_grave": 35.0}


class OxygenThresholdTests(unittest.TestCase):
    def setUp(self):
        self.client = api.app.test_client()
        api.limiter.reset()
        with api.app.app_context():
            api.db.drop_all()
            api.db.create_all()
            user = api.User(username="o2_operator", role="operador")
            user.set_password("o2-operator-password")
            api.db.session.add(user)
            api.db.session.commit()
            self.auth = {"Authorization": f"Bearer {api.generate_jwt_token(user)}"}

    def save(self, *items):
        return self.client.post("/api/umbrales", json=list(items), headers=self.auth)

    def post_reading(self, modulo, **values):
        payload = {
            "id_lectura": f"o2-{uuid.uuid4().hex[:12]}",
            "modulo": modulo,
            "hora": (datetime.now(timezone.utc) - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "temperatura": 24.0,
            "humedad": 55.0,
            "co2": 800,
            **values,
        }
        response = self.client.post(
            "/lecturas", json=payload,
            headers={"X-Ingest-Key": os.environ["INGEST_API_KEY"]},
        )
        self.assertEqual(response.status_code, 201, response.get_json())

    def alerts_for(self, modulo, tipo):
        with api.app.app_context():
            api.check_and_create_alerts()
            return [(a.prioridad, a.umbral) for a in
                    api.Alerta.query.filter_by(modulo=modulo, tipo=tipo).all()]

    def test_oxygen_thresholds_must_descend(self):
        self.assertEqual(self.save(OXYGEN).status_code, 200, self.save(OXYGEN).get_json())
        ascending = {**OXYGEN, "valor_medio": 18.0, "valor_grave": 19.5}
        response = self.save(ascending)
        self.assertEqual(response.status_code, 400)
        self.assertIn("medio", response.get_json()["error"])

    def test_rising_variables_still_must_ascend(self):
        self.assertEqual(self.save(TEMPERATURE).status_code, 200)
        descending = {**TEMPERATURE, "valor_medio": 35.0, "valor_grave": 25.0}
        self.assertEqual(self.save(descending).status_code, 400)

    def test_get_reports_the_direction_of_each_variable(self):
        self.save(OXYGEN, TEMPERATURE)
        rows = {r["variable"]: r for r in self.client.get("/api/umbrales", headers=self.auth).get_json()}
        self.assertEqual(rows["oxigeno"]["direccion"], "baja")
        self.assertEqual(rows["temperatura"]["direccion"], "sube")

    def test_low_oxygen_raises_alerts_by_severity(self):
        self.save(OXYGEN)
        self.post_reading("M1", oxigeno=20.9)   # aire normal
        self.post_reading("M2", oxigeno=18.8)   # por debajo del umbral alto
        self.post_reading("M3", oxigeno=17.5)   # por debajo del umbral grave
        self.assertEqual(self.alerts_for("M1", "oxigeno"), [])
        self.assertEqual(self.alerts_for("M2", "oxigeno"), [("warning", 19.0)])
        self.assertEqual(self.alerts_for("M3", "oxigeno"), [("critical", 18.0)])

    def test_high_oxygen_does_not_alert(self):
        self.save(OXYGEN)
        self.post_reading("M4", oxigeno=24.5)
        self.assertEqual(self.alerts_for("M4", "oxigeno"), [])

    def test_rising_variable_alerts_are_unchanged(self):
        self.save(TEMPERATURE)
        self.post_reading("M5", temperatura=36.0)
        self.assertEqual(self.alerts_for("M5", "temperatura"), [("critical", 35.0)])

    def test_default_thresholds_include_descending_oxygen(self):
        defaults = {d["variable"]: d for d in api.DEFAULT_UMBRALES}
        o2 = defaults["oxigeno"]
        self.assertGreater(o2["valor_medio"], o2["valor_alto"])
        self.assertGreater(o2["valor_alto"], o2["valor_grave"])
        for variable, d in defaults.items():
            if variable != "oxigeno":
                self.assertLess(d["valor_medio"], d["valor_alto"], variable)
                self.assertLess(d["valor_alto"], d["valor_grave"], variable)


if __name__ == "__main__":
    unittest.main()
