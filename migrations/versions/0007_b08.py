"""B08 — private photos, attendance, comfort observations and account profile."""

from alembic import op

revision = "0007_b08"
down_revision = "0006_metering"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    -- Account profile fields. Every existing account keeps a compatible default.
    ALTER TABLE users
      ADD COLUMN position text NOT NULL DEFAULT '',
      ADD COLUMN notifications_enabled boolean NOT NULL DEFAULT true,
      ADD COLUMN version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
      ADD COLUMN updated_at timestamptz NOT NULL DEFAULT now();

    -- Monthly attendance. (office_id, month) is the CSV natural key; API exposes
    -- visitor_count. source keeps the original synthetic/import origin.
    CREATE TABLE visitor_counts (
      id text PRIMARY KEY CHECK (btrim(id) <> ''),
      office_id text NOT NULL REFERENCES offices(office_id),
      month date NOT NULL CHECK (EXTRACT(DAY FROM month) = 1),
      count integer NOT NULL CHECK (count >= 0),
      source text NOT NULL DEFAULT 'api' CHECK (btrim(source) <> ''),
      author_id text REFERENCES users(id),
      version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
      created_at timestamptz NOT NULL DEFAULT now(),
      updated_at timestamptz NOT NULL DEFAULT now(),
      UNIQUE (office_id, month)
    );
    CREATE INDEX visitor_counts_office_month_idx ON visitor_counts(office_id, month);

    -- Independent comfort observations. The source CSV has no such rows, so the
    -- API is the only writer in this release.
    CREATE TABLE comfort_reports (
      id text PRIMARY KEY CHECK (btrim(id) <> ''),
      office_id text NOT NULL REFERENCES offices(office_id),
      observed_on date NOT NULL,
      temperature_c numeric NOT NULL
        CHECK (temperature_c NOT IN ('NaN'::numeric, 'Infinity'::numeric,
          '-Infinity'::numeric)),
      complaint text,
      author_id text NOT NULL REFERENCES users(id),
      version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
      created_at timestamptz NOT NULL DEFAULT now(),
      CHECK (complaint IS NULL OR btrim(complaint) <> '')
    );
    CREATE INDEX comfort_reports_office_date_idx
      ON comfort_reports(office_id, observed_on, id);

    -- Private attachment metadata. The bytes live on the backend volume under a
    -- server-generated storage_key; only that key and metadata reach PostgreSQL.
    CREATE TABLE attachments (
      id text PRIMARY KEY CHECK (btrim(id) <> ''),
      actor_id text NOT NULL REFERENCES users(id),
      context_id text NOT NULL CHECK (btrim(context_id) <> ''),
      purpose text NOT NULL
        CHECK (purpose IN ('branch_photo','reading_photo','incident_photo','visit_proof')),
      office_id text NOT NULL REFERENCES offices(office_id),
      filename text NOT NULL CHECK (btrim(filename) <> ''),
      media_type text NOT NULL
        CHECK (media_type IN ('image/jpeg','image/png','image/webp')),
      size integer NOT NULL CHECK (size > 0 AND size <= 12582912),
      storage_key text NOT NULL UNIQUE CHECK (btrim(storage_key) <> ''),
      expires_at timestamptz NOT NULL,
      created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX attachments_actor_idx ON attachments(actor_id, context_id);
    CREATE INDEX attachments_office_idx ON attachments(office_id);

    -- Parent links keep a history: the active link has unlinked_at IS NULL.
    CREATE TABLE attachment_links (
      id text PRIMARY KEY CHECK (btrim(id) <> ''),
      attachment_id text NOT NULL REFERENCES attachments(id),
      parent_type text NOT NULL
        CHECK (parent_type IN ('branch','reading','incident','planned_work')),
      parent_id text NOT NULL CHECK (btrim(parent_id) <> ''),
      actor_id text NOT NULL REFERENCES users(id),
      linked_at timestamptz NOT NULL DEFAULT now(),
      unlinked_at timestamptz,
      CHECK (unlinked_at IS NULL OR unlinked_at >= linked_at)
    );
    CREATE UNIQUE INDEX attachment_links_active_parent_idx
      ON attachment_links(parent_type, parent_id) WHERE unlinked_at IS NULL;
    CREATE INDEX attachment_links_attachment_idx
      ON attachment_links(attachment_id, linked_at);
    """)


def downgrade() -> None:
    op.execute("""
    DROP TABLE attachment_links;
    DROP TABLE attachments;
    DROP TABLE comfort_reports;
    DROP TABLE visitor_counts;
    ALTER TABLE users
      DROP COLUMN updated_at,
      DROP COLUMN version,
      DROP COLUMN notifications_enabled,
      DROP COLUMN position;
    """)
