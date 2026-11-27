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

## Notes

- `/api/v1` is reserved for public API routes (B04+).
- Authentication is added in B04.
