# Technical Design: Sourcing Intake

## Overview

The Hiring_Platform is a Python 3.12 FastAPI service with a separate worker process, backed by PostgreSQL 16. It follows the conventions of the Outreach_Service so the two codebases read the same way: SQLAlchemy 2 async with psycopg 3, Alembic migrations, Pydantic v2 contracts with `extra="forbid"`, a dependency container, the port triad for every external dependency, a transactional outbox with leased workers, and Hypothesis property tests.

Fake_Sources is a second FastAPI application in the same repository. It is a development and test tool, not a production component.

```mermaid
flowchart LR
    subgraph Partners["Source providers (fake now, partner APIs later)"]
        NK[Naukri API]
        LI[LinkedIn API]
    end
    subgraph HP[Hiring Platform]
        API[REST API]
        WH[Webhook receiver]
        W[Worker: poller, processor, CV fetcher, forwarder]
        DB[(PostgreSQL)]
        OS[(Object storage)]
    end
    OUT[Outreach Service<br/>POST /v1/outreach-records]
    R[Recruiter]

    R -->|jobs, queries, approvals| API
    W -->|search / profile / resume| NK
    W -->|search / profile / resume| LI
    NK -->|signed webhook| WH
    LI -->|signed webhook| WH
    API --> DB
    WH --> DB
    W --> DB
    W --> OS
    W -->|outreach-request-v1| OUT
```

## Repository Layout

```
hiring-platform/
  pyproject.toml              # uv-managed; scripts: hiring-platform-api, hiring-platform-worker, fake-sources
  alembic.ini
  migrations/versions/
  docker-compose.yml          # postgres, api, worker, fake-sources
  .env.example
  src/hiring_platform/
    app.py  main.py  config.py  container.py  errors.py  logging.py
    api/            routes: jobs, sourcing_queries, candidates, applications, webhooks, operator, health
    domain/         enums, identifiers, state transitions
    jobs/           job service, slot rules, match-filter settings
    sourcing/
      contract.py   SourcedCandidateV1
      ports.py      SourceProviderPort
      http.py       shared httpx client with retry/backoff
      naukri.py     NaukriAdapter
      linkedin.py   LinkedInAdapter
      poller.py     Sourcing_Query runner
    ingestion/
      raw_store.py  normalize.py  skills_aliases.py  dedupe.py  pipeline.py  quarantine.py
    cv/             cv service, content sniffing, profile snapshot
    applications/   match_filter.py  readiness.py  service.py
    forwarding/
      builder.py    Outreach_Request builder + schema validation
      client.py     OutreachClientPort + HTTP adapter
      service.py    forwarder, error classification, pause switch
    workers/        outbox.py  retry_policy.py  supervisor.py
    security/       api_keys.py  webhook_auth.py  secrets.py  redaction.py
    persistence/    database.py  unit_of_work.py  models.py  repositories.py
    audit/          audit.py
  src/fake_sources/
    app.py  generator.py  resumes.py  scenarios.py  faults.py  push.py
    providers/naukri.py  providers/linkedin.py
  tests/  unit/  properties/  integration/  contract/
```

## Components

### Configuration and Container

`config.py` defines `Settings` with env prefix `HIRING_PLATFORM_`. Every port has a `*_backend: Literal["local", "injected"]` setting. `container.py` builds the services and, when `environment` is `staging` or `production`, raises at startup if any backend is `local` or any Source_Provider base URL points at Fake_Sources (Requirement 11.6, 12.6). Source_Provider base URLs are configuration, so switching from Fake_Sources to a partner API changes configuration and the adapter only.

### Ports

Each port follows the Outreach_Service triad: a `Protocol`, a `validate_*` shape check, a `Local*` adapter forbidden outside local and test, and a `require_*` selector that fails closed.

| Port | Local adapter | Injected adapter |
|---|---|---|
| `SourceProviderPort` (one per provider) | none; both adapters are HTTP and are pointed at Fake_Sources locally | `NaukriAdapter`, `LinkedInAdapter` |
| `OutreachClientPort` | `InMemoryOutreachClient` for unit tests | `HttpOutreachClient` |
| `ObjectStoragePort` | `LocalFilesystemObjectStorage` | S3-compatible adapter (later) |
| `SecretProviderPort` | `EnvironmentSecretProvider` | vault adapter (later) |
| `OperatorNotifierPort` | `LogOperatorNotifier` | email or chat adapter (later) |

### Source Adapters

```python
class SourceProviderPort(Protocol):
    provider: SourceProvider

    async def search(self, query: SourcingQuerySpec, cursor: str | None) -> SearchPage: ...
    async def get_profile(self, source_profile_id: str) -> RawProfile: ...
    async def download_resume(self, ref: ResumeRef) -> ResumeFile: ...
    def to_sourced_candidate(
        self, raw: RawProfile
    ) -> SourcedCandidateV1: ...  # raises MappingError
    def parse_webhook(self, body: bytes) -> WebhookBatch: ...  # event id + raw profiles + job ref
```

`sourcing/http.py` wraps `httpx.AsyncClient` with per-request timeouts and the retry policy in Requirement 3.5: exponential backoff (base 1 s, factor 2, cap 60 s, ±25 % jitter, 5 attempts), with a `Retry-After` header taking precedence. A 401 or 403 raises `ProviderAuthError`, which the poller turns into provider disablement (Requirement 3.6).

Mapping is the only place partner field names appear. The interim partner shapes, which Fake_Sources serves, are:

**Naukri-style profile**

```json
{
  "profileId": "NK-000123",
  "name": "Priya Sharma",
  "emailId": "priya.sharma@example.in",
  "mobile": "98450 12345",
  "currentLocation": "Bengaluru",
  "preferredLocations": ["Bengaluru", "Pune"],
  "totalExperience": {"years": 5, "months": 3},
  "currentDesignation": "Senior Software Engineer",
  "currentEmployer": "Acme Tech",
  "keySkills": "Java, Spring Boot, Microservices, AWS",
  "noticePeriod": "30 Days",
  "expectedCtc": {"amount": 1800000, "currency": "INR"},
  "education": [{"degree": "B.Tech", "institute": "VIT", "year": 2018}],
  "resume": {"fileName": "Priya_Sharma.pdf", "mimeType": "application/pdf", "resumeId": "R-77"},
  "jobRef": "NKJOB-42",
  "lastModified": "2025-01-10T09:30:00Z",
  "profileUrl": "https://fake.naukri.local/profile/NK-000123"
}
```

**LinkedIn-style profile**

```json
{
  "id": "urn:li:person:aB3dE",
  "firstName": "Rahul",
  "lastName": "Verma",
  "emailAddress": "rahul.verma@example.in",
  "phoneNumbers": [{"type": "MOBILE", "number": "+91 98765 43210"}],
  "location": {"city": "Hyderabad", "country": "IN"},
  "headline": "Data Engineer at Foo Analytics",
  "positions": [
    {"title": "Data Engineer", "companyName": "Foo Analytics",
     "startDate": {"year": 2021, "month": 4}, "endDate": null}
  ],
  "skills": [{"name": "Python"}, {"name": "Apache Spark"}],
  "resumeAttachment": {"attachmentId": "att-9", "fileName": "rahul.docx"},
  "jobPostingUrn": "urn:li:jobPosting:555",
  "lastModifiedAt": 1736501400000,
  "publicProfileUrl": "https://fake.linkedin.local/in/rahul-verma"
}
```

Both shapes are interim. When a partner contract is agreed, only that provider's adapter, its Fake_Sources module and their contract tests change.

### Raw Store and Webhook Receiver

`POST /v1/tenants/{tenant_id}/sources/{provider}/webhooks` reads the raw body, verifies the HMAC with that tenant's secret for that provider before parsing (Requirement 4.2, 4.3), then, in one transaction, inserts a `webhook_events` row, one `raw_source_records` row per profile and one `process_raw_record` outbox command per row, and responds 202. The primary key of `webhook_events` on `(tenant_id, provider, provider_event_id)` makes a repeated event respond 200 with no new rows (Requirement 4.5). The tenant is in the path because the receiver must know it before row-level security allows any read or write. The signature scheme matches the Outreach_Service's webhook scheme so one helper library pattern serves both.

Pulled profiles take the same path: the poller writes `raw_source_records` with `received_via = 'pull'` and enqueues `process_raw_record`. Every profile, pulled or pushed, is therefore processed by one pipeline.

### Ingestion Pipeline

`ingestion/pipeline.py` processes one Raw_Source_Record in one transaction:

1. `adapter.to_sourced_candidate(raw)`; on `MappingError` or contract validation failure, mark the record `quarantined` with the reason and stop (Requirement 2.4).
2. `normalize(candidate)` (Requirement 5): `email-validator` for emails, `phonenumbers` with region `IN` for phones, the experience parser, and the skill alias table `skills_aliases.py` with version `skills-aliases-v1`.
3. `dedupe.resolve(normalized)` (Requirement 6):
   - match on `(provider, source_profile_id)`; else
   - match on normalized email and on E.164 phone; one distinct Candidate → link; two different Candidates → create new and raise `possible_duplicate` flags; none → create new.
   - merge rule: per field, latest `last_modified` among Source_Profiles with a non-empty value; provenance kept in `candidate_field_provenance`.
4. Enqueue `fetch_cv` when the profile carries a resume reference that is not already stored (same provider resume id or same checksum).
5. Create or reuse the Application when the record has a job (pull query's job, or a mapped push job reference), then run the Match_Filter and Readiness_Check.

The experience parser accepts, in this order: structured year/month values; text matching `(\d+(\.\d+)?)\s*(yrs?|years?)` with optional `(\d+)\s*(mos?|months?)`; and position date ranges merged as intervals, with an open end date meaning today. The result is rounded to two decimals.

### CV Service

`fetch_cv` downloads through the adapter, sniffs content (`%PDF-` magic for PDF, ZIP container with `word/document.xml` for DOCX, valid UTF-8 without NUL bytes for text), enforces 10 MB, computes SHA-256 and writes to object storage under `cv/{tenant}/{candidate}/{sha256}`. A declared type that disagrees with the sniffed type is a rejection (Requirement 7.2). On success the CV becomes current and readiness is re-run for the Candidate's unforwarded Applications.

`cv/profile_snapshot.py` renders a deterministic plain-text document from the Candidate's fields with the first line `Generated from portal profile ({provider}); not a candidate-supplied CV.` It is built at forwarding time and is never stored as a Candidate_CV (Requirement 9.2).

### Applications, Match Filter and Readiness

Application status:

```mermaid
stateDiagram-v2
    [*] --> evaluating
    evaluating --> excluded: match filter fails
    evaluating --> incomplete: readiness fails
    evaluating --> ready: both pass
    excluded --> evaluating: override or data change
    incomplete --> evaluating: data change
    ready --> evaluating: data change
    ready --> approved: recruiter approval (manual_approval)
    ready --> forwarding: auto mode
    approved --> forwarding
    forwarding --> forwarded: 201 or replay
    forwarding --> forward_rejected: 422
    forwarding --> forward_failed: retries exhausted
    forward_rejected --> evaluating: recruiter retry
    forward_failed --> evaluating: recruiter retry
    forwarded --> [*]
```

`evaluating` is transient within one transaction and is not observable through the API. `forwarded` is terminal for this feature. Transitions live in `domain/transitions.py` as an explicit table, and every transition increments the Application's version.

`match_filter.py` is a pure function `evaluate(candidate, job) -> MatchResult` returning one `RuleResult(rule, passed, expected, actual)` per rule. Skill comparison uses canonical names, case-insensitive. A Recruiter override is stored as `match_override` with reason and actor and bypasses only the Match_Filter, never the Readiness_Check.

`readiness.py` is a pure function returning the list of missing items: `email`, `phone`, `experience`, `location`, `cv`, `future_slot`, `job_not_open`.

### Forwarding

`forwarding/builder.py` maps:

| Outreach_Request field | Source |
|---|---|
| `contract_version` | constant `outreach-request-v1` |
| `submitted_at` | build time, UTC |
| `candidate.full_name`, `email`, `phone`, `location`, `total_experience_years` | Candidate (first valid email and phone) |
| `candidate.claimed_skills` | Candidate canonical skills, capped at 100 |
| `cv.filename`, `media_type`, `content_base64`, `sha256_checksum` | current Candidate_CV, or Profile_Snapshot_CV as `text/plain` |
| `job_description.title`, `full_text` | Job_Opening |
| `skill_requirements.required`, `preferred` | Job_Opening skill requirements |
| `role_context.*` | Job_Opening |
| `allowed_slots` | Job_Opening slots with a start in the future |

The built payload is validated twice: against the vendored JSON schema (`jsonschema`, Requirement 10.4) and against local rules that mirror Outreach_Service semantic checks that a schema cannot express (unique requirement identifiers, at least one required skill, valid IANA timezone, checksum matches content).

`Idempotency-Key` is `hp-app-{application_id}-v{forward_version}`. `forward_version` starts at 1 and increments only on a Recruiter retry after `forward_rejected` or `forward_failed` (Requirement 10.11). A unique constraint on `(tenant_id, candidate_id, job_id)` for Applications and a unique `outreach_record_id` enforce Requirement 10.10.

`forwarding/service.py` classifies responses:

| Response | Result |
|---|---|
| 201, or idempotent replay of the same request | `forwarded`; store `outreach_record_id`, `intake_id` |
| 422 | `forward_rejected`; store field errors; no retry |
| 409 idempotency conflict | `forward_rejected` with reason `idempotency_conflict`; operator notified (indicates a bug) |
| 429, 5xx, timeout, connection error | retry by the outbox retry policy; then `forward_failed` and operator notified |
| 401, 403 | set the global `forwarding_paused` flag, notify operator, release the command without consuming an attempt |

The auto-mode daily cap is counted per Job_Opening per UTC day from `forwarded` and `forwarding` Applications.

### Workers

One worker process (`hiring-platform-worker`) runs a supervisor with these loops, each claiming work with `SELECT … FOR UPDATE SKIP LOCKED` and a lease:

| Loop | Work |
|---|---|
| `sourcing_poller` | due Sourcing_Queries for `open` jobs and enabled providers |
| `outbox` | `process_raw_record`, `fetch_cv`, `forward_application`, `notify_operator` |
| `slot_expiry` | re-runs readiness for unforwarded Applications whose job slots have all passed |

Outbox retry policy `retry-v1`: 5 attempts, base 30 s, factor 2, cap 15 min, ±25 % jitter, then dead letter. A completed command is fenced by its lease token so a stale worker cannot overwrite a newer result.

### Security

- API keys: `api_keys` table with SHA-256 digest, role (`recruiter`, `operator`, `admin`), tenant and revocation time; presented as `Authorization: Bearer`. The application role has no privileges on `api_keys`; it resolves a key only through the `SECURITY DEFINER` function `authenticate_api_key(digest)`, because the tenant is unknown until the key is resolved.
- Database roles: migrations create a `hiring_app` group role without `BYPASSRLS`; the runtime login role is a member of it. `audit_events` grants `hiring_app` only `SELECT` and `INSERT`. The worker iterates tenants and claims work inside each tenant's transaction, so row-level security applies to every worker query; no cross-tenant function is needed.
- Webhook secrets and partner API keys come from `SecretProviderPort` by name; names are configuration, values are not.
- Row-level security: every tenant table has `tenant_id`, `ENABLE` and `FORCE ROW LEVEL SECURITY`, and a policy on `current_setting('app.tenant_id')` set per transaction, matching the Outreach_Service.
- Raw payloads are stored in `jsonb` and readable only by the `operator` role. Logs pass through a recursive redaction filter for emails, phones, base64 blobs and keys named `payload`, `content`, `resume`.

## Data Model

| Table | Key columns |
|---|---|
| `tenants` | id, name |
| `api_keys` | id, tenant_id, digest, role, revoked_at |
| `source_providers` | tenant_id, provider, enabled, disabled_reason, base_url_name |
| `job_openings` | id, tenant_id, status, title, jd_full_text, role_title, company_name, company_location, seniority, forwarding_mode, daily_forward_cap, allow_profile_snapshot_cv, match_min_years, match_max_years, match_locations[], match_min_required_skills, version |
| `job_skill_requirements` | job_id, requirement_id, kind, name, minimum_years |
| `job_slots` | id, job_id, local_start, timezone_name, duration_minutes, starts_at_utc |
| `job_provider_refs` | job_id, provider, external_job_ref (unique per provider) |
| `sourcing_queries` | id, job_id, provider, keywords[], locations[], min_years, max_years, result_cap, interval_minutes, enabled, next_run_at |
| `sourcing_runs` | id, query_id, started_at, ended_at, cursor, pages, received, quarantined, status |
| `webhook_events` | tenant_id, provider, provider_event_id, profile_count, received_at; primary key on the first three |
| `raw_source_records` | id, tenant_id, provider, received_via, provider_event_id, source_profile_id, payload jsonb, payload_sha256, sourcing_run_id, job_id, status, quarantine_reason, correlation_id |
| `candidates` | id, tenant_id, full_name, location, total_experience_years, current_title, current_employer, notice_period_days, skills[], version |
| `candidate_contacts` | candidate_id, kind (email/phone), value_normalized, source_profile_id; unique (tenant, kind, value) |
| `candidate_source_profiles` | id, candidate_id, provider, source_profile_id, profile_url, last_modified, last_raw_record_id; unique (tenant, provider, source_profile_id) |
| `candidate_field_provenance` | candidate_id, field, source_profile_id, recorded_at |
| `candidate_duplicate_flags` | id, candidate_a, candidate_b, reason, status, resolved_by, resolution |
| `candidate_cvs` | id, candidate_id, provider, provider_resume_id, object_key, filename, media_type, size_bytes, sha256, fetched_at, status, rejection_reason, is_current |
| `applications` | id, tenant_id, job_id, candidate_id, status, match_result jsonb, match_override jsonb, missing_items[], forward_version, approved_by, outreach_record_id, outreach_intake_id, last_forward_error jsonb, version; unique (tenant, job, candidate) |
| `outbox_commands` | id, tenant_id, type, payload, idempotency_key, status, attempts, next_attempt_at, lease_owner, lease_token, lease_expires_at |
| `dead_letters` | command_id, reason, payload |
| `platform_flags` | tenant_id, forwarding_paused, paused_reason |
| `audit_events` | id, tenant_id, actor, action, subject_type, subject_id, outcome, details jsonb, correlation_id, occurred_at; append-only by trigger |

`candidate_contacts` carries the uniqueness that drives de-duplication; the conflict case in Requirement 6.3 creates the new Candidate without the conflicting contact rows and records them on the duplicate flag.

## API

All routes are under `/v1`, return JSON, use the same stable error envelope as the Outreach_Service (`code`, `message`, `correlation_id`, `retryable`, `errors`), and require `Authorization: Bearer <api key>` except webhooks (HMAC) and health.

| Method and path | Role | Purpose |
|---|---|---|
| `POST /jobs` · `GET /jobs` · `GET /jobs/{id}` · `PATCH /jobs/{id}` (If-Match) | recruiter | Job_Opening CRUD |
| `POST /jobs/{id}/open` · `POST /jobs/{id}/close` | recruiter | status transitions |
| `PUT /jobs/{id}/provider-refs` | recruiter | map partner job references for push |
| `POST /jobs/{id}/sourcing-queries` · `PATCH …/{qid}` · `POST …/{qid}/run` · `GET …/{qid}/runs` | recruiter | Sourcing_Queries |
| `GET /jobs/{id}/applications?status=` | recruiter | list with reasons |
| `POST /jobs/{id}/applications` | recruiter | attach an existing Candidate |
| `POST /applications/{id}/override-match` | recruiter | override exclusion with reason |
| `POST /applications/approve` | recruiter | batch approval by ids |
| `POST /applications/{id}/retry` | recruiter | retry after rejection or failure |
| `GET /candidates?q=` · `GET /candidates/{id}` | recruiter | search and detail; contacts masked except last four characters |
| `GET /duplicate-flags` · `POST /duplicate-flags/{id}/resolve` | recruiter | duplicate review |
| `POST /tenants/{tenant_id}/sources/{provider}/webhooks` | HMAC | push intake |
| `GET /operator/quarantine` · `POST /operator/providers/{p}/enable` · `POST /operator/forwarding/resume` · `GET /operator/dead-letters` | operator | operations |
| `GET /health/live` · `GET /health/ready` | none | probes |

## Contract with the Outreach_Service

The Hiring_Platform vendors `src/hiring_platform/forwarding/outreach-request-v1.schema.json` (inside the package, so it ships with the wheel), generated from the Outreach_Service model with `OutreachRequestV1.model_json_schema()` and committed with the Outreach_Service commit hash in its `$comment`. A contract test builds requests from generated Candidates and Job_Openings and validates them against the file. A script `scripts/refresh_outreach_schema.py` regenerates it from a local Outreach_Service checkout.

The Outreach_Service authenticates the Hiring_Platform as a principal with role `upstream_system` and scope `outreach:write`. For local end-to-end runs, its `LocalAuthenticator` is configured with a development token that the Hiring_Platform reads through `SecretProviderPort`.

Upstream notifications the Outreach_Service sends back (`notify_upstream_outcome`, `report_slot_preference`) are consumed in Phase B.

## Fake Sources

`fake-sources` is a FastAPI app on its own port with these routes for each provider prefix `/naukri` and `/linkedin`:

| Route | Behaviour |
|---|---|
| `GET /{p}/v1/search?keywords=&location=&minExp=&maxExp=&cursor=` | pages of 20 profile summaries with an opaque `nextCursor` |
| `GET /{p}/v1/profiles/{id}` | full profile in that provider's shape |
| `GET /{p}/v1/resumes/{resumeId}` | resume bytes with declared `Content-Type` |
| `POST /admin/reset?seed=` | regenerate the dataset deterministically |
| `POST /admin/scenarios/{name}` | load a named scenario (Requirement 11.3) |
| `POST /admin/push` | push N profiles or a scenario to the Hiring_Platform webhook, signed |
| `PUT /admin/faults` | set error rate, latency, 429 burst length and `Retry-After` |

`generator.py` uses Faker with the `en_IN` locale and a seeded `random.Random`, a fixed catalogue of Indian cities, role families and skill sets, and the reserved domain `example.in` for emails. `resumes.py` renders PDF with `fpdf2`, DOCX with `python-docx`, and text. These libraries are in a `fake` optional dependency group so the Hiring_Platform runtime does not install them.

## Error Handling

- Every API error uses the stable error envelope with a machine-readable `code`.
- Webhook authentication failures return one generic 401 regardless of cause.
- Pipeline failures that are not data problems (database errors, storage errors) leave the outbox command for retry; data problems quarantine the record and complete the command.
- Provider auth failures disable the provider; Outreach auth failures pause forwarding. Both are visible through operator endpoints and readiness reports them as degraded.

## Correctness Properties

1. **Normalization is idempotent.** For any Sourced_Candidate `c`, `normalize(normalize(c)) == normalize(c)`. (5.5)
2. **Experience parsing is bounded and order-independent.** Results are in [0, 70]; permuting position ranges does not change the result; overlapping ranges are counted once. (5.3)
3. **Phone normalization agrees with E.164.** Every retained phone matches `^\+[1-9]\d{6,14}$` and is accepted by the Outreach_Service phone pattern. (5.2)
4. **De-duplication never merges on conflicting keys.** When email and phone point to different Candidates, no merge occurs and a flag exists. (6.3)
5. **One Application per Candidate and job.** Any interleaving of ingestions yields at most one Application per pair. (6.5, 10.10)
6. **Merge is deterministic.** Ingesting the same set of Source_Profiles in any order yields the same Candidate field values. (6.4)
7. **Match filter is pure.** The same inputs always yield the same `MatchResult`, and every rule is reported. (8.2)
8. **Readiness lists every missing item.** For any Candidate and job, `missing_items` is empty exactly when the built request passes validation. (9.1, 9.3, 10.4)
9. **Built requests conform.** Every request built from a `ready` Application validates against the vendored schema and contains only future slots. (10.3, 10.4)
10. **Forwarding is at most once.** Under any sequence of retries, timeouts and duplicate worker claims, at most one outreach record is created per Application per `forward_version`. (10.5, 10.10)
11. **Webhook authentication precedes parsing.** No request with a bad signature produces a stored row or a parse attempt. (4.2, 4.3)
12. **Quarantine isolates.** A quarantined Raw_Source_Record never creates or changes a Candidate. (2.4)
13. **Fake data is deterministic.** The same seed produces byte-identical datasets and resumes. (11.2)

## Testing Strategy

- **Unit tests** for normalization, experience parsing, alias mapping, match filter, readiness, builder and response classification.
- **Property tests** with Hypothesis, one module per property above, at least 100 examples each.
- **Adapter contract tests** run each Source_Adapter against the Fake_Sources ASGI app through `httpx.ASGITransport`, so the real HTTP adapter code is exercised without a network.
- **Integration tests** against a disposable PostgreSQL 16 (pytest marker `integration`) for migrations, RLS, unique constraints, outbox leasing and the full pipeline.
- **Outreach contract test** validates built requests against the vendored schema.
- **End-to-end test** (marker `e2e`, Task 8.2) runs Fake_Sources, the Hiring_Platform API and worker, and a local Outreach_Service, then asserts that a happy-path Naukri candidate produces an Outreach_Service record and that each negative scenario ends in the expected Application status.
- Gate before every pull request: `pytest`, `ruff check`, `ruff format --check`, `mypy --strict`.
