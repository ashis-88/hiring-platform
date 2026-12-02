# Provider connectors: Naukri and LinkedIn

V2 task 13 · `P5-REQ-009`, `P5-REQ-016`, `P5-REQ-078` · AI HRMS design §12.1 (connector triad),
§20 (no scraping) · LD-13 (official APIs and partner feeds only), LD-19 (tenant-held credentials)

The platform reaches job boards only through official partner APIs and partner feeds. Nothing in
this service scrapes a job board, and no code path may be added that does.

> **Status: UNCERTIFIED.** Naukri (Info Edge) and LinkedIn (Talent Solutions) release their
> partner API specifications only under partner agreements. The bundled contract files describe
> assumed shapes and are marked `UNCERTIFIED — replace with partner-provided spec`. Production
> refuses to start with them. See [What still needs the partner specs](#what-still-needs-the-partner-specs).

## The connector triad

| Part | Where |
| --- | --- |
| Ports | `SourceProviderPort` (`sourcing/ports.py`: candidate search, profile fetch, CV fetch, webhook parsing) plus `JobPostSyncPort`, `ReconciliationListingPort` and `ConnectorDescriptor` (`connectors/ports.py`) |
| Production adapter | `PartnerConnector` (`connectors/partner.py`), driven by a contract file; `NaukriPartnerConnector` (API key or OAuth2) and `LinkedInPartnerConnector` (OAuth2 only) |
| Local fake | the interim adapters `sourcing/naukri.py` and `sourcing/linkedin.py`, which talk to Fake_Sources; descriptor kind `fake` |
| Selector | `require_source_connectors` (`connectors/selector.py`) |
| Error classifier | every failure is a `ProviderError` with `error_class` `retryable`, `permanent`, `quota` or `auth` (`sourcing/errors.py`, `classify()`) |
| Contract fixture | `contracts/partners/<provider>/<provider>-partner.v0.contract.json` and `examples/` |
| Operator health | `GET /v1/operator/connectors/health` |
| Credential rotation | current and next credential versions (`connectors/credentials.py`) |
| Certification | `connectors/certification.py`, `hiring-platform-certify-connector` |

## Selection and the production refusal rule

`HIRING_PLATFORM_SOURCE_API_BACKEND`:

- `local`: the Fake_Sources interim adapters. Local and test only.
- `injected`: the official partner connectors, built from `HIRING_PLATFORM_<PROVIDER>_CONTRACT_PATH`.

In `staging` and `production` the service collects every offence and then refuses to start
(`SourceConnectorRefusal`):

- `source_api_backend=local`, or any connector whose descriptor is `fake` or missing;
- a partner base URL or OAuth2 token URL that is not HTTPS or points at a local host
  (`localhost`, loopback, `fake-sources`, `*.local`), which also keeps Fake_Sources out;
- a missing or invalid contract file;
- in `production` only, a contract whose `certification.status` is not `certified`. Staging may run
  an uncertified contract, because staging is where certification runs.

Fake_Sources itself (`fake-sources`) exits when `HIRING_PLATFORM_ENVIRONMENT` is `staging` or
`production`. Production images are built with `--build-arg INSTALL_FAKE_SOURCES=0`, which leaves
out the `fake` extra; the platform never imports `fake_sources`.

## The contract file

`connectors/contract.py` (`PartnerContract`) defines the format. Everything partner-specific lives
in the file, so replacing the file is the only change the real contract needs:

| Section | Contents |
| --- | --- |
| `_notice`, `certification` | `uncertified` files must carry the UNCERTIFIED notice; `certified` files record `certified_at` and `evidence` |
| `auth` | `api_key` (header, prefix) or `oauth2_client_credentials` (`token_url`, `client_secret_post`/`basic`, scopes) |
| `default_headers` | static headers such as `LinkedIn-Version` (never `Authorization`) |
| `search` | endpoint, query parameter names, page size, `cursor` or `offset` pagination, result paths |
| `profile` | endpoint, optional envelope, and a field map from partner paths to `sourced-candidate-v1` |
| `cv` | endpoint for the resume download |
| `webhook` | signature/timestamp/delivery-id headers, encoding, prefix, string-to-sign (`{timestamp}.{body}`, `hmacsha256={body}`, ...), event and applicant paths, optional ownership challenge |
| `job_posts` | create/update/close endpoints, constants, our field -> partner path, status paths |
| `listings` | `applicant` and `profile` lists for a time window (reconciliation) |
| `quota` | default token bucket (`capacity`, `refill_per_minute`, `default_retry_after_seconds`) |
| `health_probe` | optional side-effect-free GET |

Field paths are dotted: `resume.resumeId`, `elements.0.id`, `phoneNumbers[].number`. Path values
(`{profile_id}`, `{resume_id}`, `{provider_job_ref}`, `{external_id}`) are URL-encoded, so a partner
identifier cannot change the request path. Paths under `/partner-spec-required/` in the bundled
files are deliberately not plausible real endpoints.

### What the LinkedIn file takes from public docs

| Item | Source |
| --- | --- |
| OAuth2 client credentials at `https://www.linkedin.com/oauth/v2/accessToken`, form-encoded, `expires_in` possibly a string | [client-credentials flow](https://learn.microsoft.com/en-us/linkedin/shared/authentication/client-credentials-flow) |
| `POST /rest/simpleJobPostings`, `x-restli-method: batch_create`, `LinkedIn-Version`, `externalJobPostingId`, `jobPostingOperationType` `CREATE`/`UPDATE`/`CLOSE`, per-element `status` inside a 200 | [create jobs](https://learn.microsoft.com/en-us/linkedin/talent/job-postings/api/create-jobs) |
| `X-LI-Signature` = hex HMAC-SHA256 of `"hmacsha256=" + raw body` under the app client secret; no timestamp; de-duplicate by notification id; `challengeCode` -> `challengeResponse` | [webhook validation](https://learn.microsoft.com/en-us/linkedin/shared/api-guide/webhook-validation) |
| Customer provisioning and `integrationContext` | [Apply Connect customer application](https://learn.microsoft.com/en-us/linkedin/talent/apply-connect/create-configure-customer-application?view=li-lts-2026-04) |

## Credentials and rotation

Secrets are referenced by name and read through the configured secret provider (locally
`HIRING_PLATFORM_SECRET_<NAME>`). A credential secret is `{template}-v{version}`; the default
templates contain `{tenant_id}` because job-board credentials are tenant-held:

| Setting | Default |
| --- | --- |
| `NAUKRI_CREDENTIAL_SECRET`, `LINKEDIN_CREDENTIAL_SECRET` | `naukri-partner-{tenant_id}`, `linkedin-partner-{tenant_id}` |
| `<PROVIDER>_CREDENTIAL_VERSION`, `<PROVIDER>_NEXT_CREDENTIAL_VERSION` | `1`, unset |
| `NAUKRI_WEBHOOK_SECRET`, `LINKEDIN_WEBHOOK_SECRET` | `webhook-naukri-{tenant_id}`, `webhook-linkedin-{tenant_id}` |
| `<PROVIDER>_WEBHOOK_SECRET_VERSION`, `<PROVIDER>_NEXT_WEBHOOK_SECRET_VERSION` | `1`, unset |

The value is the bare API key, or JSON `{"api_key"}` / `{"client_id", "client_secret"}` with an
optional `"expires_at"` (ISO-8601), which operator health reports as credential expiry.

Rotation without downtime:

1. Store the new credential as version N+1 and set `<PROVIDER>_NEXT_CREDENTIAL_VERSION=N+1`.
2. Rotate at the partner. Calls keep using version N; when the partner rejects it (401/403), the
   call is repeated once with N+1 (OAuth2: after one fresh-token retry), and that tenant stays on
   N+1. Health shows `rotation_pending: true`.
3. Set `<PROVIDER>_CREDENTIAL_VERSION=N+1`, clear the next version, delete secret N.

Webhook secrets rotate the same way: while a next version is set, signatures under either secret
are accepted. For LinkedIn the webhook secret is the app's client secret.

## Webhooks

`POST /v1/tenants/{tenant_id}/sources/{provider}/webhooks`:

1. size limit (`WEBHOOK_MAX_BODY_BYTES`), then raw bytes;
2. signature over the raw bytes per the contract, accepting current and next secret versions;
3. the signed timestamp inside `WEBHOOK_TIMESTAMP_TOLERANCE_SECONDS`, when the partner signs one;
4. parse the body (400 if it is not the contract shape);
5. in one transaction: record the delivery id in `connector_webhook_deliveries` (a repeat returns
   `200 {"duplicate": true}`), then store each applicant as a raw record with its
   `process_raw_record` command (`webhook_events` still de-duplicates by event id).

Every authentication failure is the same 401. The delivery id is the contract's delivery-id header,
or a delivery id in the body (read only after the signature verified), or else the signature.
LinkedIn signs no timestamp, so for LinkedIn the delivery ledger is the only replay protection,
and its rows are never pruned.

`GET` on the same path answers the LinkedIn ownership challenge (`challengeCode` ->
`challengeResponse`). Because the delivery secret computes the answer, only codes made of letters,
digits and hyphens (8-128 characters) are answered; such a code can never be a string-to-sign for
a JSON body, so the endpoint is not a signing oracle.

## Quota

Each tenant and provider has a token bucket in `connector_quota_buckets` shared by every process.
Each partner request takes a token; an empty bucket raises `ProviderQuotaError` (class `quota`)
without calling the partner. A partner 429 blocks the bucket until `Retry-After` (or the contract's
`default_retry_after_seconds`). A `Retry-After` up to `CONNECTOR_MAX_INLINE_RETRY_AFTER_SECONDS`
(10) is waited out inline; a longer one fails the operation so the caller reschedules (the
sourcing run ends `failed`, the CV fetch retries through the outbox). Defaults come from the
contract; `PUT /v1/operator/connectors/{provider}/quota` sets a tenant override (audited).

## Operator health

`GET /v1/operator/connectors/health` (operator or admin) returns per connector: status
(`healthy`, `degraded`, `failing`, `disabled`, `unknown`) with reasons; last success and failure;
last error class and code; requests, errors and error rate in the window
(`CONNECTOR_HEALTH_WINDOW_MINUTES`); consecutive failures; quota (capacity, remaining, blocked
until, totals); credential version, expiry, token expiry and pending rotation; webhook last
received, last lag (receipt minus signed timestamp) and time since the last delivery; last
reconciliation run and open discrepancies; and the contract id, version and certification status.
Values are codes and counts only, never partner messages or candidate data.

## Reconciliation

Every `CONNECTOR_RECONCILIATION_INTERVAL_MINUTES` (360) the worker (`connector_reconciliation`)
lists, for each enabled partner connector whose contract has a listing, the provider's applicants
and profiles changed in the last `CONNECTOR_RECONCILIATION_WINDOW_HOURS` (24), and compares them
with local raw records and candidate source profiles:

| Kind | Meaning |
| --- | --- |
| `missing_locally` | the provider has it; we never received it, not even quarantined |
| `missing_at_provider` | we hold it, changed inside the window (away from the edges by `CONNECTOR_RECONCILIATION_EDGE_MINUTES`), and the provider's complete list omits it |
| `changed` | profiles only: the provider's copy is newer than ours |

Findings go to `connector_discrepancies`, one unresolved row per finding with an occurrence count,
and an operator notification. Nothing is deleted, re-ingested or merged: the application role has
no DELETE on the reconciliation tables. A listing cut off at `CONNECTOR_RECONCILIATION_MAX_PAGES`
does not report `missing_at_provider`.

| Route | Purpose |
| --- | --- |
| `GET /v1/operator/connectors/discrepancies?status=open&provider=` | list |
| `POST /v1/operator/connectors/discrepancies/{id}/resolve` | `{"status": "acknowledged" \| "resolved", "note"}` (audited) |
| `POST /v1/operator/connectors/{provider}/reconcile?subject=applicant` | run one window now |

## Job post sync

`POST /v1/jobs/{job_id}/provider-posts/{provider}` with `{"action": "publish" | "update" | "close"}`
(recruiter) and `GET /v1/jobs/{job_id}/provider-posts`. The board keys the posting on our
`external_id` (`hp-{job_id}`), so a retried publish is safe. A successful publish records the
board's job reference and the external id in `job_provider_refs`, so applicant webhooks carrying
either attach to the job. Results are stored in `connector_job_posts` and audited.

## Certification

`P5-REQ-078` criterion 2 requires these scenarios to pass against the current official contract:

| Scenario | What the harness does | Passes when |
| --- | --- | --- |
| `success` | search, fetch a profile, map it, download its CV; publish a job (offline, or sandbox with `--allow-job-post`); verify, parse and map a signed webhook; verify a captured partner delivery when given | every call succeeds, the profile maps to `sourced-candidate-v1`, the CV is non-empty, a tampered body is rejected |
| `duplicate` | replay a signed delivery; re-fetch a profile; publish the same job twice | the replay is a duplicate, the event id and payload digest are stable, both publishes carry the same external id |
| `timeout` | induce read timeouts | `retryable`, code `timeout`, exactly `PROVIDER_MAX_ATTEMPTS` requests with backoff, failure in health |
| `malformed` | induce an unparseable 200; send a wrong-shape webhook; map a profile without required fields | `permanent`; webhook rejected; profile quarantined |
| `quota` | induce a 429 with `Retry-After: 120`; then exhaust a one-token budget | `quota` with retry-after 120; the next call is refused with no partner request |
| `credential_rotation` | current version rejected, next valid | calls succeed on the next version, `rotation_pending`, a webhook signed with the next secret verifies |
| `outage` | induce 503s, then recover | `retryable`, code `http_503`, failure then success in health |
| `reconciliation` | list each subject for 24 h and compare with a synthetic local snapshot | the local-only record is `missing_at_provider`, provider records we lack are `missing_locally`, nothing deleted |

Modes:

- `offline`: the connector talks to the contract's own example files through an in-process
  transport with synthetic credentials (versions 1 and 2). It checks the adapter against the
  contract file and can never certify.
- `sandbox`: the connector talks to the partner sandbox with the configured URL and credentials.
  `timeout`, `malformed`, `quota` and `outage` are induced at the HTTP transport and marked
  `"induced": true`. For `credential_rotation`, configure the current version with a revoked
  credential and the next with a valid one.

```bash
uv run hiring-platform-certify-connector --provider naukri --mode offline --out var/certification/naukri-offline.json
HIRING_PLATFORM_ENVIRONMENT=test HIRING_PLATFORM_NAUKRI_BASE_URL=https://<sandbox> \
HIRING_PLATFORM_NAUKRI_NEXT_CREDENTIAL_VERSION=2 \
uv run hiring-platform-certify-connector --provider naukri --mode sandbox \
    --tenant <tenant uuid> --captured-webhook var/certification/naukri-delivery.json \
    --allow-job-post --out var/certification/naukri-sandbox.json
```

`--captured-webhook` is a real partner delivery: `{"headers": {...}, "body_base64": "...",
"received_at": "<ISO-8601>"}`. The command exits 1 when a scenario fails or errors.

### Evidence format: `connector-certification-v1`

```json
{
  "schema": "connector-certification-v1",
  "run_id": "uuid",
  "generated_at": "2026-10-01T10:00:00+00:00",
  "started_at": "2026-10-01T09:59:58+00:00",
  "service": {"name": "hiring-platform", "version": "0.1.0"},
  "environment": "staging",
  "mode": "sandbox",
  "provider": "naukri",
  "connector": {"name": "naukri-partner", "kind": "partner", "base_url_host": "sandbox.partner.example"},
  "contract": {"id": "naukri.partner", "version": "1.0.0", "sha256": "<file digest>", "certification_status": "uncertified", "source": "Info Edge partner spec v1.0"},
  "tenant_digest": "<16 hex>",
  "scenarios": [
    {
      "name": "quota",
      "status": "passed",
      "induced": true,
      "started_at": "...",
      "duration_ms": 41,
      "http_requests": 1,
      "error_classes_observed": ["quota"],
      "assertions": [
        {"name": "429 is a quota error", "passed": true, "expected": "quota", "observed": {"class": "quota", "code": "http_429"}}
      ],
      "notes": []
    }
  ],
  "summary": {"passed": 8, "failed": 0, "skipped": 0, "error": 0, "required": ["success", "duplicate", "timeout", "malformed", "quota", "credential_rotation", "outage", "reconciliation"]},
  "certifiable": true
}
```

Scenario `status` is `passed`, `failed`, `skipped` (not applicable with this configuration) or
`error` (the harness itself failed). `certifiable` is true only for a `sandbox` run in which all
eight scenarios passed. Evidence holds no credentials, candidate data or partner identifiers.

### Certifying a contract

1. Replace the contract file with the partner-provided spec; set `version` and
   `certification.source`; keep `status: uncertified`.
2. Update `examples/` from the partner's samples (synthetic data only) and run `--mode offline`.
3. In staging, run `--mode sandbox` with a captured delivery and job posting allowed.
4. Review the evidence (privacy, security and the partner agreement, `P5-REQ-078` criteria 3-4),
   store it, then set `certification.status: certified`, `certified_at` and `evidence` in the
   contract file. The changed file has a new `sha256`, recorded with the release.

## What still needs the partner specs

| Item | Naukri | LinkedIn |
| --- | --- | --- |
| Base URL and API versioning | needed | public for job postings (`/rest`, `LinkedIn-Version`); others needed |
| Auth scheme, scopes, token lifetime | needed (API key assumed) | client credentials public; scopes and partner/child application model needed |
| Candidate search | needed (Resdex) | needed; may not be offered to partners at all |
| Profile and CV/attachment fetch | needed | needed (RSC / Apply Connect) |
| Applicant webhook: body, signature, timestamp, delivery id | needed (all assumed) | signature and challenge public; body shape and notification id field needed |
| Job post fields and statuses | needed | required fields beyond the basics (`integrationContext`, `listedAt`, workplace type), task-status polling via `simpleJobPostingTasks` |
| Reconciliation listings | needed (applications and profile changes) | needed (no public applicant listing) |
| Rate limits | needed (defaults assumed) | needed (defaults assumed) |
| Sandbox access | needed | needed |

## Data

Migration `0004_provider_connectors` adds `connector_webhook_deliveries`,
`connector_quota_buckets`, `connector_health`, `connector_reconciliation_runs`,
`connector_discrepancies` and `connector_job_posts`, all under forced row-level security. The
application role has SELECT, INSERT and UPDATE but no DELETE on the reconciliation tables.
