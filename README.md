# Hiring Platform

The upstream system for the Candidate Outreach Scheduling Service. It takes candidate profiles from job-portal partner APIs (Naukri, LinkedIn), normalizes and de-duplicates them, attaches them to job openings, checks that each candidate has everything outreach needs, and forwards ready candidates to the Outreach Service as `outreach-request-v1` submissions.

Partner API contracts are still being agreed. Until then the bundled **Fake Sources** service imitates both partners over HTTP with synthetic data. Partner field names live only in `src/hiring_platform/sourcing/naukri.py`, `src/hiring_platform/sourcing/linkedin.py` and their Fake Sources counterparts, so the real contracts change those files and nothing else.

## Specification

- [Requirements](.kiro/specs/sourcing-intake/requirements.md)
- [Technical design](.kiro/specs/sourcing-intake/design.md)
- [Implementation tasks](.kiro/specs/sourcing-intake/tasks.md) (all waves complete)

## How it works

```
Fake Sources / partner APIs
   │  pull: sourcing queries run by the worker      push: signed webhooks
   ▼                                                 ▼
raw_source_records (+ process_raw_record command, same transaction)
   │  adapter -> sourced-candidate-v1 -> normalize   (malformed -> quarantine)
   ▼
candidates (de-duplicated by partner ID, email, phone; conflicts flagged, never merged)
   │  fetch_cv: download, sniff type, size check, store, make current
   ▼
applications: match filter -> readiness -> excluded | incomplete | ready
   │  manual_approval: recruiter approves      auto: queued when ready (daily cap)
   ▼
forward_application: build + validate against the vendored Outreach schema,
store the exact bytes, POST with Idempotency-Key hp-app-{id}-v{n}
   ▼
Outreach Service POST /v1/outreach-records  -> forwarded (outreach_record_id stored)
```

All side effects go through a transactional outbox with leased, fenced workers and the `retry-v1` policy. Every tenant table is under PostgreSQL row-level security.

## Requirements

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- Docker, for PostgreSQL, the integration tests and the local stack

## Run the local stack

```bash
docker compose up --build
```

This starts PostgreSQL (port 5434), runs migrations and the demo seed, then starts the API (http://127.0.0.1:8200), the worker and Fake Sources (http://127.0.0.1:8300). The seed creates:

| What | Value |
|---|---|
| Tenant | `00000000-0000-4000-8000-000000000001` |
| Recruiter key | `hp_demo-recruiter-key-change-me` |
| Operator key | `hp_demo-operator-key-change-me` |
| Demo job | "Senior Java Developer (demo)", open, manual approval, Naukri ref `NKJOB-DEMO`, LinkedIn ref `urn:li:jobPosting:demo`, one sourcing query per partner |

Within a minute the worker has run both sourcing queries. Check with:

```bash
uv run python scripts/smoke_stack.py --push    # also pushes 3 profiles through a signed webhook
```

Try the API:

```bash
KEY="Authorization: Bearer hp_demo-recruiter-key-change-me"
curl -s -H "$KEY" http://127.0.0.1:8200/v1/jobs
curl -s -H "$KEY" "http://127.0.0.1:8200/v1/jobs/<job-id>/applications?status=ready"
curl -s -H "$KEY" -H "Content-Type: application/json" \
     -d '{"application_ids": ["<id>"]}' http://127.0.0.1:8200/v1/applications/approve
```

Forwarding needs an Outreach Service. Point `OUTREACH_BASE_URL` and `OUTREACH_API_TOKEN` at one before `docker compose up` (default `http://host.docker.internal:8000/v1`); see "End-to-end with the Outreach Service" for a local one.

## Fake Sources

Admin routes (no authentication; bind to localhost only):

| Route | Purpose |
|---|---|
| `POST /admin/reset?seed=&size=` | regenerate the default dataset |
| `GET /admin/scenarios` | list scenarios |
| `POST /admin/scenarios/{name}` | load a scenario; returns each profile with its expected outcome |
| `PUT /admin/faults` | `error_rate`, `latency_ms`, `burst_429`, `retry_after_seconds`, `auth_fail`, `provider` |
| `POST /admin/push` | push profiles to a Hiring Platform webhook, signed with the partner secret |

Scenarios:

| Name | What it contains | Expected outcome |
|---|---|---|
| `happy_path` | 3 Naukri + 2 LinkedIn complete Java/Bengaluru profiles | ready |
| `missing_email` | Naukri profile without email | incomplete: email |
| `missing_phone` | LinkedIn profile without phone | incomplete: phone |
| `missing_resume` | Naukri profile without resume | incomplete: cv (ready if the job allows a profile-snapshot CV) |
| `cross_source_duplicate` | same person on both partners | one candidate, two partner profiles |
| `conflicting_contacts` | third profile with the first's email and the second's phone | new candidate plus duplicate flags |
| `malformed_payload` | Naukri profile with wrong field types | quarantined |
| `oversized_resume` | 11 MB resume | CV rejected: too_large |
| `disguised_resume` | executable declared as PDF | CV rejected: type_mismatch |
| `rate_limit_burst` | happy path behind three 429s | ready after retries |

## Development

```bash
uv sync --extra dev --extra fake
cp .env.example .env
docker compose up -d postgres
uv run alembic upgrade head
HIRING_PLATFORM_APP_PASSWORD=change-me uv run hiring-platform-seed
uv run hiring-platform-api        # http://127.0.0.1:8200/v1/health/ready
uv run hiring-platform-worker     # or --once for a single tick
uv run fake-sources               # http://127.0.0.1:8300
```

## Tests

```bash
powershell -ExecutionPolicy Bypass -File scripts/gate.ps1   # ruff, format, mypy --strict, full suite
uv run pytest -m "not integration"                          # no Docker needed
```

- Integration tests start a disposable `postgres:16-alpine` container, or use `TEST_DATABASE_URL` (migrator) and `TEST_DATABASE_APP_URL` (runtime role).
- Property tests (Hypothesis, `tests/properties`, 100 examples by default; `HYPOTHESIS_PROFILE=dev` for 25) cover the 13 correctness properties in the design.
- Contract tests run the source adapters against the Fake Sources ASGI app, and run built requests through the **real** Outreach Service validator when its checkout sits next to this repository.

### End-to-end with the Outreach Service

`tests/e2e` starts a real Outreach Service process on its own migrated database, runs Fake Sources and the Hiring Platform in-process, and checks the whole path: sourcing through a 429 burst, CV fetch, evaluation, auto forwarding, accepted intake attempts and outreach records on the Outreach side, idempotent replay, a signed webhook push, an incomplete candidate and a quarantined payload.

It needs the Outreach Service checkout at `../ai_agentic_Calling_Emailing_and_Scheduling` with its virtualenv (`uv sync` there); otherwise it is skipped. To run an Outreach Service yourself with this platform registered as its upstream system, see `scripts/e2e/outreach_local.py`.

When the Outreach Service contract changes, refresh the vendored schema:

```bash
uv run python scripts/refresh_outreach_schema.py
```

## Configuration

Settings use the `HIRING_PLATFORM_` prefix; see `.env.example` and `src/hiring_platform/config.py`. Configuration names secrets and never holds them. The local secret provider reads `HIRING_PLATFORM_SECRET_<NAME>`:

| Secret name | Used for |
|---|---|
| `naukri-api-key`, `linkedin-api-token` | partner API credentials |
| `outreach-api-token` | bearer token for the Outreach Service (`upstream_system`, `outreach:write`) |
| `webhook-{provider}-{tenant_id}` | per-tenant partner webhook secret |

Every external dependency has a `*_backend` setting (`local` or `injected`). In `staging` and `production` the service refuses to start with any `local` backend, with partner URLs that are not HTTPS or point at a local host (which keeps Fake Sources out), or with a non-HTTPS Outreach URL.

## API overview

| Area | Routes |
|---|---|
| Jobs | `POST/GET /v1/jobs`, `GET/PATCH /v1/jobs/{id}` (If-Match), `POST /v1/jobs/{id}/open`, `/close`, `PUT /v1/jobs/{id}/provider-refs` |
| Sourcing | `POST/GET /v1/jobs/{id}/sourcing-queries`, `PATCH …/{qid}`, `POST …/{qid}/run`, `GET …/{qid}/runs` |
| Webhooks | `POST /v1/tenants/{tenant_id}/sources/{provider}/webhooks` (HMAC) |
| Candidates | `GET /v1/candidates`, `GET /v1/candidates/{id}`, `GET /v1/duplicate-flags`, `POST /v1/duplicate-flags/{id}/resolve` |
| Applications | `GET/POST /v1/jobs/{id}/applications`, `GET /v1/applications/{id}`, `POST /v1/applications/{id}/override-match`, `POST /v1/applications/approve`, `POST /v1/applications/{id}/retry` |
| Operator | `GET /v1/operator/status`, `/quarantine`, `/dead-letters`, `POST /v1/operator/providers/{p}/enable`, `/forwarding/resume` |
| Health | `GET /v1/health/live`, `/ready` |

Interactive docs are at `/docs` outside production.

## Not in scope here

Consuming the Outreach Service's scheduled-interview handoff, driving the Interview Agent and collecting interview results are Phase B and get their own spec.
