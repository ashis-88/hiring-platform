# Implementation Plan: Sourcing Intake

## Overview

Build the Hiring_Platform sourcing intake in dependency waves. A wave starts only when every task in the previous wave is complete. Each task ends with its tests passing and the gate green (`pytest`, `ruff check`, `ruff format --check`, `mypy --strict`). Tasks marked `*` are test-only tasks.

Phase B (consuming the Outreach_Service handoff, driving the Interview Agent, collecting results) is out of scope and gets its own spec.

## Tasks

- [x] 1. Wave 1: Foundation
  - [x] 1.1 Scaffold the service
    - `pyproject.toml` (uv, Python 3.12), scripts `hiring-platform-api`, `hiring-platform-worker`, `fake-sources`; optional group `fake` for Faker, fpdf2, python-docx.
    - `config.py` with `HIRING_PLATFORM_` prefix and `*_backend` settings; `container.py` with fail-closed checks for staging/production; app factory; problem-detail errors; correlation-ID middleware; redacting JSON logger; `/v1/health/live` and `/v1/health/ready`.
    - ruff, mypy strict, pytest and Hypothesis configuration; `.env.example`; `README.md` with run instructions.
    - _Requirements: 12.4, 12.6, 13.1, 13.4_
  - [x] 1.2 Implement persistence and migrations
    - Async engine, tenant unit of work setting `app.tenant_id` per transaction, SQLAlchemy models and the first Alembic migration for every table in the design, RLS on every tenant table, append-only trigger on `audit_events`.
    - _Requirements: 12.2, 12.5_
  - [x] 1.3 Implement security primitives and audit
    - API-key authentication (digest, role, tenant, revocation) and role guards; `SecretProviderPort` with environment adapter; HMAC webhook verifier with freshness window; audit recorder.
    - _Requirements: 4.2, 4.3, 12.1, 12.3, 12.5_
  - [x]* 1.4 Write foundation integration tests
    - Tenant isolation through RLS, append-only audit, API-key rejection paths, webhook verifier rejection paths, fail-closed container in production.
    - **Property 11: Webhook authentication precedes parsing**
    - _Requirements: 4.3, 12.1, 12.2, 12.6_

- [x] 2. Wave 2: Core contracts and job openings
  - [x] 2.1 Implement Job_Opening management
    - Job CRUD with optimistic versions, skills and slots, Match_Filter settings, Forwarding_Mode, daily cap, Profile_Snapshot_CV flag, provider job references, open/close transitions with validation, audit events.
    - _Requirements: 1.1–1.8, 4.6_
  - [x] 2.2 Define `sourced-candidate-v1` and normalization
    - Contract model with `extra="forbid"`; email, E.164 phone, experience parser, `skills-aliases-v1` alias table, field provenance structure.
    - _Requirements: 2.1–2.3, 5.1–5.6_
  - [x]* 2.3 Write normalization property tests
    - **Property 1: Normalization is idempotent**
    - **Property 2: Experience parsing is bounded and order-independent**
    - **Property 3: Phone normalization agrees with E.164**
    - _Requirements: 5.2, 5.3, 5.5_

- [x] 3. Wave 3: Fake Sources
  - [x] 3.1 Build the Fake_Sources data generator and pull APIs
    - Seeded `en_IN` generator, Naukri-style and LinkedIn-style shapes, search with cursor paging, profile and resume endpoints with API-key auth, PDF/DOCX/text resume rendering, `/admin/reset`.
    - _Requirements: 11.1, 11.2_
  - [x] 3.2 Add scenarios, push and fault injection
    - Named scenarios from Requirement 11.3, `/admin/push` with signed webhooks, `/admin/faults` for error rate, latency, 429 bursts and `Retry-After`.
    - _Requirements: 11.3–11.5_
  - [x]* 3.3 Write Fake_Sources tests
    - **Property 13: Fake data is deterministic**
    - Each scenario produces the documented defect; pushed webhooks verify with the shared secret.
    - _Requirements: 11.2–11.4_

- [x] 4. Wave 4: Source adapters and intake paths
  - [x] 4.1 Implement the source adapter port and HTTP client
    - `SourceProviderPort`, shared httpx client with timeouts, backoff, jitter and `Retry-After`; `ProviderAuthError` handling.
    - _Requirements: 3.5, 3.6_
  - [x] 4.2 Implement the Naukri and LinkedIn adapters
    - Search, profile, resume download, `to_sourced_candidate` mapping, `parse_webhook`; Fake_Sources base URLs rejected in staging/production.
    - _Requirements: 2.4, 3.3, 3.4, 11.6_
  - [x] 4.3 Implement the raw store and webhook receiver
    - `POST /v1/sources/{provider}/webhooks`, raw records plus `process_raw_record` command in one transaction, duplicate-event handling, quarantine store.
    - _Requirements: 4.1–4.5, 2.4_
  - [x]* 4.4 Write adapter contract tests
    - Run both adapters against the Fake_Sources ASGI app: paging, resume download, 429 and 5xx retry, 401 disablement, malformed payload quarantine.
    - _Requirements: 3.3–3.6, 2.4_

- [x] 5. Wave 5: Ingestion
  - [x] 5.1 Implement the outbox and worker supervisor
    - Leased `SKIP LOCKED` claims, fenced completion, `retry-v1`, dead letters, `hiring-platform-worker` entry point running the poller, outbox and slot-expiry loops.
    - _Requirements: 3.2, 10.8_
  - [x] 5.2 Implement the ingestion pipeline and de-duplication
    - Raw record → Sourced_Candidate → normalize → resolve → merge with provenance → duplicate flags → Application creation for pull runs and mapped push jobs; duplicate-flag review endpoints.
    - _Requirements: 2.4, 3.8, 4.6, 4.7, 5.6, 6.1–6.6_
  - [x] 5.3 Implement CV fetch and storage
    - `ObjectStoragePort` with local filesystem adapter, content sniffing, size limit, checksum, current-CV selection, rejection reasons.
    - _Requirements: 7.1–7.5_
  - [x] 5.4 Implement the sourcing poller
    - Due-query selection, cursor persistence and resume, result cap, run records, manual run endpoint, provider disablement with audit.
    - _Requirements: 3.1–3.8_
  - [x]* 5.5 Write ingestion property and integration tests
    - **Property 4: De-duplication never merges on conflicting keys**
    - **Property 5: One Application per Candidate and job**
    - **Property 6: Merge is deterministic**
    - **Property 12: Quarantine isolates**
    - _Requirements: 2.4, 6.3–6.5_

- [x] 6. Wave 6: Applications
  - [x] 6.1 Implement the Match_Filter and overrides
    - Pure evaluator with per-rule results, `excluded` status, override endpoint with mandatory reason, re-evaluation on Candidate or Match_Filter change.
    - _Requirements: 8.1–8.5_
  - [x] 6.2 Implement the Readiness_Check and Profile_Snapshot_CV
    - Missing-item list, `incomplete`/`ready` transitions, re-run on data change, snapshot renderer, application listing endpoint.
    - _Requirements: 9.1–9.4, 13.3_
  - [x]* 6.3 Write application property tests
    - **Property 7: Match filter is pure**
    - **Property 8: Readiness lists every missing item**
    - _Requirements: 8.2, 9.1, 9.3_

- [x] 7. Wave 7: Forwarding to the Outreach_Service
  - [x] 7.1 Implement the Outreach_Request builder
    - Field mapping, future-slot filter, vendored `outreach-request-v1.schema.json` with refresh script, schema and semantic validation.
    - _Requirements: 10.3, 10.4_
  - [x] 7.2 Implement the Outreach client and forwarder
    - `OutreachClientPort` with HTTP and in-memory adapters, Idempotency-Key versioning, response classification, global pause flag, approval and retry endpoints, auto-mode daily cap, operator notifications.
    - _Requirements: 10.1, 10.2, 10.5–10.11_
  - [x]* 7.3 Write forwarding property and contract tests
    - **Property 9: Built requests conform**
    - **Property 10: Forwarding is at most once**
    - _Requirements: 10.3–10.5, 10.10_

- [ ] 8. Wave 8: Local stack and end-to-end
  - [x] 8.1 Add the local stack
    - `docker-compose.yml` with PostgreSQL, API, worker and Fake_Sources; seed script for a demo tenant, API keys and one open job with Naukri and LinkedIn queries; operator endpoints for quarantine, dead letters, provider enable and forwarding resume.
    - _Requirements: 13.1, 13.2_
  - [x]* 8.2 Write the end-to-end test against a local Outreach_Service
    - Happy path from a Fake_Sources Naukri profile to an Outreach_Service record; each negative scenario ends in the expected Application status; correlation ID traceable from raw record to forwarding attempt.
    - _Requirements: 3, 4, 9, 10, 13.4_
  - [ ] 8.3 Final checkpoint
    - Full gate green, README run guide and scenario catalogue complete, all task boxes ticked.
