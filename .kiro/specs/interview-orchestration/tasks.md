# Implementation Plan: Interview Orchestration

## Overview

Build Phase B in dependency waves. A wave starts only when every task in the previous wave is complete. By agreement with the product owner this phase is delivered code-first: each implementation task ends with the static gate green (`ruff check`, `ruff format --check`, `mypy --strict`); no tests are written or run until the deferred test wave, which is done together with end-to-end testing. Tasks marked `*` are test-only tasks. Migrations are written but not applied during implementation.

## Tasks

- [x] 1. Wave 1: Schema and CV text
  - [x] 1.1 Add the schema
    - Migration `0003_interview_orchestration`: `outreach_status_events` and `interviews` with checks, unique and partial unique indexes, composite tenant foreign keys, RLS and grants; `process_outreach_event` in the outbox command-type check.
    - ORM models, `InterviewState` and `StatusEventStatus` enums, `CommandType.PROCESS_OUTREACH_EVENT`, expected Alembic revision.
    - _Requirements: 1.8, 4.5, 5.1_
  - [x] 1.2 Emit `Skill:` lines
    - Profile-snapshot renderer and Fake_Sources resume renderer list one `Skill: <name>` line per skill.
    - _Requirements: 7.1–7.3_

- [x] 2. Wave 2: Ports
  - [x] 2.1 Implement the Interview Agent port
    - `InterviewAgentPort`, request and response models, error types, `HttpInterviewAgent` (httpx, timeouts, `X-API-Key` from the secret provider), `LocalInterviewAgent`, `validate_interview_agent`, `require_interview_agent`; settings and container wiring with fail-closed checks.
    - _Requirements: 5.2–5.8, 8.1–8.3_
  - [x] 2.2 Implement the Outreach handoff client
    - `OutreachHandoffPort`, `ScheduledHandoffV1`, `HttpOutreachHandoffClient` with the downstream bearer credential, `InMemoryOutreachHandoffClient`; settings and container wiring.
    - _Requirements: 2.1, 2.2, 2.5_

- [x] 3. Wave 3: Event intake and handoff processing
  - [x] 3.1 Implement the status-event receiver
    - ISO-8601 timestamp HMAC verifier, `StatusEventV1`, `POST /v1/tenants/{tenant_id}/outreach/status-events`, event store with de-duplication and the `process_outreach_event` command in one transaction.
    - _Requirements: 1.1–1.8_
  - [x] 3.2 Implement event processing
    - `ProcessOutreachEventHandler`: handoff pull and classification, mapping by `applications.outreach_record_id`, `apply_handoff` (create, no-op, supersede, running-conflict notification), unscheduled cancellation, ignored types, audit events.
    - _Requirements: 2.1–2.4, 3.1–3.4, 4.1–4.7_

- [x] 4. Wave 4: Scheduler
  - [x] 4.1 Implement the interview scheduler
    - Leased claims with fenced settlement, prepare at lead time with handoff refresh, recorded start with status reconciliation, status polling, report retrieval, retry with backoff and jitter, timeouts and terminal failures, audit events; `interview_scheduler` periodic job and handler registration in the worker.
    - _Requirements: 4.8, 5.1–5.13_

- [x] 5. Wave 5: Recruiter API, configuration and docs
  - [x] 5.1 Implement the recruiter interview API
    - `InterviewService`; `GET /v1/jobs/{id}/interviews`, `GET /v1/candidates/{id}/interviews`, `GET /v1/interviews/{id}`.
    - _Requirements: 6.1–6.4_
  - [x] 5.2 Update configuration, compose and documentation
    - `.env.example`, `docker-compose.yml`, README (flow, API, settings, secrets, local runs with the fake or a real Interview Agent); final static gate.
    - _Requirements: 8.1, 8.4_

- [x] 6. Wave 6: Tests (deferred to the end-to-end testing pass)
  - [x]* 6.1 Write unit and property tests
    - **Property 1: Event intake is at most once**
    - **Property 2: Authentication precedes parsing**
    - **Property 3: One live interview per outreach record**
    - **Property 4: Reschedule replaces**
    - **Property 5: Start is at most once**
    - **Property 6: Timing is respected**
    - **Property 7: Terminal states are final**
    - **Property 8: Skill lines**
    - _Requirements: 1.2–1.7, 4.3, 4.5, 5.2, 5.3, 5.9, 5.11, 7.1, 7.2_
  - [x]* 6.2 Write integration tests
    - Migration `0003` applies and downgrades, RLS on both tables, model/schema drift check, lease fencing in the scheduler, outbox command-type constraint.
    - _Requirements: 1.8, 4.5, 5.12_
  - [x]* 6.3 Write adapter contract tests
    - `HttpInterviewAgent` against an ASGI stub of the agreed Interview Agent contract; `HttpOutreachHandoffClient` against the Outreach_Service handoff route; signature verification against `sign_status_event` from the Outreach_Service checkout.
    - _Requirements: 1.2, 2.1–2.4, 5.2–5.8_
  - [x]* 6.4 Run the end-to-end flow
    - Fake_Sources → Hiring_Platform → Outreach_Service (scheduled) → status event → handoff → Interview Agent (local fake and real) → stored report; reschedule and unscheduled paths.
    - Done in `tests/e2e/test_interview_full_chain.py` against the real Interview Agent app with fake vendors (`ai-interview-agent_Service/scripts/e2e_fake_agent.py`), including a reschedule through the Outreach slot-selection route. The local fake agent and the unscheduled cancellation are covered by the 6.2 integration tests: the Outreach_Service public surface has no way to move a scheduled record back to unscheduled.
    - _Requirements: 1–8_

## Task Dependency Graph

```mermaid
flowchart LR
    T11[1.1 Schema] --> T21[2.1 Agent port]
    T12[1.2 Skill lines] --> T21
    T11 --> T22[2.2 Handoff client]
    T21 --> T31[3.1 Receiver]
    T22 --> T31
    T31 --> T32[3.2 Event processing]
    T32 --> T41[4.1 Scheduler]
    T41 --> T51[5.1 Recruiter API]
    T41 --> T52[5.2 Config and docs]
    T51 --> T6[6.x Deferred tests]
    T52 --> T6
```

## Notes

- One commit per task, with the task number in the message and the box ticked in the same commit.
- `applications.outreach_record_id` already exists from Phase A (Task 7.2), so Requirement 3.1 needs no schema change.
