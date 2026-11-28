FROM python:3.12-slim-bookworm@sha256:0f086103b026048cc50cb5da25ec435c023c5241a83fc44daea593377abc61c4

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app
RUN pip install --no-cache-dir uv==0.9.13

COPY pyproject.toml uv.lock alembic.ini ./
COPY migrations ./migrations
RUN uv sync --locked --python 3.12 --no-dev --no-install-project

COPY app ./app
COPY docker/prepare_db_access.py ./docker/prepare_db_access.py
COPY docker/prepare_demo_db.py ./docker/prepare_demo_db.py
COPY scripts/bootstrap_user.py scripts/seed_demo.py scripts/seed_g2.py scripts/seed_demo_water_heat.py ./scripts/

RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /var/lib/postcode/files \
    && chown -R appuser:appuser /app /var/lib/postcode
USER appuser
EXPOSE 8000
CMD ["/app/.venv/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
