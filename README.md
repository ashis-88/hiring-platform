# Hiring Platform

The upstream system for the Candidate Outreach Scheduling Service. It receives candidate profiles from job-portal partner APIs (Naukri, LinkedIn), normalizes and de-duplicates them, attaches them to job openings, checks that each candidate is complete, and forwards ready candidates to the Outreach Service as `outreach-request-v1` submissions.

Partner API contracts are still being agreed. Until then a bundled Fake Sources service imitates both partners over HTTP with synthetic data.

## Specification

- [Requirements](.kiro/specs/sourcing-intake/requirements.md)
- [Technical design](.kiro/specs/sourcing-intake/design.md)
- [Implementation tasks](.kiro/specs/sourcing-intake/tasks.md)

## Status

Wave 1 (foundation) is implemented: configuration, dependency container with fail-closed checks, error envelope, correlation IDs, redacting JSON logs, health probes, the full database schema with row-level security, API-key authentication, the secret-provider port, webhook HMAC verification and the audit trail. Later waves are tracked in `tasks.md`.

## Requirements

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- Docker, for PostgreSQL and the integration tests

## Getting started

```bash
uv sync --extra dev
cp .env.example .env            # then change the passwords
docker compose up -d postgres
uv run alembic upgrade head     # uses HIRING_PLATFORM_MIGRATION_DATABASE_URL
```

The migration creates a `hiring_app` group role without `BYPASSRLS`. Create the runtime login role once and make it a member:

```sql
CREATE ROLE hiring_app_login LOGIN PASSWORD 'change-me' IN ROLE hiring_app;
```

Then run the API:

```bash
uv run hiring-platform-api      # http://127.0.0.1:8200/v1/health/ready
```

## Tests

```bash
uv run pytest                   # unit, property and integration tests
uv run pytest -m "not integration"
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

Integration tests start a disposable `postgres:16-alpine` container through Docker, or use `TEST_DATABASE_URL` (migrator) and `TEST_DATABASE_APP_URL` (runtime role) when set. They are skipped when neither Docker nor those variables are available.

## Configuration

All settings use the `HIRING_PLATFORM_` prefix; see `.env.example`. Secrets are never configuration values. The configuration names a secret and the secret provider fetches it; the local provider reads `HIRING_PLATFORM_SECRET_<NAME>` variables and is refused in staging and production.
