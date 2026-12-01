# Technical Design: Interview Orchestration

## Overview

Phase B adds three things to the existing service, using only patterns Phase A already has:

- a signed webhook receiver for Outreach_Service Status_Events, which stores the event and queues a `process_outreach_event` outbox command in one transaction;
- an outbox handler that pulls the Handoff, maps it to the local Application and creates, supersedes or cancels Interviews;
- an `interview_scheduler` periodic job in the existing worker that claims due Interviews with leases and drives the Interview_Agent through prepare, start, status polling and report retrieval.

No new process is added: `hiring-platform-worker` runs the scheduler beside the sourcing poller, slot expiry and outbox loops.

## Architecture

```mermaid
flowchart LR
    OUT[Outreach Service]
    subgraph HP[Hiring Platform]
        WH[Status-event receiver]
        OB[(outbox_commands)]
        EV[(outreach_status_events)]
        PE[process_outreach_event handler]
        IV[(interviews)]
        SCH[interview_scheduler loop]
        API[Recruiter API]
    end
    IA[Interview Agent]
    R[Recruiter]

    OUT -->|signed downstream-status-v1| WH
    WH --> EV
    WH --> OB
    OB --> PE
    PE -->|GET /outreach-records/id/handoff| OUT
    PE --> IV
    SCH --> IV
    SCH -->|prepare / start / status / report| IA
    R --> API --> IV
```

## Repository Layout

New and changed modules:

```
src/hiring_platform/
  interviews/
    contracts.py        StatusEventV1, ScheduledHandoffV1, Interview API models
    agent.py            InterviewAgentPort, validate_interview_agent, HttpInterviewAgent,
                        LocalInterviewAgent, require_interview_agent
    handoff_client.py   OutreachHandoffPort, HttpOutreachHandoffClient, InMemoryOutreachHandoffClient
    events.py           store_status_event, ProcessOutreachEventHandler
    handoffs.py         fetch_handoff (classification), apply_handoff, cancel_unstarted
    scheduler.py        InterviewScheduler (claim, act, settle) and the retry policy
    service.py          InterviewService (recruiter reads)
  api/routes/interviews.py           recruiter routes
  api/routes/outreach_events.py      status-event receiver
  security/webhook_auth.py           + verify_iso_timestamp_webhook
  cv/profile_snapshot.py             Skill: lines
  workers/outbox.py                  + CommandType.PROCESS_OUTREACH_EVENT
  workers/runtime.py                 + handler and interview_scheduler periodic job
src/fake_sources/resumes.py          Skill: lines
migrations/versions/0003_interview_orchestration.py
```

## Components and Interfaces

### Status-Event Receiver

`POST /v1/tenants/{tenant_id}/outreach/status-events`. The order follows the Phase A partner webhook receiver:

1. Enforce `webhook_max_body_bytes` and read the raw body.
2. Read the secret `outreach-status-webhook-{tenant_id}` from `SecretProviderPort` and call `verify_iso_timestamp_webhook`. Any failure, including a missing secret, returns the generic 401 (Requirement 1.4).
3. Parse the body as `StatusEventV1` (Requirement 1.5).
4. In one tenant transaction, insert into `outreach_status_events` with `ON CONFLICT (tenant_id, event_id) DO NOTHING`; when a row was inserted, enqueue `process_outreach_event` with idempotency key `process_outreach_event:{event_id}`.
5. Respond 202 after commit, or 200 with `duplicate: true` when the event existed (Requirement 1.6, 1.7).

The Outreach_Service signs with `timestamp = datetime.now(UTC).isoformat()`, for example `2025-09-01T10:15:30.123456+00:00`, and computes `hmac_sha256(secret, timestamp_bytes + b"." + body).hexdigest()`. `verify_iso_timestamp_webhook` therefore signs over the header string exactly as received, never a re-formatted value, and parses it only for the freshness check with `datetime.fromisoformat`, rejecting naive values. The Phase A verifier (Unix-seconds timestamps) is unchanged.

`StatusEventV1` mirrors `StatusEvent.document()` in the Outreach_Service (`handoff/status_events.py`):

```json
{
  "schema_version": "downstream-status-v1",
  "event_id": "uuid",
  "event_type": "interview.scheduled",
  "outreach_record_id": "uuid",
  "interview_status": "scheduled",
  "occurred_at": "2025-09-01T10:15:30.123456+00:00",
  "correlation_id": "uuid"
}
```

The model uses `extra="forbid"` and requires `schema_version == "downstream-status-v1"`. `event_type` is any dotted lower-case string so a future type is stored and ignored rather than refused.

The Outreach_Service derives `event_id` as UUID5 over (tenant, record, status, subscription), so one record produces at most one event per status. A reschedule therefore may not produce a new `interview.scheduled` event; Requirement 4.8 (re-fetch before prepare) covers that case.

### Outreach Handoff Client

```python
class OutreachHandoffPort(Protocol):
    async def fetch(self, outreach_record_id: UUID, *, correlation_id: UUID) -> HandoffResponse: ...
```

`HandoffResponse` carries the status code and, on 200, the parsed JSON object. `HttpOutreachHandoffClient` calls `GET {outreach_base_url}/outreach-records/{id}/handoff` with `Authorization: Bearer <outreach-downstream-token>` and `X-Correlation-ID`, raising `OutreachTransportError` when no response arrives. The token is read by name on every call, as the Phase A intake client does. `InMemoryOutreachHandoffClient` is the test adapter.

`ScheduledHandoffV1` mirrors `ScheduledHandoffResponse` (`api/routes/handoff.py`) with `extra="ignore"`, because it is a response from another service and an added field must not break interviews:

| Field | Use |
|---|---|
| `outreach_record_id` | must equal the event's |
| `candidate.{candidate_id, full_name, email, phone, location}` | stored in the handoff document only; local Candidate data is authoritative |
| `role_title`, `role_summary`, `job_description_reference` | stored; the reference is not dereferenced |
| `slot.{confirmed_slot_id, starts_at, local_datetime, timezone_name, duration_minutes}` | Interview schedule |
| `skill_match` | stored opaquely |
| `calendar_event_id`, `meet_url` | stored; `meet_url` is the agent's meeting link |
| `downstream_owns_execution`, `downstream_owns_results` | execution must be owned downstream |

Response classification in the event handler:

| Response | Result |
|---|---|
| 200 and valid | apply the Interview rules |
| 200 but invalid, or `downstream_owns_execution` false | dead-letter (`handoff_invalid`) and notify |
| 403 (generic refusal: not scheduled yet or not allowed) | `RetryableCommandError("handoff_unavailable")` |
| 401, 429, 5xx, timeout | `RetryableCommandError` |
| other 4xx | dead-letter |

Retries use the outbox `retry-v1` policy; a dead letter queues an operator notification through the existing supervisor path.

### Process-Outreach-Event Handler

`ProcessOutreachEventHandler` loads the stored event and dispatches on `event_type`:

- `interview.scheduled`: fetch and validate the Handoff (no transaction open during the call), then, fenced by the command lease, look up the Application by `outreach_record_id` and call `apply_handoff`. No match marks the event `unmatched` and notifies an Operator (Requirement 3.3).
- `interview.unscheduled`: cancel Interviews for the record in `scheduled` or `prepared`; Interviews already starting or running are left alone and audited.
- anything else: mark the event `ignored`.

`apply_handoff(session, application, handoff)` is shared with the scheduler's pre-prepare refresh:

1. An Interview with the same `(outreach_record_id, confirmed_slot_id)` exists: do nothing.
2. An active Interview exists in `scheduled` or `prepared`: insert the new Interview, mark the old one `superseded` with `superseded_by`, audit both.
3. An active Interview exists in `starting`, `in_progress` or `awaiting_report`: change nothing, notify an Operator (`interview_reschedule_while_running`).
4. Otherwise insert the new Interview in `scheduled`.

A partial unique index allows one non-terminal Interview per `(tenant_id, outreach_record_id)` (Requirement 4.5), so two concurrent handlers cannot both create one. Superseding updates the old row before inserting the new one, so `superseded_by` is a deferred foreign key.

### Interview Agent Port

The port follows the triad from the steering file.

```python
class InterviewAgentPort(Protocol):
    async def prepare(self, request: PrepareRequest) -> PreparedSession: ...
    async def start(self, session_id: str) -> StartedSession: ...
    async def status(self, session_id: str) -> SessionStatus: ...
    async def report(self, session_id: str) -> dict[str, Any] | None: ...  # None while 404
```

Errors raised by adapters:

| Error | HTTP |
|---|---|
| `AgentValidationError(field, message)` | 400 (terminal) |
| `AgentNotFoundError` | 404 |
| `AgentAuthError` | 401, 403 |
| `AgentUnavailableError` | timeout, connection failure, 429, 5xx, unparseable response |

Contract (all routes send `X-API-Key`):

| Operation | Request | Response |
|---|---|---|
| prepare | `POST /api/interviews/prepare` `{candidate_id, job_description, candidate_profile_text, resume_file: {filename, content_type, data(base64)} or null, meeting_link, languages, behavior: {question_kinds, time_limit_minutes}, evaluation_criteria: {dimensions: [{name, scale_lower, scale_upper}]}}`; the agent requires `behavior` and `evaluation_criteria` (time limit = slot length clamped to 1-240; one 1-5 dimension per required skill, at most 20, else `Overall`) | `{session_id, system_instruction, questions}` |
| start | `POST /api/interviews/{session_id}/start` `{"questions": null}` | `{bot_id}`; 404 when not prepared |
| status | `GET /api/interviews/{session_id}/status` | `{session_id, state, bot_id, failure_reason}`; `state` in `prepared`, `starting`, `in_progress`, `completed`, `failed` |
| report | `GET /api/interviews/{session_id}/report` | 404 until ready, then a JSON object |

- `HttpInterviewAgent` uses its own `httpx.AsyncClient` with `interview_agent_timeout_seconds`, no redirects, and reads the key by name (`interview-agent-api-key`) on every call. Response bodies are validated with Pydantic models that ignore extra fields.
- `LocalInterviewAgent` keeps sessions in memory: `start` moves to `in_progress`, and the session reports `completed` with a synthetic report after `local_interview_agent_complete_after_seconds`. It is refused in staging and production. Because state is in memory, a worker restart loses its sessions; the scheduler then records `agent_session_lost`.
- `validate_interview_agent(obj)` checks the object implements the port.
- `require_interview_agent(...)` returns an injected instance after validation, the local fake when `interview_agent_backend = "local"`, or the HTTP adapter when `injected`; in staging and production it refuses the local fake and a non-HTTPS base URL.

### Interview Scheduler

Interview states:

```mermaid
stateDiagram-v2
    [*] --> scheduled
    scheduled --> prepared: prepare ok (at start - lead time)
    scheduled --> superseded: new confirmed slot
    scheduled --> cancelled: unscheduled
    prepared --> starting: start requested (recorded before the call)
    prepared --> superseded
    prepared --> cancelled
    starting --> in_progress: bot_id stored / agent reports starting or in_progress
    in_progress --> awaiting_report: agent reports completed
    starting --> awaiting_report
    awaiting_report --> completed: report stored
    scheduled --> failed
    prepared --> failed
    starting --> failed
    in_progress --> failed
    awaiting_report --> failed
    completed --> [*]
    failed --> [*]
    superseded --> [*]
    cancelled --> [*]
```

Each `interviews` row carries `next_action_at`, `attempts` and lease columns. Every tick, per tenant, the scheduler claims up to `worker_batch_size` rows with `state` non-terminal, `next_action_at <= now()` and no live lease, using `FOR UPDATE SKIP LOCKED`, and sets a fresh `lease_token` and `lease_expires_at = now + worker_lease_seconds`. Calls to the agent happen outside any transaction. Every write afterwards is `UPDATE … WHERE id = :id AND lease_token = :token`; zero rows updated means the lease was lost and the result is dropped (Requirement 5.12).

Actions by state:

| State | Action |
|---|---|
| `scheduled` | If `now > starts_at + grace`: fail `start_window_missed`. Refresh the Handoff; a changed slot goes through `apply_handoff` and this row becomes `superseded`; 403 or transport errors retry. Build the prepare request from local data and call `prepare`. Success stores `session_id` and sets `prepared` with `next_action_at = starts_at`. |
| `prepared` | If `now > starts_at + grace`: fail `start_window_missed`. Record `starting` with `start_requested_at` (fenced commit), then call `start`. Success stores `bot_id`, sets `in_progress`. 404 returns the row to `scheduled` to prepare again. Any other failure leaves `starting` for reconciliation. |
| `starting` | Reconcile: read `status`. `prepared` means the earlier start did not take effect, so call `start` once. `starting`/`in_progress` adopts the state, `completed` moves to `awaiting_report`, `failed` fails, 404 fails `agent_session_lost`. |
| `in_progress` | Read `status` every `interview_status_poll_seconds`; `completed` moves to `awaiting_report`; `failed` fails with the agent's reason; after `starts_at + duration + overrun`, fail `status_timeout`. |
| `awaiting_report` | Read `report`; `None` (404) re-polls every `interview_report_poll_seconds` until `completed_at + report_timeout`, then fails `report_timeout`; a JSON object is stored and the row becomes `completed`. |

Transient failures (`AgentUnavailableError`, `AgentAuthError`, Outreach 403/5xx/transport on refresh) increment `attempts` and set `next_action_at = now + min(cap, base * 2^(attempts-1)) * (1 ± 25 %)`. At `interview_max_attempts` the Interview fails with the last failure code. A successful step resets `attempts` to 0. `AgentValidationError` from prepare fails immediately with `agent_validation_failed` and the returned field and message (Requirement 5.8). `AgentAuthError` also queues one operator notification per day (`interview_agent_auth_failed`).

Prepare request:

| Field | Source |
|---|---|
| `candidate_id` | Hiring_Platform Candidate id |
| `job_description` | `job_openings.jd_full_text` |
| `candidate_profile_text` | `render_snapshot` of the Candidate (same renderer as the Profile_Snapshot_CV, so skills appear as `Skill:` lines) |
| `resume_file` | the current accepted Candidate_CV from object storage, base64, or `null` |
| `meeting_link` | Handoff `meet_url` |
| `languages` | `["en"]` |

Crash safety (Requirement 5.11): the only non-idempotent call is `start`. The `starting` state is committed before the call, so after any crash the row is in `prepared` (start never sent) or `starting` (start maybe sent), and `starting` is resolved by reading `status` first. A crash between `prepare` succeeding and its result committing leaves the row in `scheduled`, and the retry prepares a new session; the orphaned prepared session is never started. Settings validation requires `interview_agent_timeout_seconds + outreach_timeout_seconds < worker_lease_seconds`, so a step cannot outlive its lease and let a second worker reconcile while a `start` call is still in flight.

### Interview Service and API

| Method and path | Role | Purpose |
|---|---|---|
| `GET /jobs/{job_id}/interviews?state=` | recruiter | list for a job |
| `GET /candidates/{candidate_id}/interviews` | recruiter | list for a candidate |
| `GET /interviews/{interview_id}` | recruiter | detail with stored report |
| `POST /tenants/{tenant_id}/outreach/status-events` | HMAC | Status_Event intake |

List items omit the report and the handoff document and carry `has_report`. The detail includes the report. Neither returns the handoff's candidate contact details.

### Skill Lines

The Outreach_Service's local CV extractor reads each line as `label: value` and recognizes the label `skill`. `render_snapshot` and the Fake_Sources resume renderer emit a `Skills` heading followed by one `Skill: <name>` line per skill, in the existing order. The previous comma-separated `Skills:` line is removed. PDF and DOCX resumes carry the same lines, though the local extractor reads only text CVs.

## Data Models

| Table | Key columns |
|---|---|
| `outreach_status_events` | tenant_id, event_id (PK with tenant), schema_version, event_type, outreach_record_id, interview_status, occurred_at, sender_correlation_id, document jsonb, body_sha256, status (`received`, `processed`, `ignored`, `unmatched`), application_id, received_at, processed_at, correlation_id |
| `interviews` | id, tenant_id, application_id, job_id, candidate_id, outreach_record_id, confirmed_slot_id, starts_at, local_datetime, timezone_name, duration_minutes, meet_url, calendar_event_id, handoff jsonb, state, next_action_at, attempts, last_error_code, lease_owner, lease_token, lease_expires_at, agent_session_id, agent_bot_id, agent_state, failure_code, failure_detail jsonb, report jsonb, prepared_at, start_requested_at, started_at, agent_completed_at, completed_at, failed_at, cancelled_at, superseded_by, source_event_id, correlation_id, version, created_at, updated_at |

Constraints: `UNIQUE (tenant_id, outreach_record_id, confirmed_slot_id)`; partial unique index on `(tenant_id, outreach_record_id)` where `state` is non-terminal; `CHECK` on state and status vocabularies; `(state = 'completed') = (report IS NOT NULL)`; `(lease_token IS NULL) = (lease_expires_at IS NULL)`; composite tenant foreign keys to `applications`, `job_openings`, `candidates`. Both tables get RLS (enable, force, `tenant_isolation` policy) and `SELECT, INSERT, UPDATE, DELETE` for `hiring_app`. The `outbox_commands.command_type` check gains `process_outreach_event`. `applications.outreach_record_id` already exists from Phase A and gets no change.

## Configuration

| Setting (`HIRING_PLATFORM_` prefix) | Default |
|---|---|
| `OUTREACH_BASE_URL` (existing) | `http://127.0.0.1:8000/v1` |
| `OUTREACH_DOWNSTREAM_TOKEN_SECRET` | `outreach-downstream-token` |
| `INTERVIEW_AGENT_BACKEND` | `local` |
| `INTERVIEW_AGENT_BASE_URL` | `http://127.0.0.1:8100` |
| `INTERVIEW_AGENT_API_KEY_SECRET` | `interview-agent-api-key` |
| `INTERVIEW_AGENT_TIMEOUT_SECONDS` | 30 |
| `INTERVIEW_PREPARE_LEAD_MINUTES` | 10 |
| `INTERVIEW_START_GRACE_MINUTES` | 15 |
| `INTERVIEW_STATUS_POLL_SECONDS` | 30 |
| `INTERVIEW_REPORT_POLL_SECONDS` | 30 |
| `INTERVIEW_REPORT_TIMEOUT_MINUTES` | 60 |
| `INTERVIEW_OVERRUN_MINUTES` | 60 |
| `INTERVIEW_MAX_ATTEMPTS` | 5 |
| `INTERVIEW_RETRY_BASE_SECONDS` / `INTERVIEW_RETRY_CAP_SECONDS` | 15 / 300 |
| `LOCAL_INTERVIEW_AGENT_COMPLETE_AFTER_SECONDS` | 60 |

Secrets (local provider: `HIRING_PLATFORM_SECRET_<NAME>`): `outreach-downstream-token` (Outreach principal with role `downstream_service` and the candidate-read scope), `interview-agent-api-key`, and `outreach-status-webhook-{tenant_id}` per tenant.

## Error Handling

- The status-event receiver returns the Phase A error envelope; every authentication failure is the same 401.
- Handoff and mapping failures go through the outbox: retry, then dead letter and operator notification.
- Scheduler failures are recorded on the Interview (`failure_code`, `failure_detail`) and audited; an unexpected exception in one Interview is logged with its type only and retried with backoff, so one bad row cannot stop the loop.
- Logs carry identifiers and codes only; the redacting formatter masks anything else.

## Correctness Properties

### Property 1: Event intake is at most once

Any number of deliveries of one `event_id` yields one stored event and one processing command. (1.6, 1.7)

### Property 2: Authentication precedes parsing

No request with a bad signature, stale or naive timestamp, or unknown tenant secret stores a row or reaches the parser. (1.2–1.4)

### Property 3: One live interview per outreach record

Under any interleaving of scheduled, unscheduled and refresh results, at most one Interview per outreach record is non-terminal. (4.5)

### Property 4: Reschedule replaces

Applying a Handoff with a new slot to an unstarted Interview leaves exactly one non-terminal Interview, on the new slot, and the old one `superseded`. (4.3)

### Property 5: Start is at most once

Under crashes at any point and duplicate claims, `start` is called at most once per Agent_Session unless the agent reports it still `prepared`. (5.11, 5.12)

### Property 6: Timing is respected

`prepare` is never called before `starts_at - lead_time`, `start` never before `starts_at` and never after `starts_at + grace`. (5.2, 5.3, 5.9)

### Property 7: Terminal states are final

No action changes an Interview in `completed`, `failed`, `cancelled` or `superseded`. (5.5–5.10)

### Property 8: Skill lines

Every skill in a rendered snapshot or Fake_Sources text resume appears as exactly one `Skill: <name>` line. (7.1, 7.2)

## Testing Strategy

By agreement with the product owner, Phase B is delivered code-first: no tests are written or run during implementation, and the whole flow is tested end to end afterwards. Static checks (`ruff check`, `ruff format --check`, `mypy --strict`) run before every commit. The deferred test tasks in `tasks.md` list what that later work covers: property tests for the properties above, integration tests for the migration, RLS and leasing, adapter tests against the agreed Interview_Agent contract, and an end-to-end run with the Outreach_Service and the Interview_Agent.
