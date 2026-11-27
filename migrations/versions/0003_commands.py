"""Shared command audit, idempotency and PostgreSQL work queue."""

from alembic import op

revision = "0003_commands"
down_revision = "0002_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE audit_events (
      id uuid PRIMARY KEY, actor_id text NOT NULL REFERENCES users(id),
      principal_id text NOT NULL REFERENCES users(id), delegation_id text,
      context_id text NOT NULL, request_id text NOT NULL,
      occurred_at timestamptz NOT NULL DEFAULT now(),
      entity_type text NOT NULL, entity_id text NOT NULL, reason text NOT NULL,
      before_state jsonb NOT NULL DEFAULT '{}'::jsonb,
      after_state jsonb NOT NULL DEFAULT '{}'::jsonb
    );
    CREATE INDEX audit_events_entity_idx ON audit_events(entity_type,entity_id,occurred_at);
    CREATE INDEX audit_events_actor_idx ON audit_events(actor_id,occurred_at);
    CREATE TABLE idempotency_records (
      actor_id text NOT NULL REFERENCES users(id), context_id text NOT NULL,
      idempotency_key uuid NOT NULL, fingerprint bytea NOT NULL,
      response_status smallint, response_body jsonb,
      response_headers jsonb NOT NULL DEFAULT '{}'::jsonb,
      secret_already_shown boolean NOT NULL DEFAULT false,
      created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL,
      PRIMARY KEY(actor_id,context_id,idempotency_key),
      CHECK(expires_at >= created_at + interval '24 hours'),
      CHECK((response_status IS NULL) = (response_body IS NULL))
    );
    CREATE INDEX idempotency_expiry_idx ON idempotency_records(expires_at);
    CREATE TABLE background_jobs (
      id uuid PRIMARY KEY, kind text NOT NULL, payload jsonb NOT NULL,
      effect_key text NOT NULL UNIQUE, source_type text, source_id text, source_version bigint,
      status text NOT NULL DEFAULT 'queued'
        CHECK(status IN ('queued','running','succeeded','failed')),
      attempts integer NOT NULL DEFAULT 0 CHECK(attempts >= 0),
      run_after timestamptz NOT NULL DEFAULT now(), lease_owner uuid, lease_until timestamptz,
      result jsonb, last_error text, created_at timestamptz NOT NULL DEFAULT now(),
      updated_at timestamptz NOT NULL DEFAULT now(),
      CHECK((lease_owner IS NULL) = (lease_until IS NULL))
    );
    CREATE INDEX background_jobs_claim_idx ON background_jobs(run_after,created_at)
      WHERE status IN ('queued','running');
    CREATE FUNCTION reject_audit_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'audit_events is append-only' USING ERRCODE='55000'; END $$;
    CREATE TRIGGER audit_events_immutable BEFORE UPDATE OR DELETE ON audit_events
      FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();
    CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON audit_events
      FOR EACH STATEMENT EXECUTE FUNCTION reject_audit_mutation();
    """)


def downgrade() -> None:
    op.execute("""
    DROP TABLE background_jobs, idempotency_records, audit_events CASCADE;
    DROP FUNCTION reject_audit_mutation();
    """)
