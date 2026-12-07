# Data protection and governance (V2 task 12)

Requirements: P5-REQ-007 (privacy, retention, data-subject rights), P5-REQ-019 criterion 3
(encrypted contacts, blind indexes), P5-REQ-073 (keys through reviewed ports). Guardrail:
ARCH-INV-09 (envelope encryption + HMAC blind index + masked fragment). Concepts and codes follow
AI HRMS `packages/crypto` and `packages/privacy`; the implementation lives in this service, in
`src/hiring_platform/protection/` and `src/hiring_platform/privacy/`.

## What is encrypted

| Data | Where | Form |
| --- | --- | --- |
| Candidate e-mail and phone | `candidate_contacts` | `value_ciphertext` (AES-256-GCM), `value_blind_index` (HMAC-SHA256 of the normalized value), `value_masked` (`********1234`), `value_key_version` |
| Raw partner payload | `raw_source_records` | `payload_ciphertext`, `payload_key_version` |
| Outreach handoff document | `interviews` | `handoff_ciphertext`, `handoff_key_version` |
| Interview report (with transcript) | `interviews` | `report_ciphertext`, `report_key_version` |
| CV files | object storage, `cv/{tenant}/{candidate}/{sha256}.sealed` | sealed object; `candidate_cvs.key_version` |
| Stored Outreach requests (contacts + base64 CV) | object storage, `forward/{tenant}/{application}/v{n}.json` | sealed object |

The e-mail and phone copies that used to sit in `candidate_source_profiles.normalized` are removed
(migration 0005 strips existing ones; new profiles are stored without them).

Not encrypted, deliberately: the candidate profile fields (name, title, skills, location), which
the recruiter search and matching read; `payload_sha256` (a digest of a whole profile, not
enumerable); the meeting link and calendar id on `interviews`. Erasure anonymizes the profile.

## Keys

- Each tenant has a **data key** (encrypts values) and an **index key** (blind indexes), stored in
  `tenant_data_keys` wrapped by a key-encrypting key (KEK) that never enters the database. Keys
  are provisioned on first use.
- Every ciphertext starts with its key version and is sealed with associated data naming the
  tenant, the column and the row (`candidate_contacts.value:<id>`, `object:<key>`, ...). A value
  copied to another row, tenant or object does not decrypt.
- `HIRING_PLATFORM_KEY_WRAPPER_BACKEND`:
  - `local` (local/test only, refused in staging/production): the KEK is a base64 32-byte secret
    read through the secret provider under `HIRING_PLATFORM_DATA_KEK_SECRET` (default
    `data-kek`, i.e. `HIRING_PLATFORM_SECRET_DATA_KEK` with the environment provider). Generate it
    with `openssl rand -base64 32`.
  - `injected`: the deployment passes a `KeyWrapperPort` (`protection/keys.py`) to
    `ApplicationContainer(key_wrapper=...)`, typically KMS `Encrypt`/`Decrypt` using the
    `WrapContext` as encryption context. Supplying it is production composition (task 12.1).
- Readiness (`/v1/health/ready`) reports `data_protection`; the probe performs no key operation.
- **Rotation**: `POST /v1/privacy/data-keys/rotate` (admin) or
  `hiring-platform-data-protection rotate --tenant <id>` retires the active data key and activates a
  new version. The index key is carried over, so blind indexes stay valid. Old values remain
  readable and the backfill re-encrypts them to the new version.
- **KEK change** (local KEK to KMS, or KMS key replacement) needs the wrapped keys re-wrapped; that
  is not automated. Losing the KEK makes every encrypted value unreadable: back it up with the
  database recovery material (task 11).

## Migrating existing plaintext rows

Migration `0005_data_protection` (down revision `0004_provider_connectors`) adds the ciphertext
columns and makes the plaintext ones nullable; it cannot encrypt because it has no KEK. Then:

1. Deploy the new build with the KEK configured. From this point every new value is written
   encrypted only, and readers accept both forms.
2. The worker's `data_protection_backfill` job encrypts the remaining plaintext in batches
   (`HIRING_PLATFORM_DATA_PROTECTION_BACKFILL_BATCH_SIZE`) and clears it; legacy CV objects are
   sealed under `<key>.sealed`, the rows repointed and the plaintext object deleted; stored
   Outreach requests are sealed in place (`applications.request_objects_key_version` records it).
   To finish at once: `hiring-platform-data-protection backfill`.
3. `hiring-platform-data-protection status` prints, per tenant, the active key version and what is
   still plaintext or under a retired key. All zeros is the completion evidence.
4. A later migration can drop the plaintext columns once `status` is zero everywhere.

CHECK constraints keep each value in exactly one form. The downgrade of 0005 refuses to run once
anything is encrypted or purged, because dropping those columns would destroy data with no
plaintext copy.

## Retention

`retention_profiles` holds the defaults, with AI HRMS profile codes (`platform.retention_profile`,
migration 0082); all are `default_pending_approval`:

| Code | Trigger | Default | Purges |
| --- | --- | --- | --- |
| `sourcing_raw_record` | record received | 90 days | raw payload (processed or quarantined records) |
| `candidate_contact` | applications closed | 365 days | contacts, stored Outreach requests |
| `candidate_cv` | applications closed | 180 days | CV objects; CV rows marked purged |
| `interview_transcript` | interview ended | 180 days | interview report |
| `interview_schedule` | interview ended | 365 days | handoff document |

"Applications closed": the candidate has no application for a job that is not `closed` and no
interview that has not ended; the period runs from the latest of the candidate's, its
applications', its jobs' closing and its interviews' last change.

A tenant sets its own period with a reason: `PUT /v1/privacy/retention-policies/{code}`
`{"retention_days": 120, "reason": "..."}`; `GET /v1/privacy/retention-policies` lists the
effective policies. The worker's `retention_sweep` runs per tenant every
`HIRING_PLATFORM_RETENTION_SWEEP_INTERVAL_MINUTES` (disable with
`HIRING_PLATFORM_RETENTION_SWEEP_ENABLED=false`); `hiring-platform-data-protection retention-sweep`
runs it now. Each batch is audited as `retention.purged` with counts. Rows stay with a
`*_purged_at` marker; values and objects are gone. Object stores with versioning must expire
noncurrent versions.

## Legal holds

`POST /v1/privacy/legal-holds` `{"scope": "candidate"|"tenant", "candidate_id": ..., "reference":
"MATTER-1", "reason": "..."}`; release with `POST /v1/privacy/legal-holds/{id}/release`
`{"reason": "..."}`. A hold suspends retention and erasure; it never expires on its own. A
candidate hold covers the candidate's merge lineage. Replaying a placement returns the open hold.

## Access audit

Reads that return decrypted data to a person record `data.accessed` in the same transaction:
interview detail with a report (`GET /v1/interviews/{id}`), quarantine payloads
(`GET /v1/operator/quarantine?include_payload=true`) and subject exports. Contact lookups record
`data.searched`. Key rotation, policy changes, holds, links and erasures are audited too.

## Data subjects

- `PUT /v1/privacy/subjects/{principal_id}/candidates` `{"candidate_id": ...}` links a candidate
  to its AI HRMS data principal (`platform.data_principal`).
- `POST /v1/privacy/subject-lookup` `{"kind": "email", "value": "..."}` finds candidates by blind
  index, for linking at hire or for a request that names only a contact.
- `GET /v1/privacy/subjects/{principal_id}`: what is held (masked), across the merge lineage.
- `GET /v1/privacy/subjects/{principal_id}/export?confirm=true`: the decrypted values (CV files
  listed, not inlined), audited.
- `POST /v1/privacy/subjects/{principal_id}/erasure` `{"request_reference": "<platform request>"}`:
  deletes contacts and stored requests, purges raw payloads, CVs, reports and handoffs, anonymizes
  the candidate profile, and returns a receipt whose `receipt_id` is the audit event. Refused with
  `409 legal_hold` while a hold applies.

All `/v1/privacy` routes need the `admin` role.

## Limits

- Receipts are audit-event ids, not signed receipts; signing belongs to the platform erasure
  contract (AI HRMS task 7.1).
- Erasure does not suppress re-collection: a partner that pushes the same profile again creates
  new data. Suppression is enforced by the platform consent/suppression service.
- `outreach_status_events.document` (identifiers and status only) and `outbox_commands` /
  `dead_letters` payloads (identifiers and partner resume references) are not encrypted or swept
  here; they carry no contact values.
