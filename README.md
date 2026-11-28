# EMS/CMMS Backend

FastAPI backend for the Energy Management / CMMS system.

## Prerequisites

- Python 3.12
- [uv](https://docs.astral.sh/uv/) package manager
- PostgreSQL 16 for integration smoke checks (ordinary tests do not require a database)
- Docker Engine and Docker Compose v2 for the local Compose stand

## Setup

```sh
uv sync --locked --python 3.12
```

## Run

```sh
uv run --locked uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Health checks (in a second terminal):

```sh
curl -fsSi http://127.0.0.1:8000/health/live
curl -fsSi http://127.0.0.1:8000/health/ready
```

## Tests

```sh
uv run --locked ruff check .
uv run --locked ruff format --check app tests migrations docker ml_stub
uv run --locked pytest -q --ignore=tests/integration
```

## Local PostgreSQL 16 smoke

The following commands use a disposable local cluster on port 55432 and synthetic
credentials. Run them from the repository root with PostgreSQL 16 binaries on `PATH`.
They create separate migration and application roles; the cluster must not contain a
`postcode_app` role. Keep these example passwords local.

```sh
initdb -D /tmp/postcode-pg16 -A trust -E UTF8 --no-locale
pg_ctl -D /tmp/postcode-pg16 -o "-p 55432 -h 127.0.0.1" -l /tmp/postcode-pg16.log start
createdb -h 127.0.0.1 -p 55432 -U "$(whoami)" postcode_dev
psql -h 127.0.0.1 -p 55432 -U "$(whoami)" -d postgres -v ON_ERROR_STOP=1 <<'SQL'
CREATE ROLE review_migrator LOGIN PASSWORD 'local-migration-password' CREATEDB;
CREATE ROLE review_runtime LOGIN PASSWORD 'local-app-password';
GRANT CONNECT ON DATABASE postcode_dev TO review_runtime, review_migrator;
ALTER DATABASE postcode_dev OWNER TO review_migrator;
SQL
psql -h 127.0.0.1 -p 55432 -U "$(whoami)" -d postcode_dev -v ON_ERROR_STOP=1 <<'SQL'
GRANT USAGE ON SCHEMA public TO review_runtime;
SELECT current_database(), current_setting('server_version');
SELECT to_regclass('public.alembic_version') AS alembic_version,
       (SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public') AS public_tables;
SQL
export DATABASE_URL='postgresql+psycopg://review_runtime:local-app-password@127.0.0.1:55432/postcode_dev'
export MIGRATION_DATABASE_URL='postgresql+psycopg://review_migrator:local-migration-password@127.0.0.1:55432/postcode_dev'
uv run --locked alembic upgrade head
uv run --locked alembic current
uv run --locked alembic heads
psql -h 127.0.0.1 -p 55432 -U "$(whoami)" -d postcode_dev -v ON_ERROR_STOP=1 \
  -c 'GRANT SELECT ON alembic_version TO review_runtime'
pg_dump -h 127.0.0.1 -p 55432 -U "$(whoami)" -d postcode_dev --schema-only --no-owner --no-privileges > /tmp/postcode-schema-1.sql
uv run --locked alembic upgrade head
uv run --locked alembic current
uv run --locked alembic heads
pg_dump -h 127.0.0.1 -p 55432 -U "$(whoami)" -d postcode_dev --schema-only --no-owner --no-privileges > /tmp/postcode-schema-2.sql
diff -u <(sed -E '/^\\(un)?restrict /d' /tmp/postcode-schema-1.sql) <(sed -E '/^\\(un)?restrict /d' /tmp/postcode-schema-2.sql)
uv run --locked pytest -q tests/integration/test_db_smoke.py
pg_ctl -D /tmp/postcode-pg16 stop
rm -rf /tmp/postcode-pg16 /tmp/postcode-pg16.log /tmp/postcode-schema-1.sql /tmp/postcode-schema-2.sql
```

### Shared command primitives (B05)

The PostgreSQL integration scenarios for B05 use the synthetic local runtime and
migration DSNs above. The runtime role needs the grants from
`uv run --locked python -m docker.prepare_db_access` with `MIGRATION_DATABASE_URL`
and `APP_ROLE` set. Run the command tests and B05 PostgreSQL coverage with:

```sh
uv run --locked pytest -q tests/test_command_headers.py
uv run --locked pytest -q tests/integration/test_commands_postgres.py
```

Set `DATABASE_URL` to the restricted application role and `MIGRATION_DATABASE_URL`
to the local migration role. Integration tests refuse to run without both values;
they use generated synthetic IDs and do not read production data.

The application remains running when `DATABASE_URL` is absent or PostgreSQL is down;
readiness returns the B01 `SERVICE_UNAVAILABLE` envelope until SQL and the expected
Alembic head are available. Apply migrations explicitly before routing traffic. A
database owner or administrator runs the `GRANT SELECT` command after the first
successful `alembic upgrade head` and before starting the application or smoke test.
This is needed because Alembic creates and owns `alembic_version`; the runtime role
receives only `USAGE` on `public` and `SELECT` on that table for readiness checks.

## Lint and format check

```sh
uv run --locked ruff check .
uv run --locked ruff format --check app tests migrations docker ml_stub
```

## Compose stand (local synthetic data)

Copy `.env.example` to `.env` and keep its synthetic passwords local. Compose supplies
separate PostgreSQL administrator, migration and runtime roles. Only frontend publishes
a port, bound to `127.0.0.1`; backend, PostgreSQL and the ML placeholder have no host
ports. The ML service is a deterministic stub and does not implement an approved ML DTO.

Run this stand as a separately named test Compose project. The example uses
`postcode-b03-r2` and loopback port `18084`; check that port is free first and select
another free port if necessary. The explicit project name gives PostgreSQL a separate
named volume (`postcode-b03-r2_postgres_data`). These commands use `.env.example`
directly, so they do not depend on a possibly unrelated `.env` file.

Validate configuration and start with a fresh named database volume:

```sh
python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 18084)); s.close(); print("127.0.0.1:18084 is free")'
export FRONTEND_PORT=18084
dc() { docker compose -p postcode-b03-r2 --env-file .env.example "$@"; }
dc down --volumes --remove-orphans
dc config --quiet
dc build
dc up -d --wait
dc ps
```

`down --volumes` deletes only this named test project's database volume and containers.
For routine container recreation, retain the test database volume:

```sh
dc down --remove-orphans
dc up -d --build --wait
dc ps
```

Use the same `dc` function for the remaining Compose checks in this section. To remove
only this test stand when finished, run `dc down --volumes --remove-orphans`.

Compose first starts PostgreSQL, then the one-shot `migrate` container applies
`alembic upgrade head` and grants the runtime role SELECT on `alembic_version`.
The migrate container should show `Exited (0)`; exactly four services remain running.
The database volume preserves the revision on later starts. To confirm it through the
runtime role, run:

```sh
dc exec backend /app/.venv/bin/python -c 'from sqlalchemy import create_engine,text; import os; e=create_engine(os.environ["DATABASE_URL"]); print(e.connect().execute(text("select version_num from alembic_version")).scalar_one())'
```

HTTP checks through the only published port:

```sh
curl -i "http://127.0.0.1:${FRONTEND_PORT}/"
curl -i "http://127.0.0.1:${FRONTEND_PORT}/health/live"
curl -i "http://127.0.0.1:${FRONTEND_PORT}/api/v1/not-implemented"
```

`/health/live` is answered by the proxy itself. The unknown API path returns the
backend's B01 JSON `NOT_FOUND` envelope, with the same request ID in the response
header and body. Internal backend liveness/readiness and ML checks can be issued from
the backend container:

```sh
dc exec backend /app/.venv/bin/python -c 'import urllib.request; [print(u, urllib.request.urlopen(u).status) for u in ("http://127.0.0.1:8000/health/live", "http://127.0.0.1:8000/health/ready", "http://ml:8080/health")]'
dc exec backend /app/.venv/bin/python -c 'import urllib.request; [(lambda r: print(r.status, r.read().decode()))(urllib.request.urlopen(urllib.request.Request("http://ml:8080"+p, data=b"{}", headers={"Content-Type":"application/json"}))) for p in ("/analyze", "/predict-norm")]'
```

Confirm the one-shot migration result in `dc ps -a` (`migrate` must be `Exited (0)`),
and inspect the network memberships. The frontend must appear only on
`postcode-b03-r2_frontend_backend`; it must not appear on the database or ML networks.

```sh
dc ps -a
docker network inspect postcode-b03-r2_frontend_backend postcode-b03-r2_backend_db postcode-b03-r2_backend_ml
```

Check that the service remains healthy while ML is stopped, then restore ML:

```sh
dc stop ml
dc exec backend /app/.venv/bin/python -c 'import urllib.request; [print(u, urllib.request.urlopen(u).status) for u in ("http://127.0.0.1:8000/health/live", "http://127.0.0.1:8000/health/ready")]'
curl -i "http://127.0.0.1:${FRONTEND_PORT}/api/v1/not-implemented"
dc start ml
dc exec backend /app/.venv/bin/python -c 'import urllib.request; print(urllib.request.urlopen("http://ml:8080/health").read().decode())'
```

For the persistence check, recreate containers without removing the test volume, then
repeat the `dc exec backend ... select version_num from alembic_version` query above.
The revision must remain `0001_base`. Inspect the configured daemon and built backend
image platform; record the actual output rather than inferring it from the host:

```sh
docker info --format '{{.OSType}}/{{.Architecture}}'
dc images --format '{{.Repository}} {{.Tag}} {{.ID}}'
docker image inspect postcode-b03-r2-backend --format '{{.Os}}/{{.Architecture}}'
```

The stub returns `{"status":"ok","stub":true}` from `GET /health` and
`{"stub":true,"endpoint":"/analyze","accepted":true}` (or `/predict-norm`)
from each POST. The ML container has no published port. Stopping it does not affect
backend startup/readiness: readiness checks the database only. Restart it to restore
the internal ML health endpoint.

Run application checks:

```sh
uv sync --locked --python 3.12
uv run --locked ruff check .
uv run --locked ruff format --check app tests migrations ml_stub
uv run --locked pytest -q --ignore=tests/integration
```

The Python, PostgreSQL and Nginx base images are pinned by digest. On the verified
Docker Engine 29.9.3 `linux/arm64` host, the built PostgreSQL and Nginx images were
`linux/arm64`; backend, migration and ML images were `linux/amd64` and ran with Docker's
platform emulation warning. Check actual platforms on other hosts with the commands
above. Docker Compose v2 is required.

## B04 cookie and demo HTTP checks

Compose defaults to `DEMO_MODE=false`: a fresh or existing B03 volume migrates only
the primary database and does not require a demo database. To enable an isolated demo
stand later, keep the same Compose project and volume, and set a distinct database and
runtime role. The migration service creates the database if needed, migrates it, grants
the runtime role and seeds only synthetic personas:

```sh
DEMO_MODE=true DEMO_POSTGRES_DB=postcode_demo_local APP_ROLE=postcode_app_demo \
APP_PASSWORD=local-demo-app-password docker compose -p postcode-local \
  --env-file .env.example up -d --build --wait
```

For a new standalone project, use a fresh project name and the same environment
overrides. To return to non-demo operation, run Compose with `DEMO_MODE=false`; the
demo database remains isolated on the volume and is not read by the backend.

Use distinct PostgreSQL database names for the primary and demo URLs. For Compose,
use the same local server and the configured migration and runtime roles for both
databases. Demo provisioning rejects privileged runtime roles and preserves the
password and attributes of an existing role. If that role already exists, provide
its current local password. Existing B04 demo volumes update the standard synthetic
regional assignment to code `77` during seeding. Other assignments are retained.

Preparation now requires both `DATABASE_URL` and `DEMO_DATABASE_URL`, with the
configured runtime role and `APP_PASSWORD`. Before any mutation it checks actual
login credentials against both existing databases (or the primary database when demo
is absent), plus effective privileges in each existing target. Direct and `PUBLIC`
DDL grants, role membership, object ownership and excess B04 table/column privileges
cause refusal. Existing role passwords and attributes are never rewritten. Quoted
PostgreSQL role names, including names with a hyphen, are supported.

For manual grants run `uv run --locked python -m docker.prepare_db_access` with
`MIGRATION_DATABASE_URL` and `APP_ROLE`; unsafe existing grants cause refusal instead
of being silently repaired. Runtime HTTP performs the same privilege checks.

New cookies contain `l1_` or `d1_` followed by the canonical unpadded base64url encoding
of 32 random bytes. Noncanonical encodings (including nonzero unused bits) are rejected
before opening either database.

After an upgrade, a browser with a legacy session cookie must sign in again. When a
selected delegation expires, protected requests return `CONTEXT_EXPIRED`. Refresh
the session through `GET /api/v1/session` to restore a valid own assignment.

Run these against two disposable PostgreSQL databases, both migrated to `head` with the
migration role and granted to the runtime role using `docker/prepare_db_access.py`. The
demo database must be different from the application database. `scripts/seed_demo.py`
adds five named synthetic personas and two registry records to the demo database.
The employee persona can switch from branch 1201 to the zone containing both demo branches.

```sh
export DATABASE_URL='postgresql+psycopg://b04_runtime:b04-runtime-password@127.0.0.1:55437/postcode_b04_final'
export DEMO_DATABASE_URL='postgresql+psycopg://b04_runtime:b04-runtime-password@127.0.0.1:55437/postcode_b04_final_demo'
export MIGRATION_DATABASE_URL='postgresql+psycopg://b04_migrator:b04-migration-password@127.0.0.1:55437/postcode_b04_final'
export DEMO_MIGRATION_DATABASE_URL='postgresql+psycopg://b04_migrator:b04-migration-password@127.0.0.1:55437/postcode_b04_final_demo'
export DEMO_MODE=true
export CSRF_HMAC_KEY='synthetic-b04-csrf-key-0123456789'
uv run --locked python scripts/seed_demo.py
uv run --locked pytest -q tests/integration/test_access_http.py tests/integration/test_access_policy_postgres.py tests/integration/test_db_smoke.py
```

Run the B06 registry and lookup checks with the same databases, grants and demo seed.

```sh
uv run --locked pytest -q tests/integration/test_branches_postgres.py
make db-smoke
```

Run the B07 directory and custom-field checks with the same databases, grants and demo
seed. `0005_directories` seeds the six §09 dictionaries, registers existing
`offices.type_id` values as stable `type` entries and adds `offices.custom`. The runtime
role needs the grants from `python -m docker.prepare_db_access` for `dictionaries`,
`dictionary_items` and `custom_field_definitions`; the B07 suite creates and removes its
own regional catalogue entries and field definitions, while the demo check is read-only.

```sh
uv run --locked pytest -q tests/integration/test_directories_postgres.py
uv run --locked pytest -q tests/test_directories_validation.py
make db-smoke
```

Run the B09 metering checks with the same databases, grants and demo seed.
`0006_metering` adds equipment, channels, reading revisions, periods, tariff versions,
daily weather, D07 baseline/indicator/M&V tables and the `v_consumption_intervals` and
`v_monthly_consumption` views. The runtime role receives read access to the new tables
and views, `UPDATE (custom, updated_at)` on `equipment` and `INSERT` only on the
lazy-creation columns of `reading_periods` (`id`, `office_id`, `month`, `created_at`,
`updated_at`); `status` and `version` stay on their database defaults `open` and `1`.
The B09 suite creates and removes its own synthetic channels, tariffs and periods.

```sh
uv run --locked pytest -q tests/integration/test_metering_postgres.py
uv run --locked pytest -q tests/test_metering_validation.py
make db-smoke
```

Run the B08 photo, attendance, comfort and profile checks with the same databases and
grants. `0007_b08` adds `visitor_counts`, `comfort_reports`, `attachments` and
`attachment_links` plus the account profile columns. The runtime role may update only
the profile columns of `users` (`full_name`, `position`, `work_email`,
`normalized_email`, `notifications_enabled`, `version`, `updated_at`); account status,
password hashes and assignments stay outside these grants.

Photo bytes live on a private backend volume, never in PostgreSQL. Set
`FILE_STORAGE_DIR` to a writable directory (Compose uses the named `files_data` volume
at `/var/lib/postcode/files`). Uploads are accepted up to 12 MiB of real JPEG, PNG or
WebP content, and the frontend proxy allows a 16 MiB multipart body. Photo purposes
follow the accepting commands: `branch_photo` for M/R, `reading_photo` for E,
`incident_photo` for E/M/Z and `visit_proof` for E. Files are written under a
per-database subdirectory with a hash suffix, so a primary and a demo database sharing
one volume do not expose each other's bytes even when their names sanitize to the same
text. Existing rows keep their original storage key. Keep `FILE_STORAGE_DIR` while
PostgreSQL is preserved: metadata without the volume makes existing photos return
`404`.

```sh
export FILE_STORAGE_DIR=/tmp/postcode-b08-files
uv run --locked pytest -q tests/integration/test_b08_postgres.py
make db-smoke
```

The B08 suite uploads synthetic images, binds them to `PATCH /branches/{id}`, and
recreates the backend client against the same database and directory to verify that
linked content survives a restart. It removes its own synthetic records.

Run the B11 equipment and reading checks with the same databases and grants. B11 adds
`GET/POST /equipment`, `GET/PATCH /equipment/{id}`,
`POST /equipment/{id}/replace`, `POST /equipment/{id}/archive`,
`GET/POST /readings`, `GET/PATCH /readings/{id}`, `POST /readings/validate` and
`GET /branches/{id}/periods/{month}`. Equipment commands are Z-only; manual readings
and corrections are E-only. The runtime role needs `SELECT, INSERT, UPDATE` on
`equipment` and `readings`, `SELECT, INSERT` plus `UPDATE (serial)` on `meters`, and
the B08 attachment grants for `reading_photo`. A channel keeps its serial number in
`meters` per `docs/DATABASE.md`; `PATCH /equipment/{id}` writes that column and the
card projection reads it. Equipment without a channel keeps the serial in
`equipment`.

B11-R1 and B11-R2 enforce the following rules:

- A cumulative value below the previous active reading, or below `meters.initial_value`
  when no predecessor exists, is a blocking `VALUE_DECREASE` error for manual input,
  edit, import, replacement and correction previews. Equality at either neighbour stays
  valid. `acknowledged_warnings` never clears a blocking error. The replacement and
  archive commands use the same bound under the office lock, so a closing `final` can no
  longer create a negative interval.
- POST and PATCH check the target month and the month of the nearest following active
  reading under the office row lock. A closed interval gives `409 PERIOD_CLOSED` with
  no reading row, revision, attachment link or audit event.
- The correction preview of M additionally requires at least one closed affected
  interval: the current month or the month of the nearest following reading. With both
  open it returns the blocking `PERIOD_OPEN` reason. A correction may lower the corrected
  value relative to its old value while the proposed value stays inside both cumulative
  boundaries; the `VALUE_DECREASE` and `VALUE_ABOVE_NEXT` errors still apply.
- The journal returns only the active revision of each logical reading; technical
  baseline/final rows remain visible. Previously issued revision IDs keep resolving to
  the current active revision, and a stale `If-Match` on an available reading gives
  `412 VERSION_CONFLICT`. `allowed_actions` reflects the author, the point state, the
  branch state and both periods. A detail read takes a shared lock on the office row
  from the scope check through the card and history queries, so the card, its revisions,
  the ETag and the scope decision come from one consistent pre- or post-edit snapshot.
- A month is complete for a continuing channel only with an active ordinary reading on
  the last calendar day; a series retired inside the month needs the special final
  reading on the retirement date. A baseline, a mid-month reading or a new series'
  baseline on the last day leaves the channel in `missing_meter_ids`. `close_due_on` is
  currently the fifth day of the next month until B13 adds `close_day_of_next_month`.
- The date-gap threshold (35 days) and the anomaly factor (3x the average positive
  growth) are temporary, unapproved constants; the acknowledgement mechanism is
  covered by the PostgreSQL regressions.

For the synthetic G2 stand, run the idempotent seed against the demo database, then
use the demo employee session through the same proxy origin:

```sh
uv run --locked pytest -q tests/integration/test_b11_postgres.py
G2_DATABASE_URL="$DEMO_DATABASE_URL" uv run --locked python scripts/seed_g2.py
```

G2 seeds a separate channel for office 1201 and 1202, a meter kind, a water resource
and the 42.50 tariff, plus October baselines. The employee of 1201 can validate and
create `100.00 → 101.00` (consumption `1.00`, cost `42.50`), while the 1202 channel
stays outside that actor's scope. Missing tariff leaves `cost_rub` empty. Reading
photo links use the B08 private volume, and typed reading fields use the B07
definitions with author and open-period checks.

The G2 demo water/heat fixture fills the two demo offices `1201` and `1202` with
electricity, water and heat channels, their October/November history and the control
tariffs. It is an explicit, idempotent command for the demo database and never touches
the primary database or closed periods. Run it once after `seed_demo` in a demo stand:

```sh
DEMO_MODE=true docker compose --env-file .env run --rm migrate \
  /app/.venv/bin/python -m scripts.seed_demo_water_heat
```

The same command works with the local migration DSNs and `DEMO_MODE=true`. Water and
heat readings stop on 2026-11-25 (`10 m3 / 425.00` and `2 Gcal / 4360.00` for October),
so November stays incomplete; the electricity channel of 1202 deliberately has no
October closing reading. Repeat runs reuse existing catalogue, meter, reading and
tariff rows and preserve manually entered readings.

For an already installed water or heat channel, the fixture preserves the
commissioning date, opening reading and tariff band. Missing readings use the demo
offsets from that channel's opening value. The command rolls back if the dates,
unit or adjacent readings are incompatible. Closed demo offices retain their status
and can receive missing historical readings in open periods. A missing reading
that would affect a closed period causes the entire run to roll back.

The R3 preflight regressions also need `POSTGRES_ADMIN_URL` (the disposable server's
`postgres` database), `APP_ROLE`, `APP_PASSWORD`, and `MIGRATOR_ROLE`. These must match
the runtime and migration DSNs above. Run `uv run --locked pytest -q tests/integration`
to include them. They temporarily grant and revoke privileges on the isolated test
server, compare roles, ACLs and data before/after rejected preparation, and require an
administrator connection. Never point this suite at a shared or production database.

The HTTP test inserts and removes its own synthetic account in the application database.
It verifies normalized-email login, generic authentication failures, cookie attributes,
CSRF rejection and acceptance, logout/revocation, rate limiting, demo pagination,
separate-database persona sessions, and Bearer precedence. It does not alter production
data.

Initial non-demo account credentials are provisioned from an operator shell, outside
HTTP, using the migration DSN. Password entry is hidden and only an Argon2id verifier is
stored. For a regional assignment, use the numeric PostgreSQL `region_code` as
`--scope-id`.

```sh
uv run --locked python scripts/bootstrap_user.py \
  --name 'Local Operator' --email operator@example.invalid --role A \
  --scope-kind network --scope-id network --scope-label 'Technical network'
```

## Notes

- Authentication and the six B04 session/demo routes are implemented.
- `SESSION_TTL_SECONDS` defaults to 28800 on the local deployment. B04 returns
  `session.read` and role-specific menu keys in each authenticated context. G1 checks
  session expiry and these response values against the frontend build.
