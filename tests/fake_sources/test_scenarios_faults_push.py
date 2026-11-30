import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from fake_sources.scenarios import OVERSIZED_BYTES, SCENARIOS
from hiring_platform.security.webhook_auth import verify_webhook
from tests.fake_sources.conftest import LINKEDIN_HEADERS, NAUKRI_HEADERS, state_of


def load(fake: TestClient, name: str) -> dict[str, Any]:
    response = fake.post(f"/admin/scenarios/{name}")
    assert response.status_code == 200
    return response.json()  # type: ignore[no-any-return]


def profile(fake: TestClient, provider: str, profile_id: str) -> dict[str, Any]:
    if provider == "naukri":
        url, headers = f"/naukri/v1/profiles/{profile_id}", NAUKRI_HEADERS
    else:
        url, headers = f"/linkedin/v2/people/{profile_id}", LINKEDIN_HEADERS
    return fake.get(url, headers=headers).json()  # type: ignore[no-any-return]


def test_catalogue_lists_every_scenario(fake: TestClient) -> None:
    assert fake.get("/admin/scenarios").json()["scenarios"] == sorted(SCENARIOS)
    assert len(SCENARIOS) >= 10


def test_unknown_scenario_is_404(fake: TestClient) -> None:
    assert fake.post("/admin/scenarios/nope").status_code == 404


def test_happy_path_profiles_are_complete(fake: TestClient) -> None:
    loaded = load(fake, "happy_path")
    assert {p["expectation"] for p in loaded["profiles"]} == {"ready"}
    assert {p["provider"] for p in loaded["profiles"]} == {"naukri", "linkedin"}
    for item in loaded["profiles"]:
        body = profile(fake, item["provider"], item["profile_id"])
        if item["provider"] == "naukri":
            assert body["emailId"] and body["mobile"] and body["resume"]
            assert body["currentLocation"] == "Bengaluru"
        else:
            assert body["emailAddress"] and body["phoneNumbers"] and body["resumeAttachment"]


@pytest.mark.parametrize(
    ("name", "field"),
    [("missing_email", "emailId"), ("missing_resume", "resume")],
)
def test_naukri_missing_fields(fake: TestClient, name: str, field: str) -> None:
    item = load(fake, name)["profiles"][0]
    assert profile(fake, "naukri", item["profile_id"])[field] is None


def test_missing_phone_on_linkedin(fake: TestClient) -> None:
    item = load(fake, "missing_phone")["profiles"][0]
    assert profile(fake, "linkedin", item["profile_id"])["phoneNumbers"] == []


def test_cross_source_duplicate_shares_contacts(fake: TestClient) -> None:
    items = load(fake, "cross_source_duplicate")["profiles"]
    naukri = profile(fake, "naukri", items[0]["profile_id"])
    linkedin = profile(fake, "linkedin", items[1]["profile_id"])
    assert naukri["emailId"] == linkedin["emailAddress"]
    assert naukri["mobile"].replace(" ", "") in linkedin["phoneNumbers"][0]["number"].replace(
        " ", ""
    )


def test_conflicting_contacts(fake: TestClient) -> None:
    first, second, third = load(fake, "conflicting_contacts")["profiles"]
    a = profile(fake, "naukri", first["profile_id"])
    b = profile(fake, "linkedin", second["profile_id"])
    c = profile(fake, "naukri", third["profile_id"])
    assert c["emailId"] == a["emailId"]
    assert c["mobile"].replace(" ", "") in b["phoneNumbers"][0]["number"].replace(" ", "")
    assert third["expectation"] == "duplicate_flag"


def test_malformed_payload_is_served_raw(fake: TestClient) -> None:
    item = load(fake, "malformed_payload")["profiles"][0]
    body = profile(fake, "naukri", item["profile_id"])
    assert "name" not in body
    assert body["totalExperience"] == "lots"


def test_oversized_and_disguised_resumes(fake: TestClient) -> None:
    item = load(fake, "oversized_resume")["profiles"][0]
    ref = profile(fake, "naukri", item["profile_id"])["resume"]["resumeId"]
    big = fake.get(f"/naukri/v1/resumes/{ref}", headers=NAUKRI_HEADERS)
    assert len(big.content) > OVERSIZED_BYTES

    item = load(fake, "disguised_resume")["profiles"][0]
    ref = profile(fake, "naukri", item["profile_id"])["resume"]["resumeId"]
    disguised = fake.get(f"/naukri/v1/resumes/{ref}", headers=NAUKRI_HEADERS)
    assert disguised.headers["content-type"] == "application/pdf"
    assert disguised.content.startswith(b"MZ")


def test_rate_limit_burst_then_recovers(fake: TestClient) -> None:
    load(fake, "rate_limit_burst")
    statuses = [fake.get("/naukri/v1/search", headers=NAUKRI_HEADERS).status_code for _ in range(4)]
    assert statuses == [429, 429, 429, 200]


def test_faults(fake: TestClient) -> None:
    fake.put("/admin/faults", json={"burst_429": 1, "retry_after_seconds": 7})
    limited = fake.get("/naukri/v1/search", headers=NAUKRI_HEADERS)
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "7"

    fake.put("/admin/faults", json={"auth_fail": True, "provider": "linkedin"})
    assert fake.get("/linkedin/v2/talentSearch", headers=LINKEDIN_HEADERS).status_code == 401
    assert fake.get("/naukri/v1/search", headers=NAUKRI_HEADERS).status_code == 200

    fake.put("/admin/faults", json={"error_rate": 1.0})
    assert fake.get("/naukri/v1/search", headers=NAUKRI_HEADERS).status_code == 503

    fake.post("/admin/reset")
    assert fake.get("/naukri/v1/search", headers=NAUKRI_HEADERS).status_code == 200


@pytest.mark.parametrize(
    ("provider", "items_key", "ref_key"),
    [("naukri", "profiles", "jobRef"), ("linkedin", "applicants", "jobPostingUrn")],
)
def test_push_is_signed_with_the_provider_secret(
    fake: TestClient, provider: str, items_key: str, ref_key: str
) -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(202)

    state = state_of(fake)
    state.push_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    response = fake.post(
        "/admin/push",
        json={"provider": provider, "target_url": "http://hp.test/hook", "count": 3,
              "job_ref": "JOB-1"},
    )  # fmt: skip
    assert response.status_code == 200
    assert response.json()["status_code"] == 202
    request = captured[0]
    secret = getattr(state.settings, f"{provider}_webhook_secret")
    timestamp = int(request.headers["x-webhook-timestamp"])
    verify_webhook(
        secret=secret,
        body=request.content,
        headers=dict(request.headers),
        now=timestamp,
        tolerance_seconds=300,
    )
    payload = json.loads(request.content)
    assert len(payload[items_key]) == 3
    assert all(item[ref_key] == "JOB-1" for item in payload[items_key])
