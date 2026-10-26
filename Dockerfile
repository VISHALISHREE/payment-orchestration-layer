FROM python:3.12-slim

WORKDIR /app

# System deps: none required at build time -- psycopg[binary] ships its
# own bundled libpq, no libpq-dev/gcc needed for this project's wheels.

COPY pyproject.toml README.md ./
COPY app ./app
RUN pip install --no-cache-dir .

COPY migrations ./migrations
COPY alembic.ini ./alembic.ini

EXPOSE 8000

# Migrations run as part of container startup (docker-compose's `command`
# below), not baked into the image build, so the same image can be
# pointed at a fresh or already-migrated database without a rebuild.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
