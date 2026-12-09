from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
import os
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError
from uuid import uuid4

import psycopg2
from psycopg2 import sql

from temperature_collector import (
    Reading, WEATHER_TIMEZONE, collect_once, initialize_database, parse_reading, read_weather, run_collector,
    store_reading, weather_day,
)


class WeatherTests(unittest.TestCase):
    def setUp(self):
        self.url = "http://127.0.0.1:8000/sensors/outdoor/temperature"
        self.now = datetime(2026, 12, 5, 14, 25, 2, tzinfo=UTC)
        self.data = {"celsius": -0.5, "fahrenheit": 31.1, "measured_at": "2026-12-05T14:25:02Z"}

    def test_reads_fahrenheit_timestamp_and_utc_minute(self):
        reading = parse_reading(self.data, self.now)
        self.assertEqual(reading, Reading(
            self.now.replace(second=0), self.now, date(2026, 12, 5), 31.1,
        ))
        self.data.update(fahrenheit=-12.5, measured_at="2026-12-05T07:25:02-07:00")
        self.assertEqual(parse_reading(self.data, self.now).temperature_f, -12.5)
        self.assertEqual(parse_reading(self.data, self.now).source_updated_at, self.now)

    def test_five_am_boundary_and_previous_calendar_day(self):
        for value, expected in (
            ("2027-01-01T00:00:00", date(2026, 12, 31)),
            ("2027-01-01T04:59:59", date(2026, 12, 31)),
            ("2027-01-01T05:00:00", date(2027, 1, 1)),
            ("2027-01-01T23:59:59", date(2027, 1, 1)),
        ):
            with self.subTest(value=value):
                local = datetime.fromisoformat(value).replace(tzinfo=WEATHER_TIMEZONE)
                self.assertEqual(weather_day(local.astimezone(UTC)), expected)

    def test_weather_days_span_dst_changes(self):
        for day, expected_hours in ((date(2026, 3, 7), 23), (date(2026, 10, 31), 25)):
            with self.subTest(day=day):
                start = datetime.combine(day, datetime.min.time(), WEATHER_TIMEZONE).replace(hour=5)
                end = start + timedelta(days=1)
                self.assertEqual((end.astimezone(UTC) - start.astimezone(UTC)).total_seconds() / 3600, expected_hours)
                self.assertEqual(weather_day(end.astimezone(UTC) - timedelta(seconds=1)), day)
                self.assertEqual(weather_day(end), day + timedelta(days=1))

    def test_repeated_fall_hour_is_two_distinct_minutes(self):
        self.data["measured_at"] = "2026-11-01T07:30:00Z"
        first = parse_reading(self.data, datetime(2026, 11, 1, 7, 30, tzinfo=UTC))
        self.data["measured_at"] = "2026-11-01T08:30:00Z"
        second = parse_reading(self.data, datetime(2026, 11, 1, 8, 30, tzinfo=UTC))
        self.assertEqual(second.observed_at - first.observed_at, timedelta(hours=1))
        self.assertEqual(first.source_updated_at, first.observed_at)
        self.assertEqual(second.source_updated_at, second.observed_at)
        self.assertEqual(first.weather_day, date(2026, 10, 31))
        self.assertEqual(first.weather_day, second.weather_day)

    def test_freshness_boundary_and_future_clock_skew(self):
        self.assertEqual(parse_reading(self.data, self.now + timedelta(minutes=5)).temperature_f, 31.1)
        with self.assertRaisesRegex(ValueError, "stale"):
            parse_reading(self.data, self.now + timedelta(minutes=5, seconds=1))
        self.assertEqual(parse_reading(self.data, self.now - timedelta(minutes=1)).temperature_f, 31.1)
        with self.assertRaisesRegex(ValueError, "future"):
            parse_reading(self.data, self.now - timedelta(minutes=1, seconds=1))

    def test_invalid_input_is_rejected(self):
        for data in (
            None, [], {}, {"error": "Sensor unavailable"},
            {**self.data, "fahrenheit": None}, {**self.data, "fahrenheit": "31.1"},
            {**self.data, "fahrenheit": True}, {**self.data, "fahrenheit": float("nan")},
            {**self.data, "fahrenheit": float("inf")}, {**self.data, "fahrenheit": 10 ** 400},
            {**self.data, "measured_at": None}, {**self.data, "measured_at": "invalid"},
            {**self.data, "measured_at": "2026-12-05T14:25:02"},
        ):
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    parse_reading(data, self.now)

    def test_api_request_timeout_size_and_malformed_response(self):
        with patch("temperature_collector.urlopen") as open_url, patch("temperature_collector.datetime") as clock:
            response = open_url.return_value.__enter__.return_value
            response.read.return_value = json.dumps(self.data).encode()
            clock.now.return_value = self.now
            clock.fromisoformat = datetime.fromisoformat
            self.assertEqual(read_weather(self.url).temperature_f, 31.1)
            request = open_url.call_args.args[0]
            self.assertEqual(request.full_url, self.url)
            self.assertEqual(open_url.call_args.kwargs["timeout"], 10)
            self.assertEqual(response.read.call_args.args, (65537,))
            for body in (b"x" * 65537, b"not JSON", b'{"error": "missing sensor"}', b"\xff"):
                with self.subTest(body=body[:40]), self.assertRaises(ValueError):
                    response.read.return_value = body
                    read_weather(self.url)
            open_url.side_effect = URLError("unreachable")
            with self.assertRaises(URLError):
                read_weather(self.url)

    def test_sampling_recovers_after_a_failed_minute(self):
        stop = Mock()
        stop.is_set.side_effect = (False, False, True)
        with patch("temperature_collector.collect_once", side_effect=(ValueError("stale"), None)) as collect:
            with self.assertLogs("temperature_collector", level="ERROR") as logs:
                run_collector(self.url, stop)
        self.assertEqual(collect.call_count, 2)
        self.assertEqual(stop.wait.call_count, 2)
        self.assertIn("no reading recorded", logs.output[0])

    def test_bad_weather_never_opens_database(self):
        with patch("temperature_collector.database_connection") as connect, \
             patch("temperature_collector.read_weather", side_effect=ValueError("Stale API reading")):
            with self.assertRaises(ValueError):
                collect_once(self.url)
        connect.assert_not_called()


@unittest.skipUnless(os.getenv("TEMPERATURE_TEST_DSN"), "Requires a disposable PostgreSQL test database")
class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.dsn = os.environ["TEMPERATURE_TEST_DSN"]
        self.schema = "temperature_test_" + uuid4().hex
        self.admin = psycopg2.connect(self.dsn)
        self.addCleanup(self.admin.close)
        self.admin.autocommit = True
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addCleanup(self.drop_schema)
        self.connection = self.connect()
        self.addCleanup(self.connection.close)
        initialize_database(self.connection)

    def drop_schema(self):
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))

    def connect(self):
        connection = psycopg2.connect(self.dsn)
        with connection:
            with connection.cursor() as cursor:
                cursor.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema)))
        return connection

    def reading(self, timestamp, temperature):
        observed_at = datetime.fromisoformat(timestamp).astimezone(UTC)
        return Reading(observed_at, observed_at, weather_day(observed_at), temperature)

    def summaries(self):
        with self.connection.cursor() as cursor:
            cursor.execute("""
                SELECT weather_day, minimum_f, maximum_f, sample_count
                FROM temperature_daily ORDER BY weather_day
            """)
            return cursor.fetchall()

    def test_rollover_retains_history_and_duplicates_do_not_count(self):
        readings = [
            self.reading("2026-12-05T04:58:00-07:00", 30),
            self.reading("2026-12-05T04:59:00-07:00", 25),
            self.reading("2026-12-05T05:00:00-07:00", 31),
            self.reading("2026-12-06T00:00:00-07:00", 42),
            self.reading("2026-12-06T04:59:00-07:00", -2),
            self.reading("2026-12-06T05:00:00-07:00", 33),
        ]
        for reading in readings:
            self.assertTrue(store_reading(self.connection, reading))
        duplicate = self.reading("2026-12-05T04:58:00-07:00", 100)
        self.assertFalse(store_reading(self.connection, duplicate))
        initialize_database(self.connection)
        self.assertEqual(self.summaries(), [
            (date(2026, 12, 4), 25, 30, 2),
            (date(2026, 12, 5), -2, 42, 3),
            (date(2026, 12, 6), 33, 33, 1),
        ])
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM temperature_readings")
            self.assertEqual(cursor.fetchone()[0], 6)

    def test_failed_summary_rolls_back_minute_reading(self):
        with self.connection:
            with self.connection.cursor() as cursor:
                cursor.execute("ALTER TABLE temperature_daily ADD CHECK (sample_count < 2)")
        first = self.reading("2026-12-05T05:00:00-07:00", 33)
        second = self.reading("2026-12-05T05:01:00-07:00", 34)
        store_reading(self.connection, first)
        with self.assertRaises(psycopg2.IntegrityError):
            store_reading(self.connection, second)
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM temperature_readings")
            self.assertEqual(cursor.fetchone()[0], 1)
        self.assertEqual(self.summaries(), [(date(2026, 12, 5), 33, 33, 1)])

    def test_concurrent_samples_and_duplicate_minutes(self):
        readings = [self.reading(f"2026-12-05T05:{minute:02}:00-07:00", minute) for minute in range(10)]

        def insert(reading):
            with closing(self.connect()) as connection:
                return store_reading(connection, reading)

        with ThreadPoolExecutor(max_workers=4) as executor:
            inserted = list(executor.map(insert, readings + readings))
        self.assertEqual(sum(inserted), 10)
        self.assertEqual(self.summaries(), [(date(2026, 12, 5), 0, 9, 10)])


if __name__ == "__main__":
    unittest.main()
