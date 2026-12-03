"""Reporte: mínimo, promedio, máximo y tiempo en cada nivel de umbral,
calculados en SQL sobre todas las lecturas del periodo (sin muestreo).

Usa la API real con SQLite en memoria (create_all), sin mocks de la base.
"""
import base64
from contextlib import redirect_stdout
from datetime import datetime, timedelta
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


class ReportSummaryTests(unittest.TestCase):
    def setUp(self):
        self.client = api.app.test_client()
        api.limiter.reset()
        with api.app.app_context():
            api.db.drop_all()
            api.db.create_all()
            viewer = api.User(username="report_viewer", role="visor")
            viewer.set_password("report-viewer-pass")
            api.db.session.add(viewer)
            api.db.session.add_all([
                api.Umbral(variable="temperatura", valor_medio=25, valor_alto=30, valor_grave=35),
                api.Umbral(variable="oxigeno", valor_medio=19.5, valor_alto=19.0, valor_grave=18.0),
            ])
            now = datetime.utcnow()
            # 4 lecturas recientes de M1 (una en cada nivel) y una vieja de 3 días.
            for i, (t, o2) in enumerate([(20, 20.9), (26, 19.4), (31, 18.9), (36, 17.5)]):
                api.db.session.add(api.Lectura(id_lectura=f"r{i}", modulo="M1", hora=now - timedelta(hours=i + 1),
                                               temperatura=t, humedad=50, co2=800, oxigeno=o2))
            api.db.session.add(api.Lectura(id_lectura="old", modulo="M1", hora=now - timedelta(days=3),
                                           temperatura=99, humedad=50, co2=800))
            api.db.session.add(api.Lectura(id_lectura="m2", modulo="M2", hora=now - timedelta(hours=1),
                                           temperatura=10, humedad=50, co2=800))
            api.db.session.add(api.Alerta(tipo="temperatura", prioridad="critical", mensaje="x", modulo="M1",
                                          timestamp=now - timedelta(hours=2)))
            api.db.session.commit()
            self.auth = {"Authorization": f"Bearer {api.generate_jwt_token(viewer)}"}

    def summary(self, **params):
        res = self.client.get("/api/report/summary", query_string=params, headers=self.auth)
        self.assertEqual(res.status_code, 200, res.get_json())
        return res.get_json()

    def test_stats_cover_every_reading_in_range(self):
        data = self.summary(range="24h", house="M1")
        temp = data["variables"]["temperatura"]
        self.assertEqual((temp["n"], temp["min"], temp["max"]), (4, 20.0, 36.0))
        self.assertAlmostEqual(temp["avg"], 28.25)
        self.assertEqual(data["readings"], 4)
        self.assertEqual(data["alerts"], {"critical": 1, "warning": 0})

    def test_states_follow_threshold_direction(self):
        data = self.summary(range="24h", house="M1")
        self.assertEqual(data["variables"]["temperatura"]["states"], {"ok": 1, "warn": 1, "serious": 1, "crit": 1})
        # Oxígeno: el riesgo es que baje (19.4 = precaución, 18.9 = peligro, 17.5 = crítico).
        self.assertEqual(data["variables"]["oxigeno"]["states"], {"ok": 1, "warn": 1, "serious": 1, "crit": 1})
        self.assertIsNone(data["variables"]["humedad"]["states"])  # sin umbral configurado

    def test_all_modules_and_wider_range(self):
        self.assertEqual(self.summary(range="24h", house="all")["readings"], 5)
        self.assertEqual(self.summary(range="7d", house="M1")["variables"]["temperatura"]["max"], 99.0)

    def test_rejects_unknown_range_and_requires_auth(self):
        self.assertEqual(self.client.get("/api/report/summary?range=5y", headers=self.auth).status_code, 400)
        self.assertEqual(self.client.get("/api/report/summary?range=24h").status_code, 401)


if __name__ == "__main__":
    unittest.main()
