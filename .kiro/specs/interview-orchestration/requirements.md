# Requirements Document

## Introduction

Interview Orchestration is Phase B of the Hiring Platform. Phase A (Sourcing Intake) forwards ready candidates to the Outreach Service, which contacts them and books an interview slot. Once a slot is booked, the Outreach Service hands interview execution and result handling to the Hiring Platform (`downstream_owns_execution`, `downstream_owns_results`).

This feature receives the Outreach Service's signed downstream status events, pulls the scheduled-interview handoff, maps it to the Hiring Platform's own Candidate, Job_Opening and Application, and drives the Interview Agent: prepare the session shortly before the slot, start it at the slot time, follow it to completion and store its report. Recruiters read interviews and reports through the API.

The Interview Agent is being built in parallel in a separate repository. The Hiring Platform codes against the agreed HTTP contract behind a port, with a local fake adapter for development.

Out of scope for this feature: evaluating or scoring the interview report, sending results back to the Outreach Service (which exposes no route for it), candidate-facing notifications, rescheduling initiated by the Hiring Platform, and fetching CVs through the Outreach Service's CV-access grants (the Hiring Platform already holds the CV).

## Glossary

- **Hiring_Platform**: The system defined by this document and by the Sourcing Intake specification.
- **Outreach_Service**: The Candidate Outreach Scheduling Service.
- **Status_Event**: A signed `downstream-status-v1` event the Outreach_Service posts when an outreach record becomes `interview.scheduled`, `interview.unscheduled`, `interview.scheduling_failed` or `interview.awaiting_human_review`.
- **Handoff**: The scheduled-interview package returned by the Outreach_Service at `GET /v1/outreach-records/{outreach_record_id}/handoff` (`ScheduledHandoffResponse`).
- **Confirmed_Slot**: The booked slot in a Handoff, identified by `confirmed_slot_id`, with a UTC start instant, local wall-clock time, IANA zone and duration.
- **Interview_Agent**: The external service that conducts an interview through a meeting bot and produces a report.
- **Agent_Session**: An Interview_Agent session created by `prepare`, identified by `session_id`.
- **Interview**: The Hiring_Platform's record of one Confirmed_Slot for one Application, with its orchestration state, Agent_Session and report.
- **Interview_Report**: The JSON document the Interview_Agent returns for a completed Agent_Session, stored opaquely.
- **Lead_Time**: How long before the slot start the Hiring_Platform prepares the Agent_Session.
- **Application**, **Candidate**, **Job_Opening**, **Recruiter**, **Operator**, **Audit_Event**, **Profile_Snapshot_CV**: As defined in the Sourcing Intake specification.

## Requirements

### Requirement 1: Receive Outreach Status Events

**User Story:** As a platform engineer, I want the Outreach_Service's status events received safely, so that scheduled interviews reach the Hiring_Platform exactly once.

#### Acceptance Criteria

1. THE Hiring_Platform SHALL expose `POST /v1/tenants/{tenant_id}/outreach/status-events`, authenticated with a signing secret per tenant.
2. THE Hiring_Platform SHALL authenticate a Status_Event before parsing it by verifying the lower-case hex HMAC-SHA256 in `x-webhook-signature` over the bytes `{timestamp}.{raw body}`, where `timestamp` is the exact `x-webhook-timestamp` header value, using a constant-time comparison.
3. THE Hiring_Platform SHALL accept the timestamp only as a timezone-aware ISO-8601 date-time within the configured freshness window (default 5 minutes) of the current time.
4. IF the signature or timestamp is missing, malformed or wrong, the timestamp is stale, or the tenant has no signing secret, THEN THE Hiring_Platform SHALL respond 401 with one generic error and SHALL NOT store the body.
5. WHEN an authenticated body is not a valid `downstream-status-v1` document, THE Hiring_Platform SHALL respond 400 and SHALL NOT store it.
6. WHEN an authenticated, valid Status_Event is received, THE Hiring_Platform SHALL store it and queue its processing in one transaction, and SHALL respond 202 only after that transaction commits.
7. WHEN a Status_Event repeats a stored `event_id` for the tenant, THE Hiring_Platform SHALL respond 200 and SHALL NOT store or process it again.
8. THE Hiring_Platform SHALL store, for each Status_Event, the event identifier, event type, outreach record identifier, interview status, occurrence time, the sender's correlation identifier, the raw document and its processing outcome.

### Requirement 2: Pull the Scheduled Handoff

**User Story:** As a platform engineer, I want the interview package fetched from the authenticated handoff endpoint, so that interview details never travel in the webhook.

#### Acceptance Criteria

1. WHEN an `interview.scheduled` Status_Event is processed, THE Hiring_Platform SHALL request `GET {outreach_base_url}/outreach-records/{outreach_record_id}/handoff` with `Authorization: Bearer` and the `downstream_service` credential read from the secret provider.
2. THE Hiring_Platform SHALL validate the Handoff against the `ScheduledHandoffResponse` shape, SHALL require its `outreach_record_id` to equal the event's, and SHALL require `downstream_owns_execution` to be true.
3. WHEN the Outreach_Service responds 403, THE Hiring_Platform SHALL treat the Handoff as not yet available and retry later with backoff.
4. WHEN the Outreach_Service responds 401, 429 or 5xx, or the request times out, THE Hiring_Platform SHALL retry with backoff and, when retries are exhausted, dead-letter the work and notify an Operator.
5. THE Hiring_Platform SHALL NOT log the downstream credential or the Handoff's candidate contact details.

### Requirement 3: Map the Handoff to Local Records

**User Story:** As a Recruiter, I want each interview attached to my candidate and job, so that I see it where I already work.

#### Acceptance Criteria

1. THE Hiring_Platform SHALL keep, for every forwarded Application, the `outreach_record_id` returned by the Outreach_Service.
2. WHEN a Handoff is received, THE Hiring_Platform SHALL find the Application whose `outreach_record_id` matches, and through it the Candidate and Job_Opening.
3. IF no Application matches the `outreach_record_id`, THEN THE Hiring_Platform SHALL record the Status_Event as unmatched, dead-letter its processing and notify an Operator.
4. THE Hiring_Platform SHALL prepare the Agent_Session from the locally held job description text and Candidate profile text, and SHALL treat the Handoff's `job_description_reference` as a reference only.

### Requirement 4: Track Interviews and Reschedules

**User Story:** As a Recruiter, I want one live interview per candidate and job, so that a reschedule never produces two interviews.

#### Acceptance Criteria

1. WHEN a Handoff names a Confirmed_Slot not yet recorded for its outreach record, THE Hiring_Platform SHALL create an Interview in state `scheduled` with the slot's start instant, local time, zone, duration, Meet URL and calendar event identifier.
2. WHEN a Handoff names a Confirmed_Slot already recorded for its outreach record, THE Hiring_Platform SHALL NOT create another Interview.
3. WHEN a Handoff names a different Confirmed_Slot while an Interview for the same outreach record has not been started, THE Hiring_Platform SHALL mark that Interview `superseded`, link it to the new Interview, and schedule the new one.
4. WHEN a Handoff names a different Confirmed_Slot while an Interview for the same outreach record has already been started, THE Hiring_Platform SHALL NOT disturb the running Interview and SHALL notify an Operator.
5. THE Hiring_Platform SHALL ensure that at most one Interview per outreach record is in a non-terminal state.
6. WHEN an `interview.unscheduled` Status_Event is processed, THE Hiring_Platform SHALL cancel every Interview for that outreach record that has not been started.
7. WHEN an `interview.scheduling_failed` or `interview.awaiting_human_review` Status_Event, or an event of an unknown type, is processed, THE Hiring_Platform SHALL record it without changing any Interview.
8. BEFORE preparing an Agent_Session, THE Hiring_Platform SHALL fetch the Handoff again and, when its Confirmed_Slot has changed, apply criterion 3 instead of preparing.

### Requirement 5: Drive the Interview Agent

**User Story:** As a Recruiter, I want interviews to start on time without anyone pressing a button, so that candidates are not kept waiting.

#### Acceptance Criteria

1. THE Hiring_Platform SHALL keep the interview schedule in the database and SHALL run it from the worker process, so that a restart loses no scheduled work.
2. WHEN the current time reaches the slot start minus the Lead_Time (default 10 minutes), THE Hiring_Platform SHALL call the Interview_Agent `prepare` operation with the Candidate identifier, job description text, Candidate profile text, the current Candidate CV when one exists, the Handoff's Meet URL and the languages `["en"]`, and SHALL store the returned `session_id`.
3. WHEN the current time reaches the slot start, THE Hiring_Platform SHALL call the Interview_Agent `start` operation for the stored session and SHALL store the returned `bot_id`.
4. WHILE an Interview is started and not finished, THE Hiring_Platform SHALL poll the Agent_Session status at the configured interval.
5. WHEN the Agent_Session status is `completed`, THE Hiring_Platform SHALL fetch the Interview_Report, retrying while the Interview_Agent responds 404, and SHALL store it and mark the Interview `completed`.
6. WHEN the Agent_Session status is `failed`, THE Hiring_Platform SHALL mark the Interview `failed` with the agent's failure reason.
7. WHEN an Interview_Agent call times out, fails to connect or returns 429 or 5xx, THE Hiring_Platform SHALL retry with exponential backoff and jitter up to the configured maximum attempts, then mark the Interview `failed` with a machine-readable failure code.
8. WHEN `prepare` responds 400, THE Hiring_Platform SHALL mark the Interview `failed` with the returned field and message and SHALL NOT retry.
9. IF the Interview has not been started by the slot start plus the configured grace period, THEN THE Hiring_Platform SHALL mark it `failed` with code `start_window_missed` and SHALL NOT start it.
10. IF the Agent_Session is still not finished after the slot duration plus the configured overrun allowance, or no report arrives within the configured report timeout, THEN THE Hiring_Platform SHALL mark the Interview `failed` with a timeout code.
11. THE Hiring_Platform SHALL never call `start` twice for one Agent_Session: before calling `start` it SHALL durably record the start request, and after a crash or an ambiguous failure it SHALL read the Agent_Session status and call `start` again only when the status is still `prepared`.
12. THE Hiring_Platform SHALL let only one worker act on an Interview at a time, using a lease that a stale worker cannot overwrite.
13. THE Hiring_Platform SHALL record an Audit_Event for every Interview creation, supersession, cancellation, start, completion and failure.

### Requirement 6: Read Interviews

**User Story:** As a Recruiter, I want to see each interview's state and report, so that I can decide on next steps.

#### Acceptance Criteria

1. THE Hiring_Platform SHALL let a Recruiter list Interviews for a Job_Opening, optionally filtered by state.
2. THE Hiring_Platform SHALL let a Recruiter list Interviews for a Candidate.
3. THE Hiring_Platform SHALL let a Recruiter read one Interview with its state, slot, Agent_Session identifiers, failure details, timestamps and stored Interview_Report.
4. THE Hiring_Platform SHALL authenticate these routes with Recruiter API keys and SHALL scope them to the key's tenant.

### Requirement 7: Make CV Text Readable to Outreach

**User Story:** As a platform engineer, I want generated CV text in the line format the Outreach_Service's local CV extractor recognizes, so that skills are found as evidence during local runs.

#### Acceptance Criteria

1. THE Profile_Snapshot_CV SHALL list each Candidate skill on its own line in the form `Skill: <name>`.
2. THE Fake_Sources resumes SHALL list each skill on its own line in the form `Skill: <name>`.
3. THE Fake_Sources resumes SHALL remain deterministic for a given seed.

### Requirement 8: Configure and Operate

**User Story:** As an Operator, I want interview orchestration configured like the rest of the platform, so that deployments fail closed.

#### Acceptance Criteria

1. THE Hiring_Platform SHALL read the Interview_Agent base URL, the Lead_Time, poll intervals, grace and timeout periods and retry limits from settings, and the Interview_Agent API key, the Outreach downstream credential and the per-tenant status-event signing secrets from the secret provider.
2. THE Hiring_Platform SHALL send the Interview_Agent API key in the `X-API-Key` header and SHALL NOT log it.
3. THE Hiring_Platform SHALL select the Interview_Agent adapter through an `interview_agent_backend` setting and SHALL refuse to start in `staging` or `production` with the local fake adapter or a non-HTTPS Interview_Agent URL.
4. THE local stack SHALL run interview orchestration in the existing worker process and SHALL document every new setting and secret.
