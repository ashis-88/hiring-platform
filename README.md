# Hiring Platform

The upstream system for the Candidate Outreach Scheduling Service. It takes candidate profiles from job-portal partner APIs (Naukri, LinkedIn), normalizes and de-duplicates them, attaches them to job openings, checks that each candidate has everything outreach needs, and forwards ready candidates to the Outreach Service as `outreach-request-v1` submissions. Once the Outreach Service has booked an interview, the platform receives its signed status event, pulls the scheduled handoff, and runs the interview through the Interview Agent: prepare before the slot, start at the slot, follow it and store the report.

Partner API contracts are still being agreed. Until then the bundled **Fake Sources** service imitates both partners over HTTP with synthetic data. Partner field names live only in `src/hiring_platform/sourcing/naukri.py`, `src/hiring_platform/sourcing/linkedin.py` and their Fake Sources counterparts, so the real contracts change those files and nothing else.

**Provider connectors (V2 task 13).** With `HIRING_PLATFORM_SOURCE_API_BACKEND=injected` the service uses the official partner connectors in `src/hiring_platform/connectors/`, driven by versioned contract files under `contracts/partners/`. The bundled contract files are **UNCERTIFIED** assumptions until Naukri and LinkedIn provide their partner specifications; production refuses them, and staging and production refuse Fake Sources. Webhook replay protection, per-tenant quota, credential rotation, reconciliation, operator health and the certification harness are described in [docs/provider-connectors.md](docs/provider-connectors.md).

**Data protection and governance (V2 task 12).** Candidate contacts, raw partner payloads, CVs, stored Outreach requests, interview handoffs and reports are envelope-encrypted per tenant (AES-256-GCM, keys wrapped by a KEK outside the database); contacts are matched by HMAC blind index and shown as masked fragments. Retention profiles with tenant policies, legal holds, access audit and data-subject linkage (export, erasure) are under `/v1/privacy` (admin). Configure `HIRING_PLATFORM_SECRET_DATA_KEK` locally (`openssl rand -base64 32`); staging and production need `KEY_WRAPPER_BACKEND=aws_kms` (or an injected KMS key wrapper). Existing plaintext is encrypted by the worker after migration 0005; `hiring-platform-data-protection status` shows progress. See [docs/data-protection.md](docs/data-protection.md).

## Specification

- Phase A, sourcing intake: [requirements](.kiro/specs/sourcing-intake/requirements.md), [design](.kiro/specs/sourcing-intake/design.md), [tasks](.kiro/specs/sourcing-intake/tasks.md) (all waves complete)
- Phase B, interview orchestration: [requirements](.kiro/specs/interview-orchestration/requirements.md), [design](.kiro/specs/interview-orchestration/design.md), [tasks](.kiro/specs/interview-orchestration/tasks.md) (implementation and test wave complete, including the full-chain end-to-end test)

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

Phase B picks up when the Outreach Service books the interview:

```
Outreach Service --signed downstream-status-v1--> POST /v1/tenants/{tenant}/outreach/status-events
   │  HMAC over "{timestamp}.{body}" (ISO-8601 timestamp, 5 min window); stored once per event_id
   ▼
process_outreach_event (outbox): interview.scheduled -> GET /v1/outreach-records/{id}/handoff
   │  map outreach_record_id -> application/candidate/job; new confirmed slot supersedes
   │  an unstarted interview; interview.unscheduled cancels it
   ▼
interviews (worker loop "interview_scheduler", leased rows):
   starts_at - lead time: re-fetch handoff, Interview Agent prepare (local JD + profile text + CV)
   starts_at:             record "starting", then start (reconciled via status after a crash)
   then:                  poll status -> completed -> poll report -> store report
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

### Interviews (Phase B)

The worker runs the interview scheduler. By default it uses the in-process fake Interview Agent, which completes a started session after `LOCAL_INTERVIEW_AGENT_COMPLETE_AFTER_SECONDS` (60) and returns a synthetic report. Its sessions live in the worker's memory, so restarting the worker mid-interview fails that interview with `agent_session_lost`.

To use a real Interview Agent:

```bash
INTERVIEW_AGENT_BACKEND=injected \
INTERVIEW_AGENT_BASE_URL=http://host.docker.internal:8100 \
INTERVIEW_AGENT_API_KEY=<agent key> \
docker compose up --build
```

For the Outreach Service side, register a downstream subscription for the demo tenant whose endpoint is `http://<host reachable from Outreach>:8200/v1/tenants/00000000-0000-4000-8000-000000000001/outreach/status-events` and whose signing secret (the Outreach `downstream-webhook-signing-key`) equals `OUTREACH_STATUS_WEBHOOK_SECRET` (default `dev-outreach-status-webhook-secret`), and give the platform a principal with the `downstream_service` role and the `candidate:read` scope (plus `cv:read` for CV grants) through `OUTREACH_DOWNSTREAM_TOKEN` (default `dev-outreach-downstream-token`). `scripts/e2e/outreach_local.py` does all of this from environment variables; see "Full chain: partner to interview report".

The agent's prepare call carries `behavior` (question kinds `technical` and `behavioral`, the slot length as the time limit, clamped to 1-240 minutes) and `evaluation_criteria` (one dimension per required job skill, scored 1-5, at most 20, or `Overall` when the job has none).

```bash
curl -s -H "$KEY" "http://127.0.0.1:8200/v1/jobs/<job-id>/interviews?state=completed"
curl -s -H "$KEY" http://127.0.0.1:8200/v1/interviews/<interview-id>    # includes the report
```

Interview states: `scheduled` → `prepared` → `starting` → `in_progress` → `awaiting_report` → `completed`, or the terminal `failed` (with `failure_code`), `cancelled` (unscheduled) and `superseded` (rescheduled). Failure codes include `start_window_missed`, `agent_validation_failed`, `agent_session_failed`, `agent_session_lost`, `status_timeout`, `report_timeout` and the last transient error code once retries run out.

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

### Full chain: partner to interview report

`tests/e2e/test_interview_full_chain.py` runs three real services over HTTP:

- the Hiring Platform, served by uvicorn on a free port inside the test process, with its worker running in the background;
- the Outreach Service (`scripts/e2e/outreach_local.py`) with its embedded worker, local Bolna, Resend and Google Calendar clients, and the real signing downstream webhook client;
- the Interview Agent's real HTTP app with fake Recall and Gemini (`../ai-interview-agent_Service/scripts/e2e_fake_agent.py`), which also plays the meeting bot so a started interview completes.

The test pushes a signed Naukri webhook, approves the application (manual forwarding), approves any Outreach review items, posts a native Bolna completion (interested, offered slot 1), reschedules to slot 2 through Outreach's slot-selection route, and then waits for the scheduler to prepare the agent session a minute before slot 2, start it, poll it and store the report. It asserts through `GET /v1/interviews/{id}` (state `completed`, report present, the first interview `superseded`) and prints a timeline. Slots are two to four minutes ahead, the prepare lead is 1 minute and polls are 1 second, so the test takes about four to five minutes plus service start-up. It reads the Outreach database only to learn the Bolna execution id (the local Bolna client exposes none over HTTP) and timeline timestamps.

```bash
.venv/Scripts/python -m pytest -s tests/e2e/test_interview_full_chain.py
```

It also needs `../ai-interview-agent_Service` with its `.venv`; otherwise it is skipped.

The Outreach launcher takes everything the chain needs from the environment, so the same setup works by hand (run it from the Outreach checkout with that checkout's interpreter):

| Variable | Outreach side | Hiring Platform side |
|---|---|---|
| `OUTREACH_UPSTREAM_TOKEN` | `upstream_system` principal, `outreach:write` | secret `outreach-api-token` |
| `OUTREACH_DOWNSTREAM_TOKEN` | `downstream_service` principal, `candidate:read`, `cv:read` | secret `outreach-downstream-token` |
| `OUTREACH_STATUS_WEBHOOK_SECRET` | secret `downstream-webhook-signing-key` (selects the real signing webhook client) | secret `outreach-status-webhook-{tenant_id}` |
| `OUTREACH_STATUS_EVENTS_URL` | subscribed through `POST /v1/downstream-subscriptions` once the API is live | `http://<host>:<port>/v1/tenants/{tenant_id}/outreach/status-events` |
| `OUTREACH_REVIEWER_TOKEN` | `review_operator` principal, `review:resolve` | (used by the test) |
| `OUTREACH_BOLNA_WEBHOOK_TOKEN` | secret `bolna-webhook-token-{tenant_id}` for native Bolna callbacks | (used by the test) |
| `OUTREACH_EMBEDDED_WORKER=1` | runs the worker in the API process (required: local stores are in memory) | |
| `OUTREACH_CONTACT_PERMISSION_BASIS` | `review` (default) or `upstream_attestation` | |
| `OUTREACH_TENANT_ID`, `OUTREACH_PORT`, `OUTREACH_DATABASE_URL` | tenant of every principal, port, migrated database | the same tenant ID |

`OUTREACH_OPERATOR_TOKEN` names the `security_operator` used for the subscription; one is generated when it is not set. The Hiring Platform also needs `INTERVIEW_AGENT_BACKEND=injected`, `INTERVIEW_AGENT_BASE_URL` and the `interview-agent-api-key` secret equal to the agent launcher's `AGENT_E2E_API_KEY`.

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
| `outreach-downstream-token` | bearer token for the Outreach handoff (`downstream_service` role) |
| `outreach-status-webhook-{tenant_id}` | per-tenant secret that signs Outreach status events |
| `interview-agent-api-key` | `X-API-Key` for the Interview Agent |

Phase B settings (all with the `HIRING_PLATFORM_` prefix):

| Setting | Default | Meaning |
|---|---|---|
| `OUTREACH_BASE_URL` | `http://127.0.0.1:8000/v1` | shared with Phase A; the handoff is `{base}/outreach-records/{id}/handoff` |
| `OUTREACH_DOWNSTREAM_TOKEN_SECRET` | `outreach-downstream-token` | secret name of the handoff credential |
| `INTERVIEW_AGENT_BACKEND` | `local` | `local` fake or `injected` HTTP adapter |
| `INTERVIEW_AGENT_BASE_URL` | `http://127.0.0.1:8100` | agent routes are `{base}/api/interviews/...`; HTTPS in staging/production |
| `INTERVIEW_AGENT_API_KEY_SECRET` | `interview-agent-api-key` | secret name of the agent key |
| `INTERVIEW_AGENT_TIMEOUT_SECONDS` | 60 | per call; with `OUTREACH_TIMEOUT_SECONDS` it must stay below `WORKER_LEASE_SECONDS` |
| `INTERVIEW_PREPARE_LEAD_MINUTES` | 10 | prepare this long before the slot |
| `INTERVIEW_START_GRACE_MINUTES` | 15 | never start later than slot + grace |
| `INTERVIEW_STATUS_POLL_SECONDS` / `INTERVIEW_REPORT_POLL_SECONDS` | 30 / 30 | poll intervals |
| `INTERVIEW_OVERRUN_MINUTES` | 60 | fail a session still running at slot + duration + overrun |
| `INTERVIEW_REPORT_TIMEOUT_MINUTES` | 60 | fail when no report arrives this long after completion |
| `INTERVIEW_MAX_ATTEMPTS`, `INTERVIEW_RETRY_BASE_SECONDS`, `INTERVIEW_RETRY_CAP_SECONDS` | 5, 15, 300 | transient-failure backoff before the interview starts |
| `LOCAL_INTERVIEW_AGENT_COMPLETE_AFTER_SECONDS` | 60 | fake agent only |

The status-event receiver reuses `WEBHOOK_TIMESTAMP_TOLERANCE_SECONDS` (300) and `WEBHOOK_MAX_BODY_BYTES`.

Every external dependency has a `*_backend` setting (`local` or `injected`). In `staging` and `production` the service refuses to start with any `local` backend, with partner URLs that are not HTTPS or point at a local host (which keeps Fake Sources out), or with a non-HTTPS Outreach URL. `INTERVIEW_AGENT_BACKEND=local` (the fake agent) is refused there too, and the injected agent URL must be HTTPS.

### Production composition (V2 task 12.1)

The API and the worker compose the same container through `composition.build_container`. The secret provider, object storage, operator notifier and tenant-key wrapper each accept a managed adapter shipped here: `SECRET_PROVIDER_BACKEND=aws_secrets_manager`, `OBJECT_STORAGE_BACKEND=s3` (SSE-KMS), `OPERATOR_NOTIFIER_BACKEND=novu` and `KEY_WRAPPER_BACKEND=aws_kms`. Staging and production also require `TELEMETRY_EXPORTER=otlp` (OpenTelemetry traces and metrics over OTLP/HTTP). A refused configuration exits with status 78 and lists every offence. `GET /ready` reports each port's adapter and the result of every non-mutating readiness probe; the worker serves `/health/live`, `/health/ready` and `/ready` when `WORKER_HEALTH_PORT` is set. See [docs/production-composition.md](docs/production-composition.md).

## API overview

| Area | Routes |
|---|---|
| Jobs | `POST/GET /v1/jobs`, `GET/PATCH /v1/jobs/{id}` (If-Match), `POST /v1/jobs/{id}/open`, `/close`, `PUT /v1/jobs/{id}/provider-refs` |
| Sourcing | `POST/GET /v1/jobs/{id}/sourcing-queries`, `PATCH …/{qid}`, `POST …/{qid}/run`, `GET …/{qid}/runs` |
| Webhooks | `POST /v1/tenants/{tenant_id}/sources/{provider}/webhooks` (HMAC) |
| Outreach events | `POST /v1/tenants/{tenant_id}/outreach/status-events` (HMAC, ISO-8601 timestamp) |
| Interviews | `GET /v1/jobs/{id}/interviews?state=`, `GET /v1/candidates/{id}/interviews`, `GET /v1/interviews/{id}` |
| Candidates | `GET /v1/candidates`, `GET /v1/candidates/{id}`, `GET /v1/duplicate-flags`, `POST /v1/duplicate-flags/{id}/resolve` |
| Applications | `GET/POST /v1/jobs/{id}/applications`, `GET /v1/applications/{id}`, `POST /v1/applications/{id}/override-match`, `POST /v1/applications/approve`, `POST /v1/applications/{id}/retry` |
| Operator | `GET /v1/operator/status`, `/quarantine`, `/dead-letters`, `POST /v1/operator/providers/{p}/enable`, `/forwarding/resume` |
| Connectors | `GET /v1/operator/connectors/health`, `PUT …/connectors/{p}/quota`, `GET …/connectors/discrepancies`, `POST …/discrepancies/{id}/resolve`, `POST …/connectors/{p}/reconcile`, `GET/POST /v1/jobs/{id}/provider-posts[/{p}]` |
| Health | `GET /v1/health/live`, `/v1/health/ready`, `GET /ready` (composition and capability probes) |

Interactive docs are at `/docs` outside production.

## Not in scope here

Scoring or acting on interview reports, sending results back to the Outreach Service (it has no route for that) and platform-initiated rescheduling are not covered by Phase A or Phase B.
