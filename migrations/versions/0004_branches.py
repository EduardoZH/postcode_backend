"""B06 — OPS registry: regions, climate, norms, offices, passports, responsibles."""

from alembic import op

revision = "0004_branches"
down_revision = "0003_commands"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    -- Regions (reference table for offices, climate_cities, tariffs)
    CREATE TABLE regions (
      region_code integer PRIMARY KEY,
      name text NOT NULL,
      center_city text NOT NULL DEFAULT ''
    );

    -- Climate cities (from climate_cities.csv)
    CREATE TABLE climate_cities (
      city_id text PRIMARY KEY,
      city_name text NOT NULL,
      region_code integer NOT NULL REFERENCES regions(region_code),
      t_01 double precision,
      t_02 double precision,
      t_03 double precision,
      t_04 double precision,
      t_05 double precision,
      t_06 double precision,
      t_07 double precision,
      t_08 double precision,
      t_09 double precision,
      t_10 double precision,
      t_11 double precision,
      t_12 double precision,
      t_heat_avg double precision,
      heat_days integer,
      lat double precision,
      lon double precision,
      source text NOT NULL DEFAULT '',
      valid_from date NOT NULL,
      UNIQUE (city_id, region_code),
      CHECK (lat IS NULL OR (lat >= -90 AND lat <= 90)),
      CHECK (lon IS NULL OR (lon >= -180 AND lon <= 180))
    );

    -- Building norms (from building_norms.csv)
    CREATE TABLE building_norms (
      building_type text NOT NULL,
      floors integer NOT NULL CHECK (floors >= 1),
      q_base numeric NOT NULL CHECK (q_base > 0),
      source text NOT NULL,
      valid_from date NOT NULL,
      PRIMARY KEY (building_type, floors, valid_from)
    );

    -- Building norm factors (D08: versioned introduction-date factors)
    CREATE TABLE building_norm_factors (
      id text PRIMARY KEY,
      factor numeric NOT NULL CHECK (factor > 0),
      introduced_from date NOT NULL,
      valid_from date NOT NULL,
      source text NOT NULL,
      version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
      created_at timestamptz NOT NULL DEFAULT now()
    );

    -- Organizations (scope for M role)
    CREATE TABLE organizations (
      id text PRIMARY KEY,
      name text NOT NULL,
      version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
      created_at timestamptz NOT NULL DEFAULT now()
    );

    -- Service zones (scope for Z role)
    CREATE TABLE service_zones (
      id text PRIMARY KEY,
      name text NOT NULL,
      version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
      created_at timestamptz NOT NULL DEFAULT now()
    );

    -- Offices (OPS registry)
    -- office_id is a string natural key (from CSV); PK is office_id itself per DATABASE.md
    CREATE TABLE offices (
      office_id text PRIMARY KEY,
      code text NOT NULL UNIQUE,
      name text NOT NULL,
      address text NOT NULL DEFAULT '',
      region_code integer NOT NULL REFERENCES regions(region_code),
      city_id text,
      lat double precision,
      lon double precision,
      status text NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'closed', 'merged')),
      organization_id text REFERENCES organizations(id),
      zone_id text REFERENCES service_zones(id),
      type_id text,
      opens_at integer,
      hours_per_week integer,
      workdays_per_week integer,
      opening_hours jsonb,
      contact jsonb,
      photo_id text,
      merged_into_id text REFERENCES offices(office_id),
      version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
      created_at timestamptz NOT NULL DEFAULT now(),
      updated_at timestamptz NOT NULL DEFAULT now(),
      FOREIGN KEY (city_id, region_code) REFERENCES climate_cities(city_id, region_code),
      CHECK (lat IS NULL OR (lat >= -90 AND lat <= 90)),
      CHECK (lon IS NULL OR (lon >= -180 AND lon <= 180)),
      CHECK ((merged_into_id IS NOT NULL) = (status = 'merged')),
      CHECK (merged_into_id IS NULL OR merged_into_id <> office_id)
    );

    CREATE INDEX offices_region_idx ON offices(region_code, office_id);
    CREATE INDEX offices_org_idx ON offices(organization_id, office_id);
    CREATE INDEX offices_zone_idx ON offices(zone_id, office_id);
    CREATE INDEX offices_status_idx ON offices(status);

    -- Passport versions (approved technical passports per office)
    CREATE TABLE passport_versions (
      id text PRIMARY KEY,
      office_id text NOT NULL REFERENCES offices(office_id),
      valid_from date NOT NULL,
      area_m2 numeric NOT NULL CHECK (area_m2 > 0),
      floors integer NOT NULL CHECK (floors >= 1),
      ceiling_h numeric NOT NULL CHECK (ceiling_h > 0),
      wall_material text NOT NULL DEFAULT '',
      windows_type text NOT NULL DEFAULT '',
      heating_type text NOT NULL DEFAULT '',
      has_itp boolean,
      has_weather_control boolean NOT NULL DEFAULT false,
      night_mode boolean,
      lighting_type text,
      staff_count integer,
      building_type text,
      build_year integer,
      attribute_origins jsonb NOT NULL DEFAULT '{}'::jsonb,
      status text NOT NULL DEFAULT 'approved'
        CHECK (status IN ('approved', 'pending_ops', 'pending_region', 'returned', 'rejected')),
      approval_id text,
      version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
      created_at timestamptz NOT NULL DEFAULT now(),
      UNIQUE (office_id, valid_from)
    );

    -- Office responsibles (reading_owner, cleaning_owner, visit_owner)
    CREATE TABLE office_responsibles (
      office_id text NOT NULL REFERENCES offices(office_id),
      duty text NOT NULL CHECK (duty IN ('reading', 'cleaning', 'visit')),
      user_id text NOT NULL REFERENCES users(id),
      assigned_at timestamptz NOT NULL DEFAULT now(),
      PRIMARY KEY (office_id, duty)
    );

    CREATE INDEX office_responsibles_user_idx ON office_responsibles(user_id);
    """)


def downgrade() -> None:
    op.execute("""
    DROP TABLE office_responsibles;
    DROP TABLE passport_versions;
    DROP TABLE offices;
    DROP TABLE service_zones;
    DROP TABLE organizations;
    DROP TABLE building_norm_factors;
    DROP TABLE building_norms;
    DROP TABLE climate_cities;
    DROP TABLE regions;
    """)
