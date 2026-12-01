import datetime
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "edge"))
import config
import live
from app import app
from models import db, init_db


def telemetry(seq, ts, temp=31.2, rh=67.1, adc=0):
    return {"device_id": "esp32-sala-01", "room_id": "sala-01", "boot_id": "usb-1", "seq": seq,
            "ts": ts.strftime("%Y-%m-%dT%H:%M:%SZ"), "window_s": 2,
            "climate": {"temp_c": temp, "rh_pct": rh},
            "sensors": {"movement": True, "distance_cm": 155.894, "potentiometer": adc,
                        "button1": False, "button2": False, "button3": False}}


class LiveSamplesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        init_db(str(Path(self.tmp.name) / "edge.db"))
        live.reset()
        self.client = app.test_client()
        self.now = datetime.datetime.utcnow().replace(microsecond=0)

    def tearDown(self):
        db.close()
        self.tmp.cleanup()

    def test_the_bridge_sample_is_sent_once_with_the_site_and_room(self):
        self.assertEqual(201, self.client.post("/api/v1/telemetry", json=telemetry(1, self.now)).status_code)
        response = MagicMock()
        with patch.object(live.requests, "post", return_value=response) as post:
            self.assertEqual(1, live.send(log=lambda *_: None, now=self.now))
            self.assertEqual(0, live.send(log=lambda *_: None, now=self.now))
        body = post.call_args.kwargs["json"]
        self.assertEqual(config.SITE_CODE, body["site_code"])
        sample = body["samples"][0]
        self.assertEqual("sala-01", sample["room_code"])
        self.assertEqual(31.2, sample["temp_c"])
        self.assertEqual(67.1, sample["rh_pct"])
        self.assertEqual(30.0, sample["laeq"])
        self.assertEqual(155.89, sample["distance_cm"])
        self.assertTrue(sample["movement"])
        self.assertTrue(post.call_args.args[0].endswith("/live-samples"))

    def test_only_the_newest_sample_counts_and_an_old_one_is_not_live(self):
        live.record_telemetry(telemetry(2, self.now, temp=25), self.now)
        live.record_telemetry(telemetry(1, self.now, temp=20), self.now - datetime.timedelta(seconds=4))
        self.assertEqual(25, live.pending(self.now)[0]["temp_c"])
        later = self.now + datetime.timedelta(seconds=config.LIVE_MAX_AGE_S + 1)
        self.assertEqual([], live.pending(later))

    def test_a_failed_upload_is_retried_with_the_next_tick(self):
        live.record_telemetry(telemetry(1, self.now), self.now)
        with patch.object(live.requests, "post", side_effect=OSError("sin red")):
            self.assertEqual(0, live.send(log=lambda *_: None, now=self.now))
        with patch.object(live.requests, "post", return_value=MagicMock()):
            self.assertEqual(1, live.send(log=lambda *_: None, now=self.now))

    def test_the_live_url_follows_the_cloud_url(self):
        self.assertTrue(config.LIVE_URL.endswith("/api/v1/live-samples"))


if __name__ == "__main__":
    unittest.main()
