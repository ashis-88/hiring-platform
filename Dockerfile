# One image for the API, the worker, the seed job and Fake_Sources; compose picks the command.
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

RUN pip install --no-cache-dir "uv>=0.5,<1" \
    && useradd --create-home --uid 10001 app

WORKDIR /app
COPY pyproject.toml uv.lock README.md alembic.ini ./
COPY src ./src
COPY migrations ./migrations

# The "fake" extra is only needed by the fake-sources service; it is small and keeps one image.
RUN uv sync --frozen --no-dev --extra fake \
    && mkdir -p /data/objects && chown -R app:app /data

ENV PATH="/app/.venv/bin:${PATH}" \
    HIRING_PLATFORM_HOST=0.0.0.0 \
    HIRING_PLATFORM_OBJECT_STORAGE_PATH=/data/objects

USER app
EXPOSE 8200
CMD ["hiring-platform-api"]
