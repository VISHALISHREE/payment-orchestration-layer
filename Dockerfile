FROM python:3.12-slim

WORKDIR /app

# System deps: none required at build time -- psycopg[binary] ships its
# own bundled libpq, no libpq-dev/gcc needed for this project's wheels.

COPY pyproject.toml README.md ./
COPY app ./app
RUN pip install --no-cache-dir .

COPY migrations ./migrations
COPY alembic.ini ./alembic.ini

# Run as a non-root user -- python:3.12-slim's default is root, which is
# unnecessary privilege for a process that only needs to bind to port
# 8000 and talk to Postgres over the network. Flagged and fixed as part
# of this project's security review (Dockerfile had no USER directive).
RUN useradd --create-home --uid 1000 appuser && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

# Migrations run as part of container startup (docker-compose's `command`
# below), not baked into the image build, so the same image can be
# pointed at a fresh or already-migrated database without a rebuild.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
