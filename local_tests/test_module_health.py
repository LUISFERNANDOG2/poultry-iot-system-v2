"""Salud de los módulos: el suscriptor reenvía status (LWT) y heartbeat a
POST /api/modulos/<M>/salud y el tablero la lee en GET /api/modulos.

Usa la API real con SQLite en memoria (create_all), sin mocks de la base.
"""
import base64
from contextlib import redirect_stdout
from io import StringIO
import json
import os
import unittest
from unittest import mock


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
    from api_avicola import mqtt_subscriber


class ModuleHealthApiTests(unittest.TestCase):
    def setUp(self):
        self.client = api.app.test_client()
        api.limiter.reset()
        with api.app.app_context():
            api.db.drop_all()
            api.db.create_all()
            viewer = api.User(username="health_viewer", role="visor")
            viewer.set_password("health-viewer-pass")
            api.db.session.add(viewer)
            api.db.session.commit()
            self.auth = {"Authorization": f"Bearer {api.generate_jwt_token(viewer)}"}
        self.ingest = {"X-Ingest-Key": os.environ["INGEST_API_KEY"]}

    def report(self, codigo, body, headers=None):
        return self.client.post(f"/api/modulos/{codigo}/salud", json=body,
                                headers=self.ingest if headers is None else headers)

    def health_of(self, codigo):
        modules = self.client.get("/api/modulos", headers=self.auth).get_json()
        return next(m["salud"] for m in modules if m["codigo"] == codigo)

    def test_requires_ingest_key(self):
        self.assertEqual(self.report("M1", {"status": "online"}, headers={}).status_code, 401)
        self.assertEqual(self.report("M1", {"status": "online"}, headers={"X-Ingest-Key": "wrong"}).status_code, 401)

    def test_heartbeat_creates_module_and_is_listed(self):
        res = self.report("M7", {"uptime_seconds": 3600, "rssi_dbm": -58})
        self.assertEqual(res.status_code, 200, res.get_json())
        health = self.health_of("M7")
        self.assertEqual((health["estado"], health["uptime_s"], health["rssi_dbm"]), ("online", 3600, -58))
        self.assertTrue(health["ultimo_latido"].endswith("Z"))

    def test_status_change_records_since(self):
        self.report("M2", {"status": "online"})
        first = self.health_of("M2")["estado_desde"]
        self.report("M2", {"status": "online"})      # sin cambio: misma fecha
        self.assertEqual(self.health_of("M2")["estado_desde"], first)
        self.report("M2", {"status": "offline"})
        self.assertEqual(self.health_of("M2")["estado"], "offline")

    def test_rejects_invalid_payloads(self):
        for body in ({"status": "dormido"}, {"rssi_dbm": 20}, {"rssi_dbm": -60.5},
                     {"rssi_dbm": True}, {"uptime_seconds": -1}, {}, {"otro": 1}):
            self.assertEqual(self.report("M1", body).status_code, 400, body)
        self.assertEqual(self.report("../x", {"status": "online"}).status_code, 404)
        self.assertEqual(self.report("modulo1", {"status": "online"}).status_code, 400)


class SubscriberHealthForwardingTests(unittest.TestCase):
    def setUp(self):
        while not mqtt_subscriber.node_health_queue.empty():
            mqtt_subscriber.node_health_queue.get_nowait()
            mqtt_subscriber.node_health_queue.task_done()

    def queued(self):
        items = []
        while not mqtt_subscriber.node_health_queue.empty():
            items.append(mqtt_subscriber.node_health_queue.get_nowait())
            mqtt_subscriber.node_health_queue.task_done()
        return items

    def test_status_and_heartbeat_are_forwarded(self):
        mqtt_subscriber.handle_node_status("sensor/modulo1/status", "online", retained=False)
        mqtt_subscriber.handle_node_heartbeat(
            "sensor/modulo1/heartbeat",
            json.dumps({"timestamp": "2026-12-01T20:00:00Z", "uptime_seconds": 120, "rssi_dbm": -61}),
        )
        self.assertEqual(self.queued(), [
            ("M1", {"status": "online"}),
            ("M1", {"uptime_seconds": 120, "rssi_dbm": -61}),
        ])

    def test_heartbeat_without_rssi_still_works(self):
        mqtt_subscriber.handle_node_heartbeat(
            "sensor/modulo2/heartbeat",
            json.dumps({"timestamp": "2026-12-01T20:00:00Z", "uptime_seconds": 30}),
        )
        self.assertEqual(self.queued(), [("M2", {"uptime_seconds": 30})])

    def test_invalid_rssi_is_rejected(self):
        # El rechazo también reporta un evento de seguridad; aquí no hay API.
        with mock.patch.object(mqtt_subscriber, "report_security_event", return_value=True) as report:
            mqtt_subscriber.handle_node_heartbeat(
                "sensor/modulo1/heartbeat",
                json.dumps({"timestamp": "2026-12-01T20:00:00Z", "uptime_seconds": 30, "rssi_dbm": 15}),
            )
        self.assertEqual(report.call_args.kwargs["reason"], "invalid_rssi")
        self.assertEqual(self.queued(), [])


if __name__ == "__main__":
    unittest.main()
