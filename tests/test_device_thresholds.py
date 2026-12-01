"""
Umbrales del cloud aplicados en el dispositivo y alerta de humedad.

- GET /api/v1/rooms/<sala>/thresholds devuelve lo que el Edge descargo.
- El puente USB arma la linea CFG que entiende el ESP32.
- La humedad abre alerta solo si el administrador configuro su umbral.
"""
import datetime
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "edge"))
sys.path.insert(0, str(ROOT / "tools"))
import aggregator
import config
from app import app
from models import Alert, MinuteAggregate, RoomThreshold, db, init_db
from serial_bridge import config_line

T0 = datetime.datetime(2099, 1, 1, 10, 0)


class DeviceThresholdsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        init_db(str(Path(self.temp.name) / "test.db"))
        self.minute = 0

    def tearDown(self):
        if not db.is_closed():
            db.close()
        self.temp.cleanup()

    def threshold(self, metric, warn, critical=None, minutes=1, room="sala-01"):
        with db.connection_context():
            RoomThreshold.create(room_id=room, metric=metric, warn_value=warn,
                                 critical_value=critical, sustained_minutes=minutes)

    def feed(self, rh, room="sala-01"):
        ts = T0 + datetime.timedelta(minutes=self.minute)
        self.minute += 1
        with db.connection_context():
            agg = MinuteAggregate.create(
                room_id=room, minute_key=ts.strftime("%Y-%m-%dT%H:%M"), ts=ts,
                laeq=40.0, ppd=5.0, rh_pct=rh, thermal_verdict="neutral")
            aggregator.evaluate_rules(agg)

    def humidity_alerts(self):
        with db.connection_context():
            return list(Alert.select().where(Alert.rule == "high_humidity"))

    # --- endpoint -------------------------------------------------------

    def test_endpoint_returns_only_the_room_thresholds(self):
        self.threshold("temp_c", 35, 40)
        self.threshold("rh_pct", 60, 70)
        self.threshold("laeq", 55, 65, room="sala-02")
        body = app.test_client().get("/api/v1/rooms/sala-01/thresholds").get_json()
        self.assertEqual("sala-01", body["room_id"])
        self.assertEqual({"rh_pct": [60, 70], "temp_c": [35, 40]},
                         {t["metric"]: [t["warn_value"], t["critical_value"]]
                          for t in body["thresholds"]})

    def test_room_without_thresholds_returns_an_empty_list(self):
        body = app.test_client().get("/api/v1/rooms/sala-09/thresholds").get_json()
        self.assertEqual([], body["thresholds"])

    # --- linea CFG ------------------------------------------------------

    def test_config_line_includes_temperature_humidity_and_noise(self):
        line = config_line([
            {"metric": "temp_c", "warn_value": 35, "critical_value": 40},
            {"metric": "rh_pct", "warn_value": 60, "critical_value": 70},
            {"metric": "laeq", "warn_value": 55, "critical_value": None},
            {"metric": "ppd", "warn_value": 20, "critical_value": 30},
        ])
        self.assertEqual("CFG laeq=55 rh_pct=60:70 temp_c=35:40", line)

    def test_no_device_metric_means_no_line(self):
        self.assertIsNone(config_line([{"metric": "ppd", "warn_value": 20}]))
        self.assertIsNone(config_line([]))

    # --- alerta de humedad ----------------------------------------------

    def test_humidity_without_threshold_never_opens_an_alert(self):
        with patch.object(config, "ALERT_CLOSE_MINUTES", 1):
            for _ in range(3):
                self.feed(90.0)
        self.assertEqual([], self.humidity_alerts())

    def test_humidity_above_threshold_for_the_minutes_opens_and_closes(self):
        self.threshold("rh_pct", 60, 70, minutes=2)
        self.feed(75.0)
        self.assertEqual([], self.humidity_alerts())
        self.feed(76.0)
        alerts = self.humidity_alerts()
        self.assertEqual(1, len(alerts))
        self.assertIsNone(alerts[0].closed_at)
        self.assertIn("60%", alerts[0].message)
        self.feed(50.0)
        self.feed(50.0)
        self.assertIsNotNone(self.humidity_alerts()[0].closed_at)


if __name__ == "__main__":
    unittest.main()
