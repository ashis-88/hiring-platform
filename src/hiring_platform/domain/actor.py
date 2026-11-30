"""The acting party of a service call: tenant, audit label and correlation ID."""

from dataclasses import dataclass
from uuid import UUID

SYSTEM_WORKER = "system:worker"


@dataclass(frozen=True, slots=True)
class Actor:
    tenant_id: UUID
    label: str
    correlation_id: UUID

    @classmethod
    def system(cls, tenant_id: UUID, correlation_id: UUID) -> "Actor":
        return cls(tenant_id=tenant_id, label=SYSTEM_WORKER, correlation_id=correlation_id)
