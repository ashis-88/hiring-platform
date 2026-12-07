"""``GET /ready``: the composition and every non-mutating capability probe (V2 task 12.1).

Unauthenticated and outside the versioned API, like the AI HRMS runtimes' and the Candidate
Engagement Service's ``/ready``. 200 when every probe passes, 503 otherwise. The body lists each
port's adapter (``{port, kind, name}``) and each probe's result with a fixed failure code and a
static detail. It never contains a provider error message, a secret, a setting value or candidate
data. ``/v1/health/ready`` keeps its ``{status, checks}`` contract.
"""

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from hiring_platform.api.dependencies import ContainerDep

router = APIRouter(tags=["health"])


@router.get("/ready")
async def ready(container: ContainerDep) -> JSONResponse:
    report = await container.readiness_report()
    return JSONResponse(
        report.as_document(),
        status_code=200 if report.ready else 503,
        headers={"Cache-Control": "no-store"},
    )
