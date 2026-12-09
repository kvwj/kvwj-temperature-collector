from datetime import datetime, timezone
from functools import partial
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import urlopen

from temperature_api import TemperatureHandler, read_temperature
from temperature_collector import read_weather


class TemperatureAPITests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.sensor = Path(directory.name) / "w1_slave"
        self.sensor.write_text("00 00 00 : crc=00 YES\n00 00 00 t=-500\n", encoding="ascii")

    def start_server(self, include_indoor=False):
        named_sensor_files = {"/sensors/outdoor/temperature": self.sensor}
        if include_indoor:
            named_sensor_files["/sensors/indoor/temperature"] = self.sensor
        handler = partial(
            TemperatureHandler, sensor_file=self.sensor,
            named_sensor_files=named_sensor_files,
        )
        log_patch = patch.object(TemperatureHandler, "log_message")
        log_patch.start()
        self.addCleanup(log_patch.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def cleanup():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(cleanup)
        return f"http://127.0.0.1:{server.server_port}"

    def test_successful_read_keeps_values_and_adds_utc_measurement_time(self):
        before = datetime.now(timezone.utc)
        reading = read_temperature(self.sensor)
        after = datetime.now(timezone.utc)
        self.assertEqual(reading["celsius"], -0.5)
        self.assertEqual(reading["fahrenheit"], 31.1)
        self.assertTrue(reading["measured_at"].endswith("Z"))
        measured_at = datetime.fromisoformat(reading["measured_at"])
        self.assertLessEqual(before.replace(microsecond=0), measured_at)
        self.assertLessEqual(measured_at, after)

    def test_timestamp_is_generated_only_after_successful_retry(self):
        sensor = Mock()
        sensor.read_text.side_effect = (
            "00 : crc=00 NO\n00 t=-500\n",
            "00 : crc=00 YES\n00 t=-500\n",
        )
        with patch("temperature_api.time.sleep") as sleep, patch("temperature_api.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 9, 5, 0, tzinfo=timezone.utc)
            reading = read_temperature(sensor)
        self.assertEqual(reading["measured_at"], "2026-12-09T05:00:00.000Z")
        clock.now.assert_called_once_with(timezone.utc)
        sleep.assert_called_once_with(0.2)

    def test_http_endpoints_preserve_fields_and_prevent_caching(self):
        url = self.start_server(include_indoor=True)
        for endpoint in ("/temperature", "/sensors/outdoor/temperature?test=1", "/sensors/indoor/temperature"):
            with self.subTest(endpoint=endpoint), urlopen(url + endpoint, timeout=5) as response:
                body = response.read()
                data = json.loads(body)
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(int(response.headers["Content-Length"]), len(body))
                self.assertEqual((data["celsius"], data["fahrenheit"]), (-0.5, 31.1))
                self.assertIsNotNone(datetime.fromisoformat(data["measured_at"]).utcoffset())

    def test_http_failures_do_not_return_a_measurement_timestamp(self):
        url = self.start_server()
        self.sensor.write_text("00 : crc=00 YES\n00 t=invalid\n", encoding="ascii")
        for endpoint, expected in (
            ("/sensors/outdoor/temperature", 503),
            ("/sensors/indoor/temperature", 503),
            ("/unknown", 404),
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(HTTPError) as error:
                urlopen(url + endpoint, timeout=5)
            with error.exception as response:
                self.assertEqual(response.code, expected)
                data = json.loads(response.read())
                self.assertIn("error", data)
                self.assertNotIn("measured_at", data)

    def test_collector_accepts_real_api_response_without_hardware(self):
        url = self.start_server()
        reading = read_weather(url + "/sensors/outdoor/temperature")
        self.assertEqual(reading.temperature_f, 31.1)
        self.assertEqual(reading.observed_at.second, 0)
        self.assertLessEqual(
            abs((datetime.now(timezone.utc) - reading.source_updated_at).total_seconds()), 5,
        )


if __name__ == "__main__":
    unittest.main()
