# One image for the API, the worker, the seed job and Fake_Sources; compose picks the command.
# Production images: build with --build-arg INSTALL_FAKE_SOURCES=0 so the "fake" extra (synthetic
# data and resume rendering for Fake_Sources) is not installed. The platform never imports it.
FROM python:3.12-slim AS base

ARG INSTALL_FAKE_SOURCES=1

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
# Partner contract files (V2 task 13). Deployments may mount certified ones over these.
COPY contracts ./contracts

# The "fake" extra is only needed by the fake-sources service.
RUN if [ "$INSTALL_FAKE_SOURCES" = "1" ]; then EXTRAS="--extra fake"; else EXTRAS=""; fi \
    && uv sync --frozen --no-dev $EXTRAS \
    && mkdir -p /data/objects && chown -R app:app /data

ENV PATH="/app/.venv/bin:${PATH}" \
    HIRING_PLATFORM_HOST=0.0.0.0 \
    HIRING_PLATFORM_OBJECT_STORAGE_PATH=/data/objects

USER app
EXPOSE 8200
CMD ["hiring-platform-api"]
