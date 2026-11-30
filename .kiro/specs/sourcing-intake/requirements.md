# Requirements Document

## Introduction

The Hiring Platform is the upstream system for the Candidate Outreach Scheduling Service. This feature, Sourcing Intake, receives candidate profiles from external job-portal partner APIs (Naukri and LinkedIn), normalizes and de-duplicates them, attaches them to recruiter-defined job openings, checks that each candidate has everything outreach needs, and forwards ready candidates to the Outreach Service as a validated `outreach-request-v1` submission.

Profiles arrive in two ways: the Hiring Platform queries a partner's search API for a job opening (pull), or a partner posts profiles to a signed webhook (push). The partner APIs are being agreed commercially and their final contracts are not yet available, so this feature also ships a Fake Sources service that imitates both partners over HTTP. Partner-specific shapes are confined to one adapter per partner, so the final contracts change only the adapter and the fake.

Out of scope for this feature: scraping of any website, consuming the Outreach Service's scheduled-interview handoff, driving the Interview Agent, collecting interview results (all Phase B), AI-based candidate evaluation (owned by the Outreach Service), and CSV import.

## Glossary

- **Hiring_Platform**: The system defined by this document.
- **Outreach_Service**: The Candidate Outreach Scheduling Service that accepts `outreach-request-v1` submissions at `POST /v1/outreach-records`.
- **Outreach_Request**: A payload conforming to the Outreach_Service `outreach-request-v1` contract.
- **Source_Provider**: An external job portal that supplies candidate profiles. Initially `naukri` and `linkedin`.
- **Source_Adapter**: The component that talks to one Source_Provider and converts its payloads to Sourced_Candidate.
- **Fake_Sources**: A local HTTP service that imitates every Source_Provider's pull API and push webhooks with synthetic data.
- **Raw_Source_Record**: An unmodified profile payload as received from a Source_Provider, with its provenance.
- **Sourced_Candidate**: The provider-neutral, versioned candidate contract (`sourced-candidate-v1`) produced by a Source_Adapter.
- **Candidate**: The de-duplicated person record held by the Hiring_Platform, possibly linked to several Source_Profiles.
- **Source_Profile**: The link between a Candidate and one profile identifier at one Source_Provider.
- **Candidate_CV**: A CV file stored for a Candidate, with filename, media type, size and SHA-256 checksum.
- **Profile_Snapshot_CV**: A plain-text document generated from a Candidate's profile fields, used as a CV only when the job opening allows it.
- **Job_Opening**: A recruiter-defined role with complete job description, role context, skill requirements, interview slots and sourcing settings.
- **Sourcing_Query**: Saved search criteria that the Hiring_Platform runs against one Source_Provider for one Job_Opening.
- **Application**: The association of one Candidate with one Job_Opening, and its progress toward forwarding.
- **Match_Filter**: The deterministic, per-job rules that decide whether an Application is worth forwarding.
- **Readiness_Check**: The deterministic rules that decide whether an Application has every field the Outreach_Request needs.
- **Forwarding_Mode**: A per-job setting, `manual_approval` or `auto`, controlling whether a ready Application is forwarded without a recruiter's approval.
- **Recruiter**: An authenticated human user of the Hiring_Platform API.
- **Operator**: An authorized human responsible for integration failures.
- **Quarantine**: Storage for Raw_Source_Records that fail validation, excluded from processing.
- **Idempotency_Key**: A stable identifier used to recognize a repeated logical operation.
- **Audit_Event**: A timestamped record of actor, action, subject, outcome and correlation identifier.

## Requirements

### Requirement 1: Manage Job Openings

**User Story:** As a Recruiter, I want to define job openings with everything outreach needs, so that sourced candidates can be forwarded without manual data entry.

#### Acceptance Criteria

1. THE Hiring_Platform SHALL let a Recruiter create a Job_Opening containing title, complete job description text, role title, company name, company location, optional seniority, required skills, preferred skills, interview slots, Match_Filter settings, Forwarding_Mode and the Profile_Snapshot_CV setting.
2. THE Hiring_Platform SHALL store each skill requirement with a requirement identifier unique within the Job_Opening, a name and an optional minimum years of experience.
3. THE Hiring_Platform SHALL store each interview slot as a local start date-time, an IANA timezone identifier and a duration in minutes.
4. WHEN a Recruiter opens a Job_Opening, THE Hiring_Platform SHALL reject the transition unless the Job_Opening has at least one required skill, at least one interview slot starting in the future and a non-empty job description.
5. THE Hiring_Platform SHALL model Job_Opening status as `draft`, `open` or `closed`, and SHALL permit only `draft → open`, `open → closed` and `draft → closed`.
6. WHILE a Job_Opening is `closed`, THE Hiring_Platform SHALL NOT create Applications for it, run its Sourcing_Queries or forward its Applications.
7. THE Hiring_Platform SHALL protect Job_Opening updates with an optimistic version and SHALL reject an update made against a stale version.
8. THE Hiring_Platform SHALL default Forwarding_Mode to `manual_approval` and the Profile_Snapshot_CV setting to disabled.

### Requirement 2: Define the Provider-Neutral Candidate Contract

**User Story:** As a platform engineer, I want every partner's profile converted to one versioned contract, so that the rest of the system never depends on a partner's field names.

#### Acceptance Criteria

1. THE Hiring_Platform SHALL define Sourced_Candidate version `sourced-candidate-v1` with: source provider, source profile identifier, profile URL, full name, email addresses, phone numbers, current location, preferred locations, total experience, current title, current employer, skills, education entries, notice period, expected compensation, resume reference and the provider's last-modified time.
2. THE Hiring_Platform SHALL treat every Sourced_Candidate field except source provider, source profile identifier and full name as optional.
3. THE Hiring_Platform SHALL reject unknown fields in a Sourced_Candidate.
4. WHEN a Source_Adapter cannot convert a Raw_Source_Record to a valid Sourced_Candidate, THE Hiring_Platform SHALL quarantine the Raw_Source_Record with a machine-readable reason and SHALL NOT create or modify any Candidate from it.

### Requirement 3: Pull Profiles From Source Providers

**User Story:** As a Recruiter, I want the platform to search partner portals for my opening, so that candidates arrive without manual searching.

#### Acceptance Criteria

1. THE Hiring_Platform SHALL let a Recruiter attach Sourcing_Queries to a Job_Opening, each naming one Source_Provider and containing keywords, locations, minimum and maximum experience, a result cap and a run interval.
2. WHILE a Job_Opening is `open`, THE Hiring_Platform SHALL run each enabled Sourcing_Query when its run interval has elapsed, and SHALL let a Recruiter trigger a run manually.
3. WHEN a Sourcing_Query runs, THE Source_Adapter SHALL page through search results until the provider reports no further results or the result cap is reached, and SHALL persist the paging cursor so an interrupted run resumes without re-fetching completed pages.
4. WHEN a search result identifies a profile, THE Source_Adapter SHALL fetch the full profile and, when a resume reference is present, the resume file.
5. WHEN a Source_Provider responds with HTTP 429 or a 5xx status, or the request times out, THE Source_Adapter SHALL retry with exponential backoff and jitter, SHALL honour a `Retry-After` header and SHALL stop after the configured maximum attempts.
6. WHEN a Source_Provider responds with HTTP 401 or 403, THE Hiring_Platform SHALL stop the run, SHALL disable further runs for that provider until an Operator re-enables it, and SHALL record an Audit_Event.
7. THE Hiring_Platform SHALL record for every run its start time, end time, pages fetched, profiles received, profiles quarantined and terminal status.
8. THE Hiring_Platform SHALL create an Application for the run's Job_Opening for every Candidate produced by that run.

### Requirement 4: Receive Pushed Profiles

**User Story:** As a platform engineer, I want partners to push profiles to us, so that new applicants arrive in near real time.

#### Acceptance Criteria

1. THE Hiring_Platform SHALL expose `POST /v1/tenants/{tenant_id}/sources/{provider}/webhooks` for each configured Source_Provider, with a webhook secret per tenant and provider.
2. THE Hiring_Platform SHALL authenticate a webhook request before parsing it by verifying an HMAC-SHA256 signature over `{timestamp}.{raw body}` in `x-webhook-signature`, with the timestamp in `x-webhook-timestamp`, using a per-provider secret and a constant-time comparison.
3. IF the signature is missing, malformed or wrong, or the timestamp is outside the configured freshness window, THEN THE Hiring_Platform SHALL respond 401 with one generic error and SHALL NOT store the body.
4. WHEN an authenticated webhook is received, THE Hiring_Platform SHALL store it as a Raw_Source_Record and respond 202 before any profile processing.
5. WHEN a webhook repeats a previously received provider event identifier, THE Hiring_Platform SHALL respond 200 and SHALL NOT store or process it again.
6. WHEN a pushed profile names a provider job reference mapped to an `open` Job_Opening, THE Hiring_Platform SHALL create an Application for that Job_Opening.
7. WHEN a pushed profile names no mapped job reference, THE Hiring_Platform SHALL create or update the Candidate without creating an Application.

### Requirement 5: Normalize Candidate Data

**User Story:** As a Recruiter, I want candidate data in one consistent format, so that duplicates are found and outreach receives valid values.

#### Acceptance Criteria

1. THE Hiring_Platform SHALL normalize email addresses by trimming whitespace and lower-casing, and SHALL discard values that are not syntactically valid email addresses.
2. THE Hiring_Platform SHALL normalize phone numbers to E.164 using India as the default region, and SHALL discard values that cannot be parsed as valid numbers.
3. THE Hiring_Platform SHALL convert total experience to decimal years from year-and-month values, from text such as "5 Yrs 3 Mos" or "5.5 years", or from position date ranges with overlapping ranges counted once.
4. THE Hiring_Platform SHALL map skill names to canonical names using a versioned alias table, preserving unknown skills unchanged apart from whitespace trimming.
5. THE Hiring_Platform SHALL produce identical output when normalization is applied to its own output.
6. THE Hiring_Platform SHALL record which Source_Profile supplied each Candidate field value.

### Requirement 6: De-duplicate Candidates

**User Story:** As a Recruiter, I want one record per person across portals, so that a candidate is not contacted twice for the same job.

#### Acceptance Criteria

1. WHEN a Sourced_Candidate carries a source provider and profile identifier already linked to a Candidate, THE Hiring_Platform SHALL update that Candidate.
2. WHEN a Sourced_Candidate has no linked Source_Profile but its normalized email or phone matches exactly one Candidate, THE Hiring_Platform SHALL link it to that Candidate.
3. IF the normalized email matches one Candidate and the normalized phone matches a different Candidate, THEN THE Hiring_Platform SHALL NOT merge, SHALL create a new Candidate and SHALL flag both Candidates as a possible duplicate for Recruiter review.
4. WHEN merging, THE Hiring_Platform SHALL keep for each field the value from the most recently modified Source_Profile that supplies a non-empty value.
5. THE Hiring_Platform SHALL ensure that at most one Application exists per Candidate and Job_Opening.
6. WHEN a Recruiter resolves a possible-duplicate flag, THE Hiring_Platform SHALL either merge the two Candidates, moving their Source_Profiles and Applications to the surviving Candidate, or record them as distinct people.

### Requirement 7: Store CVs

**User Story:** As a Recruiter, I want each candidate's CV fetched and stored, so that outreach can evaluate it.

#### Acceptance Criteria

1. WHEN a Sourced_Candidate carries a resume reference, THE Hiring_Platform SHALL download the file through the Source_Adapter and store it through an object-storage port.
2. THE Hiring_Platform SHALL accept only PDF, DOCX and plain-text CVs up to 10 MB, determined from the file content as well as the declared media type.
3. THE Hiring_Platform SHALL store the SHA-256 checksum, size, media type, filename, providing Source_Provider and fetch time for each Candidate_CV.
4. WHEN a Candidate has several CVs, THE Hiring_Platform SHALL treat the most recently fetched accepted CV as current.
5. IF a CV fails type or size checks, THEN THE Hiring_Platform SHALL record the rejection reason and SHALL NOT make it current.

### Requirement 8: Apply the Match Filter

**User Story:** As a Recruiter, I want obviously unsuitable candidates excluded before any contact, so that outreach effort is spent on plausible candidates.

#### Acceptance Criteria

1. THE Hiring_Platform SHALL evaluate each Application against its Job_Opening's Match_Filter: minimum and maximum total experience, allowed locations (any location when empty), and the minimum number of required skills present in the Candidate's skills.
2. THE Match_Filter SHALL be deterministic and SHALL record, for every rule, whether it passed and the values compared.
3. WHEN an Application fails any Match_Filter rule, THE Hiring_Platform SHALL set it to `excluded` with the failing rules as reasons.
4. WHEN a Recruiter overrides an exclusion with a mandatory reason, THE Hiring_Platform SHALL treat the Application as matched and SHALL record an Audit_Event.
5. WHEN a Candidate or the Job_Opening's Match_Filter changes, THE Hiring_Platform SHALL re-evaluate Applications that have not yet been forwarded.

### Requirement 9: Check Readiness

**User Story:** As a Recruiter, I want to see exactly what is missing for a candidate, so that only complete requests reach outreach.

#### Acceptance Criteria

1. THE Readiness_Check SHALL require a valid email, a valid phone number, a total experience value, a current Candidate_CV, a location and a Job_Opening that is `open` with at least one interview slot starting in the future.
2. WHERE the Job_Opening enables Profile_Snapshot_CV, THE Hiring_Platform SHALL satisfy the CV requirement for a Candidate without a current Candidate_CV by generating a plain-text Profile_Snapshot_CV from the Candidate's profile fields, labelled in its first line as generated from a portal profile.
3. WHEN an Application fails the Readiness_Check, THE Hiring_Platform SHALL set it to `incomplete` and list every missing item.
4. WHEN missing data later arrives, THE Hiring_Platform SHALL re-run the Readiness_Check and move the Application to `ready` when it passes.

### Requirement 10: Forward Ready Applications to Outreach

**User Story:** As a Recruiter, I want ready candidates submitted to outreach exactly once, so that each candidate is contacted once per job.

#### Acceptance Criteria

1. WHILE Forwarding_Mode is `manual_approval`, THE Hiring_Platform SHALL forward a `ready` Application only after a Recruiter approves it, individually or in a batch.
2. WHILE Forwarding_Mode is `auto`, THE Hiring_Platform SHALL forward each `ready` Application without approval, subject to the Job_Opening's daily forwarding cap.
3. THE Hiring_Platform SHALL build the Outreach_Request from the Candidate, the current Candidate_CV or Profile_Snapshot_CV, and the Job_Opening, including only interview slots that start in the future.
4. THE Hiring_Platform SHALL validate every built Outreach_Request against a versioned copy of the Outreach_Service `outreach-request-v1` JSON schema before sending it.
5. THE Hiring_Platform SHALL send each Outreach_Request with an Idempotency_Key derived from the Application identifier and SHALL reuse the same key on every retry.
6. WHEN the Outreach_Service responds 201, or responds with a replay of an earlier acceptance, THE Hiring_Platform SHALL set the Application to `forwarded` and store the outreach record identifier and intake identifier.
7. WHEN the Outreach_Service responds 422, THE Hiring_Platform SHALL set the Application to `forward_rejected`, store the field errors and SHALL NOT retry automatically.
8. WHEN the Outreach_Service responds 5xx, 429 or times out, THE Hiring_Platform SHALL retry with exponential backoff and jitter up to the configured maximum, then set the Application to `forward_failed` and notify an Operator.
9. WHEN the Outreach_Service responds 401 or 403, THE Hiring_Platform SHALL pause all forwarding, notify an Operator and SHALL NOT retry until an Operator resumes forwarding.
10. THE Hiring_Platform SHALL never forward a second Application for the same Candidate and Job_Opening.
11. WHEN a Recruiter retries a `forward_rejected` or `forward_failed` Application after correcting data, THE Hiring_Platform SHALL rebuild the request under a new Idempotency_Key version.

### Requirement 11: Simulate Source Providers

**User Story:** As a developer, I want realistic fake Naukri and LinkedIn APIs, so that the whole intake can be tested before partner contracts exist.

#### Acceptance Criteria

1. THE Fake_Sources service SHALL expose, per Source_Provider, a search endpoint with paging, a profile endpoint and a resume download endpoint, each in that provider's own payload shape and protected by an API key.
2. THE Fake_Sources service SHALL generate synthetic Indian candidate profiles deterministically from a seed, with names, cities, skills, experience, notice periods and generated PDF, DOCX or text resumes, and SHALL NOT use any real person's data.
3. THE Fake_Sources service SHALL let a developer load named scenarios, including at least: a clean happy path, a missing email, a missing phone, a missing resume, the same person on both providers, a conflicting email and phone, a malformed payload, an oversized resume, a disguised resume type and a burst of 429 responses.
4. THE Fake_Sources service SHALL let a developer push a chosen number of profiles, or a scenario, to the Hiring_Platform webhook, signed with the configured secret.
5. THE Fake_Sources service SHALL support injecting configurable error rates, latency and `Retry-After` values.
6. THE Hiring_Platform SHALL refuse to use Fake_Sources endpoints when its environment is `staging` or `production`.

### Requirement 12: Secure the Platform

**User Story:** As a security owner, I want candidate data protected and every API authenticated, so that personal data is handled lawfully.

#### Acceptance Criteria

1. THE Hiring_Platform SHALL authenticate every Recruiter and Operator API request with an API key, stored only as a SHA-256 digest and compared in constant time, and SHALL associate each key with a role and a tenant.
2. THE Hiring_Platform SHALL take the tenant from the authenticated principal, SHALL store a tenant identifier on every tenant-owned row and SHALL enforce tenant isolation with PostgreSQL row-level security.
3. THE Hiring_Platform SHALL read provider credentials, webhook secrets and the Outreach_Service credential from a secret provider port, and SHALL NOT log them.
4. THE Hiring_Platform SHALL redact email addresses, phone numbers, CV content and raw payloads from logs.
5. THE Hiring_Platform SHALL record Audit_Events for Job_Opening transitions, match overrides, duplicate resolutions, forwarding approvals, forwarding outcomes, provider disablement and Operator actions.
6. THE Hiring_Platform SHALL refuse to start in `staging` or `production` while any local-only adapter is configured.

### Requirement 13: Observe and Operate

**User Story:** As an Operator, I want visibility of intake health, so that failures are found and fixed quickly.

#### Acceptance Criteria

1. THE Hiring_Platform SHALL expose liveness and readiness endpoints, where readiness checks the database and every configured port.
2. THE Hiring_Platform SHALL let an Operator list quarantined Raw_Source_Records with reasons, without exposing their raw contents to non-Operator roles.
3. THE Hiring_Platform SHALL let a Recruiter list Applications for a Job_Opening filtered by status, including missing items, exclusion reasons and forwarding errors.
4. THE Hiring_Platform SHALL emit structured JSON logs carrying a correlation identifier that links a Raw_Source_Record, its Candidate, its Applications and its forwarding attempts.
