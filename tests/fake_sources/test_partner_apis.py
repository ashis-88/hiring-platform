import io
import zipfile

from fastapi.testclient import TestClient

from tests.fake_sources.conftest import LINKEDIN_HEADERS, NAUKRI_HEADERS


def test_naukri_requires_api_key(fake: TestClient) -> None:
    assert fake.get("/naukri/v1/search").status_code == 401
    assert fake.get("/naukri/v1/search", headers={"X-Api-Key": "wrong"}).status_code == 401


def test_linkedin_requires_bearer_token(fake: TestClient) -> None:
    assert fake.get("/linkedin/v2/talentSearch").status_code == 401
    bad = fake.get("/linkedin/v2/talentSearch", headers={"Authorization": "Bearer nope"})
    assert bad.status_code == 401


def test_naukri_cursor_paging_covers_every_result_once(fake: TestClient) -> None:
    seen: list[str] = []
    cursor: str | None = None
    total = None
    while True:
        params = {"pageSize": 7, **({"cursor": cursor} if cursor else {})}
        body = fake.get("/naukri/v1/search", params=params, headers=NAUKRI_HEADERS).json()
        total = body["total"]
        seen += [item["profileId"] for item in body["results"]]
        cursor = body["nextCursor"]
        if cursor is None:
            break
    assert len(seen) == total == len(set(seen))
    assert total > 0


def test_naukri_rejects_forged_cursor(fake: TestClient) -> None:
    response = fake.get("/naukri/v1/search", params={"cursor": "!!"}, headers=NAUKRI_HEADERS)
    assert response.status_code == 400


def test_naukri_filters(fake: TestClient) -> None:
    body = fake.get(
        "/naukri/v1/search",
        params={"keywords": "java", "minExp": 3, "maxExp": 10, "pageSize": 100},
        headers=NAUKRI_HEADERS,
    ).json()
    for item in body["results"]:
        years = item["totalExperience"]["years"] + item["totalExperience"]["months"] / 12
        assert 3 <= years <= 10


def test_naukri_profile_and_resume(fake: TestClient) -> None:
    first = fake.get("/naukri/v1/search", headers=NAUKRI_HEADERS).json()["results"][0]
    profile = fake.get(f"/naukri/v1/profiles/{first['profileId']}", headers=NAUKRI_HEADERS).json()
    assert set(profile) >= {
        "profileId", "name", "emailId", "mobile", "currentLocation", "totalExperience",
        "keySkills", "noticePeriod", "resume", "lastModified", "profileUrl",
    }  # fmt: skip
    assert isinstance(profile["keySkills"], str)
    if profile["resume"] is not None:
        resume = fake.get(
            f"/naukri/v1/resumes/{profile['resume']['resumeId']}", headers=NAUKRI_HEADERS
        )
        assert resume.status_code == 200
        assert resume.headers["content-type"].startswith(profile["resume"]["mimeType"])


def test_linkedin_offset_paging_and_profile(fake: TestClient) -> None:
    page = fake.get(
        "/linkedin/v2/talentSearch", params={"start": 0, "count": 5}, headers=LINKEDIN_HEADERS
    ).json()
    assert page["paging"]["count"] == len(page["elements"]) <= 5
    person_id = page["elements"][0]["id"]
    assert person_id.startswith("urn:li:person:")
    person = fake.get(f"/linkedin/v2/people/{person_id}", headers=LINKEDIN_HEADERS).json()
    assert "totalExperience" not in person
    assert person["positions"] and "startDate" in person["positions"][0]
    assert isinstance(person["lastModifiedAt"], int)


def test_every_resume_format_is_well_formed(fake: TestClient) -> None:
    from tests.fake_sources.conftest import state_of

    state = state_of(fake)
    formats_seen = set()
    for provider in ("naukri", "linkedin"):
        for listing in state.dataset.ordered(provider):
            fmt = listing.person.resume_format
            if fmt is None or fmt in formats_seen:
                continue
            from fake_sources.dataset import resume_id_for

            blob = state.dataset.resume(provider, resume_id_for(provider, listing.person))
            assert blob is not None
            if fmt == "pdf":
                assert blob.content.startswith(b"%PDF-")
            elif fmt == "docx":
                assert "word/document.xml" in zipfile.ZipFile(io.BytesIO(blob.content)).namelist()
            else:
                blob.content.decode("utf-8")
            formats_seen.add(fmt)
    assert formats_seen == {"pdf", "docx", "txt"}


def test_unknown_profile_is_404(fake: TestClient) -> None:
    assert fake.get("/naukri/v1/profiles/NK-99999", headers=NAUKRI_HEADERS).status_code == 404
