# Production composition

V2 task 12.1 · `P5-REQ-006`, `P5-REQ-073` · mirrors the Candidate Engagement Service's
`docs/production-composition.md` (V2 task 14) and AI HRMS `docs/runtime-composition.md`

The API (`hiring-platform-api`, `hiring_platform.main`) and the worker (`hiring-platform-worker`)
compose the same object graph with `composition.compose_runtime`, which calls
`composition.build_container`. Staging and production refuse to start while any port is local or
fake, or while telemetry is not exported. `GET /ready` checks each adapter without causing a
provider side effect.

## Provider neutrality

The managed secret store, object storage and key wrapper are AWS. That follows LD-07 in AI HRMS
`docs/v2/launch-decisions.md`, which is **proposed, not approved** (ADR-021 defers the cloud
provider). So:

- every AWS import is under `src/hiring_platform/managed/aws/`, and nothing outside it names an
  AWS service;
- `composition.py` imports an AWS module only when its backend is selected, so a local run never
  loads boto3;
- credentials come from the SDK default provider chain (the workload's IAM role). There is no
  access-key setting.

If LD-07 is rejected, add adapters next to `managed/aws/` and new backend values in `config.py`.
Application code does not change, because every adapter implements an existing port.

## Ports and adapters

| Port (container attribute) | Managed adapter | Module | Local adapter | Selected by (`HIRING_PLATFORM_` prefix) |
| --- | --- | --- | --- | --- |
| `secret_provider` | `aws-secrets-manager`: `AWSCURRENT`, cached, rotation aware | `managed/aws/secrets_manager.py` | `EnvironmentSecretProvider` | `SECRET_PROVIDER_BACKEND=aws_secrets_manager` |
| `storage` (CV objects) | `s3-sse-kms`: SSE-KMS with a bucket key, SHA-256 checksums, idempotent `delete` | `managed/aws/s3_object_storage.py` | `LocalFilesystemObjectStorage` | `OBJECT_STORAGE_BACKEND=s3` |
| `key_wrapper` (tenant keys, V2 task 12) | `aws-kms`: `Encrypt` / `Decrypt` with an encryption context | `managed/aws/kms_key_wrapper.py` | task 12's `LocalKekWrapper` | `KEY_WRAPPER_BACKEND=aws_kms` |
| `notifier` (operator alerts) | `novu-operator-alerts`: trigger to a topic | `managed/novu.py` | `LogOperatorNotifier` | `OPERATOR_NOTIFIER_BACKEND=novu` |
| `sources` | official partner connectors (V2 task 13) | `connectors/` | Fake_Sources adapters | `SOURCE_API_BACKEND=injected` |
| `interview_agent` | `HttpInterviewAgent` | `interviews/agent.py` | `LocalInterviewAgent` (fake) | `INTERVIEW_AGENT_BACKEND=injected` |
| workload identity | OAuth2 client credentials (V2 task 4.1) | `security/workload_*.py` | static keys | `WORKLOAD_AUTH_MODE=oauth2` (or `dual`) |
| telemetry | OTLP/HTTP exporter | `observability/telemetry.py` | console exporter | `TELEMETRY_EXPORTER=otlp` |

`injected` remains available for the secret provider, object storage, notifier and key wrapper:
pass the adapter to `composition.build_container(settings, <port>=adapter)` and it wins over the
managed one. `KEY_WRAPPER_BACKEND=injected` without a wrapper is refused.

Every adapter is described in `/ready` as `{port, kind, name}`. `kind` is `managed` (a production
adapter shipped here), `injected` (passed in by the deployment) or `local` (development only).

### Refusals

`composition.composition_refusals` lists every offence at once, and the entry points exit with
`EX_CONFIG` (78) and print them to stderr. In `staging` and `production`:

- any `*_BACKEND=local` (secret provider, notifier, object storage, key wrapper, sources, Interview
  Agent) is refused;
- `TELEMETRY_EXPORTER` other than `otlp` is refused;
- existing rules still apply: `WORKLOAD_AUTH_MODE=static`, non-HTTPS Outreach, agent or partner
  URLs, loopback or Fake_Sources partner hosts, and uncertified partner contracts in production.

Each local adapter also refuses to construct in staging or production, so constructing the
container directly cannot bypass the rule. Messages name settings and rules, never values.

### Adapter notes

- **Secret store.** Secret ids are `<SECRETS_MANAGER_PREFIX><name>`. Values are cached for
  `SECRETS_CACHE_TTL_SECONDS` (300). When a refresh fails for a transient reason the stale value
  is served for at most `SECRETS_MAX_STALE_SECONDS` (900) more. A missing or unreadable secret is
  never served stale; it raises `SecretNotFoundError` exactly like the local provider. Rotation
  needs no code or configuration change. On a 401/403 the Novu notifier calls
  `invalidate(name)` so the next read fetches the rotated key. Readiness is `DescribeSecret` on
  the secret names this process always needs (`composition.declared_secret_names`), never a value
  read. Per-tenant names (partner credentials, webhook secrets) are not probed.
- **Object storage.** Every `PutObject` requires `aws:kms` with `S3_KMS_KEY_ID` and a bucket key,
  sends a SHA-256 checksum, and refuses a response without SSE-KMS. `ExpectedBucketOwner` is sent
  when configured. `delete` is idempotent (task 12's port contract): S3 answers an absent key with success, and a `NoSuchKey`/404 from an S3-compatible store is treated as success too, while a missing bucket is an error; with versioning on it adds a
  delete marker, and expiring noncurrent versions is a bucket lifecycle rule. Readiness is
  `HeadBucket`.
- **Key wrapper.** The stored value is `0x01 ‖ len(key id) ‖ key id ‖ CiphertextBlob`. `unwrap`
  accepts only blobs naming the current key or one listed in `KMS_PREVIOUS_KEY_IDS` (key ids or
  ARNs, not aliases; JSON list) and passes that `KeyId` to `Decrypt`, so a blob naming any other
  key is refused without a KMS call. The encryption context is `{service: hiring-platform,
  purpose: tenant-data-key | tenant-index-key, tenant_id}`, so a wrapped key copied to another
  tenant's row, or a data key presented as an index key, does not decrypt. Readiness is
  `DescribeKey` (enabled, symmetric, `ENCRYPT_DECRYPT`), with no cryptographic operation. Keys
  wrapped by task 12's local KEK cannot be unwrapped by `aws-kms`; moving a database needs a
  re-wrap of `tenant_data_keys`.
- **Operator notifier.** `POST /v1/events/trigger` to `NOVU_OPERATOR_TOPIC_KEY` with workflow
  `NOVU_OPERATOR_WORKFLOW_ID`. `transactionId` and `Idempotency-Key` are derived from
  `{tenant_id}:{category}:{subject}`, so an outbox retry is the same trigger. Details pass through
  `security.redaction.redact`. 401/403, 409, 429, 5xx and transport errors are retryable; other
  4xx dead-letter the command. A trigger Novu acknowledges but does not process is reported as a
  permanent failure rather than as delivered. The workflow must be a plain delivery step (no Novu
  digest or delay). Readiness is `GET /v1/integrations`.

## Readiness

| Endpoint | Body | Status |
| --- | --- | --- |
| `GET /ready` (API; worker when `WORKER_HEALTH_PORT` is set) | `{status, environment, checked_at, composition: [{port, kind, name}], capabilities: [{capability, port, adapter, kind, status, latency_ms, failure?, detail?}]}` | 200 / 503 |
| `GET /v1/health/ready` (API), `GET /health/ready` (worker) | `{status: ok \| unavailable, checks: {port: ok \| unavailable}}` (unchanged contract) | 200 / 503 |
| `GET /v1/health/live` (API), `GET /health/live` (worker) | worker: `{status: ok \| stale, seconds_since_progress}`, stale after `WORKER_LIVENESS_STALE_SECONDS` without a completed tick | 200 / 503 |

Probes never send, write, enqueue or read a secret value:

| Capability | Probe |
| --- | --- |
| `database.schema_revision` | `SELECT version_num FROM alembic_version` equals the build's revision |
| `secret_provider.describe_secret` | `DescribeSecret` per declared name (local: no-op) |
| `object_storage.head_bucket` | `HeadBucket` (local: the directory exists) |
| `key_wrapper.describe_key` (port `data_protection`) | `DescribeKey` |
| `operator_notifier.novu_integrations` | Novu `GET /v1/integrations` |
| `workload_identity.jwks` | fetch the identity provider's public JWKS |

Each probe runs under `READINESS_TIMEOUT_SECONDS`, all run concurrently, and the report is cached
for `READINESS_CACHE_SECONDS` (5) with concurrent callers sharing one run. A failure is a fixed
code (`timeout`, `unreachable`, `access_denied`, `not_found`, `misconfigured`, `schema_mismatch`,
`error`) and a static detail; provider error messages are never returned.

## Telemetry

OpenTelemetry API and SDK, exported over OTLP/HTTP to `OTLP_ENDPOINT` (`/v1/traces`,
`/v1/metrics`). Exporter headers, if the collector needs them, come from the secret
`OTLP_HEADERS_SECRET` (a JSON object). Sampling is parent-based with `TRACE_SAMPLE_RATIO` for new
traces. Only W3C `traceparent`/`tracestate` are propagated; baggage is not.

Trace context crosses:

- **HTTP in**: `TelemetryMiddleware` continues an inbound `traceparent` (one SERVER span per
  request; probe routes are measured but not traced);
- **HTTP out**: every client built by the container is an `instrumented_client`. The Outreach
  Service and the Interview Agent receive `traceparent`; partner APIs, Novu and the identity
  provider are traced locally but receive no trace context;
- **outbox**: `enqueue` stores the current trace context in `outbox_commands.trace_context`
  (migration `0006_outbox_trace_context`), and the worker runs each command in a CONSUMER span
  parented on it.

JSON log lines carry `trace_id` and `span_id` when a span is active.

Span and metric attributes are identifiers and closed codes: route templates (never concrete paths
or queries), status codes, command types, job names, outcomes and exception class names. No
bodies, exception messages, tenant ids or candidate data. Metric attributes are low-cardinality.

| Metric | Type | Attributes |
| --- | --- | --- |
| `http.server.request.duration` | histogram (s) | method, route, status code, `error.type` |
| `http.client.request.duration` | histogram (s) | method, `server.address`, `server.port`, status code, `error.type` |
| `hiring_platform.outbox.commands` | counter | command type, outcome (`completed`, `retried`, `dead_lettered`, `deferred`, `lease_lost`) |
| `hiring_platform.outbox.command.duration` | histogram (s) | command type, outcome |
| `hiring_platform.outbox.queue_age` | histogram (s) | command type |
| `hiring_platform.worker.tick.duration` | histogram (s) | outcome |
| `hiring_platform.worker.job.duration` | histogram (s) | job, outcome |
| `hiring_platform.operator_notifications` | counter | category, outcome (`delivered`, `failed`) |
| `hiring_platform.readiness.probe.duration` | histogram (s) | capability, readiness status |

Alert rules, owners, SLO impact and runbooks (P5-REQ-006 criterion 7) belong to the deployment's
monitoring configuration and are not defined in this repository.

## Merging with V2 task 12

Task 12 (`v2/task-12`) defines `protection.keys.KeyWrapperPort` and `key_wrapper_backend`
(`local` | `injected`). This branch supplies the managed wrapper without importing task 12:
`AwsKmsKeyWrapper` matches `KeyWrapperPort` structurally (`name`, `async wrap(plaintext,
context)`, `async unwrap(wrapped, context)`, `probe()`), and `context` is read through its
`tenant_id` and `purpose` attributes. The integration point is `ApplicationContainer.key_wrapper`,
which task 12 passes to `require_key_wrapper`; `composition.build_container` fills it when
`KEY_WRAPPER_BACKEND=aws_kms`. When merging:

- `config.py`: keep this branch's `key_wrapper_backend: Literal["local", "injected", "aws_kms"]`
  and task 12's `data_kek_secret`, backfill and retention settings.
- `container.py`: keep task 12's `key_wrapper: KeyWrapperPort | None` field and its
  `DataProtection` construction, drop `KeyWrapperProbe`, and keep this branch's readiness
  methods. Replace the `data_protection` probe target's check with `self.protection.probe` (run
  in a thread) so the local KEK is probed too; remove task 12's hand-written `data_protection`
  block from the old `readiness_probe`, which this branch replaced.
- `composition.py`: add task 12's `KeyConfigurationError` to `CONFIGURATION_ERRORS`. Optionally
  make `KmsKeyUnwrapError` subclass `KeyUnwrapError`.
- `persistence/database.py`: `EXPECTED_ALEMBIC_REVISION = "0006_outbox_trace_context"`, keeping
  task 12's session keys and `protection` parameter. Migration 0006 already revises
  `0005_data_protection`; on this branch alone the chain is incomplete until task 12 is merged.
- `tests/unit/test_config_container.py`, `.env.example`, `README.md`, `pyproject.toml`: take both
  sides.
