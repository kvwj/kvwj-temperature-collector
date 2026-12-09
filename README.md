# KVWJ temperature collector

A standalone temperature collector and companion DS18B20 sensor API for KVWJ.
The collector requests `http://192.168.0.115:8000/sensors/outdoor/temperature`
once per minute and stores Fahrenheit temperatures in the same PostgreSQL
database used by KVWJ Logs. It does not depend on Django or the PowerShell
script/weather HTML file, and does not change existing station tables.

## Weather days and retention

- A weather day starts at **5:00 a.m. America/Denver** and ends just before
  5:00 a.m. the next calendar day. Midnight through 4:59 a.m. belongs to the
  previous date. Daylight-saving changes naturally produce 23- or 25-hour days.
- `temperature_readings` keeps one row per observed UTC minute, including the
  source update time, temperature, and weather-day date. Historical readings
  are retained for future graphs; nothing is erased at 5:00 a.m.
- `temperature_daily` holds each day's minimum, maximum, sample count, and first
  and last observation times. A new day starts with its first successful sample.
  Summaries remain available indefinitely.
- The two tables are updated in one transaction. Duplicate attempts in the same
  minute do not overwrite readings or increment the daily count. Concurrent
  collectors cannot double-count a minute.
- Collection starts immediately, then aligns to minute boundaries. Slow reads or
  outages can leave gaps; missed minutes are not invented or backfilled. A day
  with no valid observations has no summary row, and highs/lows reflect only
  the samples actually collected.

One collector produces at most roughly **526,000 rows per year** (527,040 in
a leap year). Expect on the order of 100-200 MB per year with the supplied
indexes, depending on PostgreSQL overhead and maintenance. Backups and WAL
consume additional storage. Measure actual growth rather than treating this
estimate as a quota:

```sql
SELECT pg_size_pretty(pg_total_relation_size('temperature_readings'));
```

## Sensor API and timestamps

`temperature_api.py` is the sensor-host program, kept here alongside the
collector. It preserves the existing `/temperature`,
`/sensors/outdoor/temperature`, and `/sensors/indoor/temperature` routes,
sensor configuration, and temperature fields. Successful responses now include
`measured_at`, the UTC time immediately after a valid sensor read:

```json
{"celsius": -0.5, "fahrenheit": 31.1, "measured_at": "2026-12-09T04:58:40.332Z"}
```

The timestamp is generated only after a successful read (including any CRC
retries), not for errors or before waiting for the sensor lock. It represents
the API host's read-completion time; the sensor does not supply an independent
measurement clock. Existing consumers of `celsius` and `fahrenheit` can continue
using those fields. Error responses and `Cache-Control: no-store` are unchanged.

Deploy the API update to the sensor host **before** switching on the collector.
Back up the existing `/opt/temperature-api/temperature-api.py`, then install the
repository's `temperature_api.py` at that same path and restart its existing
service. Retain the service's current environment variables, arguments, owner,
and permissions; the deployment filename can keep its hyphen. No sensor-host
changes are performed automatically by this repository.

For manual execution on the sensor host:

```bash
OUTDOOR_SENSOR_ID=28-000000000001 INDOOR_SENSOR_ID=28-000000000002 \
  python3 temperature_api.py --host 0.0.0.0 --port 8000
```

Replace these example IDs with the actual sensor IDs. With no explicit sensor,
`/temperature` uses the first discovered `28-*/w1_slave`; `--sensor-file` overrides
that route. Named sensor routes use `OUTDOOR_SENSOR_ID` and `INDOOR_SENSOR_ID`.
Leave the default loopback binding unless LAN access is needed. This is an
unauthenticated HTTP API; restrict network access to trusted clients.

## Collector input validation

The collector uses the numeric `fahrenheit` field and requires `measured_at`
as an ISO 8601 timestamp with an explicit timezone. It records that value in
`temperature_readings.source_updated_at`, normalized to UTC. The observation
minute and weather day use the collector's clock after the HTTP response arrives.
UTC timestamps disambiguate repeated local times during daylight-saving changes.

Readings older than five minutes, timestamps more than one minute in the future,
non-finite/nonnumeric temperatures, malformed responses, HTTP errors, and network
failures are logged and skipped. Requests have a 10-second socket timeout and
responses are limited to 64 KiB. No HTML-file fallback or timestamp substitution
is used. The one-minute future tolerance allows minor clock skew; keep the API
host and collector host clocks synchronized.

## Deployment

Build the image from this directory:

```bash
docker build -t kvwj-temperature-collector .
cp .env.example .env
```

Fill in `.env` with the existing PostgreSQL database's connection settings.
Do not commit credentials. Prefer a dedicated database role; run `init-db` once
with a schema owner, then grant the collector `SELECT`, `INSERT` and `UPDATE`
on the two temperature tables plus `USAGE` on their schema. Runtime collection
does not need permission to alter tables or access the station's other tables.

Join the existing database's Docker network (replace `station-network` below).
Initialize only the new temperature tables; no existing data is deleted:

```bash
docker run --rm --network station-network --env-file .env \
  kvwj-temperature-collector init-db
```

Repeated initialization leaves existing temperature tables and data in place.
Future schema changes will need explicit migrations; `init-db` does not upgrade
an existing table layout.

Set `TEMPERATURE_API_URL` in `.env` if the sensor endpoint differs from the
default above. The container needs network access to both PostgreSQL and the
API host on port 8000. It needs no weather volume, SMB mount, privileged access,
or published web ports:

```bash
docker run -d --name kvwj-temperature-collector --restart unless-stopped \
  --network station-network --env-file .env \
  kvwj-temperature-collector
docker logs --tail 100 kvwj-temperature-collector
```

`once` performs one collection attempt and exits nonzero on failure, useful
for validating API access and the database before starting continuous work:

```bash
docker run --rm --network station-network --env-file .env \
  kvwj-temperature-collector once
```

Continuous collection logs each success, duplicate, or error to standard output/
error. Input and database failures are retried at the next minute, not stored as
zeroes or carried-forward temperatures. Startup configuration errors exit.
Monitor these logs and sample recency for outages. Configure Docker log rotation.

## Future KVWJ Logs integration

No web-app changes are required for collection. A future utility can read
`temperature_readings` by `weather_day`, ordered by `observed_at`, for daily
curves, and `temperature_daily` for historical highs/lows. Both timestamp columns
are PostgreSQL `timestamptz`; convert to America/Denver for display.

## Local development and tests

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -B -m unittest -v
```

Unit tests need no database. Integration tests run only when
`TEMPERATURE_TEST_DSN` is set. Use a disposable PostgreSQL database: tests create
and drop a uniquely named schema within it, never station tables.

```bash
TEMPERATURE_TEST_DSN='host=127.0.0.1 port=5433 dbname=temperature_test user=postgres' \
  .venv/bin/python -B -m unittest -v
```
