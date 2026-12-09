import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from http.client import HTTPException
import json
import logging
import math
import os
from pathlib import Path
import signal
import threading
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import psycopg2


LOGGER = logging.getLogger(__name__)
WEATHER_TIMEZONE = ZoneInfo("America/Denver")
MAX_AGE = timedelta(minutes=5)
FUTURE_TOLERANCE = timedelta(minutes=1)
MAX_RESPONSE_BYTES = 65536
API_TIMEOUT_SECONDS = 10
DEFAULT_TEMPERATURE_API_URL = "http://192.168.0.115:8000/sensors/outdoor/temperature"


@dataclass(frozen=True)
class Reading:
    observed_at: datetime
    source_updated_at: datetime
    weather_day: date
    temperature_f: float


def weather_day(observed_at):
    local = observed_at.astimezone(WEATHER_TIMEZONE)
    return local.date() - timedelta(days=1) if local.hour < 5 else local.date()


def parse_reading(data, now):
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("The observation time must include a timezone.")
    now = now.astimezone(UTC)
    if not isinstance(data, dict):
        raise ValueError("Temperature API must return a JSON object.")
    temperature = data.get("fahrenheit")
    if isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
        raise ValueError("Temperature API must return a numeric fahrenheit value.")
    try:
        temperature = float(temperature)
    except OverflowError as error:
        raise ValueError("Temperature must be finite.") from error
    if not math.isfinite(temperature):
        raise ValueError("Temperature must be finite.")
    measured_at = data.get("measured_at")
    if not isinstance(measured_at, str):
        raise ValueError("Temperature API must return a measured_at timestamp.")
    updated_at = datetime.fromisoformat(measured_at)
    if updated_at.tzinfo is None or updated_at.utcoffset() is None:
        raise ValueError("Temperature API measured_at must include a timezone.")
    updated_at = updated_at.astimezone(UTC)
    age = now - updated_at
    if age > MAX_AGE:
        raise ValueError(f"Temperature reading is stale: its timestamp is {age.total_seconds():.0f} seconds old.")
    if age < -FUTURE_TOLERANCE:
        raise ValueError("Temperature timestamp is more than one minute in the future.")
    return Reading(
        now.replace(second=0, microsecond=0), updated_at, weather_day(now), temperature,
    )


def read_weather(url):
    request = Request(url, headers={"Accept": "application/json", "Cache-Control": "no-cache"})
    with urlopen(request, timeout=API_TIMEOUT_SECONDS) as response:
        data = response.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise ValueError("Temperature API response exceeds 64 KiB.")
    return parse_reading(json.loads(data.decode("utf-8")), datetime.now(UTC))


def database_connection():
    return psycopg2.connect(
        dbname=os.environ["DATABASE_NAME"],
        user=os.environ["DATABASE_USER"],
        password=os.environ["DATABASE_PASSWORD"],
        host=os.environ["DATABASE_HOST"],
        port=os.getenv("DATABASE_PORT", "5432"),
        connect_timeout=10,
        application_name="kvwj-temperature-collector",
    )


def initialize_database(connection):
    with connection:
        with connection.cursor() as cursor:
            cursor.execute(Path(__file__).with_name("schema.sql").read_text(encoding="ascii"))


def store_reading(connection, reading):
    with connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO temperature_readings
                    (observed_at, source_updated_at, weather_day, temperature_f)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (observed_at) DO NOTHING
                RETURNING observed_at
                """,
                (reading.observed_at, reading.source_updated_at, reading.weather_day, reading.temperature_f),
            )
            if cursor.fetchone() is None:
                return False
            cursor.execute(
                """
                INSERT INTO temperature_daily
                    (weather_day, minimum_f, maximum_f, sample_count, first_observed_at, last_observed_at)
                VALUES (%s, %s, %s, 1, %s, %s)
                ON CONFLICT (weather_day) DO UPDATE SET
                    minimum_f = LEAST(temperature_daily.minimum_f, EXCLUDED.minimum_f),
                    maximum_f = GREATEST(temperature_daily.maximum_f, EXCLUDED.maximum_f),
                    sample_count = temperature_daily.sample_count + 1,
                    first_observed_at = LEAST(temperature_daily.first_observed_at, EXCLUDED.first_observed_at),
                    last_observed_at = GREATEST(temperature_daily.last_observed_at, EXCLUDED.last_observed_at)
                """,
                (
                    reading.weather_day, reading.temperature_f, reading.temperature_f,
                    reading.observed_at, reading.observed_at,
                ),
            )
    return True


def collect_once(url):
    reading = read_weather(url)
    with closing(database_connection()) as connection:
        inserted = store_reading(connection, reading)
    if inserted:
        LOGGER.info(
            "Recorded %.2f F for weather day %s at %s (source %s)",
            reading.temperature_f, reading.weather_day, reading.observed_at, reading.source_updated_at,
        )
    else:
        LOGGER.info("Minute %s already recorded; no changes.", reading.observed_at)


def run_collector(url, stop):
    while not stop.is_set():
        try:
            collect_once(url)
        except (OSError, UnicodeError, ValueError, HTTPException, psycopg2.Error):
            LOGGER.exception("Temperature sample failed; no reading recorded. Retrying next minute.")
        wait_seconds = 60 - datetime.now(UTC).timestamp() % 60
        stop.wait(wait_seconds)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Record KVWJ temperature readings and daily extremes.")
    parser.add_argument("command", choices=("init-db", "once", "run"), nargs="?", default="run")
    args = parser.parse_args()
    required = ("DATABASE_NAME", "DATABASE_USER", "DATABASE_PASSWORD", "DATABASE_HOST")
    missing = [key for key in required if not os.getenv(key)]
    if missing:
        parser.error("Missing configuration: " + ", ".join(missing))
    url = os.getenv("TEMPERATURE_API_URL", DEFAULT_TEMPERATURE_API_URL)
    if args.command == "init-db":
        with closing(database_connection()) as connection:
            initialize_database(connection)
        LOGGER.info("Temperature database tables initialized.")
    elif args.command == "once":
        collect_once(url)
    else:
        stop = threading.Event()
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, lambda *_: stop.set())
        LOGGER.info("Monitoring %s; weather days start at 05:00 America/Denver.", url)
        run_collector(url, stop)


if __name__ == "__main__":
    main()
