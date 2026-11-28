"""US23 el testamento MQTT abre y cierra la alerta device_offline."""
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "edge"))
import aggregator
import mqtt_ingest
from models import Alert, Device, db, init_db


def msg(device, status):
    return SimpleNamespace(
        topic="comfort/site/device/{}/status".format(device),
        payload=status.encode())


class DeviceOfflineAlertCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        init_db(str(Path(self.temp.name) / "test.db"))
        Device.create(device_id="esp-1", room_id="sala-1")

    def tearDown(self):
        if not db.is_closed():
            db.close()
        self.temp.cleanup()

    def send(self, device, status):
        mqtt_ingest._handle_status(msg(device, status), lambda *_: None)

    def alerts(self):
        with db.connection_context():
            return list(Alert.select().where(Alert.rule == "device_offline"))

    def test_offline_opens_one_alert(self):
        self.send("esp-1", "offline")
        rows = self.alerts()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].room_id, "sala-1")
        self.assertEqual(rows[0].severity, "warning")
        self.assertIsNone(rows[0].closed_at)

    def test_duplicate_offline_does_not_duplicate(self):
        self.send("esp-1", "offline")
        self.send("esp-1", "offline")
        self.assertEqual(len(self.alerts()), 1)

    def test_online_closes_alert(self):
        self.send("esp-1", "offline")
        self.send("esp-1", "online")
        rows = self.alerts()
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0].closed_at)
        self.assertGreaterEqual(rows[0].closed_at, rows[0].opened_at)

    def test_online_without_alert_is_noop(self):
        self.send("esp-1", "online")
        self.assertEqual(self.alerts(), [])

    def test_reopens_after_close(self):
        self.send("esp-1", "offline")
        self.send("esp-1", "online")
        self.send("esp-1", "offline")
        self.assertEqual(len(self.alerts()), 2)

    def test_unknown_device_ignored(self):
        self.send("ghost", "offline")
        self.assertEqual(self.alerts(), [])

    def test_alert_event_payload(self):
        self.send("esp-1", "offline")
        event = aggregator.alert_event(self.alerts()[0])
        self.assertEqual(event["rule"], "device_offline")
        self.assertEqual(event["room_id"], "sala-1")
        self.assertEqual(event["severity"], "warning")
        self.assertEqual(event["message"],
                         "Device esp-1 disconnected (broker last will)")
        self.assertIsNone(event["closed_at"])
        self.send("esp-1", "online")
        self.assertIsNotNone(aggregator.alert_event(self.alerts()[0])["closed_at"])


if __name__ == "__main__":
    unittest.main()
