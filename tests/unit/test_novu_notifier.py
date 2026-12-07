"""Novu operator notifier over a mocked HTTP transport (V2 task 12.1)."""

import json
from uuid import UUID

import httpx
import pytest

from hiring_platform.managed.novu import NovuOperatorNotifier, novu_transaction_id
from hiring_platform.readiness import ReadinessFailure, ReadinessFailureCode
from hiring_platform.security.secrets import SecretNotFoundError, SecretValue
from hiring_platform.workers.errors import PermanentCommandError, RetryableCommandError

TENANT = UUID("11111111-1111-4111-8111-111111111111")
ACCEPTED = {"data": {"acknowledged": True, "status": "processed", "transactionId": "t"}}


class RotatingSecrets:
    def __init__(self, value: str | None = "key-v1") -> None:
        self.value = value
        self.invalidated: list[str] = []

    def get(self, name: str) -> SecretValue:
        if self.value is None:
            raise SecretNotFoundError(name)
        return SecretValue(self.value)

    def probe(self) -> None:
        return None

    def invalidate(self, name: str) -> None:
        self.invalidated.append(name)


def notifier(
    responses: list[httpx.Response], seen: list[httpx.Request], secrets: RotatingSecrets
) -> NovuOperatorNotifier:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return responses.pop(0)

    return NovuOperatorNotifier(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        secrets=secrets,
        api_key_secret="novu-api-key",
        workflow_id="hp-operator-alert",
        topic_key="hp-operators",
        base_url="https://novu.example",
    )


async def test_trigger_is_idempotent_and_redacted() -> None:
    seen: list[httpx.Request] = []
    alerts = notifier([httpx.Response(201, json=ACCEPTED)], seen, RotatingSecrets())
    await alerts.notify(
        TENANT,
        "command_dead_lettered",
        {"subject": "cmd-1", "reason": "candidate jane@example.com rejected"},
    )
    request = seen[0]
    assert request.url == httpx.URL("https://novu.example/v1/events/trigger")
    assert request.headers["authorization"] == "ApiKey key-v1"
    expected = novu_transaction_id(TENANT, "command_dead_lettered", "cmd-1")
    assert request.headers["idempotency-key"] == expected
    body = json.loads(request.content)
    assert body["transactionId"] == expected
    assert body["to"] == [{"type": "Topic", "topicKey": "hp-operators"}]
    assert "jane@example.com" not in request.content.decode()
    assert "traceparent" not in request.headers


async def test_unauthorized_invalidates_the_cached_key_and_retries() -> None:
    seen: list[httpx.Request] = []
    secrets = RotatingSecrets()
    alerts = notifier([httpx.Response(401)], seen, secrets)
    with pytest.raises(RetryableCommandError):
        await alerts.notify(TENANT, "c", {"subject": "s"})
    assert secrets.invalidated == ["novu-api-key"]


@pytest.mark.parametrize("status", [409, 429, 500, 503])
async def test_transient_statuses_are_retryable(status: int) -> None:
    alerts = notifier([httpx.Response(status)], [], RotatingSecrets())
    with pytest.raises(RetryableCommandError):
        await alerts.notify(TENANT, "c", {"subject": "s"})


async def test_other_client_errors_are_permanent() -> None:
    alerts = notifier([httpx.Response(422)], [], RotatingSecrets())
    with pytest.raises(PermanentCommandError):
        await alerts.notify(TENANT, "c", {"subject": "s"})


async def test_an_unprocessed_trigger_is_not_reported_as_delivered() -> None:
    unprocessed = {"data": {"acknowledged": True, "status": "no_workflow_steps_defined"}}
    alerts = notifier([httpx.Response(201, json=unprocessed)], [], RotatingSecrets())
    with pytest.raises(PermanentCommandError):
        await alerts.notify(TENANT, "c", {"subject": "s"})


async def test_missing_api_key_is_retryable() -> None:
    alerts = notifier([], [], RotatingSecrets(value=None))
    with pytest.raises(RetryableCommandError):
        await alerts.notify(TENANT, "c", {"subject": "s"})


async def test_readiness_lists_integrations_without_triggering() -> None:
    seen: list[httpx.Request] = []
    alerts = notifier([httpx.Response(200, json={"data": []})], seen, RotatingSecrets())
    await alerts.readiness_check()
    assert [(r.method, r.url.path) for r in seen] == [("GET", "/v1/integrations")]


async def test_readiness_maps_a_refused_key_to_access_denied() -> None:
    alerts = notifier([httpx.Response(403)], [], RotatingSecrets())
    with pytest.raises(ReadinessFailure) as raised:
        await alerts.readiness_check()
    assert raised.value.code is ReadinessFailureCode.ACCESS_DENIED
