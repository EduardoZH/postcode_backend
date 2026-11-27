#!/bin/sh
set -eu

cd "$(dirname "$0")/.."

sync_dependencies() {
    uv sync --locked --python 3.12
}

lint() {
    uv run --locked --python 3.12 ruff check .
    uv run --locked --python 3.12 ruff format --check app tests migrations docker ml_stub scripts
}

test_without_database() {
    uv run --locked --python 3.12 pytest -q --ignore=tests/integration
}

usage() {
    printf 'Usage: %s [verify|sync|lint|test|db-smoke|compose-check]\n' "$0"
}

if [ "$#" -gt 1 ]; then
    usage >&2
    exit 2
fi

case "${1-verify}" in
    verify)
        sync_dependencies
        lint
        test_without_database
        ;;
    sync) sync_dependencies ;;
    lint) lint ;;
    test) test_without_database ;;
    db-smoke)
        if [ -z "${DATABASE_URL:-}" ]; then
            printf '%s\n' 'DATABASE_URL is required for the PostgreSQL smoke test.' >&2
            exit 1
        fi
        uv run --locked --python 3.12 pytest -q tests/integration/test_db_smoke.py
        ;;
    compose-check)
        docker compose --env-file .env.example config --quiet
        ;;
    -h|--help) usage ;;
    *)
        usage >&2
        exit 2
        ;;
esac
