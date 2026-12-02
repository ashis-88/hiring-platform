"""Connector certification harness (P5-REQ-078 criteria 1-2; design §12.1, §19).

Runs the eight required scenarios against one partner connector and writes evidence in the
``connector-certification-v1`` format (``docs/provider-connectors.md``):

``success``, ``duplicate``, ``timeout``, ``malformed``, ``quota``, ``credential_rotation``,
``outage``, ``reconciliation``.

Modes:

- ``offline``: the connector talks to the contract's own example files
  (``contracts/partners/<provider>/examples``) through an in-process transport, with synthetic
  credentials. It proves the adapter implements the contract file. It can never certify.
- ``sandbox``: the connector talks to the partner sandbox at the configured base URL with the
  configured credentials. ``success``, ``duplicate``, ``reconciliation`` and (when a next
  credential version is configured) ``credential_rotation`` hit the sandbox. ``timeout``,
  ``malformed``, ``quota`` and ``outage`` are induced at the HTTP transport boundary and marked
  ``induced: true``, because a partner sandbox cannot be asked to fail on demand. A captured real
  webhook delivery (``--captured-webhook``) is verified against the configured webhook secret.

Job postings have side effects on a real board, so sandbox mode posts only with
``--allow-job-post``.

Evidence never contains credentials, candidate data or partner identifiers: only operation names,
error classes and codes, counts, booleans and SHA-256 digests.
"""

import argparse
import asyncio
import base64
import hashlib
import json
import re
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx

from hiring_platform import __version__
from hiring_platform.config import Settings
from hiring_platform.connectors.contract import EndpointSpec, LoadedContract
from hiring_platform.connectors.credentials import CredentialVersions, secret_name_for
from hiring_platform.connectors.partner import PartnerConnector
from hiring_platform.connectors.ports import (
    JobPosting,
    ProviderRecordRef,
    ReconciliationSubject,
)
from hiring_platform.connectors.reconciliation import DiscrepancyKind, LocalRecord, compare
from hiring_platform.connectors.scope import tenant_scope
from hiring_platform.connectors.selector import (
    build_partner_connector,
    load_provider_contract,
    resolve_contract_path,
)
from hiring_platform.connectors.state import LocalConnectorState
from hiring_platform.connectors.webhooks import PartnerWebhookVerifier
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.ingestion.raw_store import payload_digest
from hiring_platform.security.secrets import (
    SecretNotFoundError,
    SecretProviderPort,
    SecretValue,
    require_secret_provider,
)
from hiring_platform.sourcing.errors import (
    ErrorClass,
    MappingError,
    ProviderError,
    ProviderQuotaError,
    WebhookPayloadError,
    classify,
)
from hiring_platform.sourcing.ports import SourcingQuerySpec

EVIDENCE_SCHEMA = "connector-certification-v1"
SCENARIOS: tuple[str, ...] = (
    "success",
    "duplicate",
    "timeout",
    "malformed",
    "quota",
    "credential_rotation",
    "outage",
    "reconciliation",
)
type Mode = Literal["offline", "sandbox"]
type Status = Literal["passed", "failed", "skipped", "error"]

_OFFLINE_HOST = "partner-sandbox.invalid"
_SYNTHETIC_PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n"
)
_INDUCED_RETRY_AFTER = 120


def _recon_key(
    subject: ReconciliationSubject, profile_id: str, job_ref: str | None
) -> tuple[str, str]:
    applicant = subject is ReconciliationSubject.APPLICANT
    return (profile_id, (job_ref or "") if applicant else "")


def _digest(value: str | bytes) -> str:
    data = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()[:16]


# --- transports -------------------------------------------------------------------------------


def _path_pattern(base_path: str, endpoint: EndpointSpec) -> re.Pattern[str]:
    escaped = re.escape(base_path.rstrip("/") + endpoint.path)
    return re.compile("^" + re.sub(r"\\\{[a-z_]+\\\}", "[^/]+", escaped) + "$")


class FixtureTransport(httpx.AsyncBaseTransport):
    """Offline mode: answer every contract endpoint from the contract's example files."""

    def __init__(self, loaded: LoadedContract, base_url: str, examples: Path) -> None:
        contract = loaded.contract
        base_path = httpx.URL(base_url).path
        self._examples = examples
        self._routes: list[tuple[str, re.Pattern[str], str]] = []

        def add(endpoint: EndpointSpec | None, operation: str) -> None:
            if endpoint is not None:
                self._routes.append(
                    (endpoint.method, _path_pattern(base_path, endpoint), operation)
                )

        add(contract.search.endpoint if contract.search else None, "search")
        add(contract.profile.endpoint, "profile")
        add(contract.cv.endpoint if contract.cv else None, "cv")
        add(contract.health_probe, "health_probe")
        for subject, listing in contract.listings.items():
            add(listing.endpoint, f"list_{subject}")
        if contract.job_posts is not None:
            add(contract.job_posts.create.endpoint if contract.job_posts.create else None,
                "job_post_publish")
            add(contract.job_posts.update.endpoint if contract.job_posts.update else None,
                "job_post_update")
            add(contract.job_posts.close.endpoint if contract.job_posts.close else None,
                "job_post_close")
        self._token_url = contract.auth.token_url

    def _example(self, operation: str) -> bytes | None:
        file = self._examples / f"{operation}.response.json"
        if not file.exists() and operation in ("job_post_update", "job_post_close"):
            file = self._examples / "job_post_publish.response.json"
        return file.read_bytes() if file.exists() else None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self._token_url and str(request.url).split("?")[0] == self._token_url:
            body = self._example("token") or b'{"access_token":"synthetic","expires_in":1800}'
            return httpx.Response(200, content=body, headers={"content-type": "application/json"})
        for method, pattern, operation in self._routes:
            if request.method == method and pattern.fullmatch(request.url.path):
                if operation == "cv":
                    return httpx.Response(
                        200, content=_SYNTHETIC_PDF, headers={"content-type": "application/pdf"}
                    )
                body = self._example(operation) or b"{}"
                return httpx.Response(
                    200, content=body, headers={"content-type": "application/json"}
                )
        return httpx.Response(404, content=b"{}")


type Fault = Literal["timeout", "outage", "malformed", "throttle"]


class FaultInjector(httpx.AsyncBaseTransport):
    """Wraps the real (or fixture) transport and induces failures on request."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.fault: Fault | None = None
        self.requests = 0
        self.token_requests = 0
        self.rejected_credentials: set[str] = set()
        self.bodies: list[bytes] = []

    def _carries_rejected(self, request: httpx.Request) -> bool:
        if not self.rejected_credentials:
            return False
        haystack = " ".join(request.headers.values()) + " " + request.content.decode(
            "utf-8", "replace"
        )
        return any(value and value in haystack for value in self.rejected_credentials)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        is_token = request.method == "POST" and b"grant_type=" in request.content
        if is_token:
            self.token_requests += 1
        else:
            self.requests += 1
            self.bodies.append(request.content)
        if self._carries_rejected(request):
            return httpx.Response(401, content=b"{}", request=request)
        if not is_token:
            if self.fault == "timeout":
                raise httpx.ReadTimeout("induced timeout", request=request)
            if self.fault == "outage":
                return httpx.Response(503, content=b"{}", request=request)
            if self.fault == "malformed":
                return httpx.Response(
                    200,
                    content=b'{"unexpected": [1, 2',
                    headers={"content-type": "application/json"},
                    request=request,
                )
            if self.fault == "throttle":
                return httpx.Response(
                    429,
                    content=b"{}",
                    headers={"retry-after": str(_INDUCED_RETRY_AFTER)},
                    request=request,
                )
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()


class HarnessSecrets:
    """Offline mode: synthetic credentials for versions 1 and 2, built from the templates."""

    def __init__(self, values: Mapping[str, str]) -> None:
        self._values = dict(values)

    def get(self, name: str) -> SecretValue:
        if name not in self._values:
            raise SecretNotFoundError(f"secret {name!r} is not configured (harness)")
        return SecretValue(self._values[name])

    def probe(self) -> None:
        return None


# --- evidence ---------------------------------------------------------------------------------


@dataclass
class Assertion:
    name: str
    passed: bool
    expected: Any = None
    observed: Any = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "expected": self.expected,
            "observed": self.observed,
        }


@dataclass
class ScenarioResult:
    name: str
    induced: bool = False
    status: Status = "passed"
    assertions: list[Assertion] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    http_requests: int = 0
    error_classes_observed: list[str] = field(default_factory=list)
    started_at: str = ""
    duration_ms: int = 0

    def check(self, name: str, passed: bool, expected: Any = None, observed: Any = None) -> bool:
        self.assertions.append(Assertion(name, bool(passed), expected, observed))
        return bool(passed)

    def finish(self) -> None:
        if self.status == "passed" and any(not a.passed for a in self.assertions):
            self.status = "failed"
        if self.status == "passed" and not self.assertions:
            self.status = "skipped"

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "induced": self.induced,
            "started_at": self.started_at,
            "duration_ms": self.duration_ms,
            "http_requests": self.http_requests,
            "error_classes_observed": sorted(set(self.error_classes_observed)),
            "assertions": [assertion.as_dict() for assertion in self.assertions],
            "notes": self.notes,
        }


# --- the harness ------------------------------------------------------------------------------


@dataclass
class _Rig:
    connector: PartnerConnector
    injector: FaultInjector
    state: LocalConnectorState
    verifier: PartnerWebhookVerifier | None
    client: httpx.AsyncClient
    sleeps: list[float]


class CertificationHarness:
    def __init__(
        self,
        settings: Settings,
        provider: SourceProvider,
        *,
        mode: Mode,
        tenant_id: UUID,
        secrets: SecretProviderPort | None = None,
        captured_webhook: Mapping[str, Any] | None = None,
        allow_job_post: bool = False,
    ) -> None:
        self.provider = provider
        self.mode = mode
        self.tenant_id = tenant_id
        self.captured_webhook = captured_webhook
        self.allow_job_post = allow_job_post or mode == "offline"
        self.loaded = load_provider_contract(settings, provider)
        contract_file = resolve_contract_path(self.loaded.path)
        self.examples = contract_file.parent / "examples"
        rotation_update: dict[str, Any] = {}
        prefix = provider.value
        if mode == "offline":
            # Exercise rotation offline with versions 1 -> 2 whatever is configured.
            rotation_update = {
                f"{prefix}_base_url": f"https://{_OFFLINE_HOST}/{prefix}",
                f"{prefix}_credential_version": 1,
                f"{prefix}_next_credential_version": 2,
                f"{prefix}_webhook_secret_version": 1,
                f"{prefix}_next_webhook_secret_version": 2,
            }
        self.settings = settings.model_copy(update=rotation_update)
        self.secrets = secrets if secrets is not None else self._offline_secrets()

    @property
    def _credential_template(self) -> str:
        return str(getattr(self.settings, f"{self.provider.value}_credential_secret"))

    @property
    def _webhook_template(self) -> str:
        return str(getattr(self.settings, f"{self.provider.value}_webhook_secret"))

    def _versions(self, kind: Literal["credential", "webhook_secret"]) -> tuple[int, int | None]:
        prefix = self.provider.value
        current = int(getattr(self.settings, f"{prefix}_{kind}_version"))
        following = getattr(self.settings, f"{prefix}_next_{kind}_version")
        return current, (int(following) if following is not None else None)

    def _offline_secrets(self) -> HarnessSecrets:
        values: dict[str, str] = {}
        oauth = self.loaded.contract.auth.kind == "oauth2_client_credentials"
        for version in (1, 2):
            name = secret_name_for(self._credential_template, self.tenant_id, version)
            values[name] = (
                json.dumps(
                    {
                        "client_id": f"synthetic-client-v{version}",
                        "client_secret": f"synthetic-client-secret-v{version}",
                        "expires_at": (datetime.now(UTC) + timedelta(days=90)).isoformat(),
                    }
                )
                if oauth
                else f"synthetic-api-key-v{version}"
            )
            webhook = secret_name_for(self._webhook_template, self.tenant_id, version)
            values[webhook] = f"synthetic-webhook-secret-v{version}"
        return HarnessSecrets(values)

    def _inner_transport(self) -> httpx.AsyncBaseTransport:
        if self.mode == "offline":
            base_url = str(getattr(self.settings, f"{self.provider.value}_base_url"))
            return FixtureTransport(self.loaded, base_url, self.examples)
        return httpx.AsyncHTTPTransport()

    def _rig(self) -> _Rig:
        injector = FaultInjector(self._inner_transport())
        client = httpx.AsyncClient(
            transport=injector,
            timeout=httpx.Timeout(self.settings.provider_timeout_seconds),
            follow_redirects=False,
        )
        state = LocalConnectorState(
            environment=self.settings.environment, certification_harness=True
        )
        connector = build_partner_connector(
            self.settings,
            self.provider,
            loaded=self.loaded,
            secrets=self.secrets,
            client=client,
            state=state,
        )
        sleeps: list[float] = []

        async def no_wait(seconds: float) -> None:
            sleeps.append(seconds)

        connector.transport.sleep = no_wait
        verifier = None
        if self.loaded.contract.webhook is not None:
            current, following = self._versions("webhook_secret")
            verifier = PartnerWebhookVerifier(
                provider=self.provider,
                spec=self.loaded.contract.webhook,
                secrets=self.secrets,
                secret_template=self._webhook_template,
                versions=CredentialVersions(current, following),
                tolerance_seconds=self.settings.webhook_timestamp_tolerance_seconds,
            )
        return _Rig(connector, injector, state, verifier, client, sleeps)

    # --- helpers ---

    def _sample_webhook(self) -> bytes | None:
        file = self.examples / "webhook.request.json"
        return file.read_bytes() if file.exists() else None

    def _signed_headers(
        self, verifier: PartnerWebhookVerifier, body: bytes, version: int
    ) -> dict[str, str]:
        spec = self.loaded.contract.webhook
        assert spec is not None
        secret = self.secrets.get(
            secret_name_for(self._webhook_template, self.tenant_id, version)
        ).reveal()
        headers: dict[str, str] = {}
        stamp: str | None = None
        if spec.timestamp_header is not None:
            now = datetime.now(UTC)
            stamp = {
                "unix_seconds": str(int(now.timestamp())),
                "unix_millis": str(int(now.timestamp() * 1000)),
                "iso8601": now.isoformat(),
            }[spec.timestamp_format]
            headers[spec.timestamp_header] = stamp
        headers[spec.signature_header] = verifier.sign(secret, stamp, body)
        if spec.delivery_id_header is not None:
            headers[spec.delivery_id_header] = f"cert-{uuid4()}"
        return headers

    def _posting(self) -> JobPosting:
        job_id = UUID("00000000-0000-4000-8000-0000000000aa")
        return JobPosting(
            job_id=job_id,
            external_id=f"hp-{job_id}",
            title="Certification job (synthetic)",
            description="Synthetic job posted by the connector certification harness.",
            company_name="Certification Tenant",
            location="Bengaluru",
            seniority=None,
        )

    async def _first_profile_id(self, rig: _Rig, result: ScenarioResult) -> str | None:
        contract = self.loaded.contract
        if contract.search is not None:
            page = await rig.connector.search(
                SourcingQuerySpec(keywords=("java",), locations=(), min_years=None, max_years=None),
                None,
            )
            result.check("search returns a page", True, observed={"ids": len(page.profile_ids)})
            if page.profile_ids:
                return page.profile_ids[0]
        for subject in ReconciliationSubject:
            if rig.connector.supports_listing(subject):
                now = datetime.now(UTC)
                listing = await rig.connector.list_records(
                    subject, now - timedelta(days=1), now, None
                )
                if listing.items:
                    return listing.items[0].source_profile_id
        return None

    # --- scenarios ---

    async def success(self, rig: _Rig, result: ScenarioResult) -> None:
        with tenant_scope(self.tenant_id):
            profile_id = await self._first_profile_id(rig, result)
            if profile_id is None:
                result.notes.append("the sandbox returned no candidate to fetch")
            else:
                raw = await rig.connector.get_profile(profile_id)
                candidate = rig.connector.to_sourced_candidate(raw)
                populated = sorted(
                    name
                    for name, value in candidate.model_dump(exclude={"schema_version"}).items()
                    if value not in (None, (), [], "")
                )
                result.check(
                    "profile maps to sourced-candidate-v1", True, observed={"fields": populated}
                )
                if candidate.resume is not None and self.loaded.contract.cv is not None:
                    cv = await rig.connector.download_resume(candidate.resume)
                    result.check(
                        "CV downloads",
                        len(cv.content) > 0,
                        expected="non-empty",
                        observed={"bytes": len(cv.content), "content_type": cv.content_type},
                    )
            if self.loaded.contract.job_posts is not None:
                if self.allow_job_post:
                    posted = await rig.connector.publish_job(self._posting())
                    result.check(
                        "job post accepted",
                        True,
                        observed={
                            "provider_status": posted.provider_status,
                            "accepted_async": posted.accepted_async,
                            "has_provider_ref": posted.provider_job_ref is not None,
                        },
                    )
                else:
                    result.notes.append("job posting skipped (no --allow-job-post)")
        self._webhook_success(rig, result)

    def _webhook_success(self, rig: _Rig, result: ScenarioResult) -> None:
        verifier = rig.verifier
        if verifier is None:
            result.notes.append("the contract defines no webhook")
            return
        if self.captured_webhook is not None:
            headers = {k.lower(): v for k, v in dict(self.captured_webhook["headers"]).items()}
            body = base64.b64decode(self.captured_webhook["body_base64"])
            now_text = self.captured_webhook.get("received_at")
            now = datetime.fromisoformat(now_text) if now_text else datetime.now(UTC)
            try:
                delivery = verifier.verify(
                    tenant_id=self.tenant_id, body=body, headers=headers, now=now
                )
                batch = rig.connector.parse_webhook(body)
            except Exception as exc:  # noqa: BLE001 - the failure is the evidence
                result.check(
                    "captured partner webhook verifies and parses",
                    False,
                    observed={"rejection": type(exc).__name__},
                )
            else:
                result.check(
                    "captured partner webhook verifies and parses",
                    True,
                    observed={
                        "credential_version": delivery.credential_version,
                        "profiles": len(batch.profiles),
                    },
                )
        elif self.mode == "sandbox":
            result.notes.append("no captured partner webhook given (--captured-webhook)")
        body = self._sample_webhook()
        if body is None:
            result.notes.append("no webhook example in the contract fixtures")
            return
        current, _ = self._versions("webhook_secret")
        headers = self._signed_headers(verifier, body, current)
        delivery = verifier.verify(
            tenant_id=self.tenant_id, body=body, headers=headers, now=datetime.now(UTC)
        )
        batch = rig.connector.parse_webhook(body)
        mapped = [rig.connector.to_sourced_candidate(item.payload) for item in batch.profiles]
        result.check(
            "signed contract-example webhook verifies, parses and maps",
            len(mapped) == len(batch.profiles) > 0,
            expected=">0 profiles",
            observed={"profiles": len(mapped), "credential_version": delivery.credential_version},
        )
        tampered = body + b" "
        try:
            verifier.verify(
                tenant_id=self.tenant_id, body=tampered, headers=headers, now=datetime.now(UTC)
            )
            rejected = False
        except Exception:  # noqa: BLE001 - any rejection is the expected outcome
            rejected = True
        result.check("tampered body is rejected", rejected, expected=True, observed=rejected)

    async def duplicate(self, rig: _Rig, result: ScenarioResult) -> None:
        verifier = rig.verifier
        body = self._sample_webhook()
        if verifier is not None and body is not None:
            current, _ = self._versions("webhook_secret")
            headers = self._signed_headers(verifier, body, current)
            ledger: set[str] = set()
            outcomes = []
            for _ in range(2):
                delivery = verifier.verify(
                    tenant_id=self.tenant_id, body=body, headers=headers, now=datetime.now(UTC)
                )
                outcomes.append(delivery.delivery_id not in ledger)
                ledger.add(delivery.delivery_id)
            result.check(
                "replayed delivery is a duplicate",
                outcomes == [True, False],
                expected=[True, False],
                observed=outcomes,
            )
            first, second = rig.connector.parse_webhook(body), rig.connector.parse_webhook(body)
            result.check(
                "event id is stable (event-level dedupe key)",
                first.event_id == second.event_id,
                expected=True,
                observed=first.event_id == second.event_id,
            )
        with tenant_scope(self.tenant_id):
            profile_id = await self._first_profile_id(rig, result)
            if profile_id is not None:
                one = await rig.connector.get_profile(profile_id)
                two = await rig.connector.get_profile(profile_id)
                result.check(
                    "re-fetched profile has the same payload digest",
                    payload_digest(one) == payload_digest(two),
                    expected=True,
                    observed={"digest": _digest(payload_digest(one))},
                )
            if self.loaded.contract.job_posts is not None and self.allow_job_post:
                before = len(rig.injector.bodies)
                posting = self._posting()
                await rig.connector.publish_job(posting)
                await rig.connector.publish_job(posting)
                sent = rig.injector.bodies[before:]
                keyed = all(posting.external_id.encode() in body for body in sent)
                result.check(
                    "job post retries carry the same external id",
                    keyed and len(sent) >= 2,
                    expected=True,
                    observed={"requests": len(sent), "same_external_id": keyed},
                )

    async def _expect_failure(
        self,
        rig: _Rig,
        result: ScenarioResult,
        call: Callable[[], Awaitable[Any]],
        expected: ErrorClass,
        label: str,
    ) -> ProviderError | None:
        try:
            with tenant_scope(self.tenant_id):
                await call()
        except ProviderError as exc:
            result.error_classes_observed.append(exc.error_class.value)
            result.check(
                label, classify(exc) is expected, expected=expected.value,
                observed={"class": exc.error_class.value, "code": exc.code},
            )
            return exc
        result.check(label, False, expected=expected.value, observed="no error")
        return None

    def _profile_call(self, rig: _Rig) -> Callable[[], Awaitable[Any]]:
        return lambda: rig.connector.get_profile("certification-probe")

    async def timeout(self, rig: _Rig, result: ScenarioResult) -> None:
        result.induced = True
        rig.injector.fault = "timeout"
        exc = await self._expect_failure(
            rig, result, self._profile_call(rig), ErrorClass.RETRYABLE, "timeout is retryable"
        )
        attempts = rig.connector.transport.policy.max_attempts
        result.check(
            "retried with backoff up to the policy limit",
            rig.injector.requests == attempts and len(rig.sleeps) == attempts - 1,
            expected={"requests": attempts, "waits": attempts - 1},
            observed={"requests": rig.injector.requests, "waits": len(rig.sleeps)},
        )
        result.check("error code is timeout", exc is not None and exc.code == "timeout")
        self._health_recorded(rig, result, succeeded=False)

    async def malformed(self, rig: _Rig, result: ScenarioResult) -> None:
        result.induced = True
        rig.injector.fault = "malformed"
        await self._expect_failure(
            rig, result, self._profile_call(rig), ErrorClass.PERMANENT,
            "malformed profile response is permanent",
        )
        rig.injector.fault = None
        try:
            rig.connector.parse_webhook(b'{"not": "the contract shape"}')
            rejected = False
        except WebhookPayloadError:
            rejected = True
        result.check(
            "malformed webhook body is rejected", rejected, expected=True, observed=rejected
        )
        try:
            rig.connector.to_sourced_candidate({"unexpected": True})
            mapped = True
        except MappingError as exc:
            mapped = False
            result.notes.append(f"mapping reason: {exc.reason}")
        result.check("profile without required fields is quarantined", not mapped)

    async def quota(self, rig: _Rig, result: ScenarioResult) -> None:
        result.induced = True
        rig.injector.fault = "throttle"
        exc = await self._expect_failure(
            rig, result, self._profile_call(rig), ErrorClass.QUOTA, "429 is a quota error"
        )
        retry_after = exc.retry_after_seconds if isinstance(exc, ProviderQuotaError) else None
        result.check(
            "Retry-After is honoured",
            retry_after is not None and abs(retry_after - _INDUCED_RETRY_AFTER) < 1,
            expected=_INDUCED_RETRY_AFTER,
            observed=retry_after,
        )
        before = rig.injector.requests
        rig.injector.fault = None
        await self._expect_failure(
            rig, result, self._profile_call(rig), ErrorClass.QUOTA,
            "the blocked bucket refuses the next call",
        )
        result.check(
            "no partner request while blocked",
            rig.injector.requests == before,
            expected=before,
            observed=rig.injector.requests,
        )
        # Own budget: a one-token bucket refuses the second call without a request.
        fresh = self._rig()
        contract = self.loaded.contract
        tiny = contract.quota.model_copy(update={"capacity": 1, "refill_per_minute": 0.001})
        fresh.connector.transport.contract = contract.model_copy(update={"quota": tiny})
        try:
            with tenant_scope(self.tenant_id):
                try:
                    await fresh.connector.get_profile("certification-probe")
                except ProviderError as first_error:
                    if isinstance(first_error, ProviderQuotaError):
                        raise
                sent = fresh.injector.requests
                await self._expect_failure(
                    fresh, result, self._profile_call(fresh), ErrorClass.QUOTA,
                    "an exhausted tenant budget refuses the call",
                )
                result.check(
                    "budget refusal sends nothing",
                    fresh.injector.requests == sent,
                    expected=sent,
                    observed=fresh.injector.requests,
                )
        finally:
            await fresh.client.aclose()

    async def credential_rotation(self, rig: _Rig, result: ScenarioResult) -> None:
        current, following = self._versions("credential")
        if following is None:
            result.status = "skipped"
            result.notes.append(
                f"no next credential version configured "
                f"({self.provider.value}_next_credential_version)"
            )
            return
        if self.mode == "offline":
            result.induced = True
            credential = rig.connector.transport.auth.credential(self.tenant_id, current)
            rejected = credential.client_id or credential.api_key
            assert rejected is not None
            rig.injector.rejected_credentials.add(rejected)
        else:
            result.notes.append(
                "sandbox: the current version must hold a revoked credential and the next a "
                "valid one"
            )
        with tenant_scope(self.tenant_id):
            profile_id = await self._first_profile_id(rig, result)
            if profile_id is not None:
                await rig.connector.get_profile(profile_id)
        outcomes = [outcome for _, _, outcome in rig.state.outcomes if outcome.succeeded]
        used = outcomes[-1].credential_version if outcomes else None
        result.check(
            "calls succeed on the next version",
            used == following,
            expected=following,
            observed=used,
        )
        result.check(
            "rotation is flagged for promotion",
            bool(outcomes and outcomes[-1].rotation_pending),
            expected=True,
        )
        verifier = rig.verifier
        body = self._sample_webhook()
        _, next_webhook = self._versions("webhook_secret")
        if verifier is not None and body is not None and next_webhook is not None:
            headers = self._signed_headers(verifier, body, next_webhook)
            delivery = verifier.verify(
                tenant_id=self.tenant_id, body=body, headers=headers, now=datetime.now(UTC)
            )
            result.check(
                "webhook signed with the next secret is accepted",
                delivery.credential_version == next_webhook,
                expected=next_webhook,
                observed=delivery.credential_version,
            )

    async def outage(self, rig: _Rig, result: ScenarioResult) -> None:
        result.induced = True
        rig.injector.fault = "outage"
        exc = await self._expect_failure(
            rig, result, self._profile_call(rig), ErrorClass.RETRYABLE, "5xx outage is retryable"
        )
        result.check("error code is http_503", exc is not None and exc.code == "http_503")
        self._health_recorded(rig, result, succeeded=False)
        rig.injector.fault = None
        with tenant_scope(self.tenant_id):
            profile_id = await self._first_profile_id(rig, result)
            if profile_id is not None:
                await rig.connector.get_profile(profile_id)
        self._health_recorded(rig, result, succeeded=True)

    async def reconciliation(self, rig: _Rig, result: ScenarioResult) -> None:
        subjects = [s for s in ReconciliationSubject if rig.connector.supports_listing(s)]
        if not subjects:
            result.check(
                "the contract defines a reconciliation listing", False, expected=">=1 listing"
            )
            return
        now = datetime.now(UTC)
        start = now - timedelta(days=1)
        for subject in subjects:
            items: list[ProviderRecordRef] = []
            cursor: str | None = None
            pages = 0
            with tenant_scope(self.tenant_id):
                while pages < 5:
                    page = await rig.connector.list_records(subject, start, now, cursor)
                    items.extend(page.items)
                    pages += 1
                    cursor = page.next_cursor
                    if cursor is None:
                        break
            result.check(
                f"{subject.value} listing pages",
                True,
                observed={"pages": pages, "items": len(items)},
            )
            # Compare against a synthetic local snapshot: the first provider record is held
            # locally, one local-only record changed mid-window, the rest are missing locally.
            local = [
                LocalRecord(item.source_profile_id, item.provider_job_ref, item.last_modified)
                for item in items[:1]
            ]
            local.append(LocalRecord("certification-local-only", None, now - timedelta(hours=12)))
            known = {
                _recon_key(subject, record.source_profile_id, record.provider_job_ref)
                for record in local
            }
            expected_missing = len(
                {
                    _recon_key(subject, item.source_profile_id, item.provider_job_ref)
                    for item in items
                }
                - known
            )
            complete = cursor is None
            found = compare(
                subject,
                items,
                local,
                known_keys=known,
                window_start=start,
                window_end=now,
                edge=timedelta(minutes=30),
                provider_list_complete=complete,
            )
            kinds = [discrepancy.kind for discrepancy in found]
            result.check(
                f"{subject.value}: local-only record reported as missing at provider",
                kinds.count(DiscrepancyKind.MISSING_AT_PROVIDER) == (1 if complete else 0),
                expected=1 if complete else 0,
                observed=kinds.count(DiscrepancyKind.MISSING_AT_PROVIDER),
            )
            result.check(
                f"{subject.value}: provider records we lack reported as missing locally",
                kinds.count(DiscrepancyKind.MISSING_LOCALLY) == expected_missing,
                expected=expected_missing,
                observed=kinds.count(DiscrepancyKind.MISSING_LOCALLY),
            )
        result.notes.append("reconciliation only records discrepancies; it issues no deletes")

    def _health_recorded(self, rig: _Rig, result: ScenarioResult, *, succeeded: bool) -> None:
        last = rig.state.outcomes[-1][2] if rig.state.outcomes else None
        result.check(
            f"health records the {'success' if succeeded else 'failure'}",
            last is not None and last.succeeded is succeeded,
            expected=succeeded,
            observed=None if last is None else last.succeeded,
        )

    # --- run ---

    async def run(self, only: tuple[str, ...] = SCENARIOS) -> dict[str, Any]:
        started = datetime.now(UTC)
        results: list[ScenarioResult] = []
        for name in only:
            result = ScenarioResult(name=name, started_at=datetime.now(UTC).isoformat())
            rig = self._rig()
            clock = time.monotonic()
            try:
                await getattr(self, name)(rig, result)
            except ProviderError as exc:
                result.status = "failed"
                result.error_classes_observed.append(exc.error_class.value)
                result.notes.append(f"unexpected {exc.error_class.value} error: {exc.code}")
            except Exception as exc:  # noqa: BLE001 - recorded as evidence, never re-raised
                result.status = "error"
                result.notes.append(f"harness error: {type(exc).__name__}")
            finally:
                await rig.client.aclose()
            result.duration_ms = int((time.monotonic() - clock) * 1000)
            result.http_requests = rig.injector.requests
            result.finish()
            results.append(result)
        return self._evidence(started, results)

    def _evidence(self, started: datetime, results: list[ScenarioResult]) -> dict[str, Any]:
        contract = self.loaded.contract
        counts = {
            status: sum(1 for r in results if r.status == status)
            for status in ("passed", "failed", "skipped", "error")
        }
        all_passed = counts["passed"] == len(SCENARIOS) and len(results) == len(SCENARIOS)
        base_url = str(getattr(self.settings, f"{self.provider.value}_base_url"))
        return {
            "schema": EVIDENCE_SCHEMA,
            "run_id": str(uuid4()),
            "generated_at": datetime.now(UTC).isoformat(),
            "started_at": started.isoformat(),
            "service": {"name": "hiring-platform", "version": __version__},
            "environment": self.settings.environment,
            "mode": self.mode,
            "provider": self.provider.value,
            "connector": {
                "name": f"{self.provider.value}-partner",
                "kind": "partner",
                "base_url_host": httpx.URL(base_url).host,
            },
            "contract": {
                "id": contract.contract_id,
                "version": contract.version,
                "sha256": self.loaded.sha256,
                "certification_status": contract.certification.status,
                "source": contract.certification.source,
            },
            "tenant_digest": _digest(str(self.tenant_id)),
            "scenarios": [result.as_dict() for result in results],
            "summary": {**counts, "required": list(SCENARIOS)},
            # Evidence supports certification only from a sandbox run where every required
            # scenario passed. A human reviewer still signs off (P5-REQ-078 criterion 3).
            "certifiable": self.mode == "sandbox" and all_passed,
        }


# --- command line -----------------------------------------------------------------------------


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="hiring-platform-certify-connector",
        description="Run the connector certification scenarios and write evidence JSON.",
    )
    parser.add_argument("--provider", required=True, choices=[p.value for p in SourceProvider])
    parser.add_argument("--mode", choices=["offline", "sandbox"], default="offline")
    parser.add_argument("--tenant", type=UUID, default=UUID("00000000-0000-4000-8000-000000000001"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--captured-webhook",
        type=Path,
        help='JSON {"headers": {...}, "body_base64": "...", "received_at": "<ISO-8601>"}',
    )
    parser.add_argument("--allow-job-post", action="store_true")
    parser.add_argument("--scenario", action="append", choices=list(SCENARIOS))
    return parser.parse_args(argv)


def run(argv: list[str] | None = None) -> None:
    args = _parse(argv)
    settings = Settings()
    provider = SourceProvider(args.provider)
    secrets: SecretProviderPort | None = None
    if args.mode == "sandbox":
        secrets = require_secret_provider(
            None, backend=settings.secret_provider_backend, environment=settings.environment
        )
    captured = None
    if args.captured_webhook is not None:
        captured = json.loads(args.captured_webhook.read_text(encoding="utf-8"))
    harness = CertificationHarness(
        settings,
        provider,
        mode=args.mode,
        tenant_id=args.tenant,
        secrets=secrets,
        captured_webhook=captured,
        allow_job_post=args.allow_job_post,
    )
    only = tuple(args.scenario) if args.scenario else SCENARIOS
    evidence = asyncio.run(harness.run(only))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(evidence, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    summary = evidence["summary"]
    print(
        f"{provider.value} {args.mode}: {summary['passed']} passed, {summary['failed']} failed, "
        f"{summary['skipped']} skipped, {summary['error']} errors -> {args.out}"
    )
    sys.exit(0 if summary["failed"] == 0 and summary["error"] == 0 else 1)


if __name__ == "__main__":
    run()
