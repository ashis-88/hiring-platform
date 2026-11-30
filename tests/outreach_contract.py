"""Access to the real Outreach_Service intake validator, when its checkout is next to this repo.

Contract tests run our built requests through the Outreach_Service's own ``validate_submission``
(schema plus semantic policy), which is stronger than the vendored JSON schema alone. Without the
sibling checkout the tests that need it are skipped.
"""

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

CHECKOUT = Path(__file__).resolve().parents[2] / "ai_agentic_Calling_Emailing_and_Scheduling"


def outreach_errors(payload: dict[str, Any], *, at: datetime | None = None) -> list[str]:
    source = CHECKOUT / "src"
    if not (source / "candidate_outreach").exists():
        pytest.skip("Outreach_Service checkout not found next to this repository")
    if str(source) not in sys.path:
        sys.path.append(str(source))
    from candidate_outreach.intake.validation import (
        OUTREACH_REQUEST_V1,
        VALIDATION_POLICY_V1,
        validate_submission,
    )

    _, outcome = validate_submission(
        payload,
        contract_version=OUTREACH_REQUEST_V1,
        policy_version=VALIDATION_POLICY_V1,
        evaluated_at=at or datetime.now(UTC),
    )
    return [f"{'.'.join(map(str, e.location))}:{e.code}" for e in outcome.errors]
