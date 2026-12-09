CREATE TABLE IF NOT EXISTS temperature_readings (
    observed_at timestamptz PRIMARY KEY,
    source_updated_at timestamptz NOT NULL,
    weather_day date NOT NULL,
    temperature_f double precision NOT NULL,
    CHECK (observed_at = date_trunc('minute', observed_at)),
    CHECK (temperature_f > '-Infinity'::double precision AND temperature_f < 'Infinity'::double precision)
);

CREATE INDEX IF NOT EXISTS temperature_readings_weather_day_observed_at_idx
    ON temperature_readings (weather_day, observed_at);

CREATE TABLE IF NOT EXISTS temperature_daily (
    weather_day date PRIMARY KEY,
    minimum_f double precision NOT NULL,
    maximum_f double precision NOT NULL,
    sample_count integer NOT NULL CHECK (sample_count > 0),
    first_observed_at timestamptz NOT NULL,
    last_observed_at timestamptz NOT NULL,
    CHECK (minimum_f > '-Infinity'::double precision AND maximum_f < 'Infinity'::double precision),
    CHECK (minimum_f <= maximum_f),
    CHECK (first_observed_at <= last_observed_at)
);
