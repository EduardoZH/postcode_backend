"""B09 — metering channels, reading history, periods, tariff versions and D07 data."""

from alembic import op

revision = "0006_metering"
down_revision = "0005_directories"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    -- Equipment card for both metering channels and equipment without a channel.
    -- A channel adds a meters row whose meter_id is also this card's id.
    CREATE TABLE equipment (
      id text PRIMARY KEY CHECK (btrim(id) <> ''),
      office_id text NOT NULL REFERENCES offices(office_id),
      kind text NOT NULL CHECK (btrim(kind) <> ''),
      serial text NOT NULL DEFAULT '',
      valid_from date NOT NULL,
      valid_to date,
      next_service_date date,
      previous_meter_id text REFERENCES equipment(id),
      replacement_meter_id text REFERENCES equipment(id),
      version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
      custom jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(custom) = 'object'),
      created_at timestamptz NOT NULL DEFAULT now(),
      updated_at timestamptz NOT NULL DEFAULT now(),
      UNIQUE (id, office_id),
      CHECK (valid_to IS NULL OR valid_to >= valid_from),
      CHECK (previous_meter_id IS NULL OR previous_meter_id <> id),
      CHECK (replacement_meter_id IS NULL OR replacement_meter_id <> id)
    );
    CREATE INDEX equipment_office_idx ON equipment(office_id, id);
    CREATE INDEX equipment_kind_idx ON equipment(office_id, kind, id);

    -- Channels keep the seven meters.csv fields. resource is the stable resource
    -- dictionary ID; its code is the original CSV token.
    CREATE TABLE meters (
      meter_id text PRIMARY KEY REFERENCES equipment(id),
      office_id text NOT NULL,
      resource text NOT NULL REFERENCES dictionary_items(id),
      unit text NOT NULL CHECK (btrim(unit) <> ''),
      serial text NOT NULL DEFAULT '',
      installed_at date NOT NULL,
      initial_value numeric NOT NULL
        CHECK (initial_value NOT IN ('NaN'::numeric, 'Infinity'::numeric,
          '-Infinity'::numeric)),
      tariff_band text NOT NULL DEFAULT 'default' CHECK (btrim(tariff_band) <> ''),
      created_at timestamptz NOT NULL DEFAULT now(),
      FOREIGN KEY (meter_id, office_id) REFERENCES equipment(id, office_id)
    );
    CREATE INDEX meters_office_resource_idx ON meters(office_id, resource, meter_id);
    CREATE INDEX meters_resource_band_idx ON meters(resource, tariff_band);

    -- Reading revisions: the natural source key (meter_id, reading_date) is shared by
    -- every revision of one logical reading_id; one revision is active at a time.
    CREATE TABLE readings (
      id text PRIMARY KEY CHECK (btrim(id) <> ''),
      reading_id text NOT NULL CHECK (btrim(reading_id) <> ''),
      revision_no integer NOT NULL CHECK (revision_no >= 1),
      supersedes_id text REFERENCES readings(id),
      meter_id text NOT NULL REFERENCES meters(meter_id),
      reading_date date NOT NULL,
      value numeric NOT NULL
        CHECK (value NOT IN ('NaN'::numeric, 'Infinity'::numeric, '-Infinity'::numeric)),
      source text NOT NULL
        CHECK (source IN ('synthetic','manual','import','commission','retire','demo')),
      status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','superseded')),
      author_id text REFERENCES users(id),
      photo_id text,
      is_baseline boolean NOT NULL DEFAULT false,
      is_final boolean NOT NULL DEFAULT false,
      custom jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(custom) = 'object'),
      created_at timestamptz NOT NULL DEFAULT now(),
      UNIQUE (reading_id, revision_no),
      CHECK (NOT (is_baseline AND is_final))
    );
    CREATE UNIQUE INDEX readings_active_logical_idx ON readings(reading_id)
      WHERE status = 'active';
    CREATE UNIQUE INDEX readings_active_meter_date_idx ON readings(meter_id, reading_date)
      WHERE status = 'active';
    CREATE UNIQUE INDEX readings_one_baseline_idx ON readings(meter_id)
      WHERE is_baseline AND status = 'active';
    CREATE UNIQUE INDEX readings_one_final_idx ON readings(meter_id)
      WHERE is_final AND status = 'active';
    CREATE INDEX readings_meter_date_idx ON readings(meter_id, reading_date, revision_no);
    CREATE INDEX readings_supersedes_idx ON readings(supersedes_id);

    -- Open/closed month per office. Lazy creation returns one stable row per pair.
    CREATE TABLE reading_periods (
      id text PRIMARY KEY CHECK (btrim(id) <> ''),
      office_id text NOT NULL REFERENCES offices(office_id),
      month date NOT NULL CHECK (EXTRACT(DAY FROM month) = 1),
      status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed')),
      version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
      closed_at timestamptz,
      closed_by text REFERENCES users(id),
      created_at timestamptz NOT NULL DEFAULT now(),
      updated_at timestamptz NOT NULL DEFAULT now(),
      UNIQUE (office_id, month)
    );
    CREATE INDEX reading_periods_office_month_idx ON reading_periods(office_id, month);

    -- Versioned tariff lines. Valid from a day until the next version's day (exclusive).
    CREATE TABLE tariffs (
      id text PRIMARY KEY CHECK (btrim(id) <> ''),
      region_code integer NOT NULL REFERENCES regions(region_code),
      resource text NOT NULL REFERENCES dictionary_items(id),
      price numeric NOT NULL
        CHECK (price >= 0 AND price NOT IN ('NaN'::numeric, 'Infinity'::numeric,
          '-Infinity'::numeric)),
      unit text NOT NULL CHECK (btrim(unit) <> ''),
      valid_from date NOT NULL,
      reason text NOT NULL DEFAULT '',
      tariff_band text NOT NULL DEFAULT 'default' CHECK (btrim(tariff_band) <> ''),
      version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
      created_at timestamptz NOT NULL DEFAULT now(),
      UNIQUE (region_code, resource, tariff_band, valid_from)
    );
    CREATE INDEX tariffs_lookup_idx
      ON tariffs(region_code, resource, tariff_band, valid_from DESC);

    -- D07: daily city weather used by the consumption projections. CSV decimals are
    -- stored as finite numeric values, never as binary floating point.
    CREATE TABLE weather (
      city_id text NOT NULL REFERENCES climate_cities(city_id),
      date date NOT NULL,
      t_mean numeric NOT NULL
        CHECK (t_mean NOT IN ('NaN'::numeric, 'Infinity'::numeric, '-Infinity'::numeric)),
      PRIMARY KEY (city_id, date)
    );

    -- D07/F15: model baselines, yearly indicators and measurement & verification.
    CREATE TABLE baselines (
      id text PRIMARY KEY CHECK (btrim(id) <> ''),
      office_id text NOT NULL REFERENCES offices(office_id),
      resource text NOT NULL REFERENCES dictionary_items(id),
      training_from date NOT NULL,
      training_to date NOT NULL,
      version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
      parameters jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(parameters) = 'object'),
      cv_rmse numeric,
      nmbe numeric,
      is_reliable boolean NOT NULL DEFAULT false,
      quality_reason text,
      created_at timestamptz NOT NULL DEFAULT now(),
      CHECK (training_to >= training_from)
    );
    CREATE INDEX baselines_office_resource_idx ON baselines(office_id, resource, version DESC);

    CREATE TABLE energy_indicators (
      office_id text NOT NULL REFERENCES offices(office_id),
      resource text NOT NULL REFERENCES dictionary_items(id),
      year integer NOT NULL CHECK (year BETWEEN 1900 AND 2200),
      unit text NOT NULL CHECK (btrim(unit) <> ''),
      normalized_quantity numeric,
      quantity_per_m2 numeric,
      heat_characteristic numeric,
      norm numeric,
      deviation numeric,
      energy_class text,
      quality_reason text,
      version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
      calculated_at timestamptz NOT NULL DEFAULT now(),
      PRIMARY KEY (office_id, resource, year),
      CHECK (energy_class IS NOT NULL OR quality_reason IS NOT NULL)
    );
    CREATE INDEX energy_indicators_year_idx ON energy_indicators(year, resource);

    -- The job table arrives in B15; job_id keeps the stable identifier without an FK.
    CREATE TABLE mv_results (
      id text PRIMARY KEY CHECK (btrim(id) <> ''),
      job_id text NOT NULL CHECK (btrim(job_id) <> ''),
      job_cycle integer NOT NULL CHECK (job_cycle >= 1),
      office_id text NOT NULL REFERENCES offices(office_id),
      resource text NOT NULL REFERENCES dictionary_items(id),
      unit text NOT NULL CHECK (btrim(unit) <> ''),
      baseline_from date NOT NULL,
      baseline_to date NOT NULL,
      measured_from date NOT NULL,
      measured_to date NOT NULL,
      forecast_quantity numeric,
      actual_quantity numeric,
      savings_quantity numeric,
      forecast_cost_rub numeric,
      actual_cost_rub numeric,
      savings_rub numeric,
      tariff_version_id text REFERENCES tariffs(id),
      tariff_origin text,
      calculation_version integer NOT NULL DEFAULT 1 CHECK (calculation_version >= 1),
      quality_reason text,
      created_at timestamptz NOT NULL DEFAULT now(),
      CHECK (baseline_to >= baseline_from),
      CHECK (measured_to >= measured_from),
      CHECK (measured_from >= baseline_from)
    );
    CREATE INDEX mv_results_job_idx ON mv_results(job_id, job_cycle);
    CREATE INDEX mv_results_office_resource_idx ON mv_results(office_id, resource);

    -- Intervals are computed over all active revisions before any month filter is applied.
    -- A channel stops contributing after its active final reading and after the
    -- equipment validity end (inclusive); the final reading itself stays in the series.
    CREATE VIEW v_consumption_intervals AS
    WITH active_readings AS (
      SELECT r.id, r.reading_id, r.revision_no, r.meter_id, r.reading_date, r.value,
             r.is_baseline, r.is_final, r.source
      FROM readings r
      WHERE r.status = 'active'
    ), series AS (
      SELECT a.*, m.office_id, m.resource, m.unit, m.tariff_band, m.initial_value,
             e.valid_to AS equipment_valid_to,
             MAX(CASE WHEN a.is_final THEN a.reading_date END) OVER (
               PARTITION BY a.meter_id
             ) AS final_reading_date,
             LAG(a.value) OVER (
               PARTITION BY a.meter_id ORDER BY a.reading_date
             ) AS lag_value
      FROM active_readings a
      JOIN meters m ON m.meter_id = a.meter_id
      JOIN equipment e ON e.id = a.meter_id
    ), bounded AS (
      SELECT * FROM series
      WHERE (final_reading_date IS NULL OR reading_date <= final_reading_date)
        AND (equipment_valid_to IS NULL OR reading_date <= equipment_valid_to)
    )
    SELECT
      b.office_id,
      b.meter_id,
      b.reading_id,
      b.revision_no,
      b.reading_date,
      date_trunc('month', b.reading_date)::date AS month,
      CASE WHEN b.is_baseline THEN b.value
           ELSE COALESCE(b.lag_value, b.initial_value) END AS previous_value,
      b.value,
      b.value - CASE WHEN b.is_baseline THEN b.value
                     ELSE COALESCE(b.lag_value, b.initial_value) END AS consumption,
      b.resource,
      b.unit,
      b.tariff_band,
      o.region_code,
      b.is_baseline,
      b.is_final,
      b.source,
      tf.id AS tariff_version_id,
      tf.price AS tariff_price,
      CASE WHEN b.is_baseline THEN 0::numeric
           WHEN tf.id IS NULL THEN NULL
           ELSE ROUND((b.value - COALESCE(b.lag_value, b.initial_value)) * tf.price, 2)
      END AS cost_rub,
      (NOT b.is_baseline AND tf.id IS NULL) AS missing_tariff,
      pv.area_m2,
      o.city_id,
      w.t_mean
    FROM bounded b
    JOIN offices o ON o.office_id = b.office_id
    LEFT JOIN LATERAL (
      SELECT t.id, t.price
      FROM tariffs t
      WHERE t.region_code = o.region_code
        AND t.resource = b.resource
        AND t.tariff_band = b.tariff_band
        AND t.valid_from <= b.reading_date
      ORDER BY t.valid_from DESC
      LIMIT 1
    ) tf ON true
    LEFT JOIN LATERAL (
      SELECT p.area_m2
      FROM passport_versions p
      WHERE p.office_id = b.office_id AND p.status = 'approved'
        AND p.valid_from <= b.reading_date
      ORDER BY p.valid_from DESC
      LIMIT 1
    ) pv ON true
    LEFT JOIN weather w ON w.city_id = o.city_id AND w.date = b.reading_date;

    -- Monthly projection for ML and analytics. Rounded line costs are summed as-is;
    -- a group with an untariffed interval has no whole-group cost (F08 null value).
    -- Climate coverage and the monthly mean come from the office city's daily rows for
    -- the calendar month, so adding channels or moving reading dates cannot change them.
    CREATE VIEW v_monthly_consumption AS
    WITH interval_groups AS (
      SELECT
        office_id,
        resource,
        month,
        unit,
        SUM(consumption) AS quantity,
        CASE WHEN COALESCE(bool_or(missing_tariff), false) THEN NULL
             ELSE SUM(cost_rub) END AS cost_rub,
        COALESCE(bool_or(missing_tariff), false) AS missing_tariff,
        COALESCE(bool_or(area_m2 IS NULL), false) AS missing_area,
        COUNT(*) AS interval_count,
        MAX(reading_date) AS observed_through,
        (ARRAY_AGG(area_m2 ORDER BY reading_date DESC))[1] AS area_m2
      FROM v_consumption_intervals
      GROUP BY office_id, resource, month, unit
    ), city_weather AS (
      SELECT
        o.office_id,
        date_trunc('month', w.date)::date AS month,
        AVG(w.t_mean) AS avg_t_mean,
        COUNT(*)::integer AS weather_days,
        EXTRACT(DAY FROM date_trunc('month', w.date)
          + INTERVAL '1 month' - INTERVAL '1 day')::integer AS month_days
      FROM offices o
      JOIN weather w ON w.city_id = o.city_id
      GROUP BY o.office_id, date_trunc('month', w.date)
    )
    SELECT
      g.office_id,
      g.resource,
      g.month,
      g.unit,
      g.quantity,
      g.cost_rub,
      g.missing_tariff,
      g.missing_area,
      (cw.avg_t_mean IS NULL
        OR cw.weather_days < cw.month_days) AS missing_weather,
      (NOT g.missing_tariff
        AND NOT g.missing_area
        AND cw.avg_t_mean IS NOT NULL
        AND cw.weather_days >= cw.month_days) AS complete,
      g.interval_count,
      g.observed_through,
      g.area_m2,
      cw.avg_t_mean
    FROM interval_groups g
    LEFT JOIN city_weather cw
      ON cw.office_id = g.office_id AND cw.month = g.month;
    """)


def downgrade() -> None:
    op.execute("""
    DROP VIEW v_monthly_consumption;
    DROP VIEW v_consumption_intervals;
    DROP TABLE mv_results, energy_indicators, baselines, weather, tariffs;
    DROP TABLE reading_periods;
    DROP TABLE readings;
    DROP TABLE meters;
    DROP TABLE equipment;
    """)
