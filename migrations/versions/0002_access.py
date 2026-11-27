"""B04 access identities, assignments, sessions and substitutions."""

from alembic import op

revision = "0002_access"
down_revision = "0001_base"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE access_scopes (
      kind text NOT NULL CHECK (kind IN ('branch','organization','zone','region','network')),
      id text NOT NULL, label text NOT NULL, PRIMARY KEY (kind,id)
    );
    CREATE TABLE users (
      id text PRIMARY KEY, full_name text NOT NULL, work_email text NOT NULL,
      normalized_email text NOT NULL UNIQUE, password_hash text, status text NOT NULL
        CHECK(status IN ('active','pending_approval','blocked','archived')),
      synthetic boolean NOT NULL DEFAULT false, created_at timestamptz NOT NULL DEFAULT now(),
      CHECK(normalized_email = lower(btrim(work_email)))
    );
    CREATE TABLE assignments (
      id text PRIMARY KEY, user_id text NOT NULL REFERENCES users(id),
      role text NOT NULL CHECK(role IN ('E','M','Z','R','A')),
      scope_kind text NOT NULL, scope_id text NOT NULL,
      status text NOT NULL DEFAULT 'active' CHECK(status IN ('active','inactive')),
      valid_from date NOT NULL DEFAULT current_date, valid_until date,
      FOREIGN KEY(scope_kind,scope_id) REFERENCES access_scopes(kind,id),
      CHECK((role='E' AND scope_kind='branch') OR
            (role='M' AND scope_kind='organization') OR
            (role='Z' AND scope_kind='zone') OR
            (role='R' AND scope_kind IN ('region','network')) OR
            (role='A' AND scope_kind='network')),
      CHECK(valid_until IS NULL OR valid_until >= valid_from)
    );
    CREATE TABLE substitutions (
      id text PRIMARY KEY, from_assignment_id text NOT NULL REFERENCES assignments(id),
      to_user_id text NOT NULL REFERENCES users(id),
      principal_user_id text NOT NULL REFERENCES users(id),
      role text NOT NULL CHECK(role IN ('E','M','Z','R','A')),
      scope_kind text NOT NULL, scope_id text NOT NULL,
      start_date date NOT NULL, end_date date NOT NULL, status text NOT NULL DEFAULT 'active'
        CHECK(status IN ('active','revoked')),
      revoked_at timestamptz,
      FOREIGN KEY(scope_kind,scope_id) REFERENCES access_scopes(kind,id),
      CHECK((role='E' AND scope_kind='branch') OR
            (role='M' AND scope_kind='organization') OR
            (role='Z' AND scope_kind='zone') OR
            (role='R' AND scope_kind IN ('region','network')) OR
            (role='A' AND scope_kind='network')),
      CHECK(to_user_id <> principal_user_id),
      CHECK(end_date >= start_date)
    );
    CREATE TABLE sessions (
      id_hash text PRIMARY KEY, actor_id text NOT NULL REFERENCES users(id),
      context_id text NOT NULL,
      context_type text NOT NULL CHECK(context_type IN ('assignment','substitution')),
      created_at timestamptz NOT NULL, expires_at timestamptz NOT NULL, revoked_at timestamptz,
      CHECK(expires_at > created_at)
    );
    CREATE TABLE login_attempts (
      bucket text PRIMARY KEY, attempts integer NOT NULL, window_started timestamptz NOT NULL
    );
    CREATE INDEX assignments_user_status_idx ON assignments(user_id,status);
    CREATE INDEX substitutions_user_status_idx
      ON substitutions(to_user_id,status,start_date,end_date);
    CREATE INDEX sessions_actor_idx ON sessions(actor_id,expires_at);
    """)


def downgrade() -> None:
    op.execute(
        "DROP TABLE login_attempts, sessions, substitutions, assignments, users, "
        "access_scopes CASCADE"
    )
