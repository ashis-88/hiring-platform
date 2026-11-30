"""Request-body builders shared by tests."""

from datetime import UTC, datetime, timedelta
from typing import Any


def future_local(days: int = 7, hour: int = 10) -> str:
    moment = datetime.now(UTC) + timedelta(days=days)
    return moment.replace(hour=hour, minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")


def job_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "title": "Senior Java Developer",
        "jd_full_text": (
            "Build and run Spring Boot microservices on AWS for our payments platform. "
            "You will own services end to end."
        ),
        "role_title": "Senior Java Developer",
        "company_name": "Acme Payments",
        "company_location": "Bengaluru, India",
        "seniority": "Senior",
        "required_skills": [
            {"requirement_id": "java", "name": "Java", "minimum_years": 4},
            {"requirement_id": "spring-boot", "name": "Spring Boot"},
        ],
        "preferred_skills": [{"requirement_id": "aws", "name": "AWS"}],
        "slots": [
            {
                "local_start": future_local(7),
                "timezone_name": "Asia/Kolkata",
                "duration_minutes": 45,
            },
            {
                "local_start": future_local(8),
                "timezone_name": "Asia/Kolkata",
                "duration_minutes": 45,
            },
        ],
        "match_filter": {
            "min_years": "3",
            "max_years": "10",
            "locations": ["Bengaluru", "Pune"],
            "min_required_skills": 1,
        },
    }
    body.update(overrides)
    return body
