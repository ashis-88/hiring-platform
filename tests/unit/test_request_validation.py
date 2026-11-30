"""The vendored schema plus semantic checks reject what the Outreach_Service would reject."""

import base64
import copy
import hashlib
from typing import Any

import pytest

from hiring_platform.forwarding.builder import outreach_schema, validate_request
from tests.factories import future_local
from tests.outreach_contract import outreach_errors

CV = b"%PDF-1.7 resume"


def payload() -> dict[str, Any]:
    return {
        "contract_version": "outreach-request-v1",
        "submitted_at": "2025-08-30T10:00:00Z",
        "candidate": {
            "full_name": "Priya Sharma",
            "email": "priya@example.in",
            "phone": "+919845012345",
            "location": "Bengaluru",
            "total_experience_years": 5.25,
            "claimed_skills": ["Java", "AWS"],
        },
        "cv": {
            "filename": "priya.pdf",
            "media_type": "application/pdf",
            "content_base64": base64.b64encode(CV).decode(),
            "sha256_checksum": hashlib.sha256(CV).hexdigest(),
        },
        "job_description": {"title": "Java Developer", "full_text": "Build services."},
        "skill_requirements": {
            "required": [{"requirement_id": "java", "name": "Java", "minimum_years": 3}],
            "preferred": [{"requirement_id": "aws", "name": "AWS"}],
        },
        "role_context": {
            "role_title": "Java Developer",
            "company_name": "Acme",
            "company_location": "Bengaluru",
        },
        "allowed_slots": [
            {
                "local_start": future_local(5),
                "timezone_name": "Asia/Kolkata",
                "duration_minutes": 45,
            }
        ],
    }


def test_vendored_schema_records_its_source_commit() -> None:
    assert "commit" in outreach_schema()["$comment"]


def test_valid_payload_passes_both_validators() -> None:
    assert validate_request(payload()) == []
    assert outreach_errors(payload()) == []


def mutate(path: list[str | int], value: Any) -> dict[str, Any]:
    body = copy.deepcopy(payload())
    target: Any = body
    for part in path[:-1]:
        target = target[part]
    if value is KeyError:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return body


@pytest.mark.parametrize(
    ("path", "value", "code"),
    [
        (["candidate", "email"], None, "schema_type"),
        (["candidate", "unknown"], "x", "schema_additionalProperties"),
        (["candidate", "full_name"], KeyError, "schema_required"),
        (["skill_requirements", "required"], [], "required_skills_empty"),
        (["skill_requirements", "preferred"], [{"requirement_id": "java", "name": "J"}],
         "duplicate_skill_requirement"),
        (["allowed_slots", 0, "timezone_name"], "Mars/Base", "unknown_timezone"),
        (["allowed_slots", 0, "local_start"], "2030-03-10T02:30", "nonexistent_local_time"),
        (["cv", "sha256_checksum"], "0" * 64, "cv_checksum_mismatch"),
    ],
)  # fmt: skip
def test_invalid_payloads_are_rejected_by_both(
    path: list[str | int], value: Any, code: str
) -> None:
    body = mutate(path, value)
    if path[-1] == "local_start":
        body["allowed_slots"][0]["timezone_name"] = "America/New_York"
    ours = [problem.code for problem in validate_request(body)]
    assert code in ours, ours
    assert outreach_errors(body), "the Outreach_Service accepted what we rejected"
